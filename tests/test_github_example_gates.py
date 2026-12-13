#!/usr/bin/env python3
"""The GitHub example workflow's three floors fail on the tree they describe.

ruff, kustomize and kubeconform all exit 0 on nothing, so each floor is checked
in the step's own shell. Version pins live in tests/test_pin_parity.py.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / "ci" / "github" / "ci.example.yml"

STUB = "#!/bin/sh\nexit 0\n"


def _run_script(job: str, step_name: str) -> str:
    """The `run:` body of one named step of one job."""
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    assert job in jobs, f"{WORKFLOW} has no job {job!r}"
    matches = [
        step["run"]
        for step in jobs[job]["steps"]
        if step.get("name") == step_name and "run" in step
    ]
    assert len(matches) == 1, f"expected one {job}/{step_name!r} run step"
    return matches[0]


SKIP_FREE_SUMMARY = "Summary: 1 resource found - Valid: 1, Invalid: 0, Errors: 0, Skipped: 0"


def _workflow_env(name: str) -> str:
    """One `env:` entry, resolved to the literal a consumer that sets no
    repository variable runs."""
    value = str(yaml.safe_load(WORKFLOW.read_text())["env"][name])
    match = re.fullmatch(r"\$\{\{\s*vars\.\w+\s*\|\|\s*'([^']+)'\s*\}\}", value)
    return match.group(1) if match else value


def _stub_bin(tmp_path: Path, *names: str, kustomize_output: str = "",
              kubeconform_summary: str = SKIP_FREE_SUMMARY) -> Path:
    """A PATH directory holding a stub per name."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in names:
        script = bin_dir / name
        if name == "kustomize":
            script.write_text(f"#!/bin/sh\nprintf '%s' '{kustomize_output}'\n")
        elif name == "kubeconform":
            script.write_text(f"#!/bin/sh\nprintf '%s\\n' '{kubeconform_summary}'\n")
        else:
            script.write_text(STUB)
        script.chmod(0o755)
    return bin_dir


def _bash(script: str, cwd: Path, bin_dir: Path, **env: str):
    environ = dict(os.environ)
    environ["PATH"] = f"{bin_dir}:{environ['PATH']}"
    environ.update(env)
    return subprocess.run(
        ["bash", "-c", script],
        cwd=cwd,
        env=environ,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture(autouse=True)
def _needs_bash():
    if not shutil.which("bash"):
        pytest.skip("bash not available")


class TestPythonLintFloor:
    """ruff exits 0 on a directory holding no Python file."""

    SCRIPT = ("python-lint", "Lint scripts/")

    def test_fails_when_no_python_is_covered(self, tmp_path):
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts" / "helper.sh").write_text("#!/bin/sh\n")
        result = _bash(
            _run_script(*self.SCRIPT), tmp_path, _stub_bin(tmp_path, "ruff")
        )
        assert result.returncode != 0
        assert "ruff matched no Python file" in result.stdout

    def test_passes_when_a_python_file_is_covered(self, tmp_path):
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts" / "gate.py").write_text("x = 1\n")
        result = _bash(
            _run_script(*self.SCRIPT), tmp_path, _stub_bin(tmp_path, "ruff")
        )
        assert result.returncode == 0, result.stderr


def _vendor_flux_lint(tmp_path: Path) -> None:
    """The step runs the tenant's vendored copy of scripts/flux-lint.sh."""
    (tmp_path / "scripts").mkdir(exist_ok=True)
    shutil.copy(REPO / "scripts" / "flux-lint.sh", tmp_path / "scripts" / "flux-lint.sh")


class TestFluxLintEmptyRender:
    """An emptied `resources:` list renders nothing and Flux prunes the lot."""

    SCRIPT = ("flux-lint", "Render + validate")

    def _result(self, tmp_path, rendered: str, summary: str = SKIP_FREE_SUMMARY,
                allowed_skips: str = "0"):
        _vendor_flux_lint(tmp_path)
        bin_dir = _stub_bin(
            tmp_path, "kustomize", "kubeconform", kustomize_output=rendered,
            kubeconform_summary=summary,
        )
        runner_temp = tmp_path / "runner"
        runner_temp.mkdir()
        return _bash(
            _run_script(*self.SCRIPT),
            tmp_path,
            bin_dir,
            RUNNER_TEMP=str(runner_temp),
            K8S_VERSION="1.36.0",
            K8S_VERSION_OVERRIDE="1.36.0",
            ALLOWED_SKIPS=allowed_skips,
            CRD_CATALOG_REF=_workflow_env("CRD_CATALOG_REF"),
            MANIFEST_ROOT=_workflow_env("MANIFEST_ROOT"),
        )

    def test_fails_when_kubeconform_skipped_a_resource(self, tmp_path):
        result = self._result(
            tmp_path, "kind: ConfigMap\n",
            summary="Summary: 2 resources found - Valid: 1, Skipped: 1",
        )
        assert result.returncode != 0
        assert "against no schema" in result.stdout

    def test_passes_a_skip_within_allowed_skips(self, tmp_path):
        result = self._result(
            tmp_path, "kind: ConfigMap\n", allowed_skips="1",
            summary="Summary: 2 resources found - Valid: 1, Skipped: 1",
        )
        assert result.returncode == 0, result.stderr

    def test_fails_on_a_non_integer_allowed_skips(self, tmp_path):
        """`[ -gt ]` on a non-integer errors instead of comparing, and an error
        inside an `if` condition does not trip `set -e`, so the ceiling has to
        be validated before the comparison."""
        result = self._result(
            tmp_path, "kind: ConfigMap\n", allowed_skips="two",
            summary="Summary: 2 resources found - Valid: 1, Skipped: 1",
        )
        assert result.returncode != 0
        assert "allowed_skips must be a non-negative integer, got 'two'" in result.stdout

    def test_fails_on_a_negative_allowed_skips(self, tmp_path):
        result = self._result(
            tmp_path, "kind: ConfigMap\n", allowed_skips="-1",
            summary="Summary: 2 resources found - Valid: 1, Skipped: 1",
        )
        assert result.returncode != 0
        assert "allowed_skips must be a non-negative integer, got '-1'" in result.stdout

    def test_passes_a_zero_ceiling_against_zero_skips(self, tmp_path):
        """The shipped fallback is `0`, which the validation accepts."""
        result = self._result(tmp_path, "kind: ConfigMap\n", allowed_skips="0")
        assert result.returncode == 0, result.stderr

    def test_fails_when_the_summary_carries_no_skipped_field(self, tmp_path):
        """The unreachable-catalog signature: no field at all, not a zero."""
        result = self._result(
            tmp_path, "kind: ConfigMap\n", summary="Summary: 2 resources found",
        )
        assert result.returncode != 0
        assert "against no schema" in result.stdout

    def test_fails_on_an_empty_render(self, tmp_path):
        result = self._result(tmp_path, "")
        assert result.returncode != 0
        assert "rendered no document" in result.stdout

    def test_passes_on_a_render_holding_a_document(self, tmp_path):
        result = self._result(tmp_path, "kind: ConfigMap\n")
        assert result.returncode == 0, result.stderr

    def test_announces_an_unset_k8s_version(self, tmp_path):
        _vendor_flux_lint(tmp_path)
        bin_dir = _stub_bin(
            tmp_path, "kustomize", "kubeconform", kustomize_output="kind: ConfigMap\n"
        )
        runner_temp = tmp_path / "runner"
        runner_temp.mkdir()
        result = _bash(
            _run_script(*self.SCRIPT),
            tmp_path,
            bin_dir,
            RUNNER_TEMP=str(runner_temp),
            K8S_VERSION="1.36.0",
            K8S_VERSION_OVERRIDE="",
            ALLOWED_SKIPS="0",
            CRD_CATALOG_REF=_workflow_env("CRD_CATALOG_REF"),
            MANIFEST_ROOT=_workflow_env("MANIFEST_ROOT"),
        )
        assert result.returncode == 0, result.stderr
        assert "K8S_VERSION not set" in result.stdout

    def test_renders_the_manifest_root(self, tmp_path):
        """flux-lint and manifest-gates read one tree, so a tenant that moves
        MANIFEST_ROOT moves both."""
        _vendor_flux_lint(tmp_path)
        bin_dir = _stub_bin(tmp_path, "kubeconform")
        kustomize = bin_dir / "kustomize"
        kustomize.write_text(
            '#!/bin/sh\n[ "$2" = "deploy/tree" ] || exit 9\nprintf "kind: ConfigMap\\n"\n'
        )
        kustomize.chmod(0o755)
        runner_temp = tmp_path / "runner"
        runner_temp.mkdir()
        result = _bash(
            _run_script(*self.SCRIPT),
            tmp_path,
            bin_dir,
            RUNNER_TEMP=str(runner_temp),
            K8S_VERSION="1.36.0",
            K8S_VERSION_OVERRIDE="1.36.0",
            ALLOWED_SKIPS="0",
            CRD_CATALOG_REF=_workflow_env("CRD_CATALOG_REF"),
            MANIFEST_ROOT="deploy/tree",
        )
        assert result.returncode == 0, result.stderr

    @pytest.mark.parametrize("rendered", [
        "kind: ConfigMap\ndata:\n  host: ${cluster_domain}\n",
        "kind: ConfigMap\ndata:\n  shell: $${conf%/*}\n",
    ])
    def test_passes_a_cluster_key_or_an_escaped_literal(self, tmp_path, rendered):
        result = self._result(tmp_path, rendered)
        assert result.returncode == 0, result.stdout + result.stderr

    def test_fails_a_substitution_key_outside_cluster_config(self, tmp_path):
        result = self._result(tmp_path, "kind: ConfigMap\ndata:\n  v: ${APP_TAG}\n")
        assert result.returncode != 0
        assert "outside cluster-config's cluster_* set" in result.stdout
        assert "APP_TAG" in result.stdout

    def test_fails_a_malformed_substitution(self, tmp_path):
        result = self._result(tmp_path, "kind: ConfigMap\ndata:\n  v: ${1}\n")
        assert result.returncode != 0
        assert "mishandles" in result.stdout

    def test_fails_when_flux_lint_is_not_vendored(self, tmp_path):
        bin_dir = _stub_bin(tmp_path, "kustomize", "kubeconform",
                            kustomize_output="kind: ConfigMap\n")
        result = _bash(
            _run_script(*self.SCRIPT), tmp_path, bin_dir,
            K8S_VERSION="1.36.0", K8S_VERSION_OVERRIDE="1.36.0", ALLOWED_SKIPS="0",
            CRD_CATALOG_REF=_workflow_env("CRD_CATALOG_REF"),
            MANIFEST_ROOT=_workflow_env("MANIFEST_ROOT"),
        )
        assert result.returncode != 0
        assert "scripts/flux-lint.sh not found" in result.stdout

    def test_the_fallback_root_is_the_gates_default(self):
        assert _workflow_env("MANIFEST_ROOT") == "kubernetes/flux"


class TestManifestGatesFloor:
    """A repo shipping no gate script must fail, not report success."""

    SCRIPT = ("manifest-gates", "Run the manifest gates")

    def test_fails_when_no_gate_is_shipped(self, tmp_path):
        (tmp_path / "scripts").mkdir()
        result = _bash(
            _run_script(*self.SCRIPT),
            tmp_path,
            _stub_bin(tmp_path, "true"),
            MANIFEST_ROOT="kubernetes/flux",
        )
        assert result.returncode != 0
        assert "no manifest gate ran" in result.stdout

    def test_runs_a_shipped_gate_and_reports_its_failure(self, tmp_path):
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        (scripts / "check-kustomization.py").write_text(
            "import sys\nsys.exit(1)\n"
        )
        result = _bash(
            _run_script(*self.SCRIPT),
            tmp_path,
            _stub_bin(tmp_path, "true"),
            MANIFEST_ROOT="kubernetes/flux",
        )
        assert result.returncode != 0
        assert "check-kustomization.py" in result.stdout

    def test_passes_the_config_flag_when_the_policy_data_ships(self, tmp_path):
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        (scripts / "netpol-except.yaml").write_text("{}\n")
        (scripts / "check-netpol-except-parity.py").write_text(
            "import sys\nprint(' '.join(sys.argv[1:]))\n"
        )
        result = _bash(
            _run_script(*self.SCRIPT),
            tmp_path,
            _stub_bin(tmp_path, "true"),
            MANIFEST_ROOT="kubernetes/flux",
        )
        assert result.returncode == 0, result.stderr
        assert "--config scripts/netpol-except.yaml kubernetes/flux" in result.stdout


EXPECTED_JOBS = (
    "yaml-lint",
    "flux-lint",
    "manifest-gates",
    "shellcheck",
    "python-lint",
    "comment-length",
    "lint-docs-links",
    "secret-detection",
    "docker-build",
)


def test_the_workflow_ships_exactly_the_documented_job_set():
    """docs/INCLUDE-CONTRACT.md's GitHub section enumerates this set, and the
    app template's shape-parity table cites it, so a job added or renamed here
    without the docs is drift."""
    assert tuple(yaml.safe_load(WORKFLOW.read_text())["jobs"]) == EXPECTED_JOBS


class TestCommentLengthJob:
    """The gate exits 2 on a tree it could not scan, which is the floor here."""

    SCRIPT = ("comment-length", "Check comment length")

    def test_it_runs_the_vendored_gate_over_the_whole_tree(self):
        assert _run_script(*self.SCRIPT).strip() == (
            "python3 scripts/check-comment-length.py ."
        )

    def test_it_reports_the_gates_failure(self, tmp_path):
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        (scripts / "check-comment-length.py").write_text("import sys\nsys.exit(1)\n")
        result = _bash(_run_script(*self.SCRIPT), tmp_path, _stub_bin(tmp_path, "true"))
        assert result.returncode != 0


class TestScrapeWiringNamespace:
    """A byte-identical workflow cannot carry a tenant's namespace, so the gate
    derives it from the tree instead of being refused on a scoped monitor."""

    def test_the_gate_is_called_with_namespace_from_tree(self):
        script = _run_script("manifest-gates", "Run the manifest gates")
        assert "check-scrape-wiring.py --namespace-from-tree" in script

    def test_the_flag_reaches_the_gate(self, tmp_path):
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        (scripts / "check-scrape-wiring.py").write_text(
            "import sys\nprint(' '.join(sys.argv[1:]))\n"
        )
        result = _bash(
            _run_script("manifest-gates", "Run the manifest gates"),
            tmp_path,
            _stub_bin(tmp_path, "true"),
            MANIFEST_ROOT="kubernetes/flux",
        )
        assert result.returncode == 0, result.stderr
        assert "--namespace-from-tree kubernetes/flux" in result.stdout


class TestDocLinksJob:
    """CHECK_DOC_LINKS_PATHS turns on the backticked repo-path pass, so a doc
    citing a deleted path fails CI."""

    SCRIPT = ("lint-docs-links", "Check relative doc links")

    def _step_env(self) -> dict:
        steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["lint-docs-links"]["steps"]
        (step,) = [s for s in steps if s.get("name") == self.SCRIPT[1]]
        return step.get("env") or {}

    def test_the_path_pass_is_on(self):
        assert self._step_env().get("CHECK_DOC_LINKS_PATHS") == "1"

    def test_the_switch_reaches_the_checker(self, tmp_path):
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        (scripts / "check-doc-links.py").write_text(
            "import os\nprint(os.environ.get('CHECK_DOC_LINKS_PATHS', ''))\n"
        )
        result = _bash(
            _run_script(*self.SCRIPT), tmp_path, _stub_bin(tmp_path, "true"),
            **self._step_env(),
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "1"


TOOL_STEPS = {
    # env prefix -> (job, step)
    "KUSTOMIZE": ("flux-lint", "Install kustomize + kubeconform (sha256-verified)"),
    "SHELLCHECK": ("shellcheck", "Install shellcheck (sha256-verified)"),
    "GITLEAKS": ("secret-detection", "Install gitleaks (sha256-verified)"),
}


def _install(tmp_path: Path, job: str, step: str, payload: bytes, **pins: str):
    """One install step with curl writing `payload` and tar recording itself."""
    import hashlib

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text(
        "#!/bin/sh\n"
        'for arg in "$@"; do case "$prev" in -o) out="$arg" ;; esac; prev=$arg; done\n'
        f'printf %s {payload.decode()!r} > "$out"\n'
    )
    (bin_dir / "tar").write_text(f'#!/bin/sh\necho tar >> "{tmp_path}/tar-ran"\n')
    for name in ("curl", "tar"):
        (bin_dir / name).chmod(0o755)
    env = {name: str(value) for name, value in yaml.safe_load(WORKFLOW.read_text())["env"].items()}
    for prefix in ("KUSTOMIZE", "KUBECONFORM", "SHELLCHECK", "GITLEAKS"):
        env[f"{prefix}_SHA256"] = hashlib.sha256(payload).hexdigest()
    env.update(pins)
    env["RUNNER_TEMP"] = str(tmp_path)
    env["GITHUB_PATH"] = str(tmp_path / "github-path")
    return _bash(_run_script(job, step), tmp_path, bin_dir, **env)


class TestSha512PinsBesideTheSha256:
    """The example checks a SHA-512 pin when set; empty keeps the sha256 alone."""

    @pytest.mark.parametrize("prefix", ["KUSTOMIZE", "KUBECONFORM", "SHELLCHECK", "GITLEAKS"])
    def test_each_sha512_pin_ships_empty(self, prefix):
        assert _workflow_env(f"{prefix}_SHA512") == ""

    @pytest.mark.parametrize("prefix", sorted(TOOL_STEPS))
    def test_empty_sha512_pins_install_as_before(self, tmp_path, prefix):
        job, step = TOOL_STEPS[prefix]
        result = _install(tmp_path, job, step, b"payload")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "tar-ran").exists()

    @pytest.mark.parametrize("prefix", sorted(TOOL_STEPS))
    def test_a_mismatched_sha512_aborts_before_tar(self, tmp_path, prefix):
        job, step = TOOL_STEPS[prefix]
        result = _install(tmp_path, job, step, b"payload", **{f"{prefix}_SHA512": "0" * 128})
        assert result.returncode != 0, result.stdout + result.stderr
        assert not (tmp_path / "tar-ran").exists()

    @pytest.mark.parametrize("prefix", sorted(TOOL_STEPS))
    def test_a_matching_sha512_installs(self, tmp_path, prefix):
        import hashlib

        job, step = TOOL_STEPS[prefix]
        good = hashlib.sha512(b"payload").hexdigest()
        pins = {f"{prefix}_SHA512": good}
        if prefix == "KUSTOMIZE":
            pins["KUBECONFORM_SHA512"] = good
        result = _install(tmp_path, job, step, b"payload", **pins)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "tar-ran").exists()
