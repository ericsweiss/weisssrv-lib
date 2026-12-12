"""base's weisssrv-apt-sim, the attended install's simulation and download tool. The
apt and dpkg commands are stubs that log every call; the apt-get stub keeps a copy of
the temporary configuration it was handed, so the tests read what apt would read."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "ansible_collections" / "weisssrv" / "infra" / "roles" / "base" / "files"
    / "weisssrv-apt-sim.sh"
)
BASH = shutil.which("bash") or "/bin/bash"
VERSION = "1:10.6p2-1~bpo13+1"
INSTALLED = "1:10.0p1-7+deb13u4"
SET = ["openssh-client", "openssh-server", "openssh-sftp-server", "openssh-common"]

STUB = """#!{python}
import json, os, shutil, sys
name = os.path.basename(sys.argv[0])
args = sys.argv[1:]
cfg = os.environ.get("STUB_CFG")
with open(cfg) as handle:
    plan = json.load(handle)
with open(plan["log"], "a") as log:
    log.write(" ".join([name] + args) + "\\n")
if name == "dpkg":
    print("amd64")
elif name == "dpkg-query":
    if "apt" in args:
        print("3.0.4", end="")
    else:
        for line in plan["installed"]:
            print(line)
elif name == "apt-config":
    print('Dir::State::lists "/tmp/x/lists/";')
elif name == "apt-cache":
    if args and args[0] == "show":
        package, _, version = args[1].partition("=")
        if package in plan["available"]:
            print("Package: %s" % package)
            print("Version: %s" % version)
elif name == "apt-get":
    if args[0] == "update":
        conf = os.environ["APT_CONFIG"]
        tmp = os.path.dirname(conf)
        keep = plan["keep"]
        shutil.copy(conf, os.path.join(keep, "apt-sim.conf"))
        shutil.copytree(os.path.join(tmp, "etc"), os.path.join(keep, "etc"), dirs_exist_ok=True)
        if plan.get("touch"):
            with open(plan["touch"], "a") as handle:
                handle.write("changed\\n")
        if plan.get("update") == "unsigned":
            print("E: The repository 'http://deb.debian.org/debian trixie-backports InRelease' is not signed.")
            sys.exit(100)
        if plan.get("update") == "transient":
            print("W: Failed to fetch http://deb.debian.org/debian-security/dists/trixie-security/InRelease"
                  "  Temporary failure resolving 'deb.debian.org'")
            if "--error-on=any" in args:
                print("E: Some index files failed to download. They have been ignored, or old ones used instead.")
                sys.exit(100)
            print("W: Some index files failed to download. They have been ignored, or old ones used instead.")
    elif args[0] == "-s" and args[1] == "install":
        for line in plan["simulated_install"]:
            print(line)
    elif args[0] == "-s" and args[1] == "upgrade":
        for line in plan["simulated_upgrade"]:
            print(line)
    elif args[0] == "download":
        for spec in args[1:]:
            package, _, version = spec.partition("=")
            with open("%s_%s_amd64.deb" % (package, version.replace(":", "%3a")), "w") as deb:
                deb.write(spec)
"""
STUBS = ("apt-get", "apt-cache", "apt-config", "dpkg", "dpkg-query")


def _inst(package: str, version: str = VERSION) -> str:
    return "Inst %s [%s] (%s Debian Backports:trixie-backports [amd64])" % (
        package, INSTALLED, version)


class Sim:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name in STUBS:
            stub = self.bin / name
            stub.write_text(STUB.format(python=sys.executable), encoding="utf-8")
            stub.chmod(0o755)
        self.keep = tmp / "seen"
        self.keep.mkdir()
        self.watch = tmp / "watched"
        self.watch.mkdir()
        (self.watch / "status").write_text("Package: openssh-server\n")
        self.log = tmp / "calls.log"
        self.plan = {
            "log": str(self.log),
            "keep": str(self.keep),
            "available": list(SET),
            "installed": ["ii  %s=%s" % (p, INSTALLED) for p in SET[:3]],
            "simulated_install": [_inst(p) for p in SET],
            "simulated_upgrade": [],
            "touch": "",
        }

    def run(self, *args: str) -> subprocess.CompletedProcess:
        cfg = self.tmp / "plan.json"
        cfg.write_text(json.dumps(self.plan))
        self.log.write_text("")
        env = {
            "PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin,
            "STUB_CFG": str(cfg),
            "APT_SIM_WATCH": str(self.watch),
            "HOME": str(self.tmp),
        }
        return subprocess.run([BASH, str(SCRIPT), *args], capture_output=True, text=True,
                              env=env, timeout=120)


@pytest.fixture
def sim(tmp_path: Path) -> Sim:
    return Sim(tmp_path)


def _require_gnu_find() -> None:
    """The manifest needs GNU find's -printf, from the PATH the script runs with:
    skipped on a workstation without it, a failure in CI."""
    probe = subprocess.run(["find", "/", "-maxdepth", "0", "-printf", ""], capture_output=True,
                           env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"})
    if probe.returncode == 0:
        return
    if os.environ.get("CI"):
        pytest.fail("find has no -printf here, so the manifest check cannot run")
    pytest.skip("find has no -printf (not GNU find)")


@pytest.mark.parametrize("args", [(), ("-x",), ("-p", "openssh-server")])
def test_a_missing_version_or_an_unknown_flag_is_a_usage_error(sim, args):
    proc = sim.run(*args)
    assert proc.returncode == 3
    assert "usage:" in proc.stderr
    assert sim.log.read_text() == ""


def test_a_clean_simulation_passes_and_installs_exactly_the_set(sim):
    proc = sim.run("-v", VERSION)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CHECK: only the install set changes" in proc.stdout
    assert "CHECK: no package outside the install set comes from backports" in proc.stdout
    assert "RESULT rc=0" in proc.stdout
    simulated = [line for line in sim.log.read_text().splitlines()
                 if line.startswith("apt-get -s install")]
    assert simulated == ["apt-get -s install " + " ".join("%s=%s" % (p, VERSION) for p in SET)]


def test_every_apt_path_is_redirected_and_every_hook_cleared(sim):
    assert sim.run("-v", VERSION).returncode == 0
    conf = (sim.keep / "apt-sim.conf").read_text()
    for key in ("Dir::Etc::sourcelist", "Dir::Etc::sourceparts", "Dir::Etc::preferences",
                "Dir::Etc::preferencesparts", "Dir::State::lists", "Dir::Cache",
                "Dir::Cache::archives", "Dir::Cache::pkgcache", "Dir::Cache::srcpkgcache",
                "Dir::Log", "Dir::Etc::parts", "Dir::Etc::main"):
        lines = [line for line in conf.splitlines() if line.startswith(key + " ")]
        assert lines, key
        assert all('"/tmp/apt-sim.' in line for line in lines), lines
    for hook in ("APT::Update::Pre-Invoke", "APT::Update::Post-Invoke",
                 "APT::Update::Post-Invoke-Success", "APT::Update::Post-Invoke-Stats",
                 "DPkg::Pre-Invoke", "DPkg::Post-Invoke", "DPkg::Pre-Install-Pkgs",
                 "APT::Periodic"):
        assert "#clear %s;" % hook in conf.splitlines()
    assert 'Debug::NoLocking "true";' in conf


def test_the_default_candidate_files_pin_the_version_and_bar_other_backports(sim):
    assert sim.run("-v", VERSION).returncode == 0
    source = (sim.keep / "etc/sources.list.d/weisssrv-sim-backports.sources").read_text()
    assert "Suites: trixie-backports" in source
    assert "Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg" in source
    prefs = (sim.keep / "etc/preferences.d/weisssrv-openssh").read_text().split("\n\n")
    assert prefs[0].splitlines() == [
        "Package: openssh-client openssh-server openssh-sftp-server openssh-common",
        "Pin: version %s" % VERSION,
        "Pin-Priority: 990",
    ]
    assert prefs[1].splitlines()[1:] == ["Pin: release n=trixie-backports", "Pin-Priority: -1"]


def test_given_candidate_files_replace_the_defaults(sim, tmp_path):
    source = tmp_path / "given.sources"
    source.write_text("Types: deb\nURIs: http://mirror.example/debian\nSuites: given-backports\n")
    prefs = tmp_path / "given.pref"
    prefs.write_text("Package: openssh-server\nPin: version @VERSION@\nPin-Priority: 990\n")
    assert sim.run("-v", VERSION, "-s", str(source), "-r", str(prefs)).returncode == 0
    seen = sim.keep / "etc"
    assert (seen / "sources.list.d/weisssrv-sim-backports.sources").read_text() == source.read_text()
    assert "Pin: version %s" % VERSION in (seen / "preferences.d/weisssrv-openssh").read_text()


def test_a_package_outside_the_set_fails_the_plan(sim):
    sim.plan["simulated_install"].append(_inst("libssl3t64", "3.5.9-1~bpo13+1"))
    proc = sim.run("-v", VERSION)
    assert proc.returncode == 2
    assert "UNEXPECTED changes beyond the install set" in proc.stdout
    assert "Inst libssl3t64" in proc.stdout


def test_a_removal_fails_the_plan(sim):
    sim.plan["simulated_install"].append("Remv openssh-client-gssapi [%s]" % INSTALLED)
    assert sim.run("-v", VERSION).returncode == 2


def test_a_version_missing_from_the_index_fails_the_plan(sim):
    sim.plan["available"] = []
    proc = sim.run("-v", VERSION)
    assert proc.returncode == 2
    assert "version %s not found for any package" % VERSION in proc.stdout


@pytest.mark.parametrize("unavailable, extra, installed", [
    ("openssh-sftp-server", [], []),
    ("openssh-common", [], []),
    ("openssh-client-gssapi", ["openssh-client-gssapi"], ["ii  openssh-client-gssapi=%s" % INSTALLED]),
    ("openssh-tests", ["openssh-tests"], ["iF  openssh-tests=%s" % INSTALLED]),
], ids=["installed-of-the-set", "not-yet-installed-of-the-set", "installed-extra", "half-configured-extra"])
def test_a_package_of_the_set_or_installed_here_without_the_version_fails_the_plan(
        sim, tmp_path, unavailable, extra, installed):
    # The install would leave it on its old version beside the new ones, or leave
    # out a package the new ones need, so nothing is simulated or saved.
    packages = SET + extra
    sim.plan["available"] = [p for p in packages if p != unavailable]
    sim.plan["installed"] += installed
    sim.plan["simulated_install"] = [_inst(p) for p in sim.plan["available"]]
    dest = tmp_path / "debs"
    dest.mkdir(mode=0o700)
    proc = sim.run("-v", VERSION, "-p", " ".join(packages), "-d", str(dest))
    assert proc.returncode == 2, proc.stdout + proc.stderr
    named = [line for line in proc.stdout.splitlines()
             if line.startswith("== NOT available at %s" % VERSION)]
    assert len(named) == 1 and named[0].split(":")[-1].split() == [unavailable], proc.stdout
    assert "RESULT rc=2" in proc.stdout
    calls = sim.log.read_text().splitlines()
    assert not [c for c in calls if c.startswith(("apt-get -s install", "apt-get download"))]
    assert list(dest.iterdir()) == []


def test_a_name_neither_installed_here_nor_of_the_set_is_left_out(sim, tmp_path):
    # A host and the backport may both lack these; a package removed with its
    # configuration kept counts as not installed.
    optional = ["openssh-client-gssapi", "openssh-server-gssapi", "openssh-tests", "ssh"]
    sim.plan["installed"].append("rc  ssh=%s" % INSTALLED)
    dest = tmp_path / "debs"
    dest.mkdir(mode=0o700)
    proc = sim.run("-v", VERSION, "-p", " ".join(SET + optional), "-d", str(dest))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    left = [line for line in proc.stdout.splitlines() if line.startswith("== left out")]
    assert len(left) == 1 and left[0].split(":")[-1].split() == optional, proc.stdout
    simulated = [line for line in sim.log.read_text().splitlines()
                 if line.startswith("apt-get -s install")]
    assert simulated == ["apt-get -s install " + " ".join("%s=%s" % (p, VERSION) for p in SET)]
    assert sorted(p.name for p in (dest / "1_10.6p2-1-bpo13+1").glob("*.deb")) == sorted(
        "%s_1%%3a10.6p2-1~bpo13+1_amd64.deb" % p for p in SET)


@pytest.mark.parametrize("failure", ["unsigned", "transient"])
def test_a_failed_index_update_is_an_apt_error_and_no_check_runs(sim, tmp_path, failure):
    # The copies start without indexes, so a source that failed to update, even
    # transiently, would be missing from every check that follows.
    sim.plan["update"] = failure
    dest = tmp_path / "debs"
    dest.mkdir(mode=0o700)
    proc = sim.run("-v", VERSION, "-d", str(dest))
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "RESULT rc=3" in proc.stdout
    assert "# host apt state manifest after" in proc.stdout
    calls = sim.log.read_text().splitlines()
    assert "apt-get update --error-on=any" in calls
    assert not [c for c in calls if c.startswith(("apt-cache show", "apt-get -s", "apt-get download"))]
    assert list(dest.iterdir()) == []


def test_another_backport_in_a_routine_upgrade_fails_the_plan(sim):
    sim.plan["simulated_upgrade"] = [_inst("libfido2-1", "1.16.0-1~bpo13+1")]
    proc = sim.run("-v", VERSION)
    assert proc.returncode == 2
    assert "OTHER backports packages in a routine upgrade: libfido2-1" in proc.stdout


def test_download_saves_both_sets_with_their_checksums(sim, tmp_path):
    dest = tmp_path / "debs"
    dest.mkdir(mode=0o700)
    proc = sim.run("-v", VERSION, "-d", str(dest))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    target = dest / "1_10.6p2-1-bpo13+1"
    current = dest / "1_10.0p1-7+deb13u4"
    assert sorted(p.name for p in target.glob("*.deb")) == sorted(
        "%s_1%%3a10.6p2-1~bpo13+1_amd64.deb" % p for p in SET)
    assert sorted(p.name for p in current.glob("*.deb")) == sorted(
        "%s_1%%3a10.0p1-7+deb13u4_amd64.deb" % p for p in SET[:3])
    for directory in (target, current):
        assert directory.stat().st_mode & 0o777 == 0o700
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in directory.glob("*.deb"))
        sums = (directory / "SHA256SUMS").read_text().splitlines()
        assert sorted(line.split()[1] for line in sums) == sorted(
            p.name for p in directory.glob("*.deb"))


def test_a_change_to_the_watched_apt_state_fails_the_run(sim):
    _require_gnu_find()
    sim.plan["touch"] = str(sim.watch / "status")
    proc = sim.run("-v", VERSION)
    assert proc.returncode == 1
    assert "HOST APT STATE CHANGED" in proc.stdout


def test_an_untouched_watched_apt_state_is_reported_unchanged(sim):
    _require_gnu_find()
    proc = sim.run("-v", VERSION)
    assert proc.returncode == 0
    assert "UNCHANGED (path, mode, owner, size, mtime, sha256)" in proc.stdout
