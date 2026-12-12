# Default-identity rows

`tests/test_default_identity.py` holds a role's behaviour at a base ref (the
release tag the consumers pin) against the working tree, so a merge request
that adds inputs can show they change nothing while unset. Each `*.yml` or
`*.yaml` file in this directory is one row for one role, and the suite runs
every row. `selftest/` holds the harness's own fixtures; anything else in this
directory but this README fails the suite, as does a row that does not load.

## Row format

```yaml
role: textfile_collector   # a role of weisssrv.infra
base_ref: v0.30.2          # required: a release tag; the test job's full clone has every tag
scenario: default          # optional: molecule scenario whose variables load
host: <platform name>      # optional: which platform's inventory, default the first
inputs:                    # optional: values for inputs the role has no default for
  textfile_collector_name: example
vars:                      # optional: fixed variables for every render
  ansible_facts: {hostname: host-a}
unset: [legacy_name]       # optional: names a template reads that stay undefined
templates:                 # P1: each listed template, rendered at both refs
  - src: collector.service.j2   # as the role's template task names it
    vars: {}               # optional: variables for this render only
allow:                     # optional: differences made on purpose
  - subject: main flow     # as the report names it
    lines: ['-{...}', '+{...}']   # the changed lines, copied from the report
    reason: why the change is intended
```

The base ref must be a tag: `HEAD`, a branch or the change's own commit moves
with the change and would compare it with itself. A row without `base_ref`,
with an unknown key, or with a name both given a value and listed under `unset`
is refused. P2 runs for every row.

## P1: what reaches a host

- Defaults: every variable the base ref's `defaults/main.yml` defines keeps its
  value. Both files are read with YAML 1.1, as Ansible reads them, so an
  unquoted `yes` and a quoted `"yes"` differ. A new default is not a
  difference, unless the base ref already reads that name (through `default()`
  or `is defined`) in its tasks, handlers, templates, vars, defaults or meta.
- Role vars: every key of every `vars/` file, added, changed or removed, is a
  difference. Role vars override inventory, so none is default-off.
- Files: every file under `files/` at the base ref keeps its bytes.
- Templates: every listed template renders to the same bytes at two points.
  `defaults` is the role's defaults and vars with only the row's `inputs` and
  `vars` and the template's `vars` over them. `scenario` is the base ref's
  molecule scenario (every group's `group_vars`, every host's `host_vars`, the
  stand-in hosts of `inventory.hosts`, the converge play's `vars` and the
  variables the converge passes to the role) with the row's `vars` and the
  template's `vars`. The inventory is a directory laid out as molecule writes
  it: the row's host and its groups in `ansible_inventory.yml`, the stand-ins
  in `hosts`, which loads after it, and each `group_vars` and `host_vars` entry
  as a file beside them, every file with its keys sorted. So those files take
  precedence over the inline vars of both inventory files, and the row's host
  comes first in a group it shares with stand-ins. The render runs on the
  row's host only, so the stand-ins reach a template through `groups` and
  `hostvars`. Any other `inventory` key is refused. Each render
  runs `ansible.builtin.template` inside the role through `include_role` on
  localhost, with the role's meta dependencies left out and its template
  task's rendering options copied.
- A template the base ref has that changed, and is neither listed nor included
  by a listed one, is a difference: list it.
- Every name a listed template, or one it includes, reads must be pinned,
  followed through the values of the variables that supply it: a default, a
  role var, an `inputs` or `vars` value, a name Ansible always defines
  (`inventory_hostname`, `ansible_managed` and the like), or listed under
  `unset`. Facts, `set_fact` names, task and loop variables have no value in a
  render unless the row gives one, so a template reading one is refused until
  it does. List a template once per branch it takes on such a name or on an
  input, with that value in its `vars`.

## P2: what runs

- Main flow: `tasks/main.yml`, walked through every include and import whose
  file name is literal, keeps every task with all its keys (module and
  arguments, `vars`, `notify`, `when`, tags, loop, `become` and the rest), every
  block's keys and every include's target. A task behind a dynamic
  `include_tasks` counts.
- Every other file under `tasks/` at the base ref (one an include names
  through a variable, a `tasks_from` entry point) keeps its tasks the same way.
- Handlers: `handlers/main.yml` and its includes, the same way; a new handler
  listening on an existing topic is a difference.
- Meta: `meta/main.yml` without `galaxy_info` (dependencies and their
  parameters among it) is unchanged. In the argument specs, existing entry
  points and options are unchanged, no required option is added, and no `main`
  entry point appears, since its validation would run at every role start; a
  spec for a new entry point is not a difference.
- `ansible-playbook --list-tasks --list-tags` of a play applying the role,
  dependencies included, prints the same at both refs.

Modules of collections the test job does not install are stubbed for parsing;
nothing in either proof executes a role task.

## Allowed differences

A change made on purpose goes under `allow` with its reason: the subject as the
report names it and the exact changed lines (`-` at the base ref, `+` at the
working tree) copied from the report. A difference with a line not listed still
fails, and so does a listed line that no difference produces.

## Which roles need a row

Every role whose files outside `molecule/` and `README.md` differ between a
row's base ref and the working tree has a row of its own.

## When a row goes

A row exists for the merge requests that touch its role until the consumers pin
a release containing them. The first library merge request after that pin bump
deletes it, or a later merge request that changes that role's output on purpose
replaces it and says why in its description.

## Running one row

```sh
python3 -m pytest tests/test_default_identity.py -k <row file stem>
```
