"""cluster.fw.j2's DoT listener rules and host.fw.j2's sg-smb-server reference,
each behind a switch whose default renders the same bytes as before. Molecule
renders one value of each, so the defaults' lines and the off arms' delta live here.
"""
from __future__ import annotations

import difflib
import re
from pathlib import Path

import jinja2
import pytest
import yaml
from _helpers import ansible_env

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "ansible_collections" / "weisssrv" / "infra" / "roles" / "proxmox_firewall"
TEMPLATES = ROLE / "templates"
DEFAULTS = ROLE / "defaults" / "main.yml"
DOT = "proxmox_firewall_dns_dot_listener"
SMB = "proxmox_firewall_storage_smb_server"

DOT_RULES = [
    "IN ACCEPT -source +dc/admin_ts -p udp -dport 853 -log nolog",
    "IN ACCEPT -source +dc/admin_lan -p udp -dport 853 -log nolog",
    "IN ACCEPT -source +dc/admin_ts -p tcp -dport 853 -log nolog",
    "IN ACCEPT -source +dc/admin_lan -p tcp -dport 853 -log nolog",
]

# sg-dns as the role rendered it before the switch existed, role defaults only.
SG_DNS_BEFORE = (
    "[group sg-dns]\n"
    "\n"
    "# DoT (DNS over TLS)\n"
    + "".join(rule + "\n" for rule in DOT_RULES)
    + "IN ACCEPT -source +dc/admin_ts -p tcp -dport 443 -log nolog # resolver HTTPS admin UI\n"
    "IN ACCEPT -source +dc/admin_lan -p tcp -dport 443 -log nolog # resolver HTTPS admin UI\n"
    "IN ACCEPT -source +dc/admin_ts -p tcp -dport 3000 -log nolog # resolver plaintext admin API\n"
    "IN ACCEPT -source +dc/admin_lan -p tcp -dport 3000 -log nolog # resolver plaintext admin API\n"
    "# Standard DNS\n"
    "IN ACCEPT -source +dc/admin_ts -p tcp -dport 53 -log nolog\n"
    "IN ACCEPT -source +dc/admin_ts -p udp -dport 53 -log nolog\n"
    "IN ACCEPT -source +dc/admin_lan -p tcp -dport 53 -log nolog\n"
    "IN ACCEPT -source +dc/admin_lan -p udp -dport 53 -log nolog\n"
    "\n"
)

# host.fw of a storage node as the role rendered it before the switch existed.
STORAGE_HOST_FW_BEFORE = (
    "# managed\n\n[OPTIONS]\n\nenable: 1\nlog_level_in: nolog\nlog_level_out: nolog\n\n"
    "[RULES]\n\n\nGROUP sg-pve-cluster\nGROUP sg-host-admin\nGROUP sg-metrics\n\n"
    "# File-server rules\nGROUP sg-nfs-server\nGROUP sg-smb-server\n"
)


def defaults() -> dict:
    return yaml.safe_load(DEFAULTS.read_text(encoding="utf-8"))


def context(**overrides) -> dict:
    """The role defaults, minus the one that is a Jinja expression, plus the
    required admin set: what a site that sets nothing else renders."""
    values = {k: v for k, v in defaults().items() if not (isinstance(v, str) and "{{" in v)}
    values.update(
        ansible_managed="managed",
        groups={"all": []},
        hostvars={},
        proxmox_firewall_admin_lan_cidrs=["192.0.2.0/24"],
        proxmox_firewall_smb_client_cidrs=["192.0.2.0/24"],
        proxmox_role="compute",
    )
    values.update(overrides)
    return values


def render(name: str, **overrides) -> str:
    # trim_blocks matches the template module, so a block tag on its own line
    # eats the newline after it as it does on a node.
    env = ansible_env(undefined=jinja2.StrictUndefined, keep_trailing_newline=True,
                      trim_blocks=True, loader=jinja2.FileSystemLoader(str(TEMPLATES)))
    return env.get_template(name).render(**context(**overrides))


def section(rendered: str, header: str) -> str:
    match = re.search(r"^\[%s\]\n.*?(?=^\[)" % re.escape(header), rendered, re.M | re.S)
    assert match, f"no [{header}] section rendered"
    return match.group(0)


def delta(before: str, after: str) -> list[str]:
    return [line for line in difflib.ndiff(before.splitlines(), after.splitlines())
            if line[:2] in ("+ ", "- ")]


def test_the_dot_switch_defaults_to_rendering_the_rules() -> None:
    assert defaults()[DOT] is True


def test_the_default_sg_dns_is_the_section_rendered_before_the_switch() -> None:
    assert section(render("cluster.fw.j2"), "group sg-dns") == SG_DNS_BEFORE


def test_dot_off_drops_the_four_listener_rules_and_their_heading_only() -> None:
    """The whole file changes by those five lines: the admin surfaces and :53
    keep their rules, in order."""
    on = render("cluster.fw.j2", **{DOT: True})
    off = render("cluster.fw.j2", **{DOT: False})
    assert delta(on, off) == ["- # DoT (DNS over TLS)"] + ["- " + rule for rule in DOT_RULES]


def test_dot_off_keeps_outbound_853_for_resolvers_and_nodes() -> None:
    """The switch closes the resolver's own listener; a resolver forwarding
    upstream over DoT still leaves on 853 through the egress groups."""
    off = render("cluster.fw.j2", **{DOT: False})
    for group in ("group sg-host-egress", "group sg-smtp-relay"):
        rules = section(off, group)
        assert "OUT ACCEPT -p udp -dport 853 -log nolog" in rules
        assert "OUT ACCEPT -p tcp -dport 853 -log nolog" in rules
    assert "-dport 853" not in section(off, "group sg-dns")


@pytest.mark.parametrize("value", [False, "false", "no", "0", 0, ""])
def test_falsey_dot_values_render_no_listener_rule(value) -> None:
    """A YAML `"false"` or an `-e` string is truthy to plain Jinja, so `| bool`
    is what keeps it from leaving the port open."""
    assert "-dport 853" not in section(render("cluster.fw.j2", **{DOT: value}), "group sg-dns")


@pytest.mark.parametrize("value", [True, "true", "yes", "1", 1])
def test_truthy_dot_values_render_the_rules(value) -> None:
    assert section(render("cluster.fw.j2", **{DOT: value}), "group sg-dns") == SG_DNS_BEFORE


def test_the_smb_switch_defaults_to_referencing_the_group() -> None:
    assert defaults()[SMB] is True


def test_the_default_storage_host_fw_is_the_file_rendered_before_the_switch() -> None:
    assert render("host.fw.j2", proxmox_role="nas") == STORAGE_HOST_FW_BEFORE


def test_smb_off_drops_only_the_group_reference() -> None:
    """sg-nfs-server and the base groups stay; cluster.fw keeps the group
    definition, which nothing then references."""
    on = render("host.fw.j2", proxmox_role="nas", **{SMB: True})
    off = render("host.fw.j2", proxmox_role="nas", **{SMB: False})
    assert delta(on, off) == ["- GROUP sg-smb-server"]
    assert "[group sg-smb-server]" in render("cluster.fw.j2", **{SMB: False})


def test_smb_off_keeps_the_extra_group_references_after_the_builtins() -> None:
    off = render("host.fw.j2", proxmox_role="nas", proxmox_firewall_host_extra_groups=["sg-app"],
                 **{SMB: False})
    rules = [line for line in off.split("[RULES]")[1].splitlines() if line.startswith("GROUP ")]
    assert rules == ["GROUP sg-pve-cluster", "GROUP sg-host-admin", "GROUP sg-metrics",
                     "GROUP sg-nfs-server", "GROUP sg-app"]


@pytest.mark.parametrize("value", [True, False])
def test_the_smb_switch_leaves_a_non_storage_node_alone(value) -> None:
    assert render("host.fw.j2", proxmox_role="compute", **{SMB: value}) == render(
        "host.fw.j2", proxmox_role="compute")


@pytest.mark.parametrize("value", [False, "false", "no", "0", 0, ""])
def test_falsey_smb_values_drop_the_reference(value) -> None:
    assert "GROUP sg-smb-server" not in render("host.fw.j2", proxmox_role="nas", **{SMB: value})
