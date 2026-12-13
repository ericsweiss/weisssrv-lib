#!/usr/bin/env python3
"""scripts/with-tls-profile.sh: one command under one TLS client profile.

The wrapper resolves the profile directory, refuses a profile it cannot read,
and exports OPENSSL_CONF for the command it runs and nothing else.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "with-tls-profile.sh"
BASH = shutil.which("bash") or "/bin/bash"
PROFILE = "pq-strict-v1"
# Prints the variable the wrapper exports, so the test reads what the command saw.
SHOW = [sys.executable, "-c", "import os; print(os.environ.get('OPENSSL_CONF', 'unset'))"]


@pytest.fixture()
def profiles(tmp_path: Path) -> Path:
    directory = tmp_path / "tls"
    directory.mkdir()
    (directory / f"{PROFILE}.cnf").write_text("openssl_conf = test\n")
    return directory


def run(*args: str, profile_dir: Path | str | None = None, extra_env: dict | None = None,
        cwd: Path | None = None):
    """The wrapper in a closed environment: only PATH and what the case sets."""
    env = {"PATH": os.environ["PATH"]}
    if profile_dir is not None:
        env["WEISSSRV_TLS_PROFILE_DIR"] = str(profile_dir)
    env.update(extra_env or {})
    return subprocess.run([BASH, str(SCRIPT), *args], capture_output=True, text=True,
                          env=env, timeout=30, cwd=cwd)


class TestTheCommandRunsUnderTheProfile:
    def test_openssl_conf_names_the_profile_file(self, profiles):
        proc = run(PROFILE, *SHOW, profile_dir=profiles)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == str(profiles / f"{PROFILE}.cnf")

    def test_the_profile_replaces_a_callers_openssl_conf(self, profiles):
        proc = run(PROFILE, *SHOW, profile_dir=profiles,
                   extra_env={"OPENSSL_CONF": "/somewhere/else.cnf"})
        assert proc.stdout.strip() == str(profiles / f"{PROFILE}.cnf")

    def test_the_commands_exit_status_passes_through(self, profiles):
        proc = run(PROFILE, sys.executable, "-c", "raise SystemExit(7)", profile_dir=profiles)
        assert proc.returncode == 7

    def test_arguments_reach_the_command_unsplit(self, profiles):
        code = "import sys; print(repr(sys.argv[1:]))"
        proc = run(PROFILE, sys.executable, "-c", code, "a b", "", "c*",
                   profile_dir=profiles)
        assert proc.stdout.strip() == repr(["a b", "", "c*"])

    def test_one_line_on_stderr_names_the_profile(self, profiles):
        proc = run(PROFILE, "true", profile_dir=profiles)
        assert proc.stderr.strip() == "with-tls-profile: %s (%s)" % (
            PROFILE, profiles / f"{PROFILE}.cnf")

    def test_a_relative_directory_is_exported_absolute(self, profiles):
        """A command that changes directory must still find the file: OpenSSL would
        keep its defaults silently on a relative path that no longer resolves."""
        code = ("import os; c = os.environ['OPENSSL_CONF']; os.chdir('/'); "
                "print(c, os.path.isabs(c), os.path.isfile(c))")
        proc = run(PROFILE, sys.executable, "-c", code, profile_dir="tls", cwd=profiles.parent)
        assert proc.returncode == 0, proc.stderr
        conf, absolute, readable = proc.stdout.split()
        assert (absolute, readable) == ("True", "True")
        assert Path(conf).resolve() == (profiles / f"{PROFILE}.cnf").resolve()

    def test_a_relative_directory_names_the_absolute_path_on_a_refusal(self, profiles):
        proc = run("pq-strict-v9", "true", profile_dir="tls", cwd=profiles.parent)
        assert proc.returncode == 2
        assert str(profiles.parent / "tls" / "pq-strict-v9.cnf") in proc.stderr

    def test_stdout_stays_the_commands_own(self, profiles):
        """A caller may parse the command's output, so the wrapper writes none."""
        proc = run(PROFILE, "printf", "x", profile_dir=profiles)
        assert proc.stdout == "x"


class TestRefusals:
    def test_a_missing_profile_fails_before_the_command(self, profiles, tmp_path):
        marker = tmp_path / "ran"
        proc = run("pq-strict-v9", "touch", str(marker), profile_dir=profiles)
        assert proc.returncode == 2
        assert str(profiles / "pq-strict-v9.cnf") in proc.stderr
        assert not marker.exists()

    def test_an_empty_profile_fails(self, profiles):
        (profiles / "empty-v1.cnf").write_text("")
        proc = run("empty-v1", "true", profile_dir=profiles)
        assert proc.returncode == 2
        assert "empty" in proc.stderr

    def test_an_unreadable_profile_fails(self, profiles):
        if os.geteuid() == 0:
            pytest.skip("root reads a mode-000 file")
        target = profiles / "locked-v1.cnf"
        target.write_text("x\n")
        target.chmod(0)
        try:
            proc = run("locked-v1", "true", profile_dir=profiles)
        finally:
            target.chmod(0o644)
        assert proc.returncode == 2

    @pytest.mark.parametrize("name", ["../pq-strict-v1", "sub/pq-strict-v1", ".hidden", "", "a b"])
    def test_a_profile_name_that_is_not_a_plain_name_is_refused(self, profiles, name):
        proc = run(name, "true", profile_dir=profiles)
        assert proc.returncode == 2
        assert "profile name" in proc.stderr

    def test_a_directory_named_like_a_profile_is_refused(self, profiles):
        (profiles / "dir-v1.cnf").mkdir()
        proc = run("dir-v1", "true", profile_dir=profiles)
        assert proc.returncode == 2

    @pytest.mark.parametrize("args", [[], [PROFILE]])
    def test_a_profile_and_a_command_are_both_required(self, profiles, args):
        proc = run(*args, profile_dir=profiles)
        assert proc.returncode == 2
        assert "usage" in proc.stderr.lower()

    def test_the_default_directory_is_the_runner_volume(self):
        """Unset means the mount path the runner volume uses."""
        proc = run("pq-test-absent-v1", "true")
        assert proc.returncode == 2
        assert "/etc/weisssrv/tls/pq-test-absent-v1.cnf" in proc.stderr
