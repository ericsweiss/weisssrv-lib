#!/usr/bin/env python3
"""ci/test/tls-client-profile-smoke.yml: the job's wiring around the tls-probe
image. The driver's judgement is tests/test_tls_probe.py."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from script_loader import SCRIPTS, load_path

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "ci" / "test" / "tls-client-profile-smoke.yml"
ci_yaml = load_path(SCRIPTS / "ci_yaml.py")
_INPUT_RE = re.compile(r"\$\[\[\s*inputs\.([a-zA-Z0-9_]+)\s*\]\]")
REQUIRED = {"image", "tags", "cpu_selector", "cases_file", "profiles_dir", "changes"}


def _inputs() -> dict:
    return yaml.safe_load(TEMPLATE.read_text().split("\n---\n", 1)[0])["spec"]["inputs"]


def _job(**values) -> dict:
    """The job rendered with every input's default, or `values`, or a stand-in."""
    inputs = _inputs()

    def sub(match: re.Match) -> str:
        name = match.group(1)
        if name in values:
            return str(values[name])
        meta = inputs[name] or {}
        if "default" in meta:
            return str(meta["default"])
        return '["placeholder"]' if meta.get("type") == "array" else "placeholder"

    body = TEMPLATE.read_text().split("\n---\n", 1)[1]
    return list(ci_yaml.parse_ci(_INPUT_RE.sub(sub, body)).values())[0]


class TestInputs:
    def test_site_data_and_consumer_paths_are_required(self):
        inputs = _inputs()
        assert {name for name, meta in inputs.items() if "default" not in (meta or {})} == REQUIRED

    def test_the_schedule_guard_defaults_to_its_own_variable(self):
        assert _inputs()["schedule_guard"]["default"] == "$TLS_CLIENT_SMOKE_SCHEDULE"


class TestRules:
    def rules(self) -> list:
        return _job()["rules"]

    def test_a_schedule_runs_only_behind_the_guard(self):
        first, second = self.rules()[:2]
        assert first == {"if": '$CI_PIPELINE_SOURCE == "schedule" && $TLS_CLIENT_SMOKE_SCHEDULE'}
        assert second == {"if": '$CI_PIPELINE_SOURCE == "schedule"', "when": "never"}

    def test_a_merge_request_runs_on_the_changes_given(self):
        rule = self.rules()[2]
        assert rule["if"] == '$CI_PIPELINE_SOURCE == "merge_request_event"'
        assert rule["changes"] == ["placeholder"]

    def test_nothing_runs_after_a_merge(self):
        assert not any("CI_COMMIT_BRANCH" in rule["if"] for rule in self.rules())

    def test_a_web_pipeline_offers_it_manually(self):
        assert self.rules()[-1] == {"if": '$CI_PIPELINE_SOURCE == "web"', "when": "manual"}


class TestTheJob:
    def test_the_dind_service_answers_at_docker(self):
        job = _job()
        assert job["services"][0]["alias"] == "docker"
        assert job["variables"]["DOCKER_HOST"] == "tcp://docker:2375"

    def test_only_the_report_and_the_run_traces_are_kept(self):
        """The workdir also holds the listeners' throwaway keys."""
        artifacts = _job()["artifacts"]
        assert artifacts["paths"] == ["tls-client-smoke.json", "tls-probe/runs/"]
        assert artifacts["when"] == "always"

    def test_the_clients_share_the_job_network(self):
        smoke = [line for line in _job()["script"] if line.startswith("tls-probe smoke")]
        assert len(smoke) == 1 and "--network host" in smoke[0]


STUB = """#!/bin/sh
echo "$(basename "$0") $*" >> "$CALLS"
case "$(basename "$0") $1" in
  "tls-probe smoke") exit "${SMOKE_RC:-0}" ;;
esac
exit 0
"""


def run_script(tmp_path: Path, smoke_rc: int = 0) -> tuple[subprocess.CompletedProcess, list]:
    """The job's script lines under `set -e`, as a runner executes them, with
    tls-probe and docker stubbed."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("tls-probe", "docker"):
        (bindir / name).write_text(STUB)
        (bindir / name).chmod(0o755)
    job = _job(cases_file="ci/tls-cases.yaml", profiles_dir="profiles")
    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "CALLS": str(tmp_path / "calls"),
           "SMOKE_RC": str(smoke_rc), "CI_REGISTRY": "registry.example",
           "CI_REGISTRY_USER": "u", "CI_REGISTRY_PASSWORD": "p"}
    env.update({k: str(v) for k, v in job["variables"].items()})
    script = "set -e\n" + "\n".join(job["script"])
    proc = subprocess.run([shutil.which("bash") or "/bin/bash", "-c", script], env=env,
                          capture_output=True, text=True, timeout=60)
    calls = (tmp_path / "calls").read_text().splitlines()
    return proc, calls


class TestTheScriptRuns:
    def test_listen_then_login_then_smoke(self, tmp_path):
        proc, calls = run_script(tmp_path)
        assert proc.returncode == 0, proc.stderr
        order = [line.split()[0] + " " + line.split()[1] for line in calls]
        assert order[0] == "tls-probe listen"
        assert order.index("docker login") < order.index("tls-probe smoke")
        assert "docker info" in order and order.index("docker info") < order.index("docker login")

    def test_the_inputs_reach_the_driver(self, tmp_path):
        _, calls = run_script(tmp_path)
        smoke = next(line for line in calls if line.startswith("tls-probe smoke"))
        assert smoke.split()[2:] == [
            "--workdir", "tls-probe", "--cases", "ci/tls-cases.yaml", "--profiles", "profiles",
            "--report", "tls-client-smoke.json", "--network", "host"]

    @pytest.mark.parametrize("rc", [1, 2])
    def test_a_failed_smoke_fails_the_job(self, tmp_path, rc):
        proc, _ = run_script(tmp_path, smoke_rc=rc)
        assert proc.returncode == rc
