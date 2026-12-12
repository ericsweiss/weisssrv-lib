"""A read-only probe in a listed role runs under --check too.

Check mode skips command, shell, script and raw tasks, so whatever reads such a
probe's register sees a skip; a probe that only reads carries check_mode: false.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
COLLECTION = REPO / "ansible_collections" / "weisssrv" / "infra"
ROLES = COLLECTION / "roles"

# Roles held to the rule. A role joins once each of its registered
# `changed_when: false` probes has been read and found to change nothing.
ROLES_IN_SCOPE = ("nic_tuning", "restic_offsite")

# Modules check mode does not run: their registered result is a skip.
NOT_RUN_IN_CHECK_MODE = tuple(
    prefix + module
    for prefix in ("", "ansible.builtin.", "ansible.legacy.")
    for module in ("command", "shell", "script", "raw")
)

# Probes the rule was written for, keyed "<path under the collection>: <task
# name>", so the walk cannot quietly stop reaching them.
EXPECTED_PROBES = {
    "roles/nic_tuning/tasks/bond-primary.yml: "
    "Read the bond membership of the requested primary",
    "roles/nic_tuning/tasks/verify-offloads.yml: "
    "Read back the effective NIC offload state",
    "roles/restic_offsite/tasks/main.yml: Probe the installed rclone package version",
}

# Registered `changed_when: false` tasks that do write, keyed like
# EXPECTED_PROBES with the reason. A writer must stay skipped in check mode, so
# it is named here rather than given check_mode: false.
NOT_READ_ONLY: dict[str, str] = {}


def _flatten(tasks: object) -> list[dict]:
    """Every task in file order, descending into block/rescue/always."""
    flat: list[dict] = []
    if not isinstance(tasks, list):
        return flat
    for task in tasks:
        if not isinstance(task, dict):
            continue
        flat.append(task)
        for key in ("block", "rescue", "always"):
            flat += _flatten(task.get(key))
    return flat


def _role_tasks(roles: tuple[str, ...]) -> list[tuple[str, dict]]:
    """(path under the collection, task) for every task and handler of roles."""
    found: list[tuple[str, dict]] = []
    for role in roles:
        paths: list[Path] = []
        for sub in ("tasks", "handlers"):
            for suffix in ("yml", "yaml"):
                paths += (ROLES / role / sub).glob(f"**/*.{suffix}")
        for path in sorted(set(paths)):
            label = path.relative_to(COLLECTION).as_posix()
            found += [(label, task) for task in _flatten(yaml.safe_load(path.read_text()))]
    return found


def _declares_no_change(task: dict) -> bool:
    value = task.get("changed_when")
    return value is False or str(value).strip().lower() == "false"


def _key(label: str, task: dict) -> str:
    return f"{label}: {task.get('name', '<unnamed>')}"


def _probes(tasks: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
    """Tasks check mode would skip that register a result and declare that
    they change nothing."""
    return [
        (label, task)
        for label, task in tasks
        if any(module in task for module in NOT_RUN_IN_CHECK_MODE)
        and task.get("register")
        and _declares_no_change(task)
        and _key(label, task) not in NOT_READ_ONLY
    ]


PROBES = _probes(_role_tasks(ROLES_IN_SCOPE))


def _ids(probes: list[tuple[str, dict]]) -> list[str]:
    return [_key(label, task) for label, task in probes]


def test_every_role_in_scope_has_tasks() -> None:
    for role in ROLES_IN_SCOPE:
        assert (ROLES / role / "tasks" / "main.yml").is_file(), f"{role} is not a role"


def test_the_known_probes_are_still_in_scope() -> None:
    """The walk must keep reaching the probes the rule was written for."""
    missing = EXPECTED_PROBES - set(_ids(PROBES))
    assert not missing, (
        f"the walk no longer reaches {sorted(missing)} — a renamed task is fine, "
        "a probe that stopped being covered is not"
    )


def test_every_allowlisted_writer_states_why() -> None:
    for key, reason in NOT_READ_ONLY.items():
        assert reason.strip(), f"{key} is allowlisted with no reason"


@pytest.mark.parametrize(("label", "task"), PROBES, ids=_ids(PROBES))
def test_every_read_only_probe_runs_in_check_mode(label: str, task: dict) -> None:
    register = task["register"]
    assert task.get("check_mode") is False, (
        f"{_key(label, task)} registers {register} and declares changed_when: "
        "false, but without check_mode: false a dry run skips it and whatever "
        f"reads {register} sees no output"
    )


def _fixture(body: str) -> list[tuple[str, dict]]:
    return _probes([("fixture", task) for task in _flatten(yaml.safe_load(body))])


def test_a_probe_without_check_mode_false_is_reported() -> None:
    for extra in ("", "  check_mode: true\n"):
        probe = _fixture(
            "- name: Read\n"
            "  ansible.builtin.command: dpkg-query -W pkg\n"
            "  register: pkg_probe\n"
            "  changed_when: false\n" + extra
        )
        assert len(probe) == 1
        with pytest.raises(AssertionError):
            test_every_read_only_probe_runs_in_check_mode(*probe[0])


def test_a_probe_with_check_mode_false_passes() -> None:
    probe = _fixture(
        "- name: Read\n"
        "  shell: cat /etc/hostname\n"
        "  register: host_probe\n"
        "  changed_when: false\n"
        "  check_mode: false\n"
    )
    assert len(probe) == 1
    test_every_read_only_probe_runs_in_check_mode(*probe[0])


def test_a_probe_inside_a_block_is_found() -> None:
    nested = _fixture(
        "- name: Outer\n"
        "  block:\n"
        "    - name: Inner\n"
        "      ansible.builtin.command: true\n"
        "  always:\n"
        "    - name: Read\n"
        "      ansible.builtin.command: dpkg-query -W pkg\n"
        "      register: pkg_probe\n"
        "      changed_when: false\n"
    )
    assert _ids(nested) == ["fixture: Read"]


def test_a_writer_or_an_unregistered_command_is_not_a_probe() -> None:
    assert _fixture(
        "- name: Apply\n"
        "  ansible.builtin.shell: echo 0 > /sys/x\n"
        "  register: apply\n"
        "  changed_when: \"'CHANGED' in apply.stdout\"\n"
        "- name: Note\n"
        "  ansible.builtin.command: logger note\n"
        "  changed_when: false\n"
        "- name: Stat\n"
        "  ansible.builtin.stat:\n"
        "    path: /etc/hostname\n"
        "  register: host_stat\n"
        "  changed_when: false\n"
    ) == []


def test_an_allowlisted_writer_leaves_the_walk() -> None:
    key = "fixture: Write"
    NOT_READ_ONLY[key] = "fixture"
    try:
        assert _fixture(
            "- name: Write\n"
            "  ansible.builtin.command: touch /x\n"
            "  register: touched\n"
            "  changed_when: false\n"
        ) == []
    finally:
        del NOT_READ_ONLY[key]
