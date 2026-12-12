"""Default-identity harness: a role at a base ref (a release tag) against the
working tree; P1 compares what reaches a host, P2 what runs. The row format
and each check: tests/fixtures/default-identity/README.md."""
from __future__ import annotations

import contextlib
import dataclasses
import difflib
import functools
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from pathlib import Path
from typing import Optional

import yaml

REPO = Path(__file__).resolve().parent.parent
ROWS = REPO / "tests" / "fixtures" / "default-identity"
COLLECTION = "ansible_collections/weisssrv/infra"
FQCN = "weisssrv.infra"
ROW_KEYS = {"role", "base_ref", "scenario", "host", "inputs", "vars", "unset", "templates", "allow"}
INVENTORY_KEYS = {"group_vars", "host_vars", "hosts"}
GENERATED = "_default_identity_"
# What a role ships that is not role output: neither proof compares it.
NOT_OUTPUT = {"molecule", "README.md"}
SECTIONS = ("block", "rescue", "always")
_PREFIXES = ("", "ansible.builtin.", "ansible.legacy.")
TASK_INCLUDES = {p + m for p in _PREFIXES for m in ("include_tasks", "import_tasks", "include")}
ROLE_INCLUDES = {p + m for p in _PREFIXES for m in ("include_role", "import_role")}
TEMPLATE_MODULES = {p + "template" for p in _PREFIXES}
# Copied from the role's own template task, so the render is what a host gets.
TEMPLATE_OPTIONS = ("trim_blocks", "lstrip_blocks", "newline_sequence", "output_encoding",
                    "block_start_string", "block_end_string", "variable_start_string",
                    "variable_end_string", "comment_start_string", "comment_end_string")
_DELIMITERS = TEMPLATE_OPTIONS[4:]
# Names Ansible defines in every task (magic variables, the template module's
# own, Ansible's Jinja globals); facts are not among them and need a row value.
ALWAYS = frozenset("""
    ansible_check_mode ansible_collection_name ansible_config_file ansible_dependent_role_names
    ansible_diff_mode ansible_forks ansible_inventory_sources ansible_limit ansible_managed
    ansible_parent_role_names ansible_parent_role_paths ansible_play_batch ansible_play_hosts
    ansible_play_hosts_all ansible_play_name ansible_play_role_names ansible_playbook_python
    ansible_role_name ansible_role_names ansible_run_tags ansible_search_path ansible_skip_tags
    ansible_verbosity ansible_version group_names groups hostvars inventory_dir inventory_file
    inventory_hostname inventory_hostname_short omit play_hosts playbook_dir role_name role_names
    role_path role_uuid template_destpath template_fullpath template_host template_path
    template_run_date template_uid lookup query q now undef""".split())
# Modules of collections the test job does not install get empty stubs: parsing
# a role resolves every module name, and nothing here runs one.
_FQCN_KEY = re.compile(r"(?m)^[ \t]*(?:-[ \t]+)?([a-z][a-z0-9_]*)\.([a-z][a-z0-9_]*)"
                       r"\.([a-z][a-z0-9_]*)[ \t]*:")
_NO_STUB = {("ansible", "builtin"), ("ansible", "legacy"), tuple(FQCN.split("."))}


class RowError(ValueError):
    """A row the harness refuses, because it could not prove what it claims."""


class MissingRef(RowError):
    """The row's base ref is not in this checkout."""


class HarnessError(RuntimeError):
    """ansible-playbook failed on one side."""


@dataclasses.dataclass(frozen=True)
class Render:
    src: str
    vars: dict = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class Allow:
    subject: str
    lines: tuple
    reason: str


@dataclasses.dataclass(frozen=True)
class Row:
    path: Path
    role: str
    base_ref: str
    scenario: str = "default"
    host: Optional[str] = None
    inputs: dict = dataclasses.field(default_factory=dict)
    vars: dict = dataclasses.field(default_factory=dict)
    unset: tuple = ()
    renders: tuple = ()
    allow: tuple = ()


@dataclasses.dataclass(frozen=True)
class Difference:
    proof: str
    subject: str
    detail: str
    lines: tuple = ()


@dataclasses.dataclass(frozen=True)
class Scenario:
    host: str
    groups: tuple
    # Molecule's inventory.group_vars and host_vars: every group, every host.
    group_vars: dict
    host_vars: dict
    play_vars: dict
    role_vars: dict
    # molecule's inventory.hosts: stand-ins beside the platform, as an inventory.
    hosts: dict = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class Side:
    scenario: Scenario
    defaults: dict
    role_vars: dict
    renders: dict
    templates: dict
    covered: frozenset
    files: dict
    tree: list
    visited: frozenset
    handlers: list
    task_files: dict
    meta: dict
    argspecs: dict
    reads: dict
    listing: str


class _TolerantLoader(yaml.SafeLoader):
    """Reads Ansible task files: a custom tag (!unsafe, !vault) becomes text."""


_TolerantLoader.add_multi_constructor(
    "!", lambda loader, tag, node: f"{tag} {loader.construct_scalar(node)}"
    if isinstance(node, yaml.ScalarNode) else {tag: loader.construct_object(node, deep=True)})


def _load(path: Path, tolerant: bool = False):
    text = path.read_text(encoding="utf-8")
    try:
        return yaml.load(text, Loader=_TolerantLoader) if tolerant else yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RowError(f"{path}: {exc}") from exc


def _variables(path: Path) -> dict:
    data = (_load(path, tolerant=True) or {}) if path.is_file() else {}
    if not isinstance(data, dict):
        raise RowError(f"{path.name} in {path.parent} is not a mapping of variables")
    return data


def _mapping(path: Path, data: dict, key: str) -> dict:
    value = data.get(key) or {}
    if not isinstance(value, dict):
        raise RowError(f"{path}: {key} is a mapping")
    return dict(value)


def load_row(path: Path) -> Row:
    data = _load(path)
    if not isinstance(data, dict):
        raise RowError(f"{path}: a row is a mapping")
    if set(data) - ROW_KEYS:
        raise RowError(f"{path}: unknown key(s) {sorted(set(data) - ROW_KEYS)}")
    for key in ("role", "base_ref"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise RowError(f"{path}: {key} is required")
    inputs, variables = _mapping(path, data, "inputs"), _mapping(path, data, "vars")
    unset = data.get("unset") or []
    if not isinstance(unset, list) or not all(isinstance(n, str) for n in unset):
        raise RowError(f"{path}: unset is a list of variable names")
    renders = []
    for entry in data.get("templates") or []:
        if (not isinstance(entry, dict) or not isinstance(entry.get("src"), str)
                or set(entry) - {"src", "vars"} or not isinstance(entry.get("vars") or {}, dict)):
            raise RowError(f"{path}: a templates entry is a mapping of src and optional vars")
        renders.append(Render(entry["src"], dict(entry.get("vars") or {})))
    given = set(inputs) | set(variables) | {n for r in renders for n in r.vars}
    if given & set(unset):
        raise RowError(f"{path}: unset names {sorted(given & set(unset))} are also given values")
    allow = []
    for entry in data.get("allow") or []:
        if (not isinstance(entry, dict) or set(entry) != {"subject", "lines", "reason"}
                or not isinstance(entry["subject"], str) or not isinstance(entry["reason"], str)
                or not entry["reason"].strip()):
            raise RowError(f"{path}: an allow entry is a mapping of subject, lines and a reason")
        if (not isinstance(entry["lines"], list) or not entry["lines"]
                or not all(isinstance(line, str) for line in entry["lines"])):
            raise RowError(f"{path}: an allow entry's lines are the report's changed lines")
        allow.append(Allow(entry["subject"], tuple(entry["lines"]), entry["reason"]))
    return Row(path, data["role"], data["base_ref"], str(data.get("scenario") or "default"),
               data.get("host"), inputs, variables, tuple(unset), tuple(renders), tuple(allow))


def row_paths(directory: Path = ROWS) -> list:
    return sorted([*directory.glob("*.yml"), *directory.glob("*.yaml")])


def stray_entries(directory: Path = ROWS) -> list:
    """Whatever in the row directory is neither its README, selftest/ nor a row
    that loads: a file the suite would not run, or a row it would refuse."""
    stray = []
    for entry in sorted(directory.iterdir()):
        if entry.name == "README.md" and entry.is_file():
            continue
        if entry.name == "selftest" and entry.is_dir():
            continue
        if entry.is_file() and entry in row_paths(directory):
            try:
                load_row(entry)
            except RowError as exc:
                stray.append(f"{entry.name}: {exc}")
            continue
        stray.append(f"{entry.name}: not a row (*.yml or *.yaml at the top level)")
    return stray


def _resolve(repo: Path, ref: str) -> Optional[str]:
    proc = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet",
                           f"{ref}^{{commit}}"], capture_output=True, text=True)
    return None if proc.returncode else proc.stdout.strip()


def tag_commit(row: Row, repo: Path = REPO) -> str:
    """A live row's base ref is a tag: a ref that moves with the change (HEAD, a
    branch, the change's own commit) would compare the change with itself."""
    commit = _resolve(repo, f"refs/tags/{row.base_ref}")
    if commit:
        return commit
    if _resolve(repo, row.base_ref) is None:
        raise MissingRef(f"base_ref {row.base_ref} does not resolve to a commit in {repo}")
    raise RowError(f"{row.path}: base_ref {row.base_ref} is not a tag")


def changed_roles(repo: Path, ref: str) -> set:
    """Roles whose output (anything but molecule/ and README.md) differs between
    ref and the working tree."""
    commit = _resolve(repo, ref)
    if commit is None:
        raise MissingRef(f"base_ref {ref} does not resolve to a commit in {repo}")
    roles = f"{COLLECTION}/roles"
    names = (_git(repo, "diff", "--name-only", "-z", commit, "--", roles)
             + _git(repo, "ls-files", "-z", "--others", "--exclude-standard", "--", roles))
    found = set()
    for name in filter(None, names.decode().split("\0")):
        parts = Path(name).relative_to(roles).parts
        if len(parts) > 1 and parts[1] not in NOT_OUTPUT:
            found.add(parts[0])
    return found


def check(row: Row, repo: Path = REPO, base: Optional[Side] = None) -> list:
    """Every P1 and P2 difference between the base ref and the working tree that
    the row does not allow, and every allowed one that did not occur."""
    with tempfile.TemporaryDirectory(prefix="default-identity-") as tmp:
        work = Path(tmp)
        if base is None:
            base = collect(row, repo, row.base_ref, work=work)
        branch = collect(row, repo, None, scenario=base.scenario, work=work)
    return apply_allow(row, compare(row, base, branch))


def collect(row: Row, repo: Path, ref: Optional[str], scenario: Optional[Scenario] = None,
            work: Optional[Path] = None) -> Side:
    """One side as the proofs read it; ref None is the working tree."""
    with contextlib.ExitStack() as stack:
        if work is None:
            work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="default-identity-")))
        label = ref or "the working tree"
        side = work / "side"
        shutil.rmtree(side, ignore_errors=True)
        _materialize(repo, ref, side)
        role_dir = side / COLLECTION / "roles" / row.role
        if not (role_dir / "tasks" / "main.yml").is_file():
            raise RowError(f"{row.path}: role {row.role} has no tasks/main.yml at {label}")
        for render in row.renders:
            if not (role_dir / "templates" / render.src).is_file():
                raise RowError(f"{row.path}: templates/{render.src} is not in {row.role} at {label}")
        scenario = scenario or _scenario(row, role_dir)
        _stub_collections(side)
        defaults = _variables(role_dir / "defaults" / "main.yml")
        role_vars = {rel: _variables(role_dir / "vars" / rel)
                     for rel in _files(role_dir / "vars") if rel.endswith((".yml", ".yaml"))}
        clash = set(row.inputs) & (set(defaults) | set(role_vars.get("main.yml", {})))
        if clash:
            raise RowError(f"{row.path}: inputs {sorted(clash)} have a default or role var at {label};"
                           " the defaults render keeps those")
        covered = _check_names(row, role_dir, {**defaults, **role_vars.get("main.yml", {})}, label)
        tree, visited = _tree(role_dir, "tasks")
        handlers, handler_files = _tree(role_dir, "handlers")
        task_files = {rel: _walk(role_dir, role_dir / rel, follow=False)[0]
                      for rel in (f"{sub}/{name}" for sub in ("tasks", "handlers")
                                  for name in _files(role_dir / sub))
                      if rel.endswith((".yml", ".yaml"))}
        meta, argspecs = _meta(role_dir)
        reads = {f"{sub}/{name}": (role_dir / sub / name).read_text(encoding="utf-8", errors="replace")
                 for sub in ("tasks", "handlers", "templates", "vars", "defaults", "meta")
                 for name in _files(role_dir / sub)}
        templates = {rel: (role_dir / "templates" / rel).read_bytes()
                     for rel in _files(role_dir / "templates")}
        files = {rel: (role_dir / "files" / rel).read_bytes() for rel in _files(role_dir / "files")}
        listing = {"name": "default identity listing", "hosts": scenario.host,
                   "gather_facts": False, "vars": scenario.play_vars,
                   "roles": [{"role": f"{FQCN}.{row.role}", "vars": scenario.role_vars}]}
        jobs = {"listing": (side, scenario, listing, ["--list-tasks", "--list-tags"])}
        outputs = {}
        if row.renders:
            # The renders strip meta dependencies, so they run on their own copy.
            render_side = work / "render-side"
            shutil.rmtree(render_side, ignore_errors=True)
            shutil.copytree(side, render_side, symlinks=True)
            render_role = render_side / COLLECTION / "roles" / row.role
            _strip_dependencies(render_role)
            # The defaults point: the role's own defaults with nothing over them
            # but the row, which is what a host that sets none of its inputs gets.
            points = {"defaults": Scenario(scenario.host, (), {"all": {}}, {}, dict(row.inputs), {}),
                      "scenario": scenario}
            for point, inputs in points.items():
                play, outputs[point] = _render_play(row, inputs, point, render_role, work)
                jobs[point] = (render_side, inputs, play, [])
        done = _run_all(work, jobs, label)
        renders = {(point, key): path.read_bytes()
                   for point, paths in outputs.items() for key, path in paths.items()}
        return Side(scenario, defaults, role_vars, renders, templates, covered, files, tree,
                    visited | handler_files, handlers, task_files, meta, argspecs, reads,
                    done["listing"])


def compare(row: Row, base: Side, branch: Side) -> list:
    ref = row.base_ref
    found = []
    for key, value in sorted(base.defaults.items()):
        if key not in branch.defaults:
            found.append(_note("P1", f"defaults/main.yml: {key}", f"removed (was {value!r})"))
        elif _canonical(branch.defaults[key]) != _canonical(value):
            found.append(_note("P1", f"defaults/main.yml: {key}",
                               f"{value!r} became {branch.defaults[key]!r}"))
    for key in sorted(set(branch.defaults) - set(base.defaults)):
        word = re.compile(rf"(?<![\w.]){re.escape(key)}(?!\w)")
        readers = [rel for rel, text in sorted(base.reads.items()) if word.search(text)]
        if readers:
            found.append(_note("P1", f"defaults/main.yml: {key}",
                               f"new default for a name {ref} already reads ({', '.join(readers)})"))
    for rel in sorted(set(base.role_vars) | set(branch.role_vars)):
        before, after = base.role_vars.get(rel, {}), branch.role_vars.get(rel, {})
        for key in sorted(set(before) | set(after)):
            if key not in after:
                found.append(_note("P1", f"vars/{rel}: {key}", f"removed (was {before[key]!r})"))
            elif key not in before:
                found.append(_note("P1", f"vars/{rel}: {key}", f"added: {after[key]!r}"))
            elif _canonical(before[key]) != _canonical(after[key]):
                found.append(_note("P1", f"vars/{rel}: {key}", f"{before[key]!r} became {after[key]!r}"))
    for (point, key), before in base.renders.items():
        after = branch.renders[(point, key)]
        if after != before:
            found.append(_text_diff("P1", f"templates/{key} [{point}]", before, after, ref))
    listed = base.covered | branch.covered
    for rel, before in sorted(base.templates.items()):
        if rel not in listed and branch.templates.get(rel) != before:
            found.append(_text_diff("P1", f"templates/{rel}", before, branch.templates.get(rel), ref,
                                    "changed but not listed in the row: list it so its render is compared"))
    for rel, before in sorted(base.files.items()):
        if branch.files.get(rel) != before:
            found.append(_text_diff("P1", f"files/{rel}", before, branch.files.get(rel), ref))
    found += _line_diff("P2", "main flow", base.tree, branch.tree, ref)
    for rel, before in sorted(base.task_files.items()):
        if rel not in base.visited:
            found += _line_diff("P2", rel, before, branch.task_files.get(rel), ref)
    found += _line_diff("P2", "handlers", base.handlers, branch.handlers, ref)
    found += _line_diff("P2", "meta/main.yml", _pretty(base.meta), _pretty(branch.meta), ref)
    changes = _argspec_changes(base.argspecs, branch.argspecs)
    if changes:
        found.append(Difference("P2", "meta/argument_specs.yml", "\n".join(changes), tuple(changes)))
    found += _line_diff("P2", "--list-tasks --list-tags", base.listing.splitlines(),
                        branch.listing.splitlines(), ref)
    return found


def apply_allow(row: Row, differences: list) -> list:
    """Drops a difference whose every changed line the row allows; reports any
    allowed line that no difference produced."""
    allowed: dict = {}
    for entry in row.allow:
        allowed.setdefault(entry.subject, Counter()).update(entry.lines)
    produced: dict = {}
    remaining = []
    for difference in differences:
        lines = Counter(difference.lines)
        produced.setdefault(difference.subject, Counter()).update(lines)
        if not lines or lines - allowed.get(difference.subject, Counter()):
            remaining.append(difference)
    for subject, lines in allowed.items():
        missing = sorted((lines - produced.get(subject, Counter())).elements())
        if missing:
            remaining.append(Difference("allow", subject, "allowed in the row but not produced:\n"
                                        + "\n".join(missing), tuple(missing)))
    return remaining


def report(differences: list) -> str:
    return "\n".join(f"{d.proof} {d.subject}:\n{d.detail}" for d in differences)


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, default=repr)


def _pretty(value) -> list:
    return json.dumps(value, sort_keys=True, indent=1, default=repr).splitlines()


def _note(proof: str, subject: str, detail: str) -> Difference:
    return Difference(proof, subject, detail, (detail,))


def _line_diff(proof: str, subject: str, before: list, after: Optional[list], base_ref: str,
               note: str = "") -> list:
    if after == before:
        return []
    if after is None:
        return [_note(proof, subject, "removed at the working tree")]
    diff = list(difflib.unified_diff(before, after, base_ref, "working tree", lineterm=""))
    changed = tuple(line for line in diff[2:] if line[:1] in "+-")
    detail = "\n".join(([note] if note else []) + diff)
    return [Difference(proof, subject, detail, changed)]


def _text_diff(proof: str, subject: str, before: bytes, after: Optional[bytes], base_ref: str,
               note: str = "") -> Difference:
    if after is None:
        return _note(proof, subject, " ".join(filter(None, [note, "removed at the working tree"])))
    lines = _line_diff(proof, subject, before.decode(errors="replace").splitlines(),
                       after.decode(errors="replace").splitlines(), base_ref, note)
    return lines[0] if lines else _note(proof, subject, " ".join(
        filter(None, [note, "the bytes differ (same text once decoded)"])))


def _argspec_changes(before: dict, after: dict) -> list:
    """Argument spec changes that bind a caller that sets none of the new inputs."""
    changes = []
    if "main" in after and "main" not in before:
        changes.append("entry point main added: its argument validation runs at every role start")
    for entry, spec in sorted(before.items()):
        if entry not in after:
            changes.append(f"entry point {entry} removed")
            continue
        rules = [_spec_rules(spec), _spec_rules(after[entry])]
        if _canonical(rules[0]) != _canonical(rules[1]):
            changes.append(f"{entry}: {_canonical(rules[0])} became {_canonical(rules[1])}")
        old, new = _options(spec), _options(after[entry])
        for name in sorted(old):
            if name not in new:
                changes.append(f"{entry}: option {name} removed")
            elif _canonical(old[name]) != _canonical(new[name]):
                changes.append(f"{entry}: option {name} {_canonical(old[name])} became "
                               f"{_canonical(new[name])}")
        for name in sorted(set(new) - set(old)):
            if isinstance(new[name], dict) and new[name].get("required"):
                changes.append(f"{entry}: required option {name} added")
    return changes


def _options(spec) -> dict:
    options = spec.get("options") if isinstance(spec, dict) else None
    return options if isinstance(options, dict) else {}


def _spec_rules(spec) -> dict:
    docs = {"options", "short_description", "description", "author", "version_added"}
    return {k: v for k, v in spec.items() if k not in docs} if isinstance(spec, dict) else {}


def _meta(role_dir: Path):
    """meta/main.yml without its galaxy_info, and the role's argument specs."""
    main = role_dir / "meta" / "main.yml"
    data = (_load(main) or {}) if main.is_file() else {}
    argspecs = dict(data.get("argument_specs") or {})
    for name in ("argument_specs.yml", "argument_specs.yaml"):
        if (role_dir / "meta" / name).is_file():
            argspecs.update((_load(role_dir / "meta" / name) or {}).get("argument_specs") or {})
    return {k: v for k, v in data.items() if k not in ("galaxy_info", "argument_specs")}, argspecs


def _files(directory: Path) -> list:
    if not directory.is_dir():
        return []
    return sorted(p.relative_to(directory).as_posix() for p in directory.rglob("*")
                  if p.is_file() and not p.name.startswith(GENERATED))


def _check_names(row: Row, role_dir: Path, role_values: dict, label: str) -> frozenset:
    """Refuses a listed template that reads a name nothing pins (a fact, a
    set_fact or task var, an input without a default) and the row neither gives
    nor declares unset; returns the listed templates and those they include."""
    covered = set()
    for render in row.renders:
        names, seen = _template_names(role_dir / "templates", render.src,
                                      _template_options(role_dir, render.src))
        covered |= seen
        given = {**role_values, **row.inputs, **row.vars, **render.vars}
        missing, done, queue = set(), set(), sorted(names)
        while queue:
            name = queue.pop()
            if name in done:
                continue
            done.add(name)
            if name in given:
                queue.extend(_value_names(given[name]))
            elif name not in ALWAYS and name not in row.unset:
                missing.add(name)
        if missing:
            raise RowError(f"{row.path}: templates/{render.src} at {label} reads {sorted(missing)},"
                           " which nothing pins: give each a value (inputs, vars or the template's"
                           " vars) or list it under unset")
    return frozenset(covered)


class _AnyName(dict):
    """Filters and tests by any name: which names a template reads does not
    depend on the plugins Ansible would load."""

    def get(self, key, default=None):
        return super().get(key, _parsed_only)


def _parsed_only(*args, **kwargs):
    raise RuntimeError("the harness parses templates, it never calls their filters")


def _jinja(options: Optional[dict] = None):
    import jinja2

    env = jinja2.Environment(extensions=["jinja2.ext.do", "jinja2.ext.loopcontrols"],
                             **{k: v for k, v in (options or {}).items() if k in _DELIMITERS})
    env.filters, env.tests = _AnyName(env.filters), _AnyName(env.tests)
    return env


def _template_names(templates: Path, src: str, options: dict):
    """Names a template and every template it includes read from outside."""
    import jinja2
    import jinja2.meta

    env = _jinja(options)
    names, seen, queue = set(), set(), [(src, templates)]
    while queue:
        name, beside = queue.pop()
        # Ansible searches the role's templates/ and the including template's directory.
        path = next((p for p in (templates / name, beside / name) if p.is_file()), None)
        if path is None:
            raise RowError(f"templates/{src} includes {name}, which is not in templates/")
        current = path.relative_to(templates).as_posix()
        if current in seen:
            continue
        seen.add(current)
        try:
            ast = env.parse(path.read_text(encoding="utf-8"))
        except jinja2.TemplateSyntaxError as exc:
            raise RowError(f"templates/{current}: {exc}") from exc
        names |= jinja2.meta.find_undeclared_variables(ast)
        for included in jinja2.meta.find_referenced_templates(ast):
            if included is None:
                raise RowError(f"templates/{current} includes a template by a computed name")
            queue.append((included, path.parent))
    return names, seen


def _value_names(value) -> set:
    """Names a variable's value reads when Ansible templates it."""
    import jinja2
    import jinja2.meta

    if isinstance(value, dict):
        return set().union(set(), *(_value_names(v) for v in [*value.keys(), *value.values()]))
    if isinstance(value, list):
        return set().union(set(), *(_value_names(v) for v in value))
    if not isinstance(value, str) or value.startswith("!unsafe ") or not re.search(r"{[{%]", value):
        return set()
    try:
        return set(jinja2.meta.find_undeclared_variables(_jinja().parse(value)))
    except jinja2.TemplateSyntaxError:
        return set()


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout


def _materialize(repo: Path, ref: Optional[str], dest: Path) -> None:
    """The collection at ref (git archive) or as the working tree would commit it."""
    dest.mkdir(parents=True)
    if ref is None:
        listed = _git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                      "--", COLLECTION).decode().split("\0")
        for rel in filter(None, listed):
            source = repo / rel
            if source.is_file() or source.is_symlink():
                (dest / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, dest / rel, follow_symlinks=False)
        return
    commit = _resolve(repo, ref)
    if commit is None:
        raise MissingRef(f"base_ref {ref} does not resolve to a commit in {repo}")
    archive = _git(repo, "archive", "--format=tar", commit, "--", COLLECTION)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, filter="data")
        else:
            tar.extractall(dest)  # noqa: S202 - our own repository's archive


def _scenario(row: Row, role_dir: Path) -> Scenario:
    """The base ref's molecule inventory and converge variables for the row's host."""
    directory = role_dir / "molecule" / row.scenario
    if not (directory / "molecule.yml").is_file():
        raise RowError(f"{row.path}: {row.role} has no molecule scenario {row.scenario}")
    molecule = _load(directory / "molecule.yml") or {}
    platforms = {p.get("name"): p for p in molecule.get("platforms") or []}
    host = row.host or next(iter(platforms), None)
    if host not in platforms:
        raise RowError(f"{row.path}: host {host} is not a platform of scenario {row.scenario}")
    provisioner = molecule.get("provisioner") or {}
    inventory = provisioner.get("inventory") or {}
    if set(inventory) - INVENTORY_KEYS:
        raise RowError(f"{row.path}: inventory keys {sorted(set(inventory) - INVENTORY_KEYS)}"
                       " are not reproduced by the harness")
    hosts = inventory.get("hosts") or {}
    if not isinstance(hosts, dict):
        raise RowError(f"{row.path}: inventory hosts is a mapping of groups, as an inventory file")
    groups = tuple(platforms[host].get("groups") or ())
    group_vars = inventory.get("group_vars") or {}
    converge = directory / ((provisioner.get("playbooks") or {}).get("converge") or "converge.yml")
    play, role_vars = _converge_call(_load(converge) or [], row.role)
    if play is None:
        raise RowError(f"{row.path}: {converge.name} applies no {row.role}")
    if play.get("vars_files"):
        raise RowError(f"{row.path}: converge vars_files are not reproduced by the harness")
    # Every group's vars: a stand-in's group need not be one of the platform's.
    names = ("all", *groups, *sorted(set(group_vars) - {"all", *groups}))
    return Scenario(host, groups, {g: group_vars.get(g) or {} for g in names},
                    {h: v or {} for h, v in (inventory.get("host_vars") or {}).items()},
                    play.get("vars") or {}, role_vars, hosts)


def _converge_call(plays: list, role: str):
    """The first converge play that applies the role, and the variables it passes."""
    names = {role, f"{FQCN}.{role}"}
    for play in plays if isinstance(plays, list) else []:
        for section in ("pre_tasks", "roles", "tasks", "post_tasks"):
            roles = section == "roles"
            for entry in (play.get(section) or []) if roles else _iter_tasks(play.get(section)):
                if roles and isinstance(entry, str) and entry in names:
                    return play, {}
                if not isinstance(entry, dict):
                    continue
                if roles:
                    if (entry.get("role") or entry.get("name")) in names:
                        params = {k: v for k, v in entry.items()
                                  if k not in _keywords() | {"role", "name"}}
                        return play, {**params, **(entry.get("vars") or {})}
                    continue
                module, args = _module(entry)
                if module in ROLE_INCLUDES and isinstance(args, dict) and args.get("name") in names:
                    return play, dict(entry.get("vars") or {})
    return None, {}


def _iter_tasks(tasks):
    for task in tasks if isinstance(tasks, list) else []:
        yield task
        if isinstance(task, dict) and "block" in task:
            for section in SECTIONS:
                yield from _iter_tasks(task.get(section))


@functools.lru_cache(maxsize=1)
def _keywords() -> frozenset:
    from ansible.playbook.block import Block
    from ansible.playbook.task import Task

    return frozenset(Task.fattributes) | frozenset(Block.fattributes) | {"local_action", "listen"}


def _module(task: dict):
    for key in ("action", "local_action"):
        if key in task:
            value = task[key]
            if isinstance(value, dict):
                return str(value.get("module")), value
            return str(value).partition(" ")[0], str(value).partition(" ")[2]
    names = sorted(k for k in task if k not in _keywords() and not str(k).startswith("with_"))
    if len(names) != 1:
        return "+".join(map(str, names)) or None, None
    args = task[names[0]]
    return names[0], task.get("args") if args is None else args


def _tree(role_dir: Path, sub: str):
    """sub/main.yml walked through every include whose file name is literal."""
    lines: list = []
    visited: set = set()
    if (role_dir / sub / "main.yml").is_file():
        _walk_file(role_dir, role_dir / sub / "main.yml", 0, lines, (), visited)
    return lines, frozenset(visited)


def _walk(role_dir: Path, path: Path, follow: bool):
    lines: list = []
    visited: set = set()
    _walk_file(role_dir, path, 0, lines, (), visited, follow)
    return lines, visited


def _walk_file(role_dir: Path, path: Path, depth: int, lines: list, stack: tuple,
               visited: set, follow: bool = True) -> None:
    rel = path.relative_to(role_dir).as_posix()
    if path in stack:
        raise RowError(f"include cycle through {rel}")
    visited.add(rel)
    tasks = _load(path, tolerant=True) or []
    if not isinstance(tasks, list):
        raise RowError(f"{rel} is not a task list")
    _walk_tasks(role_dir, path, tasks, depth, lines, stack + (path,), visited, follow)


def _walk_tasks(role_dir: Path, path: Path, tasks: list, depth: int, lines: list,
                stack: tuple, visited: set, follow: bool) -> None:
    rel = path.relative_to(role_dir).as_posix()
    for task in tasks or []:
        if not isinstance(task, dict):
            lines.append("  " * depth + _canonical(task))
            continue
        # Every key but the nested sections, so arguments, vars, notify, become
        # and changed_when compare as well as name, module, tags, when and loop.
        record = {"file": rel, **{k: v for k, v in task.items() if k not in SECTIONS}}
        if "tags" in task:
            record["tags"] = sorted({str(t).strip() for t in _listify(task["tags"], split=True)})
        if "block" in task:
            lines.append("  " * depth + _canonical({**record, "kind": "block"}))
            for section in SECTIONS:
                if task.get(section):
                    lines.append("  " * (depth + 1) + _canonical({"section": section}))
                    _walk_tasks(role_dir, path, task[section], depth + 2, lines, stack, visited,
                                follow)
            continue
        lines.append("  " * depth + _canonical(record))
        module, args = _module(task)
        target = None
        if module in TASK_INCLUDES:
            target = args.get("file") or args.get("_raw_params") if isinstance(args, dict) else args
        if follow and isinstance(target, str) and "{{" not in target and "{%" not in target:
            candidates = [role_dir / path.parent.relative_to(role_dir).parts[0] / target,
                          path.parent / target, role_dir / "tasks" / target]
            found = next((c for c in candidates if c.is_file()), None)
            if found is None:
                raise RowError(f"{rel}: include {target} not found")
            _walk_file(role_dir, found, depth + 1, lines, stack, visited)


def _listify(value, split: bool = False) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return str(value).split(",") if split and isinstance(value, str) else [value]


def _stub_collections(side: Path) -> None:
    roles = side / COLLECTION / "roles"
    for path in sorted(roles.glob("*/tasks/**/*.y*ml")) + sorted(roles.glob("*/handlers/**/*.y*ml")):
        for namespace, name, module in _FQCN_KEY.findall(path.read_text(encoding="utf-8")):
            if (namespace, name) in _NO_STUB:
                continue
            stub = side / "ansible_collections" / namespace / name / "plugins" / "modules"
            stub.mkdir(parents=True, exist_ok=True)
            (stub / f"{module}.py").touch()


def _strip_dependencies(role_dir: Path) -> None:
    meta = role_dir / "meta" / "main.yml"
    if meta.is_file():
        # Dependencies would run their own tasks; the render needs only this role.
        meta.write_text(json.dumps({**(_load(meta) or {}), "dependencies": []}), encoding="utf-8")


def _render_play(row: Row, scenario: Scenario, point: str, role_dir: Path, work: Path):
    """A play rendering each listed template through the template module inside
    the role, on localhost, and where each render lands."""
    out = work / "out" / point
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    counts = Counter(r.src for r in row.renders)
    keys = [r.src if counts[r.src] == 1 else f"{r.src} [{i}]" for i, r in enumerate(row.renders)]
    tasks = []
    for index, render in enumerate(row.renders):
        generated = role_dir / "tasks" / f"{GENERATED}{point}_{index}.yml"
        options = _template_options(role_dir, render.src)
        generated.write_text(json.dumps([{"name": "Render", "ansible.builtin.template": {
            "src": render.src, "dest": str(out / str(index)), **options}}]), encoding="utf-8")
        tasks.append({"name": f"Render {keys[index]}", "ansible.builtin.include_role": {
            "name": f"{FQCN}.{row.role}", "tasks_from": generated.name},
            "vars": {**scenario.role_vars, **row.vars, **render.vars}})
    play = {"name": f"default identity render ({point})", "hosts": scenario.host,
            "gather_facts": False, "vars": scenario.play_vars, "tasks": tasks}
    return play, {key: out / str(index) for index, key in enumerate(keys)}


def _template_options(role_dir: Path, src: str) -> dict:
    found = set()
    for path in sorted((role_dir / "tasks").rglob("*.y*ml")):
        if path.name.startswith(GENERATED):
            continue
        for task in _iter_tasks(_load(path, tolerant=True)):
            module, args = _module(task) if isinstance(task, dict) else (None, None)
            if module in TEMPLATE_MODULES and isinstance(args, dict) and args.get("src") == src:
                found.add(_canonical({k: args[k] for k in TEMPLATE_OPTIONS if k in args}))
    if len(found) > 1:
        raise RowError(f"{role_dir.name} renders {src} with different options: {sorted(found)}")
    return json.loads(found.pop()) if found else {}


def _start(run: Path, collections: Path, scenario: Scenario, play: dict, flags: list):
    """ansible-playbook on localhost in its own directory, started, not awaited."""
    shutil.rmtree(run, ignore_errors=True)
    run.mkdir(parents=True)
    # Molecule's layout: the platform's file sorts before the stand-ins' `hosts`,
    # the vars are files beside them, which outrank both files' inline vars, and
    # every file is dumped with its keys sorted.
    inventory = run / "inventory"
    files = {"ansible_inventory.yml": {g: {"hosts": {scenario.host: {}}}
                                       for g in ("all", *scenario.groups)}}
    if scenario.hosts:
        files["hosts"] = scenario.hosts
    host_vars = {**scenario.host_vars, scenario.host: {
        **scenario.host_vars.get(scenario.host, {}), "ansible_connection": "local",
        "ansible_python_interpreter": sys.executable}}
    for sub, entries in (("group_vars", scenario.group_vars), ("host_vars", host_vars)):
        files.update({f"{sub}/{name}": values for name, values in entries.items()})
    for rel, data in files.items():
        (inventory / rel).parent.mkdir(parents=True, exist_ok=True)
        # JSON is YAML, and json.dumps keeps each value's type for Ansible's loader.
        (inventory / rel).write_text(json.dumps(data, default=str, sort_keys=True),
                                     encoding="utf-8")
    (run / "play.yml").write_text(json.dumps([play], default=str), encoding="utf-8")
    (run / "ansible.cfg").write_text("[defaults]\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANSIBLE_")}
    env.update(ANSIBLE_CONFIG=str(run / "ansible.cfg"), ANSIBLE_HOME=str(run / "home"),
               ANSIBLE_LOCAL_TEMP=str(run / "home" / "tmp"),
               ANSIBLE_REMOTE_TEMP=str(run / "home" / "remote"),
               ANSIBLE_COLLECTIONS_PATH=str(collections),
               ANSIBLE_COLLECTIONS_SCAN_SYS_PATH="False", ANSIBLE_ROLES_PATH=str(run / "roles"),
               ANSIBLE_NOCOLOR="1", ANSIBLE_FORCE_COLOR="0", ANSIBLE_GATHERING="explicit",
               ANSIBLE_RETRY_FILES_ENABLED="False", ANSIBLE_DEPRECATION_WARNINGS="False",
               ANSIBLE_LOCALHOST_WARNING="False", PYTHONDONTWRITEBYTECODE="1")
    # Output goes to files, so a run that prints a lot never blocks on a full pipe.
    with (run / "stdout").open("wb") as out, (run / "stderr").open("wb") as err:
        proc = subprocess.Popen([sys.executable, "-m", "ansible.cli.playbook", "-i",
                                 "inventory", "play.yml", *flags], cwd=run, env=env,
                                stdout=out, stderr=err)
    return proc, run, flags


def _run_all(work: Path, jobs: dict, label: str) -> dict:
    """The jobs in parallel; every run is awaited before the first failure is
    raised, so none outlives the side directory it reads."""
    started = {name: _start(work / name, *job) for name, job in jobs.items()}
    done, failures = {}, []
    for name, (proc, run, flags) in started.items():
        try:
            proc.wait(timeout=900)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        stdout = (run / "stdout").read_text(encoding="utf-8", errors="replace")
        if proc.returncode:
            stderr = (run / "stderr").read_text(encoding="utf-8", errors="replace")
            tail = "\n".join((stdout + stderr).splitlines()[-40:])
            failures.append(HarnessError(f"ansible-playbook {name} {' '.join(flags)} failed at "
                                         f"{label}:\n{tail}"))
        done[name] = stdout
    if failures:
        raise failures[0]
    return done
