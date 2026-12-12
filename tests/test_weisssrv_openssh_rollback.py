"""base's weisssrv-openssh-rollback, step by step: systemctl, sshd, apt, dpkg, flock and
the rest are stubs that log every call and share one JSON state file; the listener is
a real socket on 127.0.0.1 that answers only while that state says sshd listens."""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "ansible_collections" / "weisssrv" / "infra" / "roles" / "base" / "files"
    / "weisssrv-openssh-rollback.sh"
)
BASH = shutil.which("bash") or "/bin/bash"
OLDER = "1:10.0p1-7+deb13u2"
DISTRO = "1:10.0p1-7+deb13u4"
NEWER = "1:10.0p1-7+deb13u5"
BACKPORT = "1:10.6p2-1~bpo13+1"
DISTRO_BANNER = "SSH-2.0-OpenSSH_10.0p2 Debian-7+deb13u4"
NEWER_BANNER = "SSH-2.0-OpenSSH_10.0p2 Debian-7+deb13u5"
BACKPORT_BANNER = "SSH-2.0-OpenSSH_10.6p2 Debian-1~bpo13+1"
HELD = ["openssh-client", "openssh-server", "openssh-sftp-server", "openssh-common"]
CONFIGURE = "dpkg --force-confdef --force-confold --configure -a"

STUB = """#!{python}
import json, os, sys
name = os.path.basename(sys.argv[0])
args = sys.argv[1:]
root = os.environ["OPENSSH_ROLLBACK_ROOT"]
updates = os.path.join(root, "var/lib/dpkg/updates")
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(" ".join([name] + args) + "\\n")
path = os.environ["STUB_STATE"]
with open(path) as handle:
    state = json.load(handle)
# The few versions these tests use, in dpkg's order.
RANK = {rank}
rc = 0
if name == "systemctl":
    verb, units = args[0], [a for a in args[1:] if not a.startswith("-")]
    unit = units[0] if units else ""
    if verb == "is-enabled":
        value = state["enabled"].get(unit, "not-found")
        print(value)
        rc = 0 if value == "enabled" else 1
    elif verb == "is-active":
        rc = 0 if state["active"].get(unit) else 3
    elif verb == "reset-failed":
        if unit == "ssh.socket" and not state["socket_loaded"]:
            sys.stderr.write("Failed to reset failed state of unit ssh.socket: Unit ssh.socket not loaded.\\n")
            rc = 1
    elif verb == "restart":
        rc = state["restart_rc"]
        state["active"][unit] = rc == 0
    elif verb == "stop":
        state["active"][unit] = False
    elif verb == "start":
        state["active"][unit] = True
    elif verb == "disable":
        for unit in units:
            state["enabled"][unit] = "disabled"
elif name == "sshd":
    if "-t" in args:
        rc = state["sshd_t_rc"]
        if rc == 0 and not os.path.isdir(os.path.join(root, "run/sshd")):
            sys.stderr.write("Missing privilege separation directory: /run/sshd\\n")
            rc = 255
    elif "-T" in args:
        print("port %d" % state["port"])
elif name == "dpkg-query":
    print(state["installed"], end="")
elif name == "dpkg":
    if "--audit" in args:
        print(state["audit"], end="")
    elif "--configure" in args:
        rc = state["configure_rc"]
        if rc == 0:
            state["audit"] = ""
            for entry in os.listdir(updates) if os.path.isdir(updates) else []:
                os.remove(os.path.join(updates, entry))
    elif args[0] == "--compare-versions":
        left, op, right = args[1:4]
        diff = RANK[left] - RANK[right]
        rc = 0 if {{"lt": diff < 0, "le": diff <= 0, "eq": diff == 0, "ne": diff != 0,
                    "ge": diff >= 0, "gt": diff > 0}}[op] else 1
elif name == "apt-mark":
    if args[0] == "showhold":
        for package in state["held"]:
            print(package)
    elif args[0] == "unhold":
        state["held"] = [p for p in state["held"] if p not in args[1:]]
elif name == "apt-get":
    rc = state["apt_rc"]
    if state["audit"] or (os.path.isdir(updates) and os.listdir(updates)):
        print("E: dpkg was interrupted, you must manually run 'dpkg --configure -a' to correct the problem.")
        rc = 100
    if rc == 0:
        state["installed"] = state["after_install"]
        state["listening"] = state["listening"] or state["listen_after_install"]
        if state["socket_after_install"] == "inactive":
            state["active"]["ssh.socket"] = False
            state["active"]["ssh.service"] = True
elif name == "apt-cache":
    print("openssh-server:")
    print("  Installed: %s" % state["installed"])
    print("  Candidate: %s" % state["candidate"])
    print("  Version table:")
    print(" *** %s 100" % state["installed"])
    print("        100 /var/lib/dpkg/status")
    if state["security"]:
        print("     1:10.0p1-7+deb13u2 500")
        print("        500 http://deb.debian.org/debian-security trixie-security/main amd64 Packages")
elif name == "flock":
    rc = 1 if state["lock_held"] else 0
elif name == "id":
    print(state["uid"])
elif name == "timeout":
    os.execvp(args[1], args[1:])
with open(path + ".new", "w") as handle:
    json.dump(state, handle)
os.replace(path + ".new", path)
sys.exit(rc)
"""
STUBS = ("systemctl", "sshd", "dpkg-query", "dpkg", "apt-mark", "apt-get", "apt-cache",
         "flock", "id", "logger", "sleep", "timeout")
RANK = {OLDER: 0, DISTRO: 1, NEWER: 2, BACKPORT: 3}


class Listener:
    """127.0.0.1 on a free port; each connection gets the current banner line while
    the stub state says sshd listens, and is closed at once otherwise."""

    def __init__(self) -> None:
        self.banner: str | None = DISTRO_BANNER
        self.state_file: Path | None = None
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _listening(self) -> bool:
        try:
            return json.loads(self.state_file.read_text()).get("listening", True)
        except (AttributeError, OSError, ValueError):
            return True

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                if self.banner is not None and self._listening():
                    conn.sendall((self.banner + "\r\n").encode())

    def close(self) -> None:
        self.sock.close()


class Host:
    """A stubbed host under a temporary root."""

    def __init__(self, tmp: Path, listener: Listener) -> None:
        self.root = tmp / "root"
        self.bin = tmp / "bin"
        self.log = tmp / "calls.log"
        self.state_file = tmp / "state.json"
        listener.state_file = self.state_file
        self.bin.mkdir()
        for name in STUBS:
            stub = self.bin / name
            stub.write_text(STUB.format(python=sys.executable, rank=repr(RANK)), encoding="utf-8")
            stub.chmod(0o755)
        self.debs = self.root / "var/lib/weisssrv/openssh-debs"
        self.started = self.debs / "rollback-started"
        self.set_dir = self.debs / DISTRO.replace(":", "_").replace("~", "-")
        self.set_dir.mkdir(parents=True)
        for package in HELD[:3]:
            (self.set_dir / ("%s_1%%3a10.0p1-7+deb13u4_amd64.deb" % package)).write_text("deb")
        self.pqsig = self.root / "etc/ssh/sshd_config.d/20-weisssrv-pqsig.conf"
        self.prefs = self.root / "etc/apt/preferences.d/weisssrv-openssh"
        self.source = self.root / "etc/apt/sources.list.d/weisssrv-openssh-backports.sources"
        for path in (self.pqsig, self.prefs, self.source):
            path.parent.mkdir(parents=True)
            path.write_text("x\n")
        self.state = {
            "installed": BACKPORT, "after_install": DISTRO, "held": list(HELD),
            "enabled": {"ssh.socket": "disabled", "ssh.service": "enabled",
                        "weisssrv-ssh-revert.timer": "disabled",
                        "weisssrv-openssh-rollback.timer": "enabled"},
            "active": {"ssh.socket": False, "ssh.service": True},
            "socket_loaded": False, "sshd_t_rc": 0, "restart_rc": 0, "apt_rc": 0,
            "candidate": DISTRO, "security": True, "port": listener.port, "uid": "0",
            "audit": "", "configure_rc": 0, "lock_held": False, "listening": True,
            "listen_after_install": False, "socket_after_install": "",
        }
        self.record()

    def record(self, version: str = DISTRO, banner: str = DISTRO_BANNER) -> None:
        (self.debs / "rollback-target").write_text("version=%s\nbanner=%s\n" % (version, banner))

    def run(self, *args: str) -> subprocess.CompletedProcess:
        self.state_file.write_text(json.dumps(self.state))
        self.log.write_text("")
        env = {
            "PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin,
            "OPENSSH_ROLLBACK_ROOT": str(self.root),
            "STUB_LOG": str(self.log),
            "STUB_STATE": str(self.state_file),
        }
        proc = subprocess.run([BASH, str(SCRIPT), *args], capture_output=True, text=True,
                              env=env, timeout=120)
        self.state = json.loads(self.state_file.read_text())
        return proc

    def calls(self, *names: str) -> list[str]:
        lines = self.log.read_text().splitlines()
        return [line for line in lines if not names or line.split()[0] in names]


@pytest.fixture
def listener():
    server = Listener()
    yield server
    server.close()


@pytest.fixture
def host(tmp_path: Path, listener: Listener) -> Host:
    return Host(tmp_path, listener)


def test_a_full_rollback_runs_the_five_steps_in_order_on_the_standalone_layout(host):
    assert not (host.root / "run/sshd").exists()
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert host.calls("systemctl") == [
        "systemctl is-enabled weisssrv-ssh-revert.timer",
        "systemctl reset-failed ssh.service",
        "systemctl reset-failed ssh.socket",
        "systemctl is-enabled ssh.socket",
        "systemctl restart ssh.service",
        "systemctl is-enabled ssh.socket",
        "systemctl disable --now weisssrv-openssh-rollback.timer",
    ]
    order = [line.split()[0] + (" " + line.split()[1] if len(line.split()) > 1 else "")
             for line in host.calls("sshd", "systemctl", "apt-mark", "apt-get")]
    assert order.index("sshd -t") < order.index("systemctl restart")
    assert order.index("systemctl restart") < order.index("apt-mark showhold")
    assert order.index("apt-mark unhold") < order.index("apt-get install")
    assert order.index("apt-get install") < order.index("systemctl disable")
    assert not host.pqsig.exists() and not host.prefs.exists() and not host.source.exists()
    assert (host.root / "run/sshd").is_dir()
    assert host.state["held"] == []
    assert host.state["enabled"]["weisssrv-openssh-rollback.timer"] == "disabled"
    assert "rolled back to %s" % DISTRO in proc.stdout


def test_step_one_recreates_the_privilege_separation_directory_before_sshd_t(host):
    # The sshd stub fails -t without run/sshd, as sshd does after a failed unit.
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Missing privilege separation directory" not in proc.stderr
    assert len(host.calls("apt-get")) == 1


def test_the_install_disables_the_archive_sources_and_installs_only_the_saved_files(host):
    assert host.run().returncode == 0
    (install,) = host.calls("apt-get")
    words = install.split()
    assert words[:4] == ["apt-get", "install", "-y", "--allow-downgrades"]
    assert "Dir::Etc::SourceList=/dev/null" in words
    assert "DPkg::Lock::Timeout=120" in words
    parts = [w for w in words if w.startswith("Dir::Etc::SourceParts=")]
    assert len(parts) == 1 and parts[0] != "Dir::Etc::SourceParts="
    debs = [w for w in words if w.endswith(".deb")]
    assert sorted(Path(d).name for d in debs) == sorted(p.name for p in host.set_dir.glob("*.deb"))
    assert all(Path(d).parent == host.set_dir for d in debs)


def test_only_the_held_openssh_packages_are_released(host):
    host.state["held"] = ["openssh-server", "tailscale"]
    assert host.run().returncode == 0
    assert host.calls("apt-mark")[1] == "apt-mark unhold openssh-server"
    assert host.state["held"] == ["tailscale"]


def test_an_enabled_inactive_socket_gets_socket_activation_back(host):
    host.state["socket_loaded"] = True
    host.state["enabled"]["ssh.socket"] = "enabled"
    assert host.run().returncode == 0
    restart = host.calls("systemctl")[1:8]
    assert restart == [
        "systemctl reset-failed ssh.service",
        "systemctl reset-failed ssh.socket",
        "systemctl is-enabled ssh.socket",
        "systemctl is-active --quiet ssh.socket",
        "systemctl stop ssh.service",
        "systemctl start ssh.socket",
        "systemctl start ssh.service",
    ]
    assert "systemctl restart ssh.socket" not in host.calls()
    assert host.calls("systemctl").count("systemctl start ssh.socket") == 1


def test_a_socket_the_install_left_inactive_gets_socket_activation_back(host):
    # A package's own scripts leave ssh.socket inactive and ssh.service standalone.
    host.state["socket_loaded"] = True
    host.state["enabled"]["ssh.socket"] = "enabled"
    host.state["socket_after_install"] = "inactive"
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "returning the listener to ssh.socket" in proc.stdout
    assert host.calls("systemctl").count("systemctl start ssh.socket") == 2
    install = host.calls().index(next(c for c in host.calls() if c.startswith("apt-get")))
    assert "systemctl start ssh.socket" in host.calls()[install:]
    assert host.state["active"]["ssh.socket"] is True
    assert host.state["active"]["ssh.service"] is True


def test_an_active_socket_restarts_only_the_service(host):
    host.state["socket_loaded"] = True
    host.state["enabled"]["ssh.socket"] = "enabled"
    host.state["active"]["ssh.socket"] = True
    assert host.run().returncode == 0
    assert "systemctl restart ssh.service" in host.calls("systemctl")
    assert "systemctl stop ssh.service" not in host.calls()


def test_a_recorded_standalone_listener_is_not_returned_to_the_socket(host):
    host.state["socket_loaded"] = True
    host.state["enabled"]["ssh.socket"] = "enabled"
    host.state["socket_after_install"] = "inactive"
    marker = host.root / "var/lib/weisssrv/ssh-listener-standalone"
    marker.write_text("")
    assert host.run().returncode == 0
    assert "systemctl restart ssh.service" in host.calls("systemctl")
    assert "systemctl start ssh.socket" not in host.calls()


def test_a_failed_restart_does_not_stop_the_downgrade(host):
    host.state["restart_rc"] = 1
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "the restart failed; the downgrade follows" in proc.stdout
    assert len(host.calls("apt-get")) == 1


def test_a_configuration_sshd_rejects_stops_before_any_package_change(host):
    # A listener still answers, so sshd -t speaks for the configuration.
    host.state["sshd_t_rc"] = 255
    proc = host.run()
    assert proc.returncode == 1
    assert "nothing was downgraded" in proc.stdout
    assert host.calls("apt-get", "apt-mark") == []
    assert "systemctl restart ssh.service" not in host.calls()
    assert host.prefs.exists() and host.source.exists()


def test_a_backport_sshd_that_fails_sshd_t_with_nothing_listening_is_downgraded(host):
    host.state.update(sshd_t_rc=255, listening=False, listen_after_install=True)
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "the downgrade follows without a restart" in proc.stdout
    assert not [c for c in host.calls("systemctl") if c.split()[1] in ("restart", "stop", "start")]
    assert len(host.calls("apt-get")) == 1
    assert host.state["installed"] == DISTRO
    assert host.state["enabled"]["weisssrv-openssh-rollback.timer"] == "disabled"


def test_a_distribution_sshd_that_fails_sshd_t_with_nothing_listening_stops(host):
    host.state.update(sshd_t_rc=255, listening=False, installed=DISTRO)
    proc = host.run()
    assert proc.returncode == 1
    assert "nothing was downgraded" in proc.stdout
    assert host.calls("apt-get", "apt-mark") == []


def test_packages_only_skips_step_one(host):
    host.pqsig.unlink()
    proc = host.run("--packages-only")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert host.calls("sshd") == ["sshd -T"] * len(host.calls("sshd"))
    assert not [c for c in host.calls("systemctl")
                if c.split()[1] in ("restart", "stop", "start", "reset-failed")]
    assert not host.prefs.exists() and not host.source.exists()


def test_packages_only_refuses_while_the_post_quantum_drop_in_is_present(host):
    proc = host.run("--packages-only")
    assert proc.returncode == 3
    assert "remove it under the sshd revert first" in proc.stdout
    assert host.calls("apt-get", "apt-mark", "sshd") == []
    assert host.pqsig.exists() and host.prefs.exists()


@pytest.mark.parametrize("mode", [(), ("--packages-only",)])
def test_an_armed_sshd_revert_refuses_both_rollback_modes(host, mode):
    host.pqsig.unlink()
    host.state["enabled"]["weisssrv-ssh-revert.timer"] = "enabled"
    proc = host.run(*mode)
    assert proc.returncode == 3
    assert "weisssrv-ssh-revert.timer is armed" in proc.stdout
    assert host.calls("apt-get", "apt-mark", "sshd") == []
    assert host.prefs.exists()
    assert host.state["enabled"]["weisssrv-openssh-rollback.timer"] == "enabled"


@pytest.mark.parametrize("mode", [(), ("--packages-only",), ("--record",)])
def test_a_run_that_holds_the_lock_refuses_every_mode(host, mode):
    host.pqsig.unlink()
    host.state["installed"] = DISTRO if mode == ("--record",) else BACKPORT
    host.state["lock_held"] = True
    proc = host.run(*mode)
    assert proc.returncode == 3
    assert "another weisssrv-openssh-rollback run holds" in proc.stdout
    assert host.calls("apt-get", "apt-mark", "sshd", "systemctl", "dpkg-query") == []
    assert host.prefs.exists()
    assert host.state["enabled"]["weisssrv-openssh-rollback.timer"] == "enabled"


def test_a_failed_run_leaves_the_package_revert_timer_armed(host):
    host.state["candidate"] = BACKPORT
    proc = host.run()
    assert proc.returncode == 1
    assert host.state["enabled"]["weisssrv-openssh-rollback.timer"] == "enabled"
    assert "systemctl disable --now weisssrv-openssh-rollback.timer" not in host.calls()


def test_a_run_past_its_refusals_marks_that_it_started(host):
    host.state["candidate"] = BACKPORT
    assert host.run().returncode == 1
    assert host.started.is_file()


def test_a_refused_run_leaves_no_start_mark(host):
    (host.debs / "rollback-target").unlink()
    assert host.run().returncode == 3
    assert not host.started.exists()


def test_no_recorded_target_refuses(host):
    (host.debs / "rollback-target").unlink()
    proc = host.run()
    assert proc.returncode == 3
    assert "no rollback target recorded" in proc.stdout
    assert host.pqsig.exists()


def test_a_target_without_saved_packages_refuses(host):
    for deb in host.set_dir.glob("*.deb"):
        deb.unlink()
    assert host.run().returncode == 3


def test_it_refuses_to_run_unprivileged(host):
    host.state["uid"] = "1000"
    proc = host.run()
    assert proc.returncode == 3
    assert "run as root" in proc.stdout


@pytest.mark.parametrize("signal", ["audit", "updates"])
def test_an_interrupted_dpkg_run_is_configured_before_the_install(host, signal):
    if signal == "audit":
        host.state["audit"] = "The following packages are only half configured:\n openssh-server\n"
    else:
        (host.root / "var/lib/dpkg/updates").mkdir(parents=True)
        (host.root / "var/lib/dpkg/updates/0001").write_text("")
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "dpkg reports an interrupted run" in proc.stdout
    calls = host.calls("dpkg", "apt-get")
    assert CONFIGURE in calls
    assert calls.index(CONFIGURE) < calls.index(next(c for c in calls if c.startswith("apt-get")))


def test_a_clean_dpkg_is_not_reconfigured(host):
    assert host.run().returncode == 0
    assert CONFIGURE not in host.calls("dpkg")


def test_a_failed_configure_is_logged_and_the_install_still_runs(host):
    host.state.update(audit="half configured\n", configure_rc=1)
    proc = host.run()
    assert proc.returncode == 1
    assert "dpkg --configure -a failed" in proc.stdout
    assert len(host.calls("apt-get")) == 1


def test_a_newer_distribution_version_is_kept(host, listener):
    host.state.update(installed=NEWER, candidate=NEWER)
    listener.banner = NEWER_BANNER
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "nothing to install" in proc.stdout
    assert host.calls("apt-get") == []
    assert host.state["installed"] == NEWER
    assert "rolled back to %s" % NEWER in proc.stdout


def test_a_newer_distribution_version_still_needs_its_own_banner(host, listener):
    host.state.update(installed=NEWER, candidate=NEWER)
    proc = host.run()
    assert proc.returncode == 1
    assert "not '%s'" % NEWER_BANNER in proc.stdout


@pytest.mark.parametrize("installed", [OLDER, DISTRO], ids=["older", "same"])
def test_an_older_or_the_same_distribution_version_gets_the_saved_files(host, installed):
    host.state["installed"] = installed
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(host.calls("apt-get")) == 1
    assert host.state["installed"] == DISTRO


@pytest.mark.parametrize(
    "change, message",
    [
        ({"after_install": BACKPORT}, "openssh-server is %s, not %s" % (BACKPORT, DISTRO)),
        ({"candidate": BACKPORT}, "candidate is '%s'" % BACKPORT),
        ({"candidate": "(none)"}, "candidate is '(none)'"),
        ({"security": False}, "no security suite lists openssh-server"),
    ],
    ids=["version", "backport-candidate", "no-candidate", "no-security-suite"],
)
def test_the_verification_fails_on_each_check(host, change, message):
    host.state.update(change)
    proc = host.run()
    assert proc.returncode == 1
    assert message in proc.stdout


def test_a_hold_that_stays_fails_the_verification(host):
    host.state["held"] = ["openssh-server"]
    stub = host.bin / "apt-mark"
    stub.write_text(stub.read_text().replace(
        'state["held"] = [p for p in state["held"] if p not in args[1:]]', "pass"))
    proc = host.run()
    assert proc.returncode == 1
    assert "still held: openssh-server" in proc.stdout


def test_a_listener_with_another_banner_fails_the_verification(host, listener):
    listener.banner = BACKPORT_BANNER
    proc = host.run()
    assert proc.returncode == 1
    assert "not '%s'" % DISTRO_BANNER in proc.stdout


def test_no_listener_after_the_install_is_restarted_once_then_fails(host, listener):
    listener.banner = None
    host.pqsig.unlink()
    proc = host.run("--packages-only")
    assert proc.returncode == 1
    assert "restarting it once" in proc.stdout
    assert host.calls("systemctl").count("systemctl reset-failed ssh.service") == 1


def test_record_writes_the_installed_version_and_the_banner(host):
    (host.debs / "rollback-target").unlink()
    host.started.write_text("")
    host.state["installed"] = DISTRO
    proc = host.run("--record")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    target = host.debs / "rollback-target"
    assert target.read_text() == "version=%s\nbanner=%s\n" % (DISTRO, DISTRO_BANNER)
    assert target.stat().st_mode & 0o777 == 0o600
    assert not host.started.exists()
    assert host.calls("apt-get", "apt-mark", "systemctl") == []


def test_record_refuses_a_backport_version(host):
    proc = host.run("--record")
    assert proc.returncode == 3
    assert "is a backport" in proc.stdout


def test_record_refuses_without_a_saved_server_package(host):
    host.state["installed"] = DISTRO
    (host.set_dir / "openssh-server_1%3a10.0p1-7+deb13u4_amd64.deb").unlink()
    assert host.run("--record").returncode == 3


def test_record_refuses_when_nothing_listens(host, listener):
    host.state["installed"] = DISTRO
    listener.banner = None
    listener.close()
    proc = host.run("--record")
    assert proc.returncode == 3
    assert "no listener answers" in proc.stdout


@pytest.mark.parametrize("args", [("--bogus",), ("--record", "--packages-only")])
def test_usage_errors_exit_2(host, args):
    proc = host.run(*args)
    assert proc.returncode == 2
    assert "usage" in proc.stderr
    assert host.calls() == []


def test_the_script_runs_under_errexit():
    head = SCRIPT.read_text(encoding="utf-8").splitlines()[:6]
    assert "set -Eeuo pipefail" in head
