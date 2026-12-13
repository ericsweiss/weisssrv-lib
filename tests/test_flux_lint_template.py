"""ci/validate/flux-lint.yml runs scripts/flux-lint.sh rather than its own copy.

tests/test_flux_lint.py proves the program; this asserts the wiring — both arms
reach the script, and the job keeps what `extra_validation` reads.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from script_loader import SCRIPTS, load_path
from test_flux_lint import NAMESPACE, _write, build_tree

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "ci" / "validate" / "flux-lint.yml"
SCRIPT = REPO / "scripts" / "flux-lint.sh"

ci_yaml = load_path(SCRIPTS / "ci_yaml.py")

_INPUT_RE = re.compile(r"\$\[\[\s*inputs\.([a-zA-Z0-9_]+)\s*\]\]")


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    return build_tree(tmp_path)


def _spec_and_body() -> tuple[dict, str]:
    head, body = TEMPLATE.read_text(encoding="utf-8").split("\n---\n", 1)
    return yaml.safe_load(head)["spec"]["inputs"], body


def _rendered_script() -> str:
    """The job's script with every input replaced by its declared default."""
    inputs, body = _spec_and_body()
    rendered = _INPUT_RE.sub(lambda m: str(inputs[m.group(1)].get("default", "")), body)
    return ci_yaml.parse_ci(rendered)["flux-lint"]["script"][0]


def _before_script() -> str:
    job = ci_yaml.parse_ci(TEMPLATE.read_text(encoding="utf-8"))["$[[ inputs.job_name ]]"]
    return job["before_script"][0]


class TestTheProgramLivesInOneFile:
    """The render program lives in scripts/flux-lint.sh alone; a second copy
    in the job script could drift from it."""

    @pytest.mark.parametrize("fragment", [
        "envsubst --strict",
        "kustomize build",
        "kubeconform",
        "yaml.safe_load_all",
        "FLUX_ENVSUBST_VARS",
    ])
    def test_the_job_script_carries_no_piece_of_the_render_loop(self, fragment):
        assert fragment not in _rendered_script(), (
            "%r belongs in scripts/flux-lint.sh, which both this job and a "
            "consumer's flux:lint task run" % fragment
        )

    @pytest.mark.parametrize("fragment", [
        '"$flux_bin" envsubst --strict', "kustomize build", "kubeconform",
    ])
    def test_the_script_does_carry_it(self, fragment):
        """Mutation guard: the assertions above pass vacuously if the program
        is nowhere."""
        assert fragment in SCRIPT.read_text(encoding="utf-8")


class TestTheJobKeepsWhatExtraValidationReads:
    """`extra_validation` is consumer shell injected into THIS shell, so the
    corpus, the schema version and the ConfigMap exports stay job state."""

    def test_the_corpus_and_schema_version_are_exported_before_the_script(self):
        script = _rendered_script()
        assert "export RENDER_ALL" in script
        assert "export K8S_VER" in script
        assert script.index("export RENDER_ALL") < script.index(
            'bash "$FLUX_LINT_SCRIPT" \\')

    def test_the_configmap_exports_are_evaluated_in_the_job(self):
        assert 'eval "$VARS"' in _rendered_script()

    def test_a_failing_script_does_not_skip_it(self):
        script = _rendered_script()
        assert 'bash "$FLUX_LINT_SCRIPT" \\' in script
        assert "--render-all \"$RENDER_ALL\" || FAILED=1" in script
        assert script.rstrip().endswith("exit $FAILED")


class TestArmScopedInputs:
    def test_substitute_mode_requires_cluster_dir(self):
        """cluster_dir carries a default, so the substitute arm has to check it."""
        assert "cluster_dir is required when substitute=true" in _rendered_script()
        inputs, _body = _spec_and_body()
        assert inputs["cluster_dir"]["default"] == "", (
            "cluster_dir is defaulted so the simple arm need not pass an inert value"
        )

    def test_the_substitute_arm_installs_the_pinned_flux_cli(self):
        before = _before_script()
        assert 'fetch_verified flux.tar.gz "$FLUX_URL" "$FLUX_SHA256"' in before
        # The non-root tenant arm substitutes nothing, so it must not pay for
        # the download: the `else` half takes kubeconform and kustomize only.
        assert "flux" not in before.split("else", 1)[1]

    def test_the_tenant_arm_downloads_into_a_private_directory(self):
        """A fixed /tmp/<name> can be pre-seeded or raced by another process."""
        tenant_arm = _before_script().split("else", 1)[1]
        assert 'DL_DIR="$(mktemp -d)"' in tenant_arm
        assert "/tmp/" not in tenant_arm

    def test_the_substitute_arm_stops_on_a_non_root_runner_before_apt(self):
        """`tags` defaults to [], so a tag-less non-root runner can pick the
        job up; it must fail with the fix named, not as an apt permission error."""
        root_arm = _before_script().split("else", 1)[0]
        guard = next(line.strip() for line in root_arm.splitlines() if "id -u" in line)
        assert root_arm.index(guard) < root_arm.index("apt-get")
        if os.geteuid() == 0:
            pytest.skip("the guard passes as root")
        proc = subprocess.run(["bash", "-c", guard], capture_output=True, text=True)
        assert proc.returncode == 1
        assert "substitute: true needs a root runner" in proc.stderr


class TestTheWiringActuallyRuns:
    """Text assertions cannot tell a correct argv from a plausible one."""

    def _run(self, tree: Path, **env) -> subprocess.CompletedProcess:
        full = {
            "PATH": "%s:%s:/usr/bin:/bin" % (tree / "bin", Path(sys.executable).parent),
            "HOME": os.environ.get("HOME", str(tree)),
            "STUB_RENDERS": str(tree / "renders"),
            "FLUX_LINT_SCRIPT": str(SCRIPT),
            "CRD_CATALOG_REF": "deadbeef",
            "K8S_VERSION_INPUT": "",
        }
        full.update(env)
        return subprocess.run(["bash", "-c", _rendered_script()],
                              cwd=tree, env=full, capture_output=True, text=True)

    def test_the_substitute_arm_lints_the_cluster_dir(self, tree):
        proc = self._run(
            tree, SUBSTITUTE="true",
            CLUSTER_DIR="kubernetes/clusters/demo",
            VERSIONS_CONFIGMAP=(
                "kubernetes/infrastructure/sources/versions-configmap.yaml"),
            FLUX_RENDER_SCRIPT=str(REPO / "scripts" / "flux-env.sh"),
            SKIPPED_SCRIPT=str(REPO / "scripts" / "kubeconform-skipped.py"),
            EXPECTED_SKIPPED_FILE="", REQUIRE_CLUSTER_ROOT="true",
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "Building + validating kubernetes/clusters/demo/apps.yaml" in proc.stdout
        assert "Building cluster root" in proc.stdout

    def test_the_substitute_arm_fails_on_a_rejected_render(self, tree):
        _write(tree / "renders" / "kubernetes_apps.yaml",
               NAMESPACE.replace("demo", "x${conf%/*}"))
        proc = self._run(
            tree, SUBSTITUTE="true",
            CLUSTER_DIR="kubernetes/clusters/demo",
            VERSIONS_CONFIGMAP=(
                "kubernetes/infrastructure/sources/versions-configmap.yaml"),
            FLUX_RENDER_SCRIPT=str(REPO / "scripts" / "flux-env.sh"),
            SKIPPED_SCRIPT=str(REPO / "scripts" / "kubeconform-skipped.py"),
            EXPECTED_SKIPPED_FILE="", REQUIRE_CLUSTER_ROOT="true",
        )
        assert proc.returncode == 1
        assert "fails Flux's strict substitution" in proc.stdout

    def test_the_tenant_arm_builds_the_one_pinned_path(self, tree):
        proc = self._run(tree, SUBSTITUTE="false",
                         CI_PROJECT_DIR=str(tree),
                         KUSTOMIZE_PATH="kubernetes/apps", ALLOWED_SKIPS="0")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "=== kustomize build kubernetes/apps ===" in proc.stdout

    def test_the_tenant_arm_fails_on_an_empty_render(self, tree):
        _write(tree / "renders" / "kubernetes_apps.yaml", "# nothing here\n")
        proc = self._run(tree, SUBSTITUTE="false",
                         CI_PROJECT_DIR=str(tree),
                         KUSTOMIZE_PATH="kubernetes/apps", ALLOWED_SKIPS="0")
        assert proc.returncode == 1
        assert "rendered no document" in proc.stdout

    def test_a_missing_script_is_reported_before_anything_runs(self, tree):
        proc = self._run(tree, SUBSTITUTE="false",
                         FLUX_LINT_SCRIPT="scripts/flux-lint.sh",
                         CI_PROJECT_DIR=str(tree),
                         KUSTOMIZE_PATH="kubernetes/apps", ALLOWED_SKIPS="0")
        assert proc.returncode == 1
        assert "scripts/flux-lint.sh not found" in proc.stdout
        assert "scripts/vendorable-paths.yml" in proc.stdout


KC_PAYLOAD = b"kubeconform-tarball"
KZ_PAYLOAD = b"kustomize-tarball"


def _tenant_install(tmp_path: Path, **pins: str) -> subprocess.CompletedProcess:
    """The before_script's tenant arm with the downloader, tar and both tools
    stubbed; `pins` overrides the job variables the arm reads."""
    import hashlib

    bindir = tmp_path / "stubs"
    bindir.mkdir()
    stubs = {
        # argv: -c <code> <url> <dest>
        "python": (
            "#!/bin/sh\n"
            'case "$4" in\n'
            f'  */kubeconform.tar.gz) printf %s {KC_PAYLOAD.decode()!r} > "$4" ;;\n'
            f'  *) printf %s {KZ_PAYLOAD.decode()!r} > "$4" ;;\n'
            "esac\n"
        ),
        "tar": f'#!/bin/sh\necho "tar $*" >> "{tmp_path}/tar-ran"\n',
        "kubeconform": "#!/bin/sh\nexit 0\n",
        "kustomize": "#!/bin/sh\nexit 0\n",
    }
    for name, body in stubs.items():
        path = bindir / name
        path.write_text(body)
        path.chmod(0o755)
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "CI_PROJECT_DIR": str(tmp_path / "project"),
        "SUBSTITUTE": "false",
        "KUBECONFORM_VERSION": "0.8.0",
        "KUSTOMIZE_VERSION": "5.8.2",
        "KUBECONFORM_SHA256": hashlib.sha256(KC_PAYLOAD).hexdigest(),
        "KUSTOMIZE_SHA256": hashlib.sha256(KZ_PAYLOAD).hexdigest(),
        "KUBECONFORM_SHA512": "",
        "KUSTOMIZE_SHA512": "",
    }
    env.update(pins)
    return subprocess.run(["bash", "-c", _before_script()], env=env,
                          capture_output=True, text=True, timeout=60)


class TestSha512PinsBesideTheSha256:
    """Each tool takes an optional SHA-512 pin; empty keeps today's checks."""

    @pytest.mark.parametrize("tool", ["kubeconform", "kustomize", "helm", "flux"])
    def test_each_tool_has_an_empty_sha512_input(self, tool):
        inputs, _body = _spec_and_body()
        assert inputs[f"{tool}_sha512"]["default"] == ""

    @pytest.mark.parametrize("tool", ["kubeconform", "kustomize", "helm", "flux"])
    def test_each_fetch_passes_its_sha512(self, tool):
        assert f'"${tool.upper()}_SHA512"' in _before_script()

    def test_empty_sha512_pins_install_as_before(self, tmp_path):
        result = _tenant_install(tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "tar-ran").read_text().count("tar ") == 2

    def test_a_mismatched_sha512_aborts_before_tar(self, tmp_path):
        import hashlib

        result = _tenant_install(tmp_path, KUBECONFORM_SHA512="0" * 128,
                                 KUSTOMIZE_SHA512=hashlib.sha512(KZ_PAYLOAD).hexdigest())
        assert result.returncode != 0, result.stdout + result.stderr
        assert not (tmp_path / "tar-ran").exists()

    def test_matching_sha512_pins_install(self, tmp_path):
        import hashlib

        result = _tenant_install(
            tmp_path,
            KUBECONFORM_SHA512=hashlib.sha512(KC_PAYLOAD).hexdigest(),
            KUSTOMIZE_SHA512=hashlib.sha512(KZ_PAYLOAD).hexdigest(),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "tar-ran").read_text().count("tar ") == 2


SUBSTITUTE_PAYLOADS = {
    "kubeconform": b"kubeconform-tarball",
    "kustomize": b"kustomize-tarball",
    "helm": b"helm-tarball",
    "flux": b"flux-tarball",
}


def _substitute_install(tmp_path: Path, cached: tuple = (), **pins: str) -> subprocess.CompletedProcess:
    """The before_script's root arm (`substitute: true`, weisssrv's) with id, apt,
    pip, curl, tar and the tools stubbed; `cached` pre-seeds tarballs in the cache."""
    import hashlib

    bindir = tmp_path / "stubs"
    bindir.mkdir()
    cache = tmp_path / "project" / ".cache" / "flux-lint-tools"
    cache.mkdir(parents=True)
    for tool in cached:
        (cache / f"{tool}.tar.gz").write_bytes(SUBSTITUTE_PAYLOADS[tool])
    # argv: -fsSL -o <dest> <url>
    curl = "#!/bin/sh\n" f'echo "$3" >> "{tmp_path}/curl-ran"\ncase "$3" in\n'
    curl += "".join(f'  */{tool}.tar.gz) printf %s {payload.decode()!r} > "$3" ;;\n'
                    for tool, payload in SUBSTITUTE_PAYLOADS.items())
    curl += "esac\n"
    stubs = {
        "id": "#!/bin/sh\necho 0\n",
        "apt-get": "#!/bin/sh\nexit 0\n",
        "pip": "#!/bin/sh\nexit 0\n",
        "curl": curl,
        "tar": f'#!/bin/sh\necho "tar $*" >> "{tmp_path}/tar-ran"\n',
        **{name: "#!/bin/sh\nexit 0\n" for name in ("kubeconform", "kustomize", "helm", "flux", "envsubst")},
    }
    for name, body in stubs.items():
        path = bindir / name
        path.write_text(body)
        path.chmod(0o755)
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "CI_PROJECT_DIR": str(tmp_path / "project"),
        "SUBSTITUTE": "true",
        "PYYAML_VERSION": "6.0.3",
        "KUBECONFORM_VERSION": "0.8.0",
        "KUSTOMIZE_VERSION": "5.8.2",
        "HELM_VERSION": "4.0.0",
        "FLUX_VERSION": "2.8.0",
    }
    for tool, payload in SUBSTITUTE_PAYLOADS.items():
        env[f"{tool.upper()}_SHA256"] = hashlib.sha256(payload).hexdigest()
        env[f"{tool.upper()}_SHA512"] = ""
    env.update(pins)
    return subprocess.run(["bash", "-c", _before_script()], env=env,
                          capture_output=True, text=True, timeout=60)


def _tarred(tmp_path: Path) -> list:
    log = tmp_path / "tar-ran"
    lines = log.read_text().splitlines() if log.exists() else []
    return [tool for tool in SUBSTITUTE_PAYLOADS if any(f"/{tool}.tar.gz" in line for line in lines)]


class TestSha512PinsInTheSubstituteArm:
    """The root arm keeps a sha256-verified tarball cache, so a SHA-512 pin must be
    checked on a cached tarball too, not only on a fresh download."""

    def test_empty_sha512_pins_install_as_before(self, tmp_path):
        result = _substitute_install(tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _tarred(tmp_path) == list(SUBSTITUTE_PAYLOADS)

    def test_matching_sha512_pins_install(self, tmp_path):
        import hashlib

        pins = {f"{tool.upper()}_SHA512": hashlib.sha512(payload).hexdigest()
                for tool, payload in SUBSTITUTE_PAYLOADS.items()}
        result = _substitute_install(tmp_path, **pins)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _tarred(tmp_path) == list(SUBSTITUTE_PAYLOADS)

    @pytest.mark.parametrize("cached", [False, True])
    @pytest.mark.parametrize("tool", ["kubeconform", "flux"])
    def test_a_mismatched_sha512_aborts_before_that_tar(self, tmp_path, tool, cached):
        result = _substitute_install(tmp_path, cached=(tool,) if cached else (),
                                     **{f"{tool.upper()}_SHA512": "0" * 128})
        assert result.returncode != 0, result.stdout + result.stderr
        assert tool not in _tarred(tmp_path)
        curled = (tmp_path / "curl-ran").read_text() if (tmp_path / "curl-ran").exists() else ""
        assert (f"/{tool}.tar.gz" in curled) is not cached, "a cached tarball is not fetched again"
