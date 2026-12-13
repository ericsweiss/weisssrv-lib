"""The default-identity harness (P1 what reaches a host, P2 what runs): its own
self-tests against a fixture role, then every row in tests/fixtures/default-identity/."""
from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import default_identity as harness

REPO = Path(__file__).resolve().parent.parent
SELFTEST = harness.ROWS / "selftest"
ROLES = Path(harness.COLLECTION) / "roles"
PROBE_ROLE = ROLES / "identity_probe"
FIXTURE_ROLES = ("identity_probe", "identity_probe_base")


@pytest.fixture(scope="module", autouse=True)
def _ansible() -> None:
    """ansible-core is the renderer: a CI job without it must fail, not skip."""
    try:
        import ansible  # noqa: F401
    except ImportError:
        if os.environ.get("CI"):
            pytest.fail("ansible-core is not importable — the default-identity gate cannot run.")
        pytest.skip("ansible-core not installed")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=identity@example.invalid",
         "-c", "user.name=identity", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
         *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, f"{old!r} is not unique in {path}"
    path.write_text(text.replace(old, new), encoding="utf-8")


def _append(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(text)


@pytest.fixture(scope="module")
def probe_repo(tmp_path_factory) -> Path:
    """A repository holding only the fixture roles, tagged as the row's base ref."""
    root = tmp_path_factory.mktemp("identity-repo")
    _git(root, "init", "-q")
    for role in FIXTURE_ROLES:
        shutil.copytree(SELFTEST / role, root / ROLES / role)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    _git(root, "tag", "v0.0.1")
    return root


@pytest.fixture
def probe(probe_repo: Path):
    """The fixture repository, restored to its tag after each edit."""
    yield probe_repo
    _git(probe_repo, "checkout", "-q", "--", ".")
    _git(probe_repo, "clean", "-qfdx")


@pytest.fixture(scope="module")
def probe_row() -> harness.Row:
    return harness.load_row(SELFTEST / "identity_probe.yml")


@pytest.fixture(scope="module")
def probe_base(probe_repo: Path, probe_row: harness.Row) -> harness.Side:
    return harness.collect(probe_row, probe_repo, probe_row.base_ref)


def _subjects(differences) -> set[tuple[str, str]]:
    return {(d.proof, d.subject) for d in differences}


RENDERS = {("P1", "templates/probe.conf.j2 [defaults]"), ("P1", "templates/probe.conf.j2 [scenario]")}
TREE = ("P2", "main flow")
LISTING = ("P2", "--list-tasks --list-tags")


def test_identical_refs_pass(probe, probe_row, probe_base):
    assert harness.check(probe_row, probe, base=probe_base) == []


def test_the_scenario_render_carries_the_scenario_and_the_row(probe_base):
    # The stand-ins as molecule loads them: group_vars/all over a stand-in
    # group's inline var, a stand-in's host_vars over its group's, the platform
    # first in a group it shares with a stand-in, and the stand-ins sorted.
    assert probe_base.renders[("scenario", "probe.conf.j2")].decode().splitlines()[1:] == [
        "enabled=True",
        "port=8080",
        "name=from-the-inventory",
        "greeting=from-the-converge-play",
        "host=probe-host",
        "nodes=identity-probe-host,probe-node-a",
        "peers=probe-peer-a:8081,probe-peer-b:7777",
        "footer=8080",
    ]


def test_the_defaults_render_carries_only_the_defaults_and_the_row(probe_base):
    assert probe_base.renders[("defaults", "probe.conf.j2")].decode().splitlines()[1:] == [
        "enabled=True",
        "port=8080",
        "name=from-the-row",
        "greeting=hello",
        "host=probe-host",
        "nodes=",
        "peers=",
        "verbose=on",
        "footer=8080",
    ]


def _scenario_dir(tmp_path: Path, inventory: str) -> Path:
    role = tmp_path / "probe"
    (role / "molecule" / "default").mkdir(parents=True)
    (role / "molecule" / "default" / "molecule.yml").write_text(
        "platforms:\n  - name: probe-host\nprovisioner:\n  inventory:\n" + inventory,
        encoding="utf-8")
    (role / "molecule" / "default" / "converge.yml").write_text(
        "- hosts: all\n  roles:\n    - probe\n", encoding="utf-8")
    return role


@pytest.mark.parametrize("inventory, message", [
    pytest.param("    hosts: [probe-peer]\n", "hosts is a mapping", id="hosts-not-a-mapping"),
    pytest.param("    links:\n      hosts: ../hosts\n", r"inventory keys \['links'\]", id="links"),
])
def test_a_molecule_inventory_the_harness_cannot_reproduce_is_refused(tmp_path, inventory, message):
    row = harness.Row(tmp_path / "probe.yml", "probe", "v0.0.1")
    with pytest.raises(harness.RowError, match=message):
        harness._scenario(row, _scenario_dir(tmp_path, inventory))


def test_stand_in_hosts_and_their_groups_reach_the_scenario(tmp_path):
    role = _scenario_dir(tmp_path, (
        "    group_vars:\n      peers: {peer_port: 1}\n      unused: {x: 2}\n"
        "    host_vars:\n      probe-host: {y: 4}\n      peer-a: {peer_port: 5}\n"
        "    hosts:\n      peers:\n        hosts:\n          peer-a: {peer_port: 3}\n"))
    scenario = harness._scenario(harness.Row(tmp_path / "probe.yml", "probe", "v0.0.1"), role)
    assert scenario.hosts == {"peers": {"hosts": {"peer-a": {"peer_port": 3}}}}
    assert scenario.groups == ()
    assert scenario.group_vars == {"all": {}, "peers": {"peer_port": 1}, "unused": {"x": 2}}
    # Molecule writes a host_vars file for every host, a stand-in's included.
    assert scenario.host_vars == {"probe-host": {"y": 4}, "peer-a": {"peer_port": 5}}


def test_a_one_byte_template_change_fails_p1(probe, probe_row, probe_base):
    _edit(probe / PROBE_ROLE / "templates" / "probe.conf.j2", "port=", "port:")
    differences = harness.check(probe_row, probe, base=probe_base)
    assert _subjects(differences) == RENDERS
    assert all("+port:8080" in d.detail for d in differences)


def test_a_branch_only_the_defaults_take_fails_p1(probe, probe_row, probe_base):
    _edit(probe / PROBE_ROLE / "templates" / "probe.conf.j2", "verbose=on", "verbose=yes")
    differences = harness.check(probe_row, probe, base=probe_base)
    assert _subjects(differences) == {("P1", "templates/probe.conf.j2 [defaults]")}


def test_an_included_template_counts_as_listed(probe, probe_row, probe_base):
    _edit(probe / PROBE_ROLE / "templates" / "probe-footer.j2", "footer=", "footer:")
    assert _subjects(harness.check(probe_row, probe, base=probe_base)) == RENDERS


def test_a_default_flipped_through_yaml_1_1_fails_p1(probe, probe_row, probe_base):
    _edit(probe / PROBE_ROLE / "defaults" / "main.yml",
          "identity_probe_enabled: yes", 'identity_probe_enabled: "yes"')
    differences = harness.check(probe_row, probe, base=probe_base)
    assert _subjects(differences) == {("P1", "defaults/main.yml: identity_probe_enabled")} | RENDERS
    render = next(d for d in differences if d.subject.startswith("templates/"))
    assert "-enabled=True" in render.detail and "+enabled=yes" in render.detail


def test_a_new_default_is_not_a_difference(probe, probe_row, probe_base):
    _append(probe / PROBE_ROLE / "defaults" / "main.yml", "identity_probe_new_input: false\n")
    assert harness.check(probe_row, probe, base=probe_base) == []


def test_a_new_default_the_base_ref_already_reads_fails_p1(probe, probe_row, probe_base):
    _append(probe / PROBE_ROLE / "defaults" / "main.yml", 'identity_probe_suffix: "!"\n')
    differences = harness.check(probe_row, probe, base=probe_base)
    assert _subjects(differences) == {("P1", "defaults/main.yml: identity_probe_suffix")}
    assert "tasks/main.yml" in differences[0].detail


def test_a_removed_default_fails_p1(probe, probe_row, probe_base):
    _edit(probe / PROBE_ROLE / "defaults" / "main.yml", "identity_probe_backend: file\n", "")
    differences = harness.check(probe_row, probe, base=probe_base)
    assert _subjects(differences) == {("P1", "defaults/main.yml: identity_probe_backend")}


@pytest.mark.parametrize("vars_file, old, new, subjects", [
    pytest.param("main.yml", "identity-probe.service", "identity-probe@.service",
                 {("P1", "vars/main.yml: identity_probe_unit")}, id="changed"),
    pytest.param("main.yml", "identity_probe_unit: identity-probe.service\n",
                 "identity_probe_unit: identity-probe.service\nidentity_probe_enabled: false\n",
                 {("P1", "vars/main.yml: identity_probe_enabled")} | RENDERS, id="added"),
    pytest.param("other.yml", None, "---\nidentity_probe_other: 1\n",
                 {("P1", "vars/other.yml: identity_probe_other")}, id="new-file"),
])
def test_a_role_var_change_fails_p1(probe, probe_row, probe_base, vars_file, old, new, subjects):
    path = probe / PROBE_ROLE / "vars" / vars_file
    if old is None:
        path.write_text(new, encoding="utf-8")
    else:
        _edit(path, old, new)
    assert _subjects(harness.check(probe_row, probe, base=probe_base)) == subjects


def test_a_changed_file_fails_p1(probe, probe_row, probe_base):
    _edit(probe / PROBE_ROLE / "files" / "probe.txt", "verbatim", "verbatim.")
    differences = harness.check(probe_row, probe, base=probe_base)
    assert _subjects(differences) == {("P1", "files/probe.txt")}
    assert "+probe file, copied verbatim." in differences[0].detail


def test_a_changed_template_the_row_does_not_list_fails_p1(probe, probe_row, probe_base):
    _edit(probe / PROBE_ROLE / "templates" / "other.conf.j2", "other=", "other:")
    differences = harness.check(probe_row, probe, base=probe_base)
    assert _subjects(differences) == {("P1", "templates/other.conf.j2")}
    assert "not listed" in differences[0].detail


@pytest.mark.parametrize("play, expected", [
    ({"roles": [{"role": "weisssrv.infra.probe", "probe_size": 2, "vars": {"probe_on": True},
                 "tags": ["probe"]}]}, {"probe_size": 2, "probe_on": True}),
    ({"pre_tasks": [{"name": "Other", "ansible.builtin.debug": {"msg": "x"}}],
      "tasks": [{"block": [{"name": "Apply", "ansible.builtin.include_role": {"name": "probe"},
                            "vars": {"probe_name": "converge"}}]}]}, {"probe_name": "converge"}),
    ({"roles": ["weisssrv.infra.probe"]}, {}),
])
def test_the_converge_call_and_its_variables_are_found(play, expected):
    found, role_vars = harness._converge_call([{"hosts": "all"}, play], "probe")
    assert found is play and role_vars == expected


def test_a_new_task_in_the_main_flow_fails_p2(probe, probe_row, probe_base):
    _append(probe / PROBE_ROLE / "tasks" / "main.yml",
            "\n- name: Gather a capability fact\n"
            "  ansible.builtin.set_fact:\n    identity_probe_capable: true\n"
            "  tags: [always]\n")
    differences = harness.check(probe_row, probe, base=probe_base)
    assert _subjects(differences) == {TREE, LISTING}
    assert "Gather a capability fact" in differences[0].detail


def test_a_new_task_behind_a_dynamic_include_fails_p2(probe, probe_row, probe_base):
    _append(probe / PROBE_ROLE / "tasks" / "probe.yml",
            "\n- name: Restart the probe\n  ansible.builtin.debug:\n    msg: restart\n")
    differences = harness.check(probe_row, probe, base=probe_base)
    # --list-tasks does not expand include_tasks; the walker does.
    assert _subjects(differences) == {TREE}
    assert "tasks/probe.yml" in differences[0].detail


def test_a_new_tag_on_a_main_flow_task_fails_p2(probe, probe_row, probe_base):
    _edit(probe / PROBE_ROLE / "tasks" / "main.yml", "tags: [probe]", "tags: [probe, ssh]")
    assert _subjects(harness.check(probe_row, probe, base=probe_base)) == {TREE, LISTING}


def test_a_changed_gate_on_an_include_fails_p2(probe, probe_row, probe_base):
    _edit(probe / PROBE_ROLE / "tasks" / "main.yml",
          "when: identity_probe_enabled | bool", "when: identity_probe_port | int > 0")
    assert _subjects(harness.check(probe_row, probe, base=probe_base)) == {TREE}


@pytest.mark.parametrize("file, old, new", [
    pytest.param("probe.yml", 'mode: "0644"', 'mode: "0600"', id="mode"),
    pytest.param("probe.yml", "    mode: \"0644\"\n", "    mode: \"0644\"\n    backup: true\n",
                 id="added-option"),
    pytest.param("main.yml", "    identity_probe_label: port\n",
                 "    identity_probe_label: listen-port\n", id="task-var"),
    pytest.param("main.yml", "  tags: [probe]\n", "  tags: [probe]\n  notify: Apply the probe sysctl\n",
                 id="added-notify"),
    pytest.param("main.yml", "  tags: [probe]\n", "  tags: [probe]\n  become: true\n", id="become"),
])
def test_an_argument_change_in_the_main_flow_fails_p2(probe, probe_row, probe_base, file, old, new):
    _edit(probe / PROBE_ROLE / "tasks" / file, old, new)
    assert _subjects(harness.check(probe_row, probe, base=probe_base)) == {TREE}


@pytest.mark.parametrize("old, new", [
    pytest.param("dest: /etc/identity-probe.txt", "dest: /etc/identity-probe.conf", id="argument"),
    pytest.param("    mode: \"0644\"\n\n", "    mode: \"0644\"\n\n- name: New\n"
                 "  ansible.builtin.debug:\n    msg: new\n\n", id="new-task"),
])
def test_a_change_behind_a_templated_include_fails_p2(probe, probe_row, probe_base, old, new):
    _edit(probe / PROBE_ROLE / "tasks" / "backend-file.yml", old, new)
    assert _subjects(harness.check(probe_row, probe, base=probe_base)) == {
        ("P2", "tasks/backend-file.yml")}


@pytest.mark.parametrize("old, new", [
    pytest.param('value: "10"', 'value: "20"', id="changed-body"),
    pytest.param('    value: "10"\n', '    value: "10"\n\n- name: Also on the probe sysctl\n'
                 "  ansible.builtin.debug:\n    msg: listening\n"
                 "  listen: Apply the probe sysctl\n", id="new-listener"),
])
def test_a_handler_change_fails_p2(probe, probe_row, probe_base, old, new):
    _edit(probe / PROBE_ROLE / "handlers" / "main.yml", old, new)
    assert _subjects(harness.check(probe_row, probe, base=probe_base)) == {("P2", "handlers")}


def test_a_dependency_parameter_change_fails_p2(probe, probe_row, probe_base):
    _edit(probe / PROBE_ROLE / "meta" / "main.yml",
          "identity_probe_base_flag: false", "identity_probe_base_flag: true")
    differences = harness.check(probe_row, probe, base=probe_base)
    # --list-tasks names the dependency's tasks, never their parameters.
    assert _subjects(differences) == {("P2", "meta/main.yml")}


SPEC = ("---\nargument_specs:\n  {entry}:\n    short_description: probe\n"
        "    options:\n      identity_probe_port:\n        type: int\n")


def test_a_main_argument_spec_fails_p2(probe, probe_row, probe_base):
    (probe / PROBE_ROLE / "meta" / "argument_specs.yml").write_text(
        SPEC.format(entry="main"), encoding="utf-8")
    differences = harness.check(probe_row, probe, base=probe_base)
    assert _subjects(differences) == {("P2", "meta/argument_specs.yml"), LISTING}


def test_an_argument_spec_for_a_new_entry_point_is_not_a_difference(probe, probe_row, probe_base):
    (probe / PROBE_ROLE / "meta" / "argument_specs.yml").write_text(
        SPEC.format(entry="observe"), encoding="utf-8")
    assert harness.check(probe_row, probe, base=probe_base) == []


def test_argument_spec_changes_that_bind_existing_callers():
    before = {"main": {"options": {"a": {"type": "str"}}}, "observe": {"options": {}}}
    after = {"main": {"options": {"a": {"type": "int"}, "b": {"type": "str"},
                                  "c": {"type": "str", "required": True}}}}
    assert harness._argspec_changes(before, after) == [
        'main: option a {"type": "str"} became {"type": "int"}',
        "main: required option c added",
        "entry point observe removed",
    ]


def test_a_name_nothing_supplies_is_refused(probe, probe_row, probe_base):
    _edit(probe / PROBE_ROLE / "templates" / "probe.conf.j2",
          "port={{ identity_probe_port }}",
          "port={{ identity_probe_port }}{{ identity_probe_mystery | default('') }}")
    with pytest.raises(harness.RowError, match="identity_probe_mystery"):
        harness.check(probe_row, probe, base=probe_base)
    unset = dataclasses.replace(probe_row, unset=("identity_probe_mystery",))
    assert harness.check(unset, probe, base=probe_base) == []


def test_an_input_with_a_default_is_refused(probe, probe_row):
    row = dataclasses.replace(probe_row, inputs={**probe_row.inputs, "identity_probe_port": 1})
    with pytest.raises(harness.RowError, match="identity_probe_port"):
        harness.check(row, probe)


def _tree_lines(differences) -> tuple:
    return next(d for d in differences if d.subject == "main flow").lines


def test_an_allowed_difference_passes_and_only_that_one(probe, probe_row, probe_base):
    _edit(probe / PROBE_ROLE / "tasks" / "main.yml",
          "    identity_probe_label: port\n", "    identity_probe_label: listen-port\n")
    lines = _tree_lines(harness.check(probe_row, probe, base=probe_base))
    assert [line[0] for line in lines] == ["-", "+"]
    allowed = dataclasses.replace(probe_row, allow=(
        harness.Allow("main flow", lines, "the label names the listening port"),))
    assert harness.check(allowed, probe, base=probe_base) == []

    _edit(probe / PROBE_ROLE / "tasks" / "main.yml",
          "when: identity_probe_enabled | bool", "when: identity_probe_port | int > 0")
    assert _subjects(harness.check(allowed, probe, base=probe_base)) == {TREE}


def test_an_allowed_difference_that_is_not_produced_fails(probe, probe_row, probe_base):
    allowed = dataclasses.replace(probe_row, allow=(
        harness.Allow("main flow", ("+  {}",), "expected but never made"),))
    differences = harness.check(allowed, probe, base=probe_base)
    assert _subjects(differences) == {("allow", "main flow")}
    assert "+  {}" in differences[0].detail


def test_a_row_without_a_base_ref_is_refused(tmp_path):
    row = tmp_path / "base.yml"
    row.write_text("role: base\ntemplates:\n  - src: sshd_config.j2\n", encoding="utf-8")
    with pytest.raises(harness.RowError, match="base_ref"):
        harness.load_row(row)


@pytest.mark.parametrize("body, message", [
    ("role: base\nbase_ref: v0.30.2\ntask_tree: false\n", "task_tree"),
    ("role: base\nbase_ref: v0.30.2\nrenders: []\n", "unknown key"),
    ("role: base\nbase_ref: v0.30.2\ntemplates:\n  - sshd_config.j2\n", "src"),
    ("role: base\nbase_ref: v0.30.2\ninputs: [a]\n", "mapping"),
    ("role: base\nbase_ref: v0.30.2\nunset: base_x\n", "unset"),
    ("role: base\nbase_ref: v0.30.2\nvars: {base_x: 1}\nunset: [base_x]\n", "base_x"),
    ("role: base\nbase_ref: v0.30.2\nallow:\n  - subject: main flow\n    lines: ['+x']\n", "reason"),
    ("role: base\nbase_ref: v0.30.2\nallow:\n  - subject: main flow\n    lines: []\n"
     "    reason: r\n", "lines"),
])
def test_a_malformed_row_is_refused(tmp_path, body, message):
    row = tmp_path / "base.yml"
    row.write_text(body, encoding="utf-8")
    with pytest.raises(harness.RowError, match=message):
        harness.load_row(row)


def test_a_base_ref_that_does_not_resolve_is_refused(probe, probe_row):
    row = dataclasses.replace(probe_row, base_ref="v9.9.9")
    with pytest.raises(harness.MissingRef, match="v9.9.9"):
        harness.check(row, probe)


def test_a_template_missing_at_the_base_ref_is_refused(probe, probe_row):
    row = dataclasses.replace(probe_row, renders=(harness.Render("absent.conf.j2"),))
    with pytest.raises(harness.RowError, match="absent.conf.j2"):
        harness.check(row, probe)


def test_a_live_row_compares_against_a_tag(probe, probe_row):
    assert harness.tag_commit(probe_row, probe) == _git(probe, "rev-parse", "HEAD").strip()
    for moving in ("HEAD", _git(probe, "rev-parse", "HEAD").strip()):
        with pytest.raises(harness.RowError, match="not a tag"):
            harness.tag_commit(dataclasses.replace(probe_row, base_ref=moving), probe)
    with pytest.raises(harness.MissingRef):
        harness.tag_commit(dataclasses.replace(probe_row, base_ref="v9.9.9"), probe)


def test_the_roles_a_tree_changes_are_found(probe):
    assert harness.changed_roles(probe, "v0.0.1") == set()
    _append(probe / PROBE_ROLE / "molecule" / "default" / "converge.yml", "\n")
    (probe / ROLES / "identity_probe_base" / "README.md").write_text("probe\n", encoding="utf-8")
    assert harness.changed_roles(probe, "v0.0.1") == set()
    (probe / ROLES / "identity_probe_base" / "defaults").mkdir()
    (probe / ROLES / "identity_probe_base" / "defaults" / "main.yml").write_text(
        "---\nidentity_probe_base_flag: false\n", encoding="utf-8")
    _edit(probe / PROBE_ROLE / "files" / "probe.txt", "verbatim", "verbatim.")
    assert harness.changed_roles(probe, "v0.0.1") == {"identity_probe", "identity_probe_base"}


def test_rows_are_found_by_either_yaml_extension(tmp_path):
    for name in ("base.yaml", "textfile_collector.yml", "notes.txt"):
        (tmp_path / name).write_text("", encoding="utf-8")
    assert [p.name for p in harness.row_paths(tmp_path)] == ["base.yaml", "textfile_collector.yml"]


def test_anything_but_rows_in_the_row_directory_is_reported(tmp_path):
    (tmp_path / "README.md").write_text("", encoding="utf-8")
    (tmp_path / "selftest").mkdir()
    (tmp_path / "base.yaml").write_text("role: base\nbase_ref: v0.30.2\n", encoding="utf-8")
    (tmp_path / "broken.yml").write_text("role: base\n", encoding="utf-8")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "gitlab.yml").write_text("role: gitlab\nbase_ref: v0.30.2\n",
                                                     encoding="utf-8")
    (tmp_path / "proxmox_vm.yml.bak").write_text("", encoding="utf-8")
    stray = harness.stray_entries(tmp_path)
    assert [entry.split(":")[0] for entry in stray] == ["broken.yml", "nested", "proxmox_vm.yml.bak"]


def test_the_row_directory_holds_only_rows():
    assert harness.stray_entries() == []


def test_the_harness_holds_on_the_real_collection():
    """HEAD against the working tree for a real role: dependencies, collection
    stubs, molecule inventory variables and inputs, on the tree CI checks out."""
    if not (REPO / ".git").exists():
        pytest.skip("not a git checkout")
    row = harness.load_row(SELFTEST / "nas_storage.yml")
    assert harness.check(row, REPO) == []


ROW_PATHS = harness.row_paths()


def _live_base(row: harness.Row) -> str:
    try:
        return harness.tag_commit(row, REPO)
    except harness.MissingRef as exc:
        if os.environ.get("CI"):
            pytest.fail(f"{exc}: the job needs the tags (GIT_DEPTH: \"0\").")
        pytest.skip(str(exc))


@pytest.mark.parametrize("path", ROW_PATHS, ids=[path.stem for path in ROW_PATHS])
def test_row_holds(path: Path):
    row = harness.load_row(path)
    _live_base(row)
    differences = harness.check(row, REPO)
    assert differences == [], harness.report(differences)


def test_every_role_a_row_s_base_ref_sees_changed_has_a_row():
    live = [harness.load_row(path) for path in ROW_PATHS]
    rows = {row.role for row in live}
    for row in live:
        _live_base(row)
        missing = harness.changed_roles(REPO, row.base_ref) - rows
        assert not missing, f"roles changed since {row.base_ref} without a row: {sorted(missing)}"
