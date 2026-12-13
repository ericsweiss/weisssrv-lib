#!/usr/bin/env python3
"""docker/tls-probe/tls_probe.py: the smoke driver, with the docker CLI stood in for.

Fixtures: `openssl s_server -trace` slices trimmed by `trim_trace`, from the image's own
listeners; `vendor-alt-*` from the same listeners on a lab run of the rejected layout."""
from __future__ import annotations

import io
import json
import re
import subprocess
import tarfile
from pathlib import Path

import pytest
from script_loader import load_path

REPO = Path(__file__).resolve().parent.parent
probe = load_path(REPO / "docker" / "tls-probe" / "tls_probe.py", register=True)
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "tls-probe"
TARGET = "SecP384r1MLKEM1024"
AES256 = "TLS_AES_256_GCM_SHA384"


def seen_from(fixture: str, exit_code: int | None = 0) -> dict:
    return probe.observe(probe.parse_trace((FIXTURES / fixture).read_text()), exit_code)


# --- the expectation table is the design's -----------------------------------


class TestTheExpectationTable:
    """Clients-and-egress design 3.1: what each class must do at S K H C R A."""

    def test_every_class_covers_every_listener(self):
        for klass, table in probe.EXPECT.items():
            assert set(table) == set(probe.NAMES), klass
        assert set(probe.EXPECT) == {"pq-strict", "pq-vendor", "pq-reach"}

    @staticmethod
    def outcomes(table: dict) -> dict:
        return {name: (cell.outcome, cell.group, cell.suite) for name, cell in table.items()}

    def test_strict_takes_the_target_alone(self):
        table = self.outcomes(probe.EXPECT["pq-strict"])
        assert table["S"] == ("ok", TARGET, AES256)
        assert [table[n][0] for n in "KHCA"] == ["refused"] * 4
        assert table["R"][0] == "refused13", "the TLS 1.2 refusal must be the client's own"

    def test_vendor_takes_mlkem1024_and_768_but_nothing_classical(self):
        table = self.outcomes(probe.EXPECT["pq-vendor"])
        assert table["S"] == ("ok", TARGET, AES256)
        assert table["K"] == ("ok", "MLKEM1024", AES256)
        assert table["H"] == ("ok", "X25519MLKEM768", AES256)
        assert [table[n][0] for n in "CRA"] == ["refused", "refused13", "refused"]

    def test_reach_breaks_nothing(self):
        table = probe.EXPECT["pq-reach"]
        assert all(cell.outcome == "ok" for cell in table.values())
        assert table["S"].group == TARGET

    def test_the_self_test_expects_a_silent_default_at_c(self):
        assert probe.SELFTEST == {"C": probe.Cell("ok", "X25519")}

    def test_the_listeners_are_the_six_reference_servers(self):
        listeners = {item.name: item for item in probe.LISTENERS}
        assert list(listeners) == ["S", "K", "H", "C", "R", "A"]
        assert len({item.offset for item in probe.LISTENERS}) == 6
        assert listeners["S"].args == ("-tls1_3", "-groups", TARGET)
        assert listeners["R"].rsa and "-tls1_2" in listeners["R"].args
        assert "TLS_AES_128_GCM_SHA256:TLS_CHACHA20_POLY1305_SHA256" in listeners["A"].args
        assert all("-tls1_3" in item.args for item in probe.LISTENERS if item.name != "R")


# --- parsing real traces --------------------------------------------------------


class TestParseTrace:
    def test_strict_at_s_completes_on_the_target_with_aes256(self):
        seen = seen_from("strict-S-target.trace")
        assert seen["completed"] and seen["group"] == TARGET and seen["suite"] == AES256
        assert seen["offered_versions"] == ["TLS 1.3"]
        assert seen["key_shares"] == [TARGET]
        assert seen["hrr_group"] is None

    def test_strict_at_r_is_refused_with_a_tls13_only_hello(self):
        seen = seen_from("strict-R-tls13-hello-refused.trace", exit_code=1)
        assert seen["hello"] and not seen["completed"]
        assert seen["offered_versions"] == ["TLS 1.3"]

    def test_reach_at_k_completes_on_mlkem1024_after_a_retry(self):
        seen = seen_from("reach-K-hrr-mlkem1024.trace")
        assert seen["completed"] and seen["hrr_group"] == "MLKEM1024"
        assert seen["groups_of_completed"] == ["MLKEM1024"]
        assert seen["key_shares"] == [TARGET, "X25519MLKEM768", "X25519"]

    def test_reach_at_c_reads_ecdh_x25519_as_x25519(self):
        seen = seen_from("reach-C-x25519.trace")
        assert seen["groups_of_completed"] == ["X25519"]
        assert "X25519" in seen["offered_groups"]

    def test_reach_at_r_completes_tls12(self):
        seen = seen_from("reach-R-tls12.trace")
        assert seen["completed"] and seen["version"] == "TLS 1.2"
        assert seen["offered_versions"] == ["TLS 1.3", "TLS 1.2"]

    def test_reach_at_a_completes_on_chacha20(self):
        seen = seen_from("reach-A-chacha20.trace")
        assert seen["completed"] and seen["suite"] == "TLS_CHACHA20_POLY1305_SHA256"

    def test_an_empty_slice_is_no_hello(self):
        seen = probe.observe(probe.parse_trace(""), 1)
        assert not seen["hello"] and not seen["completed"]

    @pytest.mark.parametrize("fixture", sorted(p.name for p in FIXTURES.glob("*.trace")))
    def test_trimming_changes_nothing_the_parser_reads(self, fixture):
        text = (FIXTURES / fixture).read_text()
        assert probe.parse_trace(probe.trim_trace(text)) == probe.parse_trace(text)

    def test_trimming_drops_key_material_and_certificate_details(self):
        text = (
            "    ClientHello, Length=10\n"
            "            key_exchange:  (len=4): 00112233\n"
            "------details-----\nCertificate:\n-----BEGIN CERTIFICATE-----\nMIIB\n"
            "------------------\n"
            "      Signature (len=2): 0011\n"
            "    Finished, Length=48\n"
        )
        assert probe.trim_trace(text) == "    ClientHello, Length=10\n    Finished, Length=48\n"


# --- judging one run ----------------------------------------------------------


class TestJudge:
    def test_the_real_traces_pass_their_own_cells(self):
        cases = [
            ("strict-S-target.trace", probe.EXPECT["pq-strict"]["S"], 0),
            ("strict-R-tls13-hello-refused.trace", probe.EXPECT["pq-strict"]["R"], 1),
            ("strict-A-refused.trace", probe.EXPECT["pq-strict"]["A"], 1),
            ("reach-K-hrr-mlkem1024.trace", probe.EXPECT["pq-reach"]["K"], 0),
            ("reach-R-tls12.trace", probe.EXPECT["pq-reach"]["R"], 0),
            ("reach-C-x25519.trace", probe.EXPECT["pq-reach"]["C"], 0),
            ("reach-A-chacha20.trace", probe.EXPECT["pq-reach"]["A"], 0),
            ("reach-C-x25519.trace", probe.SELFTEST["C"], 0),
        ]
        for fixture, expected, code in cases:
            assert probe.judge(expected, seen_from(fixture, code))[0] == "pass", fixture

    def test_a_reach_client_completing_where_strict_must_refuse_fails(self):
        """The whole point: a profile that did not take shows up as a failure, by its
        hello and, with the hello set aside, by the completion itself."""
        strict_hello = {"offered_groups": [TARGET], "key_shares": [TARGET], "suites13": [AES256]}
        for fixture, listener in (("reach-C-x25519.trace", "C"), ("reach-R-tls12.trace", "R"),
                                  ("reach-A-chacha20.trace", "A"), ("reach-K-hrr-mlkem1024.trace", "K")):
            seen = seen_from(fixture)
            verdict, reason = probe.judge(probe.EXPECT["pq-strict"][listener], seen)
            assert verdict == "fail" and "the class offers exactly" in reason, listener
            verdict, reason = probe.judge(probe.EXPECT["pq-strict"][listener], dict(seen, **strict_hello))
            assert verdict == "fail" and "expected a refusal" in reason, listener

    def test_a_refusal_with_tls12_offered_is_not_the_clients_own(self):
        seen = dict(seen_from("reach-R-tls12.trace", 1), completed=False)
        verdict, reason = probe.judge(probe.Cell("refused13"), seen)
        assert verdict == "fail" and "TLS 1.3 alone" in reason

    def test_no_hello_is_never_a_refusal(self):
        """A client that failed before TLS (a missing module) proves nothing."""
        seen = probe.observe([], 1)
        assert probe.judge(probe.Cell("refused"), seen)[0] == "fail"
        assert probe.judge(probe.Cell("ok"), seen)[0] == "fail"

    def test_a_wrong_group_fails(self):
        verdict, reason = probe.judge(probe.Cell("ok", TARGET), seen_from("reach-C-x25519.trace"))
        assert verdict == "fail" and "X25519" in reason

    def test_a_wrong_suite_fails(self):
        seen = dict(seen_from("strict-S-target.trace"), suite="TLS_CHACHA20_POLY1305_SHA256")
        assert probe.judge(probe.Cell("ok", TARGET, AES256), seen)[0] == "fail"

    def test_a_completed_handshake_with_a_failing_client_fails(self):
        seen = seen_from("strict-S-target.trace", exit_code=1)
        verdict, reason = probe.judge(probe.Cell("ok", TARGET, AES256), seen)
        assert verdict == "fail" and "exited 1" in reason

    def test_a_timeout_is_a_harness_error_not_a_refusal(self):
        seen = probe.observe([], None)
        assert probe.judge(probe.Cell("refused"), seen, timed_out=True)[0] == "harness-error"


# --- the cases file -------------------------------------------------------------


@pytest.fixture
def profiles(tmp_path: Path) -> Path:
    directory = tmp_path / "profiles"
    directory.mkdir()
    for name in ("pq-strict-v1", "pq-vendor-v1", "pq-reach-v1", "custom-v1"):
        (directory / f"{name}.cnf").write_text("# %s\n" % name)
    return directory


GOOD = """
schema: 1
cases:
  - {id: py-strict, image: "python:3.15-slim", profile: pq-strict-v1, client: python,
     digest: "sha256:%s", openssl_copies: ["3.5.7"]}
  - {id: node-vendor, image: "node:24-slim", profile: pq-vendor-v1, client: node,
     env: {NODE_OPTIONS: "--tls-cipher-list=TLS_AES_256_GCM_SHA384"}, census: false}
  - {id: custom, image: "img", profile: custom-v1, class: pq-reach,
     command: ["app", "--url", "{url}", "--ca", "{anchor}"]}
""" % ("a" * 64)


class TestLoadCases:
    def test_a_good_file_loads_with_classes_derived(self, profiles):
        cases = probe.load_cases(GOOD, profiles)
        assert [(c.id, c.klass) for c in cases] == [
            ("py-strict", "pq-strict"), ("node-vendor", "pq-vendor"), ("custom", "pq-reach")]
        assert cases[0].openssl_copies == ["3.5.7"] and cases[0].census
        assert not cases[1].census
        assert cases[1].env == {"NODE_OPTIONS": "--tls-cipher-list=TLS_AES_256_GCM_SHA384"}

    @pytest.mark.parametrize("text, needle", [
        ("schema: 2\ncases: []\n", "schema: 1"),
        ("schema: 1\ncases: []\n", "no case"),
        ("schema: 1\ncases: [{id: a, image: i, profile: pq-strict-v1, client: curl, colour: x}]\n",
         "unknown key"),
        ("schema: 1\ncases: [{id: a, image: i, profile: pq-strict-v1, client: curl},"
         " {id: a, image: i, profile: pq-strict-v1, client: curl}]\n", "repeated"),
        ("schema: 1\ncases: [{id: A, image: i, profile: pq-strict-v1, client: curl}]\n", "case id"),
        ("schema: 1\ncases: [{id: a, profile: pq-strict-v1, client: curl}]\n", "`image` is required"),
        ("schema: 1\ncases: [{id: a, image: i, profile: pq-strict-v2, client: curl}]\n",
         "not a file"),
        ("schema: 1\ncases: [{id: a, image: i, profile: ../pq-strict-v1, client: curl}]\n",
         "plain name"),
        ("schema: 1\ncases: [{id: a, image: i, profile: pq-strict-v1}]\n", "exactly one"),
        ("schema: 1\ncases: [{id: a, image: i, profile: pq-strict-v1, client: curl,"
         " command: [x]}]\n", "exactly one"),
        ("schema: 1\ncases: [{id: a, image: i, profile: pq-strict-v1, client: wget}]\n",
         "not one of"),
        ("schema: 1\ncases: [{id: a, image: i, profile: pq-strict-v1, client: curl,"
         " env: {OPENSSL_CONF: /x}}]\n", "OPENSSL_CONF"),
        ("schema: 1\ncases: [{id: a, image: i, profile: pq-strict-v1, client: curl,"
         " digest: abc}]\n", "digest"),
        ("schema: 1\ncases: [{id: a, image: i, profile: custom-v1, client: curl}]\n",
         "names no class"),
        ("schema: 1\ncases: [{id: a, image: i, profile: custom-v1, client: curl,"
         " class: pq-loose}]\n", "not one of"),
        ("schema: 1\ncases: [{id: a, image: i, profile: pq-strict-v1, client: curl,"
         " openssl_copies: 3.5}]\n", "openssl_copies"),
        (": [", "not YAML"),
    ])
    def test_an_unusable_file_is_an_operator_error(self, profiles, text, needle):
        with pytest.raises(probe.OperatorError, match=needle.replace("`", ".")
                           .replace("(", r"\(").replace(")", r"\)")):
            probe.load_cases(text, profiles)


class TestClientCommands:
    def test_placeholders_render_per_listener(self):
        argv = probe.render_argv(["c", "{url}", "{git_url}", "{host}:{port}", "{anchor}"], 4433)
        assert argv == ["c", "https://localhost:4433/ok.txt", "https://localhost:4433/repo.git",
                        "localhost:4433", probe.ANCHOR_IN_CLIENT]

    @pytest.mark.parametrize("client", probe.BUILTIN_CLIENTS)
    def test_every_builtin_reaches_the_listener_it_is_given(self, client):
        rendered = " ".join(probe.render_argv(probe._builtin(client, ""), 4431))
        assert "localhost:4431" in rendered

    def test_an_executable_override_replaces_the_program(self):
        assert probe._builtin("python", "/opt/venv/bin/python")[0] == "/opt/venv/bin/python"

    def test_the_run_environment_names_the_profile_and_the_anchor(self, profiles):
        case = probe.load_cases(GOOD, profiles)[1]
        env = probe.run_env(case, "/etc/weisssrv/tls/pq-vendor-v1.cnf")
        assert env["OPENSSL_CONF"] == "/etc/weisssrv/tls/pq-vendor-v1.cnf"
        assert env["NODE_OPTIONS"] == "--tls-cipher-list=TLS_AES_256_GCM_SHA384"
        for name in ("SSL_CERT_FILE", "GIT_SSL_CAINFO", "NODE_EXTRA_CA_CERTS", "CURL_CA_BUNDLE"):
            assert env[name] == probe.ANCHOR_IN_CLIENT


# --- library census ---------------------------------------------------------------

ELF = b"\x7fELF"


def member(path: str, body: bytes):
    stream = io.BytesIO(body)
    return path, len(body), stream.read


class TestCensus:
    def scan(self, *members):
        return {c["path"]: (c["kind"], c["version"]) for c in probe.census_scan(members)}

    def test_copies_users_and_headers_are_told_apart(self):
        big = ELF + b"\0" * (probe.STATIC_FLOOR + 1)
        found = self.scan(
            member("/usr/lib/x86_64-linux-gnu/libcrypto.so.3", ELF + b"x OpenSSL 3.5.7 9 Jun"),
            member("/usr/bin/openssl", ELF + b"OpenSSL 3.5.7"),
            member("/usr/lib/python3/_hashlib.so", ELF + b"OpenSSL 3.0.0"),
            member("/usr/local/bin/node", big + b"OpenSSL 3.5.9"),
            member("/app/curl_cffi.so", big + b"BoringSSL"),
            member("/etc/notes.txt", b"OpenSSL 1.0.2"),
        )
        assert found == {
            "/usr/lib/x86_64-linux-gnu/libcrypto.so.3": ("copy", "3.5.7"),
            "/usr/bin/openssl": ("user", "3.5.7"),
            "/usr/lib/python3/_hashlib.so": ("header", "3.0.0"),
            "/usr/local/bin/node": ("copy", "3.5.9"),
            "/app/curl_cffi.so": ("copy", "BoringSSL"),
        }

    def test_a_binary_naming_a_header_and_its_own_copy_reports_the_highest(self):
        big = ELF + b"OpenSSL 3.0.0" + b"\0" * probe.STATIC_FLOOR + b"OpenSSL 3.5.9"
        assert self.scan(member("/opt/python/bin/python3.14", big)) == {
            "/opt/python/bin/python3.14": ("copy", "3.5.9")}

    def test_a_string_split_across_two_chunks_is_found(self, monkeypatch):
        monkeypatch.setattr(probe, "CHUNK", 8)
        found = self.scan(member("/lib/libcrypto.so.3", ELF + b"0123456OpenSSL 3.5.10 x"))
        assert found == {"/lib/libcrypto.so.3": ("copy", "3.5.10")}

    def test_tar_members_reads_regular_files_only(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as bundle:
            info = tarfile.TarInfo("usr/lib/libcrypto.so.3")
            data = ELF + b"OpenSSL 3.5.10"
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo("usr/lib/libcrypto.so")
            link.type, link.linkname = tarfile.SYMTYPE, "libcrypto.so.3"
            bundle.addfile(link)
        buffer.seek(0)
        copies = probe.census_scan(probe.tar_members(buffer))
        assert [(c["path"], c["version"]) for c in copies] == [("/usr/lib/libcrypto.so.3", "3.5.10")]

    @pytest.mark.parametrize("declared, verdict", [
        (None, "pass"), (["3.5.7"], "pass"), (["3.5.7", "3.5.9"], "fail"), ([], "fail")])
    def test_the_census_is_held_to_the_declared_copies(self, declared, verdict):
        copies = [{"kind": "copy", "version": "3.5.7"}, {"kind": "header", "version": "3.0.0"},
                  {"kind": "copy", "version": "BoringSSL"}]
        assert probe.census_verdict(copies, declared)[0] == verdict


# --- the command line ---------------------------------------------------------------


class TestCommandLine:
    def write_workdir(self, tmp_path: Path) -> Path:
        workdir = tmp_path / "work"
        workdir.mkdir()
        (workdir / "listeners.json").write_text(json.dumps(
            {"anchor": str(tmp_path / "ca.crt"), "listeners": {}}))
        return workdir

    def test_a_bad_cases_file_exits_2_before_any_container(self, tmp_path, profiles, capsys,
                                                             monkeypatch):
        def no_docker(*_args, **_kwargs):
            raise AssertionError("docker was called")

        monkeypatch.setattr(probe, "docker", no_docker)
        cases = tmp_path / "cases.yaml"
        cases.write_text("schema: 1\ncases: [{id: a, image: i, profile: pq-strict-v9, client: curl}]\n")
        rc = probe.main(["smoke", "--workdir", str(self.write_workdir(tmp_path)),
                         "--cases", str(cases), "--profiles", str(profiles),
                         "--report", str(tmp_path / "r.json")])
        assert rc == 2
        assert "pq-strict-v9.cnf" in capsys.readouterr().err

    def test_a_missing_profile_directory_exits_2(self, tmp_path, capsys):
        cases = tmp_path / "cases.yaml"
        cases.write_text(GOOD)
        rc = probe.main(["smoke", "--workdir", str(self.write_workdir(tmp_path)),
                         "--cases", str(cases), "--profiles", str(tmp_path / "absent"),
                         "--report", str(tmp_path / "r.json")])
        assert rc == 2
        assert "does not exist" in capsys.readouterr().err

    def test_the_summary_names_every_failed_cell(self):
        report = {"cases": [{
            "id": "node-strict", "profile": "pq-strict-v1",
            "runs": [{"kind": "profile", "listener": "S", "verdict": "pass", "reason": "completed"},
                     {"kind": "profile", "listener": "A", "verdict": "fail",
                      "reason": "completed on SecP384r1MLKEM1024, expected a refusal"},
                     {"kind": "selftest-missing", "listener": "C", "verdict": "pass", "reason": "x"}],
            "checks": [{"check": "census", "verdict": "pass", "reason": "found 3.5.9"}],
        }]}
        lines = probe.summary_lines(report)
        assert lines[0].split()[2:] == ["S=ok", "A=FAIL", "*C=ok", "census=pass"]
        assert lines[1] == "    A: completed on SecP384r1MLKEM1024, expected a refusal"


def test_a_one_liners_own_braces_survive_rendering():
    """JavaScript and PHP one-liners carry braces that are not placeholders."""
    argv = probe.render_argv(["node", "-e", "f(x => { g({a: 1}); })", "{url}"], 4431)
    assert argv[2] == "f(x => { g({a: 1}); })"
    assert argv[3] == "https://localhost:4431/ok.txt"


class TestMoreRealTraces:
    def test_vendor_at_h_reaches_768_by_a_retry(self):
        seen = seen_from("vendor-H-hrr-768.trace")
        assert seen["key_shares"] == [TARGET, "MLKEM1024"]
        assert seen["hrr_group"] == "X25519MLKEM768"
        assert probe.judge(probe.EXPECT["pq-vendor"]["H"], seen)[0] == "pass"

    def test_a_client_that_ignores_the_profile_fails_strict(self):
        """Debian's git links libcurl-gnutls, which never reads OPENSSL_CONF: it
        offers its own defaults and completes at C, so the strict cell fails."""
        seen = seen_from("gnutls-git-C-ignores-profile.trace")
        assert seen["offered_versions"] == ["TLS 1.3", "TLS 1.2", "TLS 1.1", "TLS 1.0"]
        verdict, reason = probe.judge(probe.EXPECT["pq-strict"]["C"], seen)
        assert verdict == "fail" and "X25519" in reason


# --- the hello each class sends, and the retry each cell allows ----------------


class TestTheHelloAndTheRetry:
    """Design 3.1: pq-vendor sends shares for the target and MLKEM1024 and lists 768
    without one, so it completes at K on its share and at H by a HelloRetryRequest."""

    def test_the_restricted_classes_name_their_exact_hello(self):
        for cell in probe.EXPECT["pq-strict"].values():
            assert (cell.groups, cell.shares, cell.suites13) == ((TARGET,), (TARGET,), (AES256,))
        for cell in probe.EXPECT["pq-vendor"].values():
            assert (cell.groups, cell.shares, cell.suites13) == (
                (TARGET, "MLKEM1024", "X25519MLKEM768"), (TARGET, "MLKEM1024"), (AES256,))
        for cell in [*probe.EXPECT["pq-reach"].values(), *probe.SELFTEST.values()]:
            assert (cell.groups, cell.shares, cell.suites13) == (None, None, None)

    def test_only_vendor_h_is_reached_by_a_retry(self):
        retries = {(klass, name): cell.hrr for klass in ("pq-strict", "pq-vendor")
                   for name, cell in probe.EXPECT[klass].items() if cell.hrr is not False}
        assert retries == {("pq-vendor", "H"): "X25519MLKEM768"}
        assert all(cell.hrr is None for cell in probe.EXPECT["pq-reach"].values())

    def test_observe_reads_the_tls13_suites_offered(self):
        assert seen_from("strict-S-target.trace")["suites13"] == [AES256]

    def test_the_vendor_layout_passes_k_by_its_share_and_h_by_a_retry(self):
        table = probe.EXPECT["pq-vendor"]
        assert probe.judge(table["K"], seen_from("vendor-K-mlkem1024-share.trace"))[0] == "pass"
        assert probe.judge(table["H"], seen_from("vendor-H-hrr-768.trace"))[0] == "pass"

    def test_the_real_strict_refusals_pass_their_cells(self):
        for listener in "KHC":
            seen = seen_from("strict-%s-refused.trace" % listener, exit_code=1)
            assert probe.judge(probe.EXPECT["pq-strict"][listener], seen)[0] == "pass", listener

    @pytest.mark.parametrize("fixture, listener", [
        ("vendor-alt-K-hrr-mlkem1024.trace", "K"), ("vendor-alt-H-768-no-hrr.trace", "H")])
    def test_the_rejected_layout_fails_the_vendor_class(self, fixture, listener):
        """Shares for the target and 768 complete at K and H too; only the hello
        and the retry tell that layout from the vendor profile."""
        verdict, reason = probe.judge(probe.EXPECT["pq-vendor"][listener], seen_from(fixture))
        assert verdict == "fail" and "key shares" in reason

    def test_a_retry_where_the_share_should_serve_fails(self):
        seen = dict(seen_from("vendor-K-mlkem1024-share.trace"), hrr_group="MLKEM1024")
        verdict, reason = probe.judge(probe.EXPECT["pq-vendor"]["K"], seen)
        assert verdict == "fail" and "HelloRetryRequest" in reason

    def test_768_without_a_retry_fails(self):
        seen = dict(seen_from("vendor-H-hrr-768.trace"), hrr_group=None)
        verdict, reason = probe.judge(probe.EXPECT["pq-vendor"]["H"], seen)
        assert verdict == "fail" and "HelloRetryRequest" in reason

    @pytest.mark.parametrize("extra", ["secp384r1", "ffdhe3072"])
    @pytest.mark.parametrize("klass, fixture, listener, code", [
        ("pq-strict", "strict-S-target.trace", "S", 0),
        ("pq-strict", "strict-C-refused.trace", "C", 1),
        ("pq-vendor", "vendor-K-mlkem1024-share.trace", "K", 0),
        ("pq-vendor", "vendor-H-hrr-768.trace", "H", 0),
    ])
    def test_an_added_classical_group_fails_every_cell(self, klass, fixture, listener, code, extra):
        """No listener offers secp384r1 or ffdhe, so only the hello shows that the
        profile was not taken as written."""
        base = seen_from(fixture, code)
        assert probe.judge(probe.EXPECT[klass][listener], base)[0] == "pass"
        seen = dict(base, offered_groups=base["offered_groups"] + [extra])
        verdict, reason = probe.judge(probe.EXPECT[klass][listener], seen)
        assert verdict == "fail" and extra in reason

    @pytest.mark.parametrize("key, value", [
        ("key_shares", [TARGET, "X25519"]),
        ("suites13", [AES256, "TLS_CHACHA20_POLY1305_SHA256"]),
    ])
    def test_an_added_share_or_suite_fails_strict(self, key, value):
        seen = dict(seen_from("strict-S-target.trace"), **{key: value})
        verdict, reason = probe.judge(probe.EXPECT["pq-strict"]["S"], seen)
        assert verdict == "fail" and value[-1] in reason

    def test_the_reach_class_and_the_self_test_constrain_no_hello(self):
        seen = seen_from("selftest-C-default.trace")
        assert probe.judge(probe.SELFTEST["C"], seen)[0] == "pass"
        assert probe.judge(probe.EXPECT["pq-reach"]["C"], seen)[0] == "pass"


def connection(fixture: str, after: str = "", added: str = "") -> str:
    """A real captured connection; with `added` put under the first line that
    reads `after`, the hello a client that left its profile would have sent."""
    lines = (FIXTURES / fixture).read_text().splitlines(True)
    if after:
        at = next(i for i, line in enumerate(lines) if line.strip() == after)
        indent = lines[at][:len(lines[at]) - len(lines[at].lstrip())]
        lines.insert(at + 1, indent + added + "\n")
    return "".join(lines)


def observe_text(text: str, exit_code: int | None) -> dict:
    return probe.observe(probe.parse_trace(text), exit_code)


class TestEveryConnectionOfARun:
    """One run can open several connections (git probes, then fetches): every
    ClientHello it sends is held to the class, the first and any later one."""

    EDITS = {  # label in the reason: (a line of the real hello, the line added, its name)
        "groups": ("SecP384r1MLKEM1024 (4589)", "secp384r1 (24)", "secp384r1"),
        "key shares": ("NamedGroup: SecP384r1MLKEM1024 (4589)", "NamedGroup: X25519 (29)", "X25519"),
        "TLS 1.3 suites": ("{0x13, 0x02} TLS_AES_256_GCM_SHA384",
                           "{0x13, 0x01} TLS_AES_128_GCM_SHA256", "TLS_AES_128_GCM_SHA256"),
    }
    CELLS = [("pq-strict", "strict-S-target.trace", "S", 0),
             ("pq-strict", "strict-K-refused.trace", "K", 1),
             ("pq-vendor", "vendor-H-hrr-768.trace", "H", 0)]

    @pytest.mark.parametrize("label", EDITS)
    @pytest.mark.parametrize("klass, fixture, listener, code", CELLS)
    def test_a_later_connection_that_leaves_the_profile_fails(self, klass, fixture, listener, code,
                                                             label):
        after, added, name = self.EDITS[label]
        deviant = connection(fixture, after, added)
        cell = probe.EXPECT[klass][listener]
        assert probe.judge(cell, observe_text(deviant, code))[0] == "fail", "the edit alone shows"
        verdict, reason = probe.judge(cell, observe_text(connection(fixture) + deviant, code))
        assert verdict == "fail" and label in reason, reason
        assert "connection 2" in reason and name in reason, reason

    @pytest.mark.parametrize("label", EDITS)
    def test_a_first_connection_that_leaves_the_profile_still_fails(self, label):
        after, added, _name = self.EDITS[label]
        deviant = connection("strict-S-target.trace", after, added)
        seen = observe_text(deviant + connection("strict-S-target.trace"), 0)
        verdict, reason = probe.judge(probe.EXPECT["pq-strict"]["S"], seen)
        assert verdict == "fail" and label in reason, reason

    def test_a_later_hello_offering_tls12_makes_the_r_refusal_not_the_clients_own(self):
        fixture = "strict-R-tls13-hello-refused.trace"
        deviant = connection(fixture, "TLS 1.3 (772)", "TLS 1.2 (771)")
        seen = observe_text(connection(fixture) + deviant, 1)
        verdict, reason = probe.judge(probe.EXPECT["pq-strict"]["R"], seen)
        assert verdict == "fail" and "TLS 1.3 alone" in reason and "TLS 1.2" in reason, reason

    @pytest.mark.parametrize("klass, fixture, listener, code", [
        *CELLS, ("pq-strict", "strict-R-tls13-hello-refused.trace", "R", 1)])
    def test_connections_that_agree_are_judged_as_one(self, klass, fixture, listener, code):
        one = observe_text(connection(fixture), code)
        assert observe_text(connection(fixture) * 2, code) == one
        assert probe.judge(probe.EXPECT[klass][listener], one)[0] == "pass"

    def test_a_real_two_connection_run_reads_as_its_one_hello(self):
        """Debian's git opens two connections with one hello: read as one, so
        the reach cell passes and the strict cell fails on that hello."""
        seen = seen_from("gnutls-git-C-ignores-profile.trace")
        assert seen["offered_groups"][:2] == ["secp256r1", "secp384r1"]
        assert probe.judge(probe.EXPECT["pq-reach"]["C"], seen)[0] == "pass"
        verdict, reason = probe.judge(probe.EXPECT["pq-strict"]["C"], seen)
        assert verdict == "fail" and "connection" not in reason, reason

    @staticmethod
    def unanswered_retry() -> str:
        """The real vendor connection at H up to its HelloRetryRequest, from a
        client that closed it without sending the second ClientHello."""
        lines = connection("vendor-H-hrr-768.trace").splitlines(True)
        retry = [i for i, line in enumerate(lines) if line.strip().startswith("ClientHello,")][1]
        return "".join(lines[:max(i for i in range(retry) if lines[i].startswith("Received TLS Record"))])

    def test_the_hello_after_an_unanswered_retry_opens_the_next_connection(self):
        """The retry repeats the first hello's Random (RFC 8446 4.1.2): a hello with
        another Random is the next connection's own, held to the class as well."""
        whole = probe.parse_trace(connection("vendor-H-hrr-768.trace"))
        assert len(whole) == 1 and whole[0]["second_hello"]["key_shares"] == ["X25519MLKEM768"]
        conns = probe.parse_trace(self.unanswered_retry() + connection("vendor-alt-H-768-no-hrr.trace"))
        assert [c["hello"]["key_shares"] for c in conns] == [[TARGET, "MLKEM1024"],
                                                            [TARGET, "X25519MLKEM768"]]
        assert conns[0]["second_hello"] is None and not conns[0]["completed"]
        verdict, reason = probe.judge(probe.EXPECT["pq-vendor"]["H"], probe.observe(conns, 0))
        assert verdict == "fail" and "key shares" in reason and "connection 2" in reason, reason

    def test_a_reconnection_after_an_unanswered_retry_is_judged_on_its_first_hello(self):
        """Connecting again, the client sends a fresh Random in its hello and its retry."""
        again = connection("vendor-H-hrr-768.trace")
        again = again.replace(re.search(r"gmt_unix_time=0x\w+", again).group(0), "gmt_unix_time=0x5EC0D1A7")
        assert again.count("gmt_unix_time=0x5EC0D1A7") == 2, "the hello and its retry"
        seen = observe_text(self.unanswered_retry() + again, 0)
        assert seen["key_shares"] == [TARGET, "MLKEM1024"]
        assert probe.judge(probe.EXPECT["pq-vendor"]["H"], seen) == (
            "pass", "completed on X25519MLKEM768 by HelloRetryRequest")


def test_the_stage_holds_exactly_the_current_profiles(tmp_path, profiles):
    """A file left from an earlier run in the same workdir must not travel."""
    stage = tmp_path / "stage"
    anchor = tmp_path / "ca.crt"
    anchor.write_text("anchor\n")
    stale = stage / "weisssrv" / "tls" / "old-v1.cnf"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale\n")
    sums = probe.stage_tree(stage, profiles, anchor)
    assert sorted(p.name for p in (stage / "weisssrv" / "tls").iterdir()) == sorted(sums)
    assert set(sums) == {"pq-strict-v1.cnf", "pq-vendor-v1.cnf", "pq-reach-v1.cnf", "custom-v1.cnf"}
    assert (stage / "weisssrv" / "tls-smoke" / "anchor.pem").read_text() == "anchor\n"


def test_a_relative_workdir_reaches_the_listeners_as_absolute_paths(tmp_path, monkeypatch):
    """The template passes a workdir relative to the checkout, and each s_server
    runs from the content directory, so every path it is given must be absolute."""
    started = []

    class FakeServer:
        def __init__(self, argv, **kwargs):
            started.append((argv, kwargs.get("cwd")))
            kwargs["stdout"].write(b"ACCEPT\n")
            kwargs["stdout"].flush()
            self.pid = 4242

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(probe, "make_pki", lambda pki: pki.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(probe, "make_www", lambda www: www.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(probe.subprocess, "Popen", FakeServer)
    assert probe.main(["listen", "--workdir", "tls-probe"]) == 0
    assert len(started) == 6
    for argv, cwd in started:
        paths = [a for a in argv if "/" in a and not a.startswith("-")]
        assert paths and all(Path(a).is_absolute() for a in paths), argv
        assert Path(cwd).is_absolute()
    state = json.loads((tmp_path / "tls-probe" / "listeners.json").read_text())
    assert Path(state["anchor"]).is_absolute()
    assert all(Path(i["trace"]).is_absolute() for i in state["listeners"].values())


def test_node_with_boringssl_strings_reads_as_its_openssl_copy():
    """Node carries BoringSSL strings beside its own OpenSSL, so the OpenSSL
    version names the copy."""
    big = ELF + b"BoringSSL" + b"\0" * probe.STATIC_FLOOR + b"OpenSSL 3.5.9"
    copies = probe.census_scan([member("/usr/local/bin/node", big)])
    assert [(c["kind"], c["version"]) for c in copies] == [("copy", "3.5.9")]


def test_tar_paths_keep_a_leading_dot_directory():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as bundle:
        data = ELF + b"OpenSSL 3.5.10"
        for name in ("./root/.local/lib/libcrypto.so.3", ".venv/lib/libssl.so.3"):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    buffer.seek(0)
    assert [p for p, _, _ in probe.tar_members(buffer)] == [
        "/root/.local/lib/libcrypto.so.3", "/.venv/lib/libssl.so.3"]


# --- a whole smoke run, with the docker CLI stood in for ---------------------------

STRICT_CELLS = {
    ("profile", "S"): ("strict-S-target.trace", 0),
    ("profile", "K"): ("strict-K-refused.trace", 1),
    ("profile", "H"): ("strict-H-refused.trace", 1),
    ("profile", "C"): ("strict-C-refused.trace", 1),
    ("profile", "R"): ("strict-R-tls13-hello-refused.trace", 1),
    ("profile", "A"): ("strict-A-refused.trace", 1),
    ("selftest-missing", "C"): ("selftest-C-default.trace", 0),
}
DIGEST = "sha256:" + "a" * 64
NODE_CIPHERS = "--tls-cipher-list=TLS_AES_256_GCM_SHA384"


def libcrypto_export(version: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as bundle:
        data = b"\x7fELF" + b"OpenSSL " + version.encode()
        info = tarfile.TarInfo("usr/lib/x86_64-linux-gnu/libcrypto.so.3")
        info.size = len(data)
        bundle.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class FakeDocker:
    """The docker CLI as run_case drives it. Each `exec` appends a real listener
    trace for that cell to the listener's trace file, as the listener would; a
    timed-out one keeps retrying, as docker leaves it, until its container stops."""

    def __init__(self, state: dict, cells: dict, digests=(DIGEST,), image_env=(),
                 tamper=False, timeouts=()):
        self.state, self.cells, self.tamper = state, cells, tamper
        self.digests, self.image_env = ["img@" + d for d in digests], list(image_env)
        self.timeouts, self.running = set(timeouts), []
        self.staged = None
        self.execs, self.calls = [], []

    def __call__(self, *args, check=True, timeout=900, stdin=None):
        self.calls.append(args)
        out, code = b"", 0
        if args[0] in ("restart", "stop", "kill", "rm"):
            self.running = []
        if args[:2] == ("image", "inspect") and "--format" in args:
            fmt = args[args.index("--format") + 1]
            out = json.dumps(self.digests if "RepoDigests" in fmt else self.image_env).encode()
        elif args[0] == "cp" and args[-1] == "-":
            out = self.copied_profiles()
        elif args[0] == "cp":
            self.staged = Path(args[1])
        elif args[0] == "exec":
            code = self.run_client(args)
        return subprocess.CompletedProcess(["docker", *args], code, out, b"")

    def copied_profiles(self) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as bundle:
            for index, path in enumerate(sorted((self.staged / "tls").glob("*.cnf"))):
                data = path.read_bytes() + (b"# changed in the copy\n" if self.tamper and not index else b"")
                info = tarfile.TarInfo("./" + path.name)
                info.size = len(data)
                bundle.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    def run_client(self, args: tuple) -> int:
        env, rest = {}, list(args[1:])
        while rest[0] in ("-e", "--user"):
            if rest[0] == "-e":
                key, value = rest[1].split("=", 1)
                env[key] = value
            rest = rest[2:]
        port = int(re.search(r"localhost:(\d+)", " ".join(rest[1:])).group(1))
        listener = next(n for n, i in self.state["listeners"].items() if i["port"] == port)
        kind = "selftest-missing" if env["OPENSSL_CONF"].endswith(".selftest-absent.cnf") else "profile"
        fixture, code = self.cells[(kind, listener)]
        for late, late_fixture in self.running:
            self.connect(late, late_fixture)
        self.execs.append((kind, listener, env))
        if (kind, listener) in self.timeouts:
            self.running.append((listener, fixture))
            raise subprocess.TimeoutExpired(["docker", *args], probe.RUN_TIMEOUT_SECONDS)
        self.connect(listener, fixture)
        return code

    def connect(self, listener: str, fixture: str) -> None:
        with open(self.state["listeners"][listener]["trace"], "a") as trace:
            trace.write((FIXTURES / fixture).read_text())


@pytest.fixture
def smoke(tmp_path, profiles, monkeypatch):
    """Runs `tls-probe smoke` on one case against a stand-in docker; returns the
    exit code, the report and the stand-in."""
    workdir = tmp_path / "work"
    (workdir / "traces").mkdir(parents=True)
    anchor = tmp_path / "ca.crt"
    anchor.write_text("anchor\n")
    state = {"anchor": str(anchor), "listeners": {}}
    for listener in probe.LISTENERS:
        trace = workdir / "traces" / ("%s.trace" % listener.name)
        trace.write_text("")
        state["listeners"][listener.name] = {"port": 4431 + listener.offset, "trace": str(trace),
                                             "meaning": listener.meaning}
    (workdir / "listeners.json").write_text(json.dumps(state))
    monkeypatch.setattr(probe.time, "sleep", lambda _seconds: None)

    def run(case: str, export_version="3.5.10", extra=(), **fake_args):
        fake = FakeDocker(state, fake_args.pop("cells", STRICT_CELLS), **fake_args)
        monkeypatch.setattr(probe, "docker", fake)

        class Export:
            def __init__(self, argv, **_kwargs):
                assert argv[:2] == ["docker", "export"]
                self.stdout = io.BytesIO(libcrypto_export(export_version))

            def wait(self):
                return 0

        monkeypatch.setattr(probe.subprocess, "Popen", Export)
        cases = tmp_path / "cases.yaml"
        cases.write_text("schema: 1\ncases:\n  - " + case + "\n")
        report = tmp_path / "report.json"
        rc = probe.main(["smoke", "--workdir", str(workdir), "--cases", str(cases),
                         "--profiles", str(profiles), "--report", str(report), *extra])
        return rc, json.loads(report.read_text()) if report.exists() else None, fake

    return run


STRICT_CASE = ('{id: c, image: img, profile: pq-strict-v1, client: curl, digest: "%s",'
               ' openssl_copies: ["3.5.10"]}' % DIGEST)


def checks_of(report: dict) -> dict:
    return {check["check"]: check["verdict"] for check in report["cases"][0]["checks"]}


class TestASmokeRun:
    def test_every_cell_and_the_missing_file_self_test_run(self, smoke):
        rc, report, fake = smoke(STRICT_CASE)
        assert rc == 0 and report["result"] == "pass"
        runs = [(run["kind"], run["listener"], run["verdict"]) for run in report["cases"][0]["runs"]]
        assert runs == [("profile", n, "pass") for n in "SKHCRA"] + [("selftest-missing", "C", "pass")]
        confs = {(kind, listener): env["OPENSSL_CONF"] for kind, listener, env in fake.execs}
        assert confs[("selftest-missing", "C")] == "/etc/weisssrv/tls/pq-strict-v1.selftest-absent.cnf"
        assert confs[("profile", "S")] == "/etc/weisssrv/tls/pq-strict-v1.cnf"
        assert checks_of(report) == {"digest": "pass", "profile copy": "pass", "census": "pass"}

    def test_a_self_test_that_does_not_complete_fails_the_job(self, smoke):
        """A client still restricted with the file absent is not reading the file."""
        cells = {**STRICT_CELLS, ("selftest-missing", "C"): ("strict-C-refused.trace", 1)}
        rc, report, _fake = smoke(STRICT_CASE, cells=cells)
        assert rc == 1 and report["result"] == "fail"

    def test_a_changed_profile_copy_fails_the_job(self, smoke):
        rc, report, _fake = smoke(STRICT_CASE, tamper=True)
        assert rc == 1 and checks_of(report)["profile copy"] == "fail"
        assert all(run["verdict"] == "pass" for run in report["cases"][0]["runs"])

    def test_a_wrong_repo_digest_fails_the_job(self, smoke):
        rc, report, _fake = smoke(STRICT_CASE, digests=("sha256:" + "b" * 64,))
        assert rc == 1 and checks_of(report)["digest"] == "fail"

    def test_a_wrong_repo_digest_stops_the_case_before_its_image_runs(self, smoke):
        """The digest is the image's integrity check: an image that fails it is
        never created, started or executed."""
        rc, report, fake = smoke(STRICT_CASE, digests=("sha256:" + "b" * 64,))
        assert rc == 1 and checks_of(report) == {"digest": "fail"}
        assert report["cases"][0]["runs"] == [] and fake.execs == []
        assert [call for call in fake.calls if call[0] in ("create", "start", "exec", "run")] == []

    def test_a_timed_out_client_cannot_reach_a_later_run(self, smoke):
        """Killing the docker CLI leaves its client running in the container; one
        still retrying at C must not land in the self-test's slice there."""
        rc, report, _fake = smoke(STRICT_CASE, timeouts={("profile", "C")})
        assert rc == 2 and report["result"] == "harness-error"
        runs = {(run["kind"], run["listener"]): run for run in report["cases"][0]["runs"]}
        assert runs[("profile", "C")]["verdict"] == "harness-error"
        selftest = runs[("selftest-missing", "C")]
        assert len(probe.parse_trace(Path(selftest["trace"]).read_text())) == 1
        assert selftest["observed"]["offered_groups"] == seen_from(
            "selftest-C-default.trace")["offered_groups"]

    def test_a_census_that_differs_from_the_declared_copies_fails_the_job(self, smoke):
        rc, report, _fake = smoke(STRICT_CASE, export_version="3.5.7")
        assert rc == 1 and checks_of(report)["census"] == "fail"


class TestTheOnlySelection:
    """`--only` narrows a run to named cases; a name the cases file lacks is a
    typo, so it stops the job instead of leaving a case, or every case, out."""

    @pytest.mark.parametrize("only", [["typo"], ["c", "typo"], []])
    def test_an_unknown_or_empty_selection_stops_the_job(self, smoke, only):
        rc, report, fake = smoke(STRICT_CASE, extra=["--only", *only])
        assert (rc, report, fake.calls) == (2, None, [])

    def test_a_known_id_runs_that_case(self, smoke):
        rc, report, _fake = smoke(STRICT_CASE, extra=["--only", "c"])
        assert rc == 0 and [case["id"] for case in report["cases"]] == ["c"]


class TestNodeOptionsJoinTheImagesOwn:
    """Design 3.1: the cipher list is merged with the NODE_OPTIONS the image already
    sets, so the smoke runs Node as the merged environment does."""

    CASE = ('{id: n, image: img, profile: pq-strict-v1, client: node, census: false,'
            ' env: {NODE_OPTIONS: "%s"}}')

    def node_options(self, fake: FakeDocker) -> set:
        return {env.get("NODE_OPTIONS") for _kind, _listener, env in fake.execs}

    def test_the_case_value_follows_the_images_own(self, smoke):
        rc, report, fake = smoke(self.CASE % NODE_CIPHERS,
                                 image_env=["PATH=/usr/bin", "NODE_OPTIONS=--max-old-space-size=256"])
        assert rc == 0, report
        assert self.node_options(fake) == {"--max-old-space-size=256 " + NODE_CIPHERS}
        assert report["cases"][0]["env"]["NODE_OPTIONS"] == "--max-old-space-size=256 " + NODE_CIPHERS

    def test_an_image_without_node_options_takes_the_case_value(self, smoke):
        _rc, _report, fake = smoke(self.CASE % NODE_CIPHERS, image_env=["PATH=/usr/bin"])
        assert self.node_options(fake) == {NODE_CIPHERS}

    def test_a_case_already_carrying_the_images_options_is_kept(self, smoke):
        both = "--max-old-space-size=256 " + NODE_CIPHERS
        _rc, _report, fake = smoke(self.CASE % both,
                                   image_env=["NODE_OPTIONS=--max-old-space-size=256"])
        assert self.node_options(fake) == {both}

    def test_a_case_without_node_options_leaves_the_images_alone(self, smoke):
        case = "{id: n, image: img, profile: pq-reach-v1, client: node, census: false}"
        _rc, _report, fake = smoke(case, image_env=["NODE_OPTIONS=--max-old-space-size=256"],
                                   cells={(kind, listener): ("reach-C-x25519.trace", 0)
                                          for kind, listener in STRICT_CELLS})
        assert self.node_options(fake) == {None}, "docker exec inherits the image's own"
