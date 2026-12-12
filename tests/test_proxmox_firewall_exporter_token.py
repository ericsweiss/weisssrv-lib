"""The monitoring@pve!exporter token inputs of proxmox_firewall's pveum reconcile,
read from the cluster-task delegate's scope. Their defaults reproduce the token the
role always created: the pveum argv, conditions and message are pinned to it here.
"""
from __future__ import annotations

import datetime
import json
import re
import shlex
from pathlib import Path

import jinja2
import pytest
import yaml
from _helpers import ansible_env

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "ansible_collections" / "weisssrv" / "infra" / "roles" / "proxmox_firewall"
DEFAULTS = ROLE / "defaults" / "main.yml"
TASKS = ROLE / "tasks" / "main.yml"
GUARD = ROLE / "tasks" / "assert_cluster_scope.yml"
RECONCILE = "Reconcile the monitoring@pve user and exporter token"
CREATE = "proxmox_firewall_exporter_token_create"
PRIVSEP = "proxmox_firewall_exporter_token_privsep"
EXPIRE = "proxmox_firewall_exporter_token_expire_days"
TOKEN_ID = "monitoring@pve!exporter"
DELEGATE = "pve-delegate"
NOW = datetime.datetime(2030, 1, 2, 3, 4, 5)

# The token the role created before these inputs existed.
ARGV_BEFORE = ["pveum", "user", "token", "add", "monitoring@pve", "exporter", "--privsep", "0"]
MESSAGE_BEFORE = (
    "API token monitoring@pve!exporter created. The secret is only printed once at "
    "creation and was discarded here (no_log) — the Proxmox UI cannot re-display it. "
    "Recover it as root from /etc/pve/priv/token.cfg on any Proxmox node, or rotate it "
    "(`pveum user token remove monitoring@pve exporter && pveum user token add "
    "monitoring@pve exporter --privsep 0`) and capture the printed value, then store it "
    "in the secret store the exporters read.\n"
)


def defaults() -> dict:
    return yaml.safe_load(DEFAULTS.read_text(encoding="utf-8"))


def reconcile_block() -> dict:
    tasks = yaml.safe_load(TASKS.read_text(encoding="utf-8"))
    return next(t for t in tasks if t.get("name") == RECONCILE)


def reconcile_task(name: str) -> dict:
    found = [t for t in reconcile_block()["block"] if t.get("name") == name]
    assert len(found) == 1, f"the reconcile block has no single task named {name!r}"
    return found[0]


def expression(value: str) -> str:
    """The expression of a value that is one `{{ ... }}`, whose type Ansible keeps."""
    text = " ".join(str(value).split())
    assert text.startswith("{{") and text.endswith("}}"), value
    return text[2:-2].strip()


def env() -> jinja2.Environment:
    """ansible_env plus the Ansible-only names these tasks use, as Ansible
    defines them; `now` is held still so an expiry is reproducible."""
    environment = ansible_env(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
    environment.filters["intersect"] = lambda a, b: [x for x in a if x in b]
    environment.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None
    environment.globals["now"] = lambda utc=False, fmt=None: NOW
    return environment


def facts(tokens=(), acls=(), delegate=None, **inputs) -> dict:
    """The registered pveum listings and the token inputs in the play's scope,
    defaults first; `delegate` is what the delegate's hostvars hold. The
    reconcile block's own vars are resolved over them, as Ansible does."""
    values = {key: value for key, value in defaults().items() if key.startswith("proxmox_firewall_exporter_token_")}
    values.update(
        proxmox_firewall_tokens={"stdout": json.dumps([{"tokenid": t} for t in tokens])},
        proxmox_firewall_acls={"stdout": json.dumps(list(acls))},
        _proxmox_firewall_delegate=DELEGATE,
        hostvars={DELEGATE: dict(delegate or {})},
    )
    values.update(inputs)
    for name, value in (reconcile_block().get("vars") or {}).items():
        values[name] = env().compile_expression(expression(value))(**values)
    return values


def runs(task: dict, **context) -> bool:
    return all(env().compile_expression(str(cond))(**context) for cond in task.get("when", []))


def argv(task: dict, **context) -> list[str]:
    return shlex.split(env().from_string(task["ansible.builtin.command"]).render(**context))


def test_the_defaults_are_the_token_the_role_always_created() -> None:
    values = defaults()
    assert values[CREATE] is True
    assert values[PRIVSEP] is False
    assert values[EXPIRE] == 0


def test_the_default_create_runs_the_same_pveum_argv_as_before() -> None:
    task = reconcile_task("Create exporter API token for monitoring@pve")
    assert runs(task, **facts())
    assert argv(task, **facts()) == ARGV_BEFORE


@pytest.mark.parametrize("value", [False, "false", "no", "0", 0])
def test_create_off_creates_nothing(value) -> None:
    task = reconcile_task("Create exporter API token for monitoring@pve")
    assert not runs(task, **facts(**{CREATE: value}))


@pytest.mark.parametrize("existing", ["exporter", TOKEN_ID])
def test_an_existing_token_is_never_recreated(existing) -> None:
    task = reconcile_task("Create exporter API token for monitoring@pve")
    assert not runs(task, **facts(tokens=[existing]))


def test_privsep_and_expiry_shape_the_created_token() -> None:
    task = reconcile_task("Create exporter API token for monitoring@pve")
    expire = int(NOW.timestamp()) + 180 * 86400
    assert argv(task, **facts(**{PRIVSEP: True, EXPIRE: 180})) == ARGV_BEFORE[:-1] + [
        "1", "--expire", str(expire)]


def test_privsep_without_a_lifetime_sets_no_expiry() -> None:
    task = reconcile_task("Create exporter API token for monitoring@pve")
    assert argv(task, **facts(**{PRIVSEP: "true", EXPIRE: "0"})) == ARGV_BEFORE[:-1] + ["1"]


@pytest.mark.parametrize("value", [0, "0", 180, "180"])
def test_a_whole_number_of_days_passes_the_input_check(value) -> None:
    task = reconcile_task("Assert the exporter token lifetime is a whole number of days")
    that = task["ansible.builtin.assert"]["that"]
    assert all(env().compile_expression(c)(**facts(**{EXPIRE: value})) for c in that)


@pytest.mark.parametrize("value", ["six months", "-1", -1, 1.5, "", None, True])
def test_anything_else_fails_the_input_check(value) -> None:
    """`| int` reads each of these as a number, so without the check a typo
    would create a token that never expires, or expires at once."""
    task = reconcile_task("Assert the exporter token lifetime is a whole number of days")
    that = task["ansible.builtin.assert"]["that"]
    assert not all(env().compile_expression(c)(**facts(**{EXPIRE: value})) for c in that)


def test_the_input_check_runs_only_where_a_token_is_created() -> None:
    check = reconcile_task("Assert the exporter token lifetime is a whole number of days")
    create = reconcile_task("Create exporter API token for monitoring@pve")
    assert check["when"] == create["when"]


def test_a_privsep_token_gets_its_own_auditor_acl() -> None:
    """A separated token holds only what its own ACL grants, so without this
    entry it reads nothing."""
    task = reconcile_task("Assign PVEAuditor role to the exporter API token")
    assert runs(task, **facts(**{PRIVSEP: True}))
    assert argv(task, **facts(**{PRIVSEP: True})) == [
        "pveum", "aclmod", "/", "--tokens", TOKEN_ID, "--roles", "PVEAuditor"]


@pytest.mark.parametrize("inputs", [{}, {PRIVSEP: "false"}, {CREATE: False, PRIVSEP: True}])
def test_no_token_acl_unless_the_role_creates_a_separated_token(inputs) -> None:
    task = reconcile_task("Assign PVEAuditor role to the exporter API token")
    assert not runs(task, **facts(**inputs))


def test_an_existing_token_gets_its_missing_acl_but_no_new_token() -> None:
    """privsep never re-creates a token, while the token's own ACL entry is
    added whichever way the token was made (the README says both)."""
    existing = facts(tokens=["exporter"], **{PRIVSEP: True})
    assert not runs(reconcile_task("Create exporter API token for monitoring@pve"), **existing)
    assert runs(reconcile_task("Assign PVEAuditor role to the exporter API token"), **existing)


def test_an_existing_token_acl_is_left_alone() -> None:
    task = reconcile_task("Assign PVEAuditor role to the exporter API token")
    acl = {"ugid": TOKEN_ID, "path": "/", "roleid": "PVEAuditor", "type": "token", "propagate": 1}
    assert not runs(task, **facts(acls=[acl], **{PRIVSEP: True}))


@pytest.mark.parametrize("acl", [
    pytest.param({"ugid": "monitoring@pve", "path": "/", "roleid": "PVEAuditor", "type": "user"},
                 id="the-user-s-own-entry"),
    pytest.param({"ugid": TOKEN_ID, "path": "/nodes", "roleid": "PVEAuditor", "type": "token"},
                 id="another-path"),
    pytest.param({"ugid": TOKEN_ID, "path": "/", "roleid": "PVEVMUser", "type": "token"},
                 id="another-role"),
])
def test_only_the_token_s_own_auditor_entry_at_the_root_counts(acl) -> None:
    """Any other entry leaves a separated token reading nothing cluster-wide,
    so the token ACL task still runs."""
    task = reconcile_task("Assign PVEAuditor role to the exporter API token")
    assert runs(task, **facts(acls=[acl], **{PRIVSEP: True}))


@pytest.mark.parametrize("play, delegate, created", [
    pytest.param({}, {CREATE: False}, False, id="off-in-the-delegate-scope-only"),
    pytest.param({CREATE: False}, {CREATE: True}, True, id="the-delegate-over-the-play"),
    pytest.param({CREATE: False}, {}, False, id="the-play-where-the-delegate-sets-none"),
])
def test_creation_follows_the_delegate_scope_first(play, delegate, created) -> None:
    """A guest play reaches the run-once reconcile too, firewall on or off, with
    only the role defaults in its own scope: the Proxmox nodes' value decides."""
    for name in ("Assert the exporter token lifetime is a whole number of days",
                 "Create exporter API token for monitoring@pve"):
        assert runs(reconcile_task(name), **facts(delegate=delegate, **play)) is created


def test_the_delegate_scope_shapes_the_token_and_its_acl() -> None:
    context = facts(delegate={PRIVSEP: True, EXPIRE: 180})
    expire = int(NOW.timestamp()) + 180 * 86400
    assert argv(reconcile_task("Create exporter API token for monitoring@pve"), **context) == (
        ARGV_BEFORE[:-1] + ["1", "--expire", str(expire)])
    assert runs(reconcile_task("Assign PVEAuditor role to the exporter API token"), **context)


def test_the_lifetime_check_reads_the_delegate_scope() -> None:
    task = reconcile_task("Assert the exporter token lifetime is a whole number of days")
    context = facts(delegate={EXPIRE: "six months"})
    assert not all(env().compile_expression(c)(**context) for c in task["ansible.builtin.assert"]["that"])


def test_each_token_input_reaches_the_tasks_through_the_delegate_scope() -> None:
    """Each input is the delegate's value, or the play's where that scope sets
    none, and no task reads an input past it."""
    inputs = sorted(k for k in defaults() if k.startswith("proxmox_firewall_exporter_token_"))
    resolved = sorted(expression(v) for v in (reconcile_block().get("vars") or {}).values())
    assert resolved == [f"hostvars[_proxmox_firewall_delegate].{k} | default({k})" for k in inputs]
    jinja = re.findall(r"\{[{%].*?[}%]\}", yaml.safe_dump(reconcile_block()["block"], width=10**6), re.S)
    whens = [str(c) for t in reconcile_block()["block"] for c in t.get("when", [])]
    assert not [k for k in inputs for text in jinja + whens if k in text]


def test_no_token_input_is_in_the_cluster_scope_guard() -> None:
    """That guard demands one value in every play's scope, so it would fail each
    guest play once the Proxmox group's vars set a token input."""
    guarded = re.findall(r"^\s+- (proxmox_firewall_[a-z0-9_]+)\s*$", GUARD.read_text(encoding="utf-8"), re.M)
    assert not [k for k in guarded if k.startswith("proxmox_firewall_exporter_token_")]


def test_the_default_message_is_the_one_printed_before() -> None:
    task = reconcile_task("Notify if new API token was created")
    assert env().from_string(task["ansible.builtin.debug"]["msg"]).render(**facts()) == MESSAGE_BEFORE


def test_the_message_repeats_the_flags_the_token_was_created_with() -> None:
    task = reconcile_task("Notify if new API token was created")
    message = env().from_string(task["ansible.builtin.debug"]["msg"]).render(
        **facts(**{PRIVSEP: True, EXPIRE: 30}))
    assert "pveum user token add monitoring@pve exporter --privsep 1 --expire " in message
