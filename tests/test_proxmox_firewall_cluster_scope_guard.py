"""proxmox_firewall's cluster-scope guard, run by Ansible over nodes and resolvers.
cluster.fw renders from the first host of whichever play includes the role, so an
input set for only some hosts, or to another value on some, must fail every play."""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "ansible_collections" / "weisssrv" / "infra" / "roles" / "proxmox_firewall"
GUARD = ROLE / "tasks" / "assert_cluster_scope.yml"
DEFAULTS = ROLE / "defaults" / "main.yml"

# Each play's hosts and cluster-task delegate. The last is a node play while
# pve-a is down, so pve-b is both its first host and the delegate.
PLAYS = {
    "proxmox": ("proxmox", "pve-a"),
    "dns": ("dns", "pve-a"),
    "pve_b_alone": ("pve-b", "pve-b"),
}

# Where each input is set: one input per placement, so one inventory holds them all.
PLACEMENTS = {
    "proxmox_firewall_admin_lan_cidrs": "group_vars/all",
    "proxmox_firewall_dns_client_sources": "group_vars/all",
    "proxmox_firewall_admin_ts_cidrs": "group_vars/all, host_vars/dns-02",
    "proxmox_firewall_dns_dot_listener": "host_vars/dns-01",
    "proxmox_firewall_dns_admin_ports": "group_vars/dns",
    "proxmox_firewall_metrics_scrape_ports": "group_vars/proxmox",
    "proxmox_firewall_k3s_ingress_int_sources": "group_vars/all, host_vars/dns-01",
    "proxmox_firewall_smb_client_cidrs": "group_vars/all, host_vars/pve-a",
    "proxmox_firewall_wan_wireguard_vips": "group_vars/all, group_vars/proxmox",
}
VALUES = {
    "proxmox_firewall_admin_lan_cidrs": ["192.0.2.0/24"],
    "proxmox_firewall_dns_client_sources": ["admin_ts", "admin_lan"],
    "proxmox_firewall_admin_ts_cidrs": ["198.51.100.0/24"],
    "proxmox_firewall_dns_dot_listener": False,
    "proxmox_firewall_dns_admin_ports": [{"port": 443, "sources": ["admin_ts"]}],
    "proxmox_firewall_metrics_scrape_ports": [{"port": 9993, "sources": ["admin_lan"]}],
    "proxmox_firewall_k3s_ingress_int_sources": ["admin_ts"],
    "proxmox_firewall_smb_client_cidrs": ["192.0.2.0/25"],
    "proxmox_firewall_wan_wireguard_vips": ["192.0.2.10"],
}
# The value a later scope sets over group_vars/all's; any other scope repeats VALUES.
OVERRIDES = {
    "host_vars/dns-01": {"proxmox_firewall_k3s_ingress_int_sources": ["admin_lan"]},
    "host_vars/pve-a": {"proxmox_firewall_smb_client_cidrs": ["192.0.2.128/25"]},
    "group_vars/proxmox": {"proxmox_firewall_wan_wireguard_vips": ["192.0.2.11"]},
}
OVERRIDDEN = {name for values in OVERRIDES.values() for name in values}

# The inputs the guard refuses, the same in every play; every other one passes.
REFUSED = {
    "proxmox_firewall_dns_dot_listener",
    "proxmox_firewall_dns_admin_ports",
    "proxmox_firewall_metrics_scrape_ports",
    "proxmox_firewall_k3s_ingress_int_sources",
    "proxmox_firewall_smb_client_cidrs",
    "proxmox_firewall_wan_wireguard_vips",
}


def _guard_task() -> dict:
    tasks = yaml.safe_load(GUARD.read_text(encoding="utf-8"))
    return tasks[0]


def _guarded() -> list:
    return _guard_task()["vars"]["_proxmox_firewall_cluster_scope_vars"]


def _inventory(root: Path) -> None:
    files: dict = {}
    for name, placement in PLACEMENTS.items():
        for scope in placement.split(", "):
            files.setdefault(scope, {})[name] = OVERRIDES.get(scope, {}).get(name, VALUES[name])
    for scope, values in files.items():
        path = root / f"{scope}.yml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(values), encoding="utf-8")
    local = {"ansible_connection": "local"}
    (root / "hosts.yml").write_text(json.dumps({"all": {"children": {
        "proxmox": {"hosts": {"pve-a": local, "pve-b": local}},
        "dns": {"hosts": {"dns-01": local, "dns-02": local}},
    }}}), encoding="utf-8")


@pytest.fixture(scope="module")
def guard_run(tmp_path_factory) -> dict:
    """One ansible-playbook run of the plays above: play -> the inputs it refused,
    and the value of every guarded input on the play's first host."""
    run = tmp_path_factory.mktemp("cluster-scope-guard")
    _inventory(run / "inventory")
    # A stand-in role carries the real defaults, so they rank below inventory
    # as the role's own do, and the real guard task, which can then register.
    role = run / "roles" / "scope_guard"
    (role / "defaults").mkdir(parents=True)
    (role / "tasks").mkdir()
    (role / "defaults" / "main.yml").write_text(DEFAULTS.read_text(encoding="utf-8"), encoding="utf-8")
    task = dict(_guard_task(), register="outcome", ignore_errors=True, run_once=True)
    report = {
        "name": "Report the refused inputs",
        "run_once": True,
        "ansible.builtin.debug": {"msg": "REFUSED {{ ansible_play_name }} {{ outcome.results "
                                         "| selectattr('failed', 'defined') | selectattr('failed') "
                                         "| map(attribute='item') | join(',') }} END"},
    }
    values = {
        "name": "Report the value cluster.fw would render from",
        "run_once": True,
        "loop": _guarded(),
        "ansible.builtin.debug": {"msg": "VALUE {{ ansible_play_name }} {{ item }} "
                                         "{{ lookup('ansible.builtin.vars', item) | to_json "
                                         "| b64encode }} END"},
    }
    (role / "tasks" / "main.yml").write_text(json.dumps([task, report, values]), encoding="utf-8")
    plays = [{
        "name": name,
        "hosts": hosts,
        "gather_facts": False,
        "vars": {"_proxmox_firewall_delegate": delegate},
        "roles": ["scope_guard"],
    } for name, (hosts, delegate) in PLAYS.items()]
    (run / "play.yml").write_text(json.dumps(plays), encoding="utf-8")
    (run / "ansible.cfg").write_text("[defaults]\nroles_path = roles\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANSIBLE_")}
    env.update(
        ANSIBLE_CONFIG=str(run / "ansible.cfg"), ANSIBLE_HOME=str(run / "home"),
        ANSIBLE_LOCAL_TEMP=str(run / "home" / "tmp"), ANSIBLE_NOCOLOR="1",
        ANSIBLE_FORCE_COLOR="0", ANSIBLE_DEPRECATION_WARNINGS="False",
        ANSIBLE_RETRY_FILES_ENABLED="False", ANSIBLE_PYTHON_INTERPRETER=sys.executable,
        PYTHONDONTWRITEBYTECODE="1",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "ansible.cli.playbook", "-i", "inventory", "play.yml"],
        cwd=run, env=env, capture_output=True, text=True, timeout=600,
    )
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-4000:]
    refused = {play: set(filter(None, names.split(",")))
               for play, names in re.findall(r"REFUSED (\w+) ([\w,]*) END", proc.stdout)}
    assert sorted(refused) == sorted(PLAYS), proc.stdout[-4000:]
    seen: dict = {play: {} for play in PLAYS}
    for play, name, value in re.findall(r"VALUE (\w+) (\w+) ([A-Za-z0-9+/=]*) END", proc.stdout):
        seen[play][name] = json.loads(base64.b64decode(value))
    assert all(sorted(seen[play]) == sorted(_guarded()) for play in PLAYS), proc.stdout[-4000:]
    return {"refused": refused, "values": seen}


@pytest.mark.parametrize("play", PLAYS)
def test_an_input_set_for_some_hosts_only_fails_every_play(guard_run, play) -> None:
    """A resolver's own value (host or group vars) and a Proxmox group value
    each fail every play, so no play writes cluster.fw from its own copy."""
    partial = {name for name, placement in PLACEMENTS.items() if "group_vars/all" not in placement}
    assert partial <= guard_run["refused"][play]


@pytest.mark.parametrize("play", PLAYS)
def test_group_vars_all_passes_every_play(guard_run, play) -> None:
    assert not {name for name, placement in PLACEMENTS.items()
                if placement == "group_vars/all"} & guard_run["refused"][play]


@pytest.mark.parametrize("play", PLAYS)
def test_a_host_repeating_the_group_vars_all_value_passes_every_play(guard_run, play) -> None:
    """The guard compares values, so a host that repeats the shared value renders
    the same cluster.fw and passes."""
    assert "proxmox_firewall_admin_ts_cidrs" not in guard_run["refused"][play]


@pytest.mark.parametrize("play", PLAYS)
def test_another_value_over_group_vars_all_fails_every_play(guard_run, play) -> None:
    """A resolver's host value, the delegate's own host value and a Proxmox group
    value over group_vars/all each fail every play, the plays whose first host
    carries the value included."""
    assert OVERRIDDEN <= guard_run["refused"][play]


def test_a_passed_input_has_one_value_whichever_host_a_play_starts_on(guard_run) -> None:
    """Two plays that both pass an input render cluster.fw from one value."""
    split = {}
    for name in _guarded():
        rendered = {json.dumps(guard_run["values"][play][name], sort_keys=True)
                    for play in PLAYS if name not in guard_run["refused"][play]}
        if len(rendered) > 1:
            split[name] = sorted(rendered)
    assert not split


@pytest.mark.parametrize("play", PLAYS)
def test_nothing_else_is_refused(guard_run, play) -> None:
    """Every input this inventory leaves unset, the role default in each play, passes."""
    assert guard_run["refused"][play] == REFUSED
