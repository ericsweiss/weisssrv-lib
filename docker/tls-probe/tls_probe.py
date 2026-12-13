#!/usr/bin/env python3
"""TLS client profile smoke: `listen` starts six reference listeners on loopback,
`smoke` runs each case's client against them and judges what each listener saw.
Contract: docs/INCLUDE-CONTRACT.md, ci/test/tls-client-profile-smoke.yml.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - the image installs python3-yaml
    yaml = None

PROFILE_MOUNT = "/etc/weisssrv/tls"
SMOKE_DIR = "/etc/weisssrv/tls-smoke"
ANCHOR_IN_CLIENT = SMOKE_DIR + "/anchor.pem"
CLIENT_PREFIX = "tls-probe-client-"
RUN_TIMEOUT_SECONDS = 60
HRR_MAGIC = "CF21AD74"  # first bytes of the HelloRetryRequest random, RFC 8446 4.1.3
TARGET = "SecP384r1MLKEM1024"
AES256 = "TLS_AES_256_GCM_SHA384"
# The lines of a trace that carry no handshake field: key shares, randoms, session
# ids, signatures. Dropping them, and each certificate's printed details, keeps a
# saved trace small and changes nothing the parser reads.
HEX_LINE = re.compile(
    r"^\s*(?:key_exchange:|random_bytes|session_id|Signature \(len=|verify_data|[0-9a-f]{4} - )")
DETAILS_START, DETAILS_END = "------details-----", "------------------"


class OperatorError(Exception):
    """A cases file, a profile or the environment the harness cannot use."""


@dataclass(frozen=True)
class Listener:
    """One reference server: which TLS shapes it accepts."""

    name: str
    offset: int
    args: tuple
    meaning: str
    rsa: bool = False


# The listener set of the client profile design: target only, MLKEM1024 only,
# 768 only, X25519 only, TLS 1.2 only (RSA-4096, DHE and ECDHE) and AES-128/ChaCha20
# only. Each port is the base port plus the offset.
LISTENERS = (
    Listener("S", 0, ("-tls1_3", "-groups", TARGET), "TLS 1.3, SecP384r1MLKEM1024 only"),
    Listener("K", 1, ("-tls1_3", "-groups", "MLKEM1024"), "TLS 1.3, MLKEM1024 only"),
    Listener("H", 2, ("-tls1_3", "-groups", "X25519MLKEM768"), "TLS 1.3, X25519MLKEM768 only"),
    Listener("C", 3, ("-tls1_3", "-groups", "X25519"), "TLS 1.3, X25519 only"),
    Listener(
        "R", 4,
        ("-tls1_2", "-cipher", "DHE-RSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384",
         "-groups", "X25519:secp384r1:secp256r1"),
        "TLS 1.2 only, RSA-4096 leaf, DHE-RSA and ECDHE-RSA AES-256-GCM", rsa=True,
    ),
    Listener(
        "A", 5,
        ("-tls1_3", "-ciphersuites", "TLS_AES_128_GCM_SHA256:TLS_CHACHA20_POLY1305_SHA256",
         "-groups", "SecP384r1MLKEM1024:MLKEM1024:X25519MLKEM768:X25519:secp384r1:secp256r1:X448"),
        "TLS 1.3, AES-128-GCM and ChaCha20 only, groups permissive",
    ),
)
NAMES = tuple(listener.name for listener in LISTENERS)


@dataclass(frozen=True)
class Cell:
    """One run's expectation: "ok" completes (on `group` and `suite` when named),
    "refused" saw a hello and no completion, "refused13" also needs that hello to be
    TLS 1.3 alone; `hrr` None either way, False none, else its group."""

    outcome: str
    group: str | None = None
    suite: str | None = None
    hrr: str | bool | None = None
    groups: tuple | None = None
    shares: tuple | None = None
    suites13: tuple | None = None


# The first ClientHello of every connection a restricted class opens, exactly: an
# added group, share or suite means the client did not take the profile as written,
# and no listener offers secp384r1 or ffdhe to catch it any other way.
STRICT_HELLO = {"groups": (TARGET,), "shares": (TARGET,), "suites13": (AES256,)}
VENDOR_HELLO = {"groups": (TARGET, "MLKEM1024", "X25519MLKEM768"),
                "shares": (TARGET, "MLKEM1024"), "suites13": (AES256,)}


def _cells(hello: dict, **cells: tuple) -> dict:
    """One class's table: (outcome, group, suite, hrr) per listener, one hello."""
    return {name: Cell(*spec, **hello) for name, spec in cells.items()}


REFUSED = ("refused", None, None, False)
EXPECT = {
    "pq-strict": _cells(
        STRICT_HELLO, S=("ok", TARGET, AES256, False), K=REFUSED, H=REFUSED, C=REFUSED,
        R=("refused13", None, None, False), A=REFUSED),
    # MLKEM1024 carries a share and 768 does not: K completes without a retry, H by one.
    "pq-vendor": _cells(
        VENDOR_HELLO, S=("ok", TARGET, AES256, False), K=("ok", "MLKEM1024", AES256, False),
        H=("ok", "X25519MLKEM768", AES256, "X25519MLKEM768"), C=REFUSED,
        R=("refused13", None, None, False), A=REFUSED),
    "pq-reach": _cells(
        {}, S=("ok", TARGET), K=("ok", "MLKEM1024"), H=("ok", "X25519MLKEM768"),
        C=("ok", "X25519"), R=("ok",), A=("ok",)),
}
# The file is absent, so the client keeps its own defaults and must complete at
# C: proof that the harness sees a silent default.
SELFTEST = {"C": Cell("ok", "X25519")}
HELLO_FIELDS = (("groups", "offered_groups", "groups"), ("shares", "key_shares", "key shares"),
                ("suites13", "suites13", "TLS 1.3 suites"))

CASE_KEYS = {
    "id", "image", "digest", "profile", "class", "client", "command", "executable",
    "env", "user", "shell", "census", "openssl_copies", "memory",
}
NAME = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
PROFILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


# --- trace parsing -----------------------------------------------------------


def _group_name(text: str) -> str:
    """The group as the expectations spell it: `ecdh_x25519` reads as X25519."""
    name = text.split(" (", 1)[0].strip()
    lowered = name.lower().removeprefix("ecdh_")
    return {"x25519": "X25519", "x448": "X448"}.get(lowered, name)


def _new_hello() -> dict:
    return {"versions": [], "groups": [], "key_shares": [], "suites13": [], "length": None}


def _new_conn(hello: dict) -> dict:
    return {"hello": hello, "hrr_group": None, "second_hello": None, "server": None,
            "completed": False, "_await_second": False, "_random": None}


def parse_trace(text: str) -> list[dict]:
    """Per connection of an `openssl s_server -trace` slice: the first ClientHello,
    any HelloRetryRequest group, the ServerHello and whether the client's
    Finished arrived. The retry is the hello that repeats the first one's Random."""
    conns: list[dict] = []
    cur = None
    direction = None
    message = None
    ext = None
    hello = None
    server = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("Received TLS Record"):
            direction, message, ext = "recv", None, None
            continue
        if line.startswith("Sent TLS Record"):
            direction, message, ext = "sent", None, None
            continue
        match = re.match(r"(\w+), Length=(\d+)$", line)
        if match:
            message, ext = match.group(1), None
            if message == "ClientHello" and direction == "recv":
                if cur is not None and cur["_await_second"]:
                    cur["_await_second"] = False
                    cur["second_hello"] = hello = _new_hello()
                else:
                    cur = _new_conn(_new_hello())
                    conns.append(cur)
                    hello = cur["hello"]
                hello["length"] = int(match.group(2))
            elif message == "ServerHello" and direction == "sent" and cur is not None:
                server = {"version": None, "suite": None, "group": None, "hrr": False}
            elif message == "Finished" and direction == "recv" and cur is not None:
                cur["completed"] = True
            elif message == "ClientKeyExchange" and direction == "recv" and cur is not None:
                cur["_tls12_kx"] = True
            continue
        if cur is None:
            continue
        type_match = re.match(r"extension_type=([a-z_]+)\(\d+\)", line)
        if message == "ClientHello" and direction == "recv":
            if line.startswith("gmt_unix_time="):
                # The retry repeats the first hello's Random (RFC 8446 4.1.2); another
                # Random is the next connection's first hello, the retry never sent.
                if hello is cur["hello"]:
                    cur["_random"] = line
                elif cur["_random"] and line != cur["_random"]:
                    cur["second_hello"] = None
                    cur = _new_conn(hello)
                    cur["_random"] = line
                    conns.append(cur)
                continue
            if type_match:
                ext = type_match.group(1)
                continue
            if line.startswith("cipher_suites"):
                ext = "cipher_suites"
                continue
            if line.startswith(("compression_methods", "extensions,")):
                ext = None
                continue
            if ext == "cipher_suites":
                suite = re.match(r"\{0x(..), 0x(..)\} (\S+)", line)
                if suite and suite.group(1) == "13":
                    hello["suites13"].append(suite.group(3))
            elif ext == "supported_groups" and re.match(r".+ \(\d+\)$", line):
                hello["groups"].append(_group_name(line))
            elif ext == "key_share" and line.startswith("NamedGroup:"):
                hello["key_shares"].append(_group_name(line.split(":", 1)[1]))
            elif ext == "supported_versions":
                version = re.match(r"((?:D?TLS) [\d.]+) \(\d+\)$", line)
                if version:
                    hello["versions"].append(version.group(1))
        elif message == "ServerHello" and direction == "sent" and server is not None:
            if type_match:
                ext = type_match.group(1)
                continue
            if line.startswith("gmt_unix_time=0x") and line.endswith(HRR_MAGIC):
                server["hrr"] = True
            suite = re.match(r"cipher_suite \{0x(..), 0x(..)\} (\S+)", line)
            if suite:
                server["suite"] = suite.group(3)
            if ext == "supported_versions":
                version = re.match(r"(TLS [\d.]+) \(\d+\)$", line)
                if version:
                    server["version"] = version.group(1)
            legacy = re.match(r"server_version=0x\w+ \((TLS [\d.]+)\)", line)
            if legacy and server["version"] is None:
                server["legacy"] = legacy.group(1)
            if ext == "key_share" and line.startswith("NamedGroup:"):
                server["group"] = _group_name(line.split(":", 1)[1])
                if server["hrr"] and cur["hrr_group"] is None:
                    cur["hrr_group"] = server["group"]
                    cur["_await_second"] = True
            if not server["hrr"]:
                cur["server"] = server
    for conn in conns:
        conn.pop("_await_second", None)
        conn.pop("_random", None)
        server = conn.get("server")
        if server and server["version"] is None:
            server["version"] = server.pop("legacy", None)
        elif server:
            server.pop("legacy", None)
        if conn.pop("_tls12_kx", False) and server:
            server["tls12_key_exchange"] = True
    return conns


def trim_trace(text: str) -> str:
    """The trace without key material, random dumps and certificate details."""
    kept, skipping = [], False
    for line in text.splitlines(True):
        marker = line.strip()
        if marker == DETAILS_START:
            skipping = True
        elif skipping and marker == DETAILS_END:
            skipping = False
        elif not skipping and not HEX_LINE.match(line):
            kept.append(line)
    return "".join(kept)


# --- one run, judged ---------------------------------------------------------


def _agreed(hellos: list[dict], key: str) -> list:
    """One hello field as every connection of the run offered it; connections that
    differ give one entry each, which no class's exact hello can equal."""
    values = [conn["hello"][key] for conn in hellos]
    if all(value == values[0] for value in values[1:]):
        return values[0] if values else []
    return ["connection %d [%s]" % (number, ",".join(value) or "none")
            for number, value in enumerate(values, 1)]


def observe(conns: list[dict], exit_code: int | None) -> dict:
    """What a run did, from the listener's side first: each hello field holds
    for every connection the run opened, not only the first."""
    hellos = [c for c in conns if c["hello"]["length"]]
    done = [c for c in hellos if c["completed"]]
    first = hellos[0] if hellos else None
    server = (done[0] if done else first or {}).get("server") or {}
    return {
        "hello": bool(hellos),
        "completed": bool(done),
        "exit_code": exit_code,
        "offered_versions": _agreed(hellos, "versions"),
        "offered_groups": _agreed(hellos, "groups"),
        "key_shares": _agreed(hellos, "key_shares"),
        "suites13": _agreed(hellos, "suites13"),
        "hrr_group": first["hrr_group"] if first else None,
        "group": server.get("group"),
        "suite": server.get("suite"),
        "version": server.get("version"),
        "groups_of_completed": sorted({c["server"]["group"] for c in done
                                       if c.get("server") and c["server"].get("group")}),
    }


def _retry_reason(expected, seen: str | None) -> str:
    if expected is False:
        return "a HelloRetryRequest asked for %s, expected none" % seen
    if seen is None:
        return "no HelloRetryRequest, expected one asking for %s" % expected
    return "a HelloRetryRequest asked for %s, expected %s" % (seen, expected)


def judge(expected: Cell, seen: dict, timed_out: bool = False) -> tuple[str, str]:
    """("pass" | "fail" | "harness-error", reason) for one run."""
    if timed_out:
        return "harness-error", "the client timed out: neither a refusal nor a success"
    ok = expected.outcome == "ok"
    if not seen["hello"]:
        return "fail", "no ClientHello reached the listener" + ("" if ok else ", so nothing was refused")
    for attr, key, label in HELLO_FIELDS:
        want = getattr(expected, attr)
        if want is not None and tuple(seen[key]) != want:
            return "fail", "the ClientHello offered %s %s, the class offers exactly %s" % (
                label, ",".join(seen[key]) or "none", ",".join(want))
    if ok:
        if not seen["completed"]:
            return "fail", "refused, expected a completed handshake"
        if seen["exit_code"] != 0:
            return "fail", "the handshake completed but the client exited %s" % seen["exit_code"]
        if expected.group and seen["groups_of_completed"] != [expected.group]:
            return "fail", "negotiated %s, expected %s" % (
                ",".join(seen["groups_of_completed"]) or "no group", expected.group)
        if expected.suite and seen["suite"] != expected.suite:
            return "fail", "negotiated %s, expected %s" % (seen["suite"], expected.suite)
    else:
        if seen["completed"]:
            return "fail", "completed on %s, expected a refusal" % (seen["group"] or seen["version"])
        if expected.outcome == "refused13" and seen["offered_versions"] != ["TLS 1.3"]:
            return "fail", "refused, but the ClientHello offered %s, not TLS 1.3 alone" % (
                ",".join(seen["offered_versions"]) or "no supported_versions")
    if expected.hrr is not None and seen["hrr_group"] != (expected.hrr or None):
        return "fail", _retry_reason(expected.hrr, seen["hrr_group"])
    if not ok:
        return "pass", "refused"
    return "pass", "completed" + (" on %s" % expected.group if expected.group else "") + (
        " by HelloRetryRequest" if expected.hrr else "")


# --- cases file ----------------------------------------------------------------


@dataclass
class Case:
    """One client image under one profile."""

    id: str
    image: str
    profile: str
    klass: str
    argv_template: list
    digest: str = ""
    env: dict = field(default_factory=dict)
    user: str = ""
    shell: str = "/bin/sh"
    census: bool = True
    openssl_copies: list | None = None
    memory: str = "512m"


def _builtin(client: str, executable: str) -> list:
    """The one-line client each runtime offers, with {url}/{git_url}/{anchor}/{host}/{port}."""
    exe = executable or {"openssl": "openssl", "curl": "curl", "python": "python3",
                         "node": "node", "node-fetch": "node", "git": "git",
                         "php": "php"}[client]
    return {
        "openssl": ["/bin/sh", "-c",
                    'printf "GET /ok.txt HTTP/1.0\\r\\n\\r\\n" | %s s_client -quiet '
                    "-connect {host}:{port} -servername {host} -CAfile {anchor} "
                    "-verify_return_error" % shlex.quote(exe)],
        "curl": [exe, "-fsS", "--max-time", "20", "--cacert", "{anchor}", "{url}"],
        "python": [exe, "-c",
                   "import ssl,sys,urllib.request; c=ssl.create_default_context(cafile=sys.argv[2]); "
                   "urllib.request.urlopen(sys.argv[1], context=c, timeout=20).read()",
                   "{url}", "{anchor}"],
        "node": [exe, "-e",
                 "require('https').get(process.argv[1], {ca: require('fs').readFileSync(process.argv[2])}, "
                 "r => { r.resume(); r.on('end', () => process.exit(r.statusCode === 200 ? 0 : 1)); })"
                 ".on('error', e => { console.error(e.message); process.exit(1); })",
                 "{url}", "{anchor}"],
        "node-fetch": [exe, "-e",
                       "fetch(process.argv[1]).then(r => process.exit(r.ok ? 0 : 1), "
                       "e => { console.error(String(e.cause || e)); process.exit(1); })",
                       "{url}"],
        "git": [exe, "ls-remote", "{git_url}"],
        "php": [exe, "-r",
                "$c = curl_init($argv[1]); curl_setopt($c, CURLOPT_CAINFO, $argv[2]); "
                "curl_setopt($c, CURLOPT_RETURNTRANSFER, true); exit(curl_exec($c) === false ? 1 : 0);",
                "{url}", "{anchor}"],
    }[client]


BUILTIN_CLIENTS = ("openssl", "curl", "python", "node", "node-fetch", "git", "php")


def class_of(profile: str, declared: str) -> str:
    """The expectation class: declared, else the profile name's prefix."""
    if declared:
        if declared not in EXPECT:
            raise OperatorError("class %r is not one of %s" % (declared, ", ".join(EXPECT)))
        return declared
    for klass in EXPECT:
        if re.match(r"^%s-v\d+$" % re.escape(klass), profile):
            return klass
    raise OperatorError(
        "profile %r names no class (pq-strict-vN, pq-vendor-vN, pq-reach-vN); "
        "set `class:` on the case" % profile)


def load_cases(text: str, profiles_dir: Path) -> list[Case]:
    """The cases of a cases file, each checked before any container starts."""
    if yaml is None:
        raise OperatorError("PyYAML is required to read the cases file")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise OperatorError("the cases file is not YAML: %s" % exc) from exc
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise OperatorError("the cases file must be a mapping with `schema: 1`")
    raw = data.get("cases")
    if not isinstance(raw, list) or not raw:
        raise OperatorError("the cases file lists no case")
    cases, seen = [], set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise OperatorError("a case is not a mapping: %r" % (entry,))
        unknown = sorted(set(entry) - CASE_KEYS)
        if unknown:
            raise OperatorError("case %r: unknown key(s) %s" % (entry.get("id"), ", ".join(unknown)))
        cid = str(entry.get("id") or "")
        if not NAME.match(cid) or cid in seen:
            raise OperatorError("case id %r is missing, not [a-z0-9._-] or repeated" % cid)
        seen.add(cid)
        for key in ("image", "profile"):
            if not isinstance(entry.get(key), str) or not entry[key]:
                raise OperatorError("case %s: `%s` is required" % (cid, key))
        profile = entry["profile"]
        if not PROFILE_NAME.match(profile):
            raise OperatorError("case %s: profile %r is not a plain name" % (cid, profile))
        if not (profiles_dir / ("%s.cnf" % profile)).is_file():
            raise OperatorError("case %s: profile %s.cnf is not a file in %s" % (cid, profile, profiles_dir))
        client, command = entry.get("client"), entry.get("command")
        if bool(client) == bool(command):
            raise OperatorError("case %s: give exactly one of `client` or `command`" % cid)
        if client and client not in BUILTIN_CLIENTS:
            raise OperatorError("case %s: client %r is not one of %s" % (cid, client, ", ".join(BUILTIN_CLIENTS)))
        if command and not (isinstance(command, list) and all(isinstance(a, str) for a in command)):
            raise OperatorError("case %s: `command` must be a list of strings" % cid)
        env = entry.get("env") or {}
        if not isinstance(env, dict) or "OPENSSL_CONF" in env:
            raise OperatorError("case %s: `env` must be a mapping and must not set OPENSSL_CONF" % cid)
        digest = str(entry.get("digest") or "")
        if digest and not re.match(r"^sha256:[0-9a-f]{64}$", digest):
            raise OperatorError("case %s: digest %r is not sha256:<64 hex>" % (cid, digest))
        copies = entry.get("openssl_copies")
        if copies is not None and not (isinstance(copies, list) and all(isinstance(c, str) for c in copies)):
            raise OperatorError("case %s: `openssl_copies` must be a list of versions" % cid)
        cases.append(Case(
            id=cid, image=entry["image"], profile=profile,
            klass=class_of(profile, str(entry.get("class") or "")),
            argv_template=list(command) if command else _builtin(client, str(entry.get("executable") or "")),
            digest=digest, env={str(k): str(v) for k, v in env.items()},
            user=str(entry.get("user") or ""), shell=str(entry.get("shell") or "/bin/sh"),
            census=bool(entry.get("census", True)), openssl_copies=copies,
            memory=str(entry.get("memory") or "512m"),
        ))
    return cases


PLACEHOLDER = re.compile(r"\{(host|port|url|git_url|anchor)\}")


def render_argv(template: list, port: int, host: str = "localhost") -> list:
    """The client argv for one listener. Only the five placeholders are
    replaced, so a one-liner's own braces (JavaScript, PHP) pass through."""
    values = {"host": host, "port": str(port), "url": "https://%s:%d/ok.txt" % (host, port),
              "git_url": "https://%s:%d/repo.git" % (host, port), "anchor": ANCHOR_IN_CLIENT}
    return [PLACEHOLDER.sub(lambda m: values[m.group(1)], arg) for arg in template]


def case_env(case: Case, image_env: dict) -> dict:
    """The case's env, its NODE_OPTIONS after the image's own as the profile delivery
    merges them (a later flag wins in Node); `docker exec -e` would replace it."""
    env = dict(case.env)
    own = image_env.get("NODE_OPTIONS", "").strip()
    if own and "NODE_OPTIONS" in env and not set(own.split()) <= set(env["NODE_OPTIONS"].split()):
        env["NODE_OPTIONS"] = "%s %s" % (own, env["NODE_OPTIONS"])
    return env


def run_env(case: Case, conf: str, image_env: dict | None = None) -> dict:
    """The environment of every client run: the profile, the trust anchor, the case's own."""
    env = {name: ANCHOR_IN_CLIENT for name in (
        "SSL_CERT_FILE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO", "NODE_EXTRA_CA_CERTS",
        "REQUESTS_CA_BUNDLE")}
    env.update(case_env(case, image_env or {}))
    env["OPENSSL_CONF"] = conf
    return env


# --- library census ------------------------------------------------------------

OSSL = re.compile(rb"OpenSSL (\d+\.\d+\.\d+[a-z]?)")
LIB = re.compile(r"(^|/)lib(ssl|crypto)[^/]*\.so[^/]*$")
STATIC_FLOOR = 2 * 1024 * 1024  # below this an ELF cannot carry a TLS library
CHUNK = 8 * 1024 * 1024
OVERLAP = 64  # longer than any marker, so one split across chunks is still seen


def _version_tuple(version: str) -> tuple:
    return tuple(int(part) for part in re.findall(r"\d+", version)[:3])


def census_scan(members) -> list[dict]:
    """Every file carrying a TLS library, classified copy, user or header (the
    rule is in docs/INCLUDE-CONTRACT.md, tls-client-profile-smoke), from
    (path, size, reader) triples."""
    found = []
    for path, size, read in members:
        head = read(4)
        is_lib = bool(LIB.search(path))
        if head != b"\x7fELF" and not is_lib:
            continue
        found_versions, boring, tail = set(), False, head
        while True:
            chunk = read(CHUNK)
            data = tail + chunk
            found_versions.update(m.group(1).decode() for m in OSSL.finditer(data))
            boring = boring or b"BoringSSL" in data
            if not chunk:
                break
            tail = data[-OVERLAP:]
        versions = sorted(found_versions, key=_version_tuple)
        if versions or boring or is_lib:
            found.append({"path": path, "size": size, "lib": is_lib, "versions": versions,
                          "boringssl": boring})
    system = {v for rec in found if rec["lib"] and "crypto" in rec["path"] for v in rec["versions"]}
    copies = []
    for rec in found:
        if rec["lib"] and rec["versions"]:
            kind = "copy"
        elif rec["versions"] and set(rec["versions"]) <= system:
            kind = "user"
        elif rec["size"] > STATIC_FLOOR and (rec["versions"] or rec["boringssl"]):
            kind = "copy"
        elif rec["versions"]:
            kind = "header"
        else:
            continue
        copies.append({**rec, "kind": kind,
                       "version": rec["versions"][-1] if rec["versions"] else "BoringSSL"})
    return sorted(copies, key=lambda c: c["path"])


def tar_members(stream):
    """(path, size, reader) for each regular file of a tar stream."""
    with tarfile.open(fileobj=stream, mode="r|") as bundle:
        for member in bundle:
            if not member.isfile():
                continue
            handle = bundle.extractfile(member)
            yield "/" + member.name.removeprefix("./").lstrip("/"), member.size, handle.read


def census_verdict(copies: list[dict], declared: list | None) -> tuple[str, str]:
    """Compare the OpenSSL copies found with the case's `openssl_copies`."""
    found = sorted({c["version"] for c in copies if c["kind"] == "copy" and c["version"] != "BoringSSL"},
                   key=_version_tuple)
    if declared is None:
        return "pass", "found %s (no openssl_copies declared)" % (", ".join(found) or "none")
    if sorted(set(declared), key=_version_tuple) != found:
        return "fail", "found %s, the case declares %s" % (", ".join(found) or "none",
                                                           ", ".join(declared) or "none")
    return "pass", "found %s, as declared" % (", ".join(found) or "none")


# --- docker --------------------------------------------------------------------


def docker(*args: str, check: bool = True, timeout: int = 900, stdin=None) -> subprocess.CompletedProcess:
    proc = subprocess.run(["docker", *args], capture_output=True, timeout=timeout, input=stdin)
    if check and proc.returncode != 0:
        raise OperatorError("docker %s failed: %s" % (" ".join(args[:2]), proc.stderr.decode(errors="replace").strip()))
    return proc


def wait_for_docker(attempts: int = 30) -> None:
    for _ in range(attempts):
        if docker("info", check=False, timeout=30).returncode == 0:
            return
        time.sleep(2)
    raise OperatorError("the docker daemon did not become ready")


def stage_tree(stage: Path, profiles_dir: Path, anchor: Path) -> dict:
    """The directory `docker cp` puts at /etc/weisssrv, and each profile's sha512.
    Rebuilt from nothing, so a file from an earlier run cannot travel."""
    shutil.rmtree(stage / "weisssrv", ignore_errors=True)
    tls = stage / "weisssrv" / "tls"
    smoke = stage / "weisssrv" / "tls-smoke"
    tls.mkdir(parents=True, exist_ok=True)
    smoke.mkdir(parents=True, exist_ok=True)
    sums = {}
    for source in sorted(profiles_dir.glob("*.cnf")):
        data = source.read_bytes()
        (tls / source.name).write_bytes(data)
        sums[source.name] = hashlib.sha512(data).hexdigest()
    (smoke / "anchor.pem").write_bytes(anchor.read_bytes())
    for path in [stage / "weisssrv", tls, smoke, *tls.iterdir(), *smoke.iterdir()]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    return sums


def copied_sums(container: str) -> dict:
    """sha512 of each profile as the container holds it (a copy needs its own check)."""
    proc = docker("cp", "%s:%s/." % (container, PROFILE_MOUNT), "-")
    sums = {}
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as bundle:
        for member in bundle:
            if member.isfile() and member.name.endswith(".cnf"):
                sums[Path(member.name).name] = hashlib.sha512(bundle.extractfile(member).read()).hexdigest()
    return sums


def repo_digests(image: str) -> list[str]:
    out = docker("image", "inspect", "--format", "{{json .RepoDigests}}", image).stdout
    return [ref.split("@", 1)[1] for ref in json.loads(out or b"[]") if "@" in ref]


def image_env(image: str) -> dict:
    """The image's own Config.Env, name to value."""
    out = docker("image", "inspect", "--format", "{{json .Config.Env}}", image).stdout
    return dict(item.split("=", 1) for item in json.loads(out or b"null") or [] if "=" in item)


def read_slice(trace: Path, start: int) -> str:
    with trace.open("rb") as handle:
        handle.seek(start)
        return handle.read().decode(errors="replace")


def run_case(case: Case, state: dict, stage: Path, sums: dict, network: str, pull: str,
             evidence: Path, prefix: str = CLIENT_PREFIX) -> dict:
    """Every run of one case, judged, plus its census and digest check."""
    report = {"id": case.id, "image": case.image, "profile": case.profile, "class": case.klass,
              "runs": [], "checks": []}
    present = docker("image", "inspect", case.image, check=False).returncode == 0
    if pull == "always" or (pull == "missing" and not present):
        docker("pull", "--quiet", case.image)
    if case.digest:
        found = repo_digests(case.image)
        ok = case.digest in found
        report["checks"].append({"check": "digest", "verdict": "pass" if ok else "fail",
                                 "reason": "pulled %s, expected %s" % (",".join(found) or "no repo digest", case.digest)})
        if not ok:
            return report
    own = image_env(case.image)
    report["env"] = case_env(case, own)
    name = prefix + case.id
    docker("rm", "-f", name, check=False)
    create = ["create", "--name", name, "--network", network, "--memory", case.memory,
              "--entrypoint", case.shell]
    if case.user:
        create += ["--user", case.user]
    create += [case.image, "-c", "trap 'exit 0' TERM; while :; do sleep 3600 & wait; done"]
    docker(*create)
    try:
        docker("cp", str(stage / "weisssrv"), "%s:/etc/" % name)
        docker("start", name)
        got = copied_sums(name)
        report["checks"].append({
            "check": "profile copy", "verdict": "pass" if got == sums else "fail",
            "reason": "sha512 of every copied profile equals the source" if got == sums
            else "copied profiles differ from the source: %s" % sorted(set(got.items()) ^ set(sums.items()))})
        conf = "%s/%s.cnf" % (PROFILE_MOUNT, case.profile)
        missing = "%s/%s.selftest-absent.cnf" % (PROFILE_MOUNT, case.profile)
        plan = [("profile", conf, EXPECT[case.klass]), ("selftest-missing", missing, SELFTEST)]
        for kind, path, table in plan:
            for listener in NAMES:
                if listener in table:
                    report["runs"].append(one_run(case, name, state, listener, kind, path,
                                                  table[listener], evidence, own))
        if case.census:
            export = subprocess.Popen(["docker", "export", name], stdout=subprocess.PIPE)
            try:
                copies = census_scan(tar_members(export.stdout))
            finally:
                export.stdout.close()
                export.wait()
            verdict, reason = census_verdict(copies, case.openssl_copies)
            report["census"] = copies
            report["checks"].append({"check": "census", "verdict": verdict, "reason": reason})
    finally:
        docker("rm", "-f", name, check=False)
    return report


def one_run(case: Case, container: str, state: dict, listener: str, kind: str, conf: str,
            expected: Cell, evidence: Path, own_env: dict | None = None) -> dict:
    info = state["listeners"][listener]
    trace = Path(info["trace"])
    start = trace.stat().st_size
    argv = render_argv(case.argv_template, info["port"])
    cmd = ["exec"]
    for key, value in sorted(run_env(case, conf, own_env).items()):
        cmd += ["-e", "%s=%s" % (key, value)]
    if case.user:
        cmd += ["--user", case.user]
    cmd += [container, *argv]
    timed_out, exit_code, output = False, None, ""
    try:
        proc = docker(*cmd, check=False, timeout=RUN_TIMEOUT_SECONDS)
        exit_code = proc.returncode
        output = (proc.stdout + proc.stderr).decode(errors="replace")[-2000:]
    except subprocess.TimeoutExpired:
        timed_out = True
        # Killing the CLI leaves the client running in the container; a restart
        # ends every process there, so it cannot reach a later run's listener.
        docker("restart", "--timeout", "0", container)
    time.sleep(0.3)  # the listener flushes its trace after the client has gone
    text = read_slice(trace, start)
    seen = observe(parse_trace(text), exit_code)
    verdict, reason = judge(expected, seen, timed_out)
    saved = evidence / ("%s.%s.%s.trace" % (case.id, kind, listener))
    saved.write_text(trim_trace(text))
    return {"listener": listener, "kind": kind, "expected": asdict(expected), "verdict": verdict,
            "reason": reason, "observed": seen, "client_output": output, "trace": str(saved)}


# --- listeners -----------------------------------------------------------------


def openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True)


def make_pki(pki: Path) -> None:
    """A throwaway P-384 anchor, a P-384 leaf, an RSA-4096 leaf and ffdhe3072 parameters."""
    pki.mkdir(parents=True, exist_ok=True)
    old = os.umask(0o077)
    try:
        san = "subjectAltName=DNS:localhost,IP:127.0.0.1"
        openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:secp384r1",
                "-sha384", "-nodes", "-days", "2", "-keyout", str(pki / "ca.key"),
                "-out", str(pki / "ca.crt"), "-subj", "/CN=tls-probe throwaway test anchor",
                "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        for name, key in (("leaf", ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:secp384r1"]),
                          ("rsa", ["-newkey", "rsa:4096"])):
            openssl("req", *key, "-nodes", "-keyout", str(pki / ("%s.key" % name)),
                    "-out", str(pki / ("%s.csr" % name)), "-subj", "/CN=localhost")
            (pki / ("%s.ext" % name)).write_text(
                "%s\nbasicConstraints=critical,CA:FALSE\nextendedKeyUsage=serverAuth\n" % san)
            openssl("x509", "-req", "-in", str(pki / ("%s.csr" % name)), "-CA", str(pki / "ca.crt"),
                    "-CAkey", str(pki / "ca.key"), "-CAcreateserial", "-days", "2", "-sha384",
                    "-extfile", str(pki / ("%s.ext" % name)), "-out", str(pki / ("%s.crt" % name)))
        openssl("genpkey", "-genparam", "-algorithm", "DH", "-pkeyopt", "group:ffdhe3072",
                "-out", str(pki / "ffdhe3072.pem"))
    finally:
        os.umask(old)
    (pki / "ca.crt").chmod(0o644)


def make_www(www: Path) -> None:
    """ok.txt, and a bare repository served over git's dumb protocol."""
    www.mkdir(parents=True, exist_ok=True)
    (www / "ok.txt").write_text("tls-probe ok\n")
    source = www.parent / "repo-src"
    env = dict(os.environ, GIT_AUTHOR_NAME="tls-probe", GIT_AUTHOR_EMAIL="tls-probe@example.invalid",
               GIT_COMMITTER_NAME="tls-probe", GIT_COMMITTER_EMAIL="tls-probe@example.invalid",
               GIT_AUTHOR_DATE="2026-01-01T00:00:00Z", GIT_COMMITTER_DATE="2026-01-01T00:00:00Z")
    for args in (["init", "-q", "-b", "main", str(source)],
                 ["-C", str(source), "commit", "-q", "--allow-empty", "-m", "tls-probe"],
                 ["clone", "-q", "--bare", str(source), str(www / "repo.git")],
                 ["-C", str(www / "repo.git"), "update-server-info"]):
        subprocess.run(["git", *args], check=True, capture_output=True, env=env)
    # s_server -WWW takes the query as part of the file name, so git's smart
    # probe finds the dumb refs under this name and falls back to dumb HTTP.
    refs = www / "repo.git" / "info" / "refs"
    (refs.parent / "refs?service=git-upload-pack").write_bytes(refs.read_bytes())


def start_listeners(workdir: Path, base_port: int) -> dict:
    """Start the six listeners; return the state `smoke` reads. Each s_server runs
    from the content directory, so every path is made absolute first."""
    workdir = workdir.resolve()
    pki, www, traces = workdir / "pki", workdir / "www", workdir / "traces"
    make_pki(pki)
    make_www(www)
    traces.mkdir(parents=True, exist_ok=True)
    state = {"base_port": base_port, "anchor": str(pki / "ca.crt"), "listeners": {}}
    for listener in LISTENERS:
        port = base_port + listener.offset
        cert = "rsa" if listener.rsa else "leaf"
        trace = traces / ("%s.trace" % listener.name)
        argv = ["stdbuf", "-o0", "-e0", "openssl", "s_server", "-accept", str(port), "-WWW",
                "-cert", str(pki / ("%s.crt" % cert)), "-key", str(pki / ("%s.key" % cert)),
                "-cert_chain", str(pki / "ca.crt"), "-trace", "-no_cache", "-num_tickets", "0",
                *listener.args]
        if listener.rsa:
            argv += ["-dhparam", str(pki / "ffdhe3072.pem")]
        with trace.open("wb") as out:
            proc = subprocess.Popen(argv, cwd=www, stdout=out, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
        state["listeners"][listener.name] = {"port": port, "trace": str(trace), "pid": proc.pid,
                                             "meaning": listener.meaning}
    deadline = time.monotonic() + 60
    for name, info in state["listeners"].items():
        while b"ACCEPT" not in Path(info["trace"]).read_bytes():
            if time.monotonic() > deadline:
                raise OperatorError("listener %s did not start: %s" % (
                    name, Path(info["trace"]).read_text(errors="replace")[-500:]))
            time.sleep(0.2)
    (workdir / "listeners.json").write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    return state


# --- commands ------------------------------------------------------------------


def summary_lines(report: dict) -> list[str]:
    lines = []
    for case in report["cases"]:
        cells = " ".join("%s%s=%s" % ("*" if r["kind"] != "profile" else "", r["listener"],
                                      "ok" if r["verdict"] == "pass" else r["verdict"].upper())
                         for r in case["runs"])
        checks = " ".join("%s=%s" % (c["check"].replace(" ", "-"), c["verdict"]) for c in case["checks"])
        lines.append("%-24s %-16s %s  %s" % (case["id"], case["profile"], cells, checks))
        for item in case["runs"] + case["checks"]:
            if item["verdict"] != "pass":
                where = item.get("listener", item.get("check"))
                lines.append("    %s: %s" % (where, item["reason"]))
    return lines


def cmd_listen(args) -> int:
    state = start_listeners(Path(args.workdir), args.base_port)
    for name, info in state["listeners"].items():
        print("listener %s on %d: %s" % (name, info["port"], info["meaning"]))
    return 0


def cmd_smoke(args) -> int:
    workdir = Path(args.workdir).resolve()
    state = json.loads((workdir / "listeners.json").read_text())
    profiles_dir = Path(args.profiles)
    if not profiles_dir.is_dir():
        raise OperatorError("profile directory %s does not exist" % profiles_dir)
    cases = load_cases(Path(args.cases).read_text(), profiles_dir)
    if args.only is not None:
        unknown = sorted(set(args.only) - {case.id for case in cases})
        if unknown or not args.only:
            raise OperatorError("--only takes case ids of the cases file%s" % (
                "; unknown: " + ", ".join(unknown) if unknown else ""))
        cases = [case for case in cases if case.id in args.only]
    wait_for_docker()
    stage = workdir / "stage"
    sums = stage_tree(stage, profiles_dir, Path(state["anchor"]))
    evidence = workdir / "runs"
    evidence.mkdir(parents=True, exist_ok=True)
    report = {"schema": 1, "listeners": {n: {"port": i["port"], "meaning": i["meaning"]}
                                          for n, i in state["listeners"].items()},
              "cases": [run_case(case, state, stage, sums, args.network, args.pull, evidence,
                                 args.name_prefix) for case in cases]}
    verdicts = [item["verdict"] for case in report["cases"] for item in case["runs"] + case["checks"]]
    report["result"] = ("harness-error" if "harness-error" in verdicts
                        else "fail" if "fail" in verdicts else "pass")
    Path(args.report).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print("\n".join(summary_lines(report)))
    print("result: %s (%d case(s); * marks the missing-file self-test)" % (report["result"], len(cases)))
    return {"pass": 0, "fail": 1}.get(report["result"], 2)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    listen = sub.add_parser("listen", help="start the six listeners and return once they accept")
    listen.add_argument("--workdir", required=True)
    listen.add_argument("--base-port", type=int, default=4431)
    smoke = sub.add_parser("smoke", help="run every case against the listeners")
    smoke.add_argument("--workdir", required=True)
    smoke.add_argument("--cases", required=True)
    smoke.add_argument("--profiles", required=True)
    smoke.add_argument("--report", required=True)
    smoke.add_argument("--network", default="host",
                       help="client network: host in a CI job pod, container:<name> elsewhere")
    smoke.add_argument("--pull", choices=("missing", "always", "never"), default="missing")
    smoke.add_argument("--only", nargs="*", help="run these case ids only")
    smoke.add_argument("--name-prefix", default=CLIENT_PREFIX,
                       help="prefix of the client container names")
    return parser


def main(argv: list | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return cmd_listen(args) if args.command == "listen" else cmd_smoke(args)
    except (OperatorError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
