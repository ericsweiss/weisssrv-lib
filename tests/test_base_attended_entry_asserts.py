"""base's attended entry points, run by Ansible on this machine with stubbed dpkg-query,
systemctl, flock, cloud-init and qm: each refuses at the task named here, before any
task that writes, for every input shape and host state a run could hand it."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
ROLE = "weisssrv.infra.base"
DISTRO = "1:10.0p1-7+deb13u4"
BACKPORT = "1:10.6p2-1~bpo13+1"
ATTENDED = "Assert this attended run applies to this host alone"
STATE = "Assert the OpenSSH package step was asked for a state it knows"
INSTALL = "Refuse the install over a backport, with a revert armed or a package hook"
PIN_ARMED = "Refuse to pin the backport while its revert timer is armed"
PIN_UNSET = "Refuse to pin a backport this step did not install"
DISTRO_REFUSAL = "Refuse the rollback before step 1, with an sshd revert armed, or with nothing saved"
GUARD_NAMED = "Assert the guest's Proxmox node and VM id are named"
GUARD_CLOUD_INIT = "Assert cloud-init is installed to read the guard"
GUARD_IDENTITY = "Refuse a VM id that does not name this guest"

pytestmark = pytest.mark.skipif(
    os.geteuid() == 0, reason="as root a wrong refusal would let the entry points act on this machine")

STUB = """#!{python}
import json, os, sys
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
with open(os.environ["STUB_STATE"]) as handle:
    state = json.load(handle)[os.environ["STUB_CASE"]]
rc = 0
if name == "dpkg-query":
    print(state.get("installed", "{distro}"), end="")
elif name == "systemctl" and args[0] == "is-enabled":
    value = state.get("enabled", {{}}).get(args[1], "disabled")
    print(value)
    rc = 0 if value == "enabled" else 1
elif name == "systemctl" and args[0] == "show":
    print(state.get("active", {{}}).get(args[-1], "inactive"))
elif name == "cloud-init":
    rc = state.get("cloud_init", 1)
elif name == "qm":
    print("name: guard-test")
    print("smbios1: uuid=7d4b6c1e-0000-4000-8000-00000000c0de")
sys.exit(rc)
"""

PACKAGE = "openssh-package"
GUARD = "ssh-host-key-guard"
NAMED = {"base_attended_apply": True, "base_attended_hosts": ["base-test"]}
BACKPORTS = dict(NAMED, base_openssh_package_state="backports", base_openssh_backport_version=BACKPORT,
                 base_openssh_backports_suite="trixie-backports")
GUARDED = dict(NAMED, base_ssh_host_key_guard_node="base-test", base_ssh_host_key_guard_vmid=9901)

# (id, entry point, play hosts, serial, role vars, stub state, {host: task it fails at})
CASES = [
    ("package-apply-unset", PACKAGE, "base-test", None,
     {"base_attended_hosts": ["base-test"], "base_openssh_package_state": "distro"}, {},
     {"base-test": ATTENDED}),
    ("package-apply-false", PACKAGE, "base-test", None,
     dict(NAMED, base_attended_apply=False, base_openssh_package_state="distro"), {},
     {"base-test": ATTENDED}),
    ("package-hosts-string", PACKAGE, "base-test", None,
     dict(NAMED, base_attended_hosts="base-test,x", base_openssh_package_state="distro"), {},
     {"base-test": ATTENDED}),
    ("package-hosts-mapping", PACKAGE, "base-test", None,
     dict(NAMED, base_attended_hosts={"base-test": True}, base_openssh_package_state="distro"), {},
     {"base-test": ATTENDED}),
    ("package-two-hosts-one-batch", PACKAGE, "base-test:x", None,
     dict(NAMED, base_attended_hosts=["base-test", "x"], base_openssh_package_state="distro"), {},
     {"base-test": ATTENDED, "x": ATTENDED}),
    ("package-two-hosts-serial", PACKAGE, "base-test:x", 1,
     dict(NAMED, base_attended_hosts=["base-test", "x"]), {},
     {"base-test": STATE, "x": STATE}),
    ("package-no-state", PACKAGE, "base-test", None, dict(NAMED), {}, {"base-test": STATE}),
    ("package-distribution-version", PACKAGE, "base-test", None,
     dict(BACKPORTS, base_openssh_backport_version=DISTRO), {}, {"base-test": STATE}),
    ("package-suite-without-facts", PACKAGE, "base-test", None,
     {k: v for k, v in BACKPORTS.items() if k != "base_openssh_backports_suite"}, {},
     {"base-test": STATE}),
    ("package-suite-unnamed", PACKAGE, "base-test", None,
     dict(BACKPORTS, base_openssh_backports_suite="-backports"), {}, {"base-test": STATE}),
    ("install-over-another-backport", PACKAGE, "base-test", None, BACKPORTS,
     {"installed": "1:10.6p1-1~bpo13+1"}, {"base-test": INSTALL}),
    ("install-sshd-revert-armed", PACKAGE, "base-test", None, BACKPORTS,
     {"enabled": {"weisssrv-ssh-revert.timer": "enabled"}}, {"base-test": INSTALL}),
    ("install-package-revert-armed", PACKAGE, "base-test", None, BACKPORTS,
     {"enabled": {"weisssrv-openssh-rollback.timer": "enabled"}}, {"base-test": INSTALL}),
    ("install-rollback-running", PACKAGE, "base-test", None, BACKPORTS,
     {"active": {"weisssrv-openssh-rollback.service": "activating"}}, {"base-test": INSTALL}),
    ("install-install-running", PACKAGE, "base-test", None, BACKPORTS,
     {"active": {"weisssrv-openssh-install.service": "activating"}}, {"base-test": INSTALL}),
    ("pin-package-revert-armed", PACKAGE, "base-test", None, BACKPORTS,
     {"installed": BACKPORT, "enabled": {"weisssrv-openssh-rollback.timer": "enabled"}},
     {"base-test": PIN_ARMED}),
    ("pin-rollback-running", PACKAGE, "base-test", None, BACKPORTS,
     {"installed": BACKPORT, "active": {"weisssrv-openssh-rollback-run.service": "activating"}},
     {"base-test": PIN_ARMED}),
    ("pin-without-steps-one-to-three", PACKAGE, "base-test", None, BACKPORTS,
     {"installed": BACKPORT}, {"base-test": PIN_UNSET}),
    ("distro-without-a-rollback", PACKAGE, "base-test", None,
     dict(NAMED, base_openssh_package_state="distro"), {"installed": BACKPORT},
     {"base-test": DISTRO_REFUSAL}),
    ("guard-apply-unset", GUARD, "base-test", None,
     {k: v for k, v in GUARDED.items() if k != "base_attended_apply"}, {}, {"base-test": ATTENDED}),
    ("guard-hosts-string", GUARD, "base-test", None,
     dict(GUARDED, base_attended_hosts="base-test,x"), {}, {"base-test": ATTENDED}),
    ("guard-hosts-mapping", GUARD, "base-test", None,
     dict(GUARDED, base_attended_hosts={"base-test": True}), {}, {"base-test": ATTENDED}),
    ("guard-two-hosts-one-batch", GUARD, "base-test:x", None,
     dict(GUARDED, base_attended_hosts=["base-test", "x"]), {},
     {"base-test": ATTENDED, "x": ATTENDED}),
    ("guard-no-node", GUARD, "base-test", None, dict(GUARDED, base_ssh_host_key_guard_node=""), {},
     {"base-test": GUARD_NAMED}),
    ("guard-bad-vmid", GUARD, "base-test", None, dict(GUARDED, base_ssh_host_key_guard_vmid="9901;x"),
     {}, {"base-test": GUARD_NAMED}),
    ("guard-no-cloud-init", GUARD, "base-test", None, GUARDED, {}, {"base-test": GUARD_CLOUD_INIT}),
    # This machine's SMBIOS UUID is unreadable or not the stub VM's, so the VM is not this guest.
    ("guard-another-guest", GUARD, "base-test", None, GUARDED, {"cloud_init": 0},
     {"base-test": GUARD_IDENTITY}),
]


def _play(index: int, case: tuple) -> dict:
    _id, entry, hosts, serial, role_vars, _state, _want = case
    report = "CASE %d {{ inventory_hostname }}" % index
    play = {
        "name": "case %d" % index,
        "hosts": hosts,
        "gather_facts": False,
        "environment": {"STUB_CASE": str(index)},
        "tasks": [{
            "block": [
                {"name": "Include the entry point", "vars": role_vars,
                 "ansible.builtin.include_role": {"name": ROLE, "tasks_from": entry}},
                {"name": "Report a run that passed", "ansible.builtin.debug": {"msg": report + " passed"}},
            ],
            "rescue": [{
                "name": "Report the refusal",
                "ansible.builtin.debug": {"msg": report + " failed at {{ ansible_failed_task.name }}"},
            }],
        }],
    }
    if serial:
        play["serial"] = serial
    return play


@pytest.fixture(scope="module")
def outcomes(tmp_path_factory) -> dict[tuple[int, str], str]:
    """Every case in one ansible-playbook run: (case, host) -> the task it failed at."""
    run = tmp_path_factory.mktemp("attended-entry-asserts")
    stubs = run / "bin"
    stubs.mkdir()
    for name in ("dpkg-query", "systemctl", "flock", "cloud-init", "qm"):
        stub = stubs / name
        stub.write_text(STUB.format(python=sys.executable, distro=DISTRO), encoding="utf-8")
        stub.chmod(0o755)
    (run / "state.json").write_text(
        json.dumps({str(index): case[5] for index, case in enumerate(CASES)}), encoding="utf-8")
    plays = [_play(index, case) for index, case in enumerate(CASES)]
    (run / "play.yml").write_text(json.dumps(plays), encoding="utf-8")
    local = {"ansible_connection": "local", "ansible_python_interpreter": sys.executable}
    (run / "inventory.json").write_text(
        json.dumps({"all": {"hosts": {"base-test": local, "x": local}}}), encoding="utf-8")
    (run / "ansible.cfg").write_text("[defaults]\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANSIBLE_")}
    env.update(
        PATH="%s:%s" % (stubs, os.environ.get("PATH", "/usr/bin:/bin")),
        STUB_STATE=str(run / "state.json"),
        ANSIBLE_CONFIG=str(run / "ansible.cfg"), ANSIBLE_HOME=str(run / "home"),
        ANSIBLE_LOCAL_TEMP=str(run / "home" / "tmp"), ANSIBLE_COLLECTIONS_PATH=str(REPO),
        ANSIBLE_NOCOLOR="1", ANSIBLE_FORCE_COLOR="0", ANSIBLE_DEPRECATION_WARNINGS="False",
        ANSIBLE_RETRY_FILES_ENABLED="False", ANSIBLE_HOST_KEY_CHECKING="False",
        PYTHONDONTWRITEBYTECODE="1",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "ansible.cli.playbook", "-i", "inventory.json", "play.yml"],
        cwd=run, env=env, capture_output=True, text=True, timeout=900,
    )
    assert proc.returncode == 0, proc.stdout[-6000:] + proc.stderr[-4000:]
    found = {}
    for index, host, verdict in re.findall(r'"CASE (\d+) (\S+) (passed|failed at [^"]+)"', proc.stdout):
        found[(int(index), host)] = verdict
    return found


@pytest.mark.parametrize("index", range(len(CASES)), ids=[case[0] for case in CASES])
def test_each_entry_point_refuses_at_the_expected_task(outcomes, index):
    case_id, _entry, _hosts, _serial, _vars, _state, want = CASES[index]
    got = {host: verdict for (i, host), verdict in outcomes.items() if i == index}
    assert got == {host: "failed at " + task for host, task in want.items()}, case_id


def test_no_case_ran_an_entry_point_to_its_end(outcomes):
    assert not [key for key, verdict in outcomes.items() if verdict == "passed"]
