"""base's effective-config assert, run by Ansible against synthetic `sshd -T` output:
sshd prints `prohibit-password` as `without-password` before 10.1 and as itself from
10.1 (mixed case from 10.4), so either spelling passes for either, and nothing else."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "ansible_collections" / "weisssrv" / "infra" / "roles" / "base"
SSH_TASKS = ROLE / "tasks" / "ssh.yml"
DEFAULTS = ROLE / "defaults" / "main.yml"
TASK = "Confirm key hardening directives reflect the intended values"

# (site input ssh_permit_root_login, the PermitRootLogin line sshd -T prints, passes)
CASES = [
    ("no", "permitrootlogin no", True),
    (False, "permitrootlogin no", True),
    ("yes", "permitrootlogin yes", True),
    ("prohibit-password", "permitrootlogin without-password", True),
    ("prohibit-password", "permitrootlogin prohibit-password", True),
    ("prohibit-password", "PermitRootLogin Prohibit-Password", True),
    ("without-password", "permitrootlogin without-password", True),
    ("without-password", "permitrootlogin prohibit-password", True),
    ("no", "permitrootlogin prohibit-password", False),
    ("no", "permitrootlogin without-password", False),
    ("prohibit-password", "permitrootlogin yes", False),
    ("prohibit-password", "permitrootlogin forced-commands-only", False),
    ("prohibit-password", "permitrootlogin prohibit-password-x", False),
    ("without-password", "permitrootlogin no", False),
]


def _assert_task() -> dict:
    tasks = yaml.safe_load(SSH_TASKS.read_text(encoding="utf-8"))
    return next(task for task in tasks if task.get("name") == TASK)


@pytest.fixture(scope="module")
def outcomes(tmp_path_factory) -> dict[int, bool]:
    """Every case in one ansible-playbook run: case index -> the assert passed."""
    run = tmp_path_factory.mktemp("root-login-assert")
    plays = []
    for index, (permit_root, printed, _passes) in enumerate(CASES):
        task = dict(_assert_task(), register="outcome", ignore_errors=True)
        plays.append({
            "name": f"case {index}",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "vars_files": [str(DEFAULTS)],
            "vars": {
                "ssh_permit_root_login": permit_root,
                "base_sshd_effective_config": {
                    "stdout": f"port 22\npasswordauthentication no\n{printed}\n",
                },
            },
            "tasks": [
                task,
                {
                    "name": "Report the case",
                    "ansible.builtin.debug": {
                        "msg": "CASE %d {{ 'failed' if outcome is failed else 'passed' }}" % index,
                    },
                },
            ],
        })
    (run / "play.yml").write_text(json.dumps(plays), encoding="utf-8")
    (run / "ansible.cfg").write_text("[defaults]\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANSIBLE_")}
    env.update(
        ANSIBLE_CONFIG=str(run / "ansible.cfg"), ANSIBLE_HOME=str(run / "home"),
        ANSIBLE_LOCAL_TEMP=str(run / "home" / "tmp"), ANSIBLE_NOCOLOR="1",
        ANSIBLE_FORCE_COLOR="0", ANSIBLE_LOCALHOST_WARNING="False",
        ANSIBLE_DEPRECATION_WARNINGS="False", ANSIBLE_RETRY_FILES_ENABLED="False",
        ANSIBLE_PYTHON_INTERPRETER=sys.executable, PYTHONDONTWRITEBYTECODE="1",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "ansible.cli.playbook", "-i", "localhost,", "play.yml"],
        cwd=run, env=env, capture_output=True, text=True, timeout=600,
    )
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-4000:]
    found = {
        int(index): verdict == "passed"
        for index, verdict in re.findall(r'"CASE (\d+) (passed|failed)"', proc.stdout)
    }
    assert sorted(found) == list(range(len(CASES))), proc.stdout[-4000:]
    return found


@pytest.mark.parametrize(
    "index", range(len(CASES)),
    ids=["%s|%s" % (case[0], case[1].replace(" ", "_")) for case in CASES],
)
def test_the_root_login_assert_accepts_only_the_intended_value(outcomes, index):
    permit_root, printed, passes = CASES[index]
    assert outcomes[index] is passes, (
        "ssh_permit_root_login=%r with sshd -T printing %r should %s the assert"
        % (permit_root, printed, "pass" if passes else "fail")
    )

