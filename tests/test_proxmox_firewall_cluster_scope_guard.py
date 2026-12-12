"""proxmox_firewall's cluster-scope guard, run by Ansible over an inventory of
nodes and resolvers. cluster.fw renders from the first host of whichever play
includes the role, so an input set for only some hosts must fail every play."""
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
ROLE = REPO / "ansible_collections" / "weisssrv" / "infra" / "roles" / "proxmox_firewall"
GUARD = ROLE / "tasks" / "assert_cluster_scope.yml"
DEFAULTS = ROLE / "defaults" / "main.yml"
PLAYS = ("proxmox", "dns")

# Where each input is set: one input per placement, so one inventory holds them all.
PLACEMENTS = {
    "proxmox_firewall_admin_lan_cidrs": "group_vars/all",
    "proxmox_firewall_dns_client_sources": "group_vars/all",
    "proxmox_firewall_dns_dot_listener": "host_vars/dns-01",
    "proxmox_firewall_dns_admin_ports": "group_vars/dns",
    "proxmox_firewall_metrics_scrape_ports": "group_vars/proxmox",
    "proxmox_firewall_k3s_ingress_int_sources": "group_vars/all, host_vars/dns-01",
}
VALUES = {
    "proxmox_firewall_admin_lan_cidrs": ["192.0.2.0/24"],
    "proxmox_firewall_dns_client_sources": ["admin_ts", "admin_lan"],
    "proxmox_firewall_dns_dot_listener": False,
    "proxmox_firewall_dns_admin_ports": [{"port": 443, "sources": ["admin_ts"]}],
    "proxmox_firewall_metrics_scrape_ports": [{"port": 9993, "sources": ["admin_lan"]}],
    "proxmox_firewall_k3s_ingress_int_sources": ["admin_ts"],
}
OVERRIDE = {"proxmox_firewall_k3s_ingress_int_sources": ["admin_lan"]}

# The inputs the guard refuses in each play, every other one passing.
REFUSED = {
    "proxmox": {
        "proxmox_firewall_dns_dot_listener",
        "proxmox_firewall_dns_admin_ports",
        "proxmox_firewall_metrics_scrape_ports",
    },
    "dns": {
        "proxmox_firewall_dns_dot_listener",
        "proxmox_firewall_dns_admin_ports",
        "proxmox_firewall_metrics_scrape_ports",
        "proxmox_firewall_k3s_ingress_int_sources",
    },
}


def _guard_task() -> dict:
    tasks = yaml.safe_load(GUARD.read_text(encoding="utf-8"))
    return tasks[0]


def _inventory(root: Path) -> None:
    files: dict = {}
    for name, placement in PLACEMENTS.items():
        for scope in placement.split(", "):
            files.setdefault(scope, {})[name] = VALUES[name]
    files["host_vars/dns-01"].update(OVERRIDE)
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
def refused(tmp_path_factory) -> dict:
    """One ansible-playbook run, a node play then a resolver play, each with the
    first node as the cluster-task delegate: play -> the inputs it refused."""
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
    (role / "tasks" / "main.yml").write_text(json.dumps([task, report]), encoding="utf-8")
    plays = [{
        "name": group,
        "hosts": group,
        "gather_facts": False,
        "vars": {"_proxmox_firewall_delegate": "pve-a"},
        "roles": ["scope_guard"],
    } for group in PLAYS]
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
    found = {group: set(filter(None, names.split(",")))
             for group, names in re.findall(r"REFUSED (\w+) ([\w,]*) END", proc.stdout)}
    assert sorted(found) == sorted(PLAYS), proc.stdout[-4000:]
    return found


@pytest.mark.parametrize("play", PLAYS)
def test_an_input_set_for_some_hosts_only_fails_every_play(refused, play) -> None:
    """A resolver's own value (host or group vars) and a Proxmox group value
    each fail both plays, so no play writes cluster.fw from its own copy."""
    partial = {name for name, placement in PLACEMENTS.items() if "group_vars/all" not in placement}
    assert partial <= refused[play]


@pytest.mark.parametrize("play", PLAYS)
def test_group_vars_all_passes_every_play(refused, play) -> None:
    assert not {name for name, placement in PLACEMENTS.items()
                if placement == "group_vars/all"} & refused[play]


def test_a_host_override_of_group_vars_all_fails_the_play_whose_first_host_has_it(refused) -> None:
    """The node play renders the shared value; the resolver play would write the
    override, so it fails before cluster.fw is written."""
    assert "proxmox_firewall_k3s_ingress_int_sources" in refused["dns"]
    assert "proxmox_firewall_k3s_ingress_int_sources" not in refused["proxmox"]


@pytest.mark.parametrize("play", PLAYS)
def test_nothing_else_is_refused(refused, play) -> None:
    """Every input this inventory leaves unset, the role default in each play, passes."""
    assert refused[play] == REFUSED[play]
