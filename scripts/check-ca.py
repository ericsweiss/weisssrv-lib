#!/usr/bin/env python3
"""Check a private CA's list and certificates against the CA profiles.

By default the repository tree; with --secrets, the list-owned Secrets on stdin.
Profiles, list format and exit codes: docs/SCRIPTS.md.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import calendar
import dataclasses
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML required: pip install pyyaml", file=sys.stderr)
    raise SystemExit(2) from None

LABEL = "pki.weisssrv.io/id"
SLH_DSA = "SLH-DSA-SHAKE-256s"
ML_DSA = "ML-DSA-87"
MIN_OPENSSL = (3, 5)
ROOT_MAX_MONTHS = 15 * 12
ISSUING_MAX_MONTHS = 30
# The longest leaf lifetime by who holds the key: a cluster Secret, a host (relay, VM leg),
# a host's management console, or a third party (a client key it presents to us).
CLASS_MAX_DAYS = {"cluster": 90, "node": 90, "console": 180, "third-party": 365}
# A session backdates notBefore by an hour, so a slow client clock accepts a fresh leaf.
LEAF_BACKDATE = timedelta(hours=1)
ISSUER_MARGIN = timedelta(days=30)
# A random 128-bit serial is shorter than 15 bytes 1 time in 65,536.
MIN_SERIAL_BYTES = 15
DATE_FORMAT = "%Y-%m-%d %H:%M:%SZ"
CA_SIGN = ("Certificate Sign", "CRL Sign")
SERVER_AUTH = "TLS Web Server Authentication"
CLIENT_AUTH = "TLS Web Client Authentication"
CA_EXTENSIONS = frozenset({"X509v3 Basic Constraints", "X509v3 Key Usage",
                           "X509v3 Name Constraints", "X509v3 Subject Key Identifier",
                           "X509v3 Authority Key Identifier"})
LEAF_EXTENSIONS = frozenset({"X509v3 Basic Constraints", "X509v3 Key Usage",
                             "X509v3 Extended Key Usage", "X509v3 Subject Alternative Name",
                             "X509v3 Subject Key Identifier", "X509v3 Authority Key Identifier"})
PEM_CERT = re.compile(rb"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.S)
# A body never runs past five dashes: a block cut before its END line, with a whole one after
# it, is one certificate to OpenSSL and the other to a decoder that skips the cut one.
PEM_BLOCK = re.compile(rb"-----BEGIN ([^-\r\n]*)-----(?:(?!-----).)*-----END \1-----", re.S)
CERT_BEGIN = b"-----BEGIN CERTIFICATE-----"
PEM_BEGIN = re.compile(rb"-----BEGIN ([^-\r\n]*)-----")
PRIVATE_LABEL = re.compile(rb"[A-Z0-9 ]*PRIVATE KEY")
PEM_KEY_MARK = re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
PEM_PUBLIC = re.compile(r"-----BEGIN PUBLIC KEY-----.+?-----END PUBLIC KEY-----", re.S)
# What a scanned tree may hold besides its text: certificates, requests and public keys.
# OpenSSL also loads TRUSTED and X509 CERTIFICATE blocks as CA file entries.
SCAN_LABELS = frozenset({b"CERTIFICATE", b"CERTIFICATE REQUEST", b"NEW CERTIFICATE REQUEST",
                         b"PUBLIC KEY"})
B64_RUN = re.compile(rb"[A-Za-z0-9+/]{24,}")
B64_WRAP = re.compile(rb"(?<=[A-Za-z0-9+/])[ \t]*\r?\n[ \t]*(?=[A-Za-z0-9+/])")
# `verify` errors that mean OpenSSL found no path to a listed CA at all.
NO_PATH_ERRORS = frozenset({2, 18, 19, 20, 21})
BINARY = ("a binary file, which these checks cannot read (DER, PKCS#12 or other); the "
          "scanned tree holds text only")
LINK = "a symbolic link, which these checks never follow (what it names may lie outside the tree)"
ID_RE = re.compile(r"[a-z0-9]([a-z0-9.-]{0,61}[a-z0-9])?")
SECRET_RE = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?/[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")
DNS_RE = re.compile(r"\.?[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*")
REMEDY = """
Never delete a list-owned Secret to clear this: its consumer keeps the mounted copy
until the next pod start and then fails. Read what each consumer serves first,
then place a fresh key and certificate at a signing session, or correct the list.
""".strip()


@dataclasses.dataclass(frozen=True)
class Profile:
    key: str
    signature: str
    basic: str
    key_usage: tuple
    eku: tuple
    name_constraints: bool
    extensions: frozenset


PROFILES = {
    "root": Profile(SLH_DSA, SLH_DSA, "CA:TRUE", CA_SIGN, (), True, CA_EXTENSIONS),
    "issuing": Profile(ML_DSA, SLH_DSA, "CA:TRUE, pathlen:0", CA_SIGN,
                       (SERVER_AUTH, CLIENT_AUTH), True,
                       CA_EXTENSIONS | {"X509v3 Extended Key Usage"}),
    "server": Profile(ML_DSA, ML_DSA, "CA:FALSE", ("Digital Signature",), (SERVER_AUTH,), False,
                      LEAF_EXTENSIONS),
    "client": Profile(ML_DSA, ML_DSA, "CA:FALSE", ("Digital Signature",), (CLIENT_AUTH,), False,
                      LEAF_EXTENSIONS),
}
PURPOSE = {"server": "sslserver", "client": "sslclient"}


class ListError(Exception):
    """The list, or a file it names, cannot be inspected: exit 2."""


class CertError(ValueError):
    """OpenSSL cannot read a certificate."""


@dataclasses.dataclass
class Cert:
    subject: str
    issuer: str
    serial: str
    not_before: datetime
    not_after: datetime
    key_algorithm: str
    signature_algorithm: str
    extensions: dict
    sha512: str
    public_key: str
    pem: bytes
    extension_names: tuple = ()


@dataclasses.dataclass
class CaList:
    path: Path
    repo_root: Path
    rows: dict
    sections: dict
    known_answer_keys: list


# --- OpenSSL ------------------------------------------------------------------------------


def run_openssl(openssl: str, args: list, data: bytes = b"") -> subprocess.CompletedProcess:
    # Always a closed stdin: OpenSSL must never wait on a terminal for a passphrase.
    return subprocess.run([openssl, *args], input=data, capture_output=True, check=False)


def openssl_problem(openssl: str) -> str:
    """Why this OpenSSL cannot check ML-DSA and SLH-DSA certificates, or ""."""
    try:
        out = run_openssl(openssl, ["version"]).stdout.decode(errors="replace").strip()
    except OSError as exc:
        out = str(exc)
    found = re.match(r"OpenSSL (\d+)\.(\d+)\.", out)
    if found and (int(found[1]), int(found[2])) >= MIN_OPENSSL:
        return ""
    return ("check-ca.py needs OpenSSL 3.5 or later for ML-DSA and SLH-DSA; `%s version` "
            "gave: %s" % (openssl, out or "nothing"))


def _first_error(proc: subprocess.CompletedProcess) -> str:
    lines = (proc.stdout + proc.stderr).decode(errors="replace").splitlines()
    picked = [ln for ln in lines if ln.startswith("error ")] or [ln for ln in lines if ln.strip()]
    return picked[0].strip() if picked else "exit %d" % proc.returncode


def _key_label(text: str) -> str:
    found = re.search(r"Public Key Algorithm: (\S+)", text)
    name = found[1] if found else "unknown"
    bits = re.search(r"Public-Key: \((\d+) bit\)", text)
    if name == "id-ecPublicKey":
        curve = re.search(r"NIST CURVE: (\S+)", text) or re.search(r"ASN1 OID: (\S+)", text)
        return "ECDSA %s" % (curve[1] if curve else "unknown curve")
    if name in ("rsaEncryption", "rsassaPss"):
        return "%s-%s" % ("RSA" if name == "rsaEncryption" else "RSA-PSS",
                          bits[1] if bits else "?")
    return name


def _parse_fields(text: str) -> dict:
    return dict(line.partition("=")[::2] for line in text.splitlines() if "=" in line)


def _parse_extensions(text: str) -> tuple[dict, tuple]:
    """Every extension `x509 -text` prints, known to OpenSSL or not: the X509v3 ones by name
    with their criticality and value lines, and every heading in order."""
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.strip() == "X509v3 extensions:"), None)
    extensions: dict = {}
    names = []
    current = None
    # Headings sit at 12 spaces, values deeper; a crafted value can add a heading, never hide one.
    for line in lines[start + 1:] if start is not None else []:
        if re.match(r" {12}\S", line):
            name = re.sub(r":( critical)?\s*$", "", line.strip())
            names.append(name)
            current = name[len("X509v3 "):] if name.startswith("X509v3 ") else None
            if current:
                extensions[current] = {"critical": line.rstrip().endswith(": critical"),
                                       "values": []}
        elif current and line.startswith(" " * 13):
            extensions[current]["values"].append(line.strip())
    return extensions, tuple(names)


def parse_certificate(openssl: str, pem: bytes) -> Cert:
    """One OpenSSL call; it prints its options in the order they are given."""
    proc = run_openssl(openssl, ["x509", "-noout", "-subject", "-issuer", "-serial", "-dates",
                                 "-nameopt", "RFC2253", "-dateopt", "iso_8601", "-pubkey",
                                 "-text", "-certopt", "no_header,no_version,no_serial,"
                                 "no_validity,no_subject,no_issuer,no_sigdump,no_aux"], pem)
    if proc.returncode != 0:
        raise CertError("OpenSSL cannot read the certificate (%s)" % _first_error(proc))
    out = proc.stdout.decode(errors="replace")
    public = PEM_PUBLIC.search(out)
    if not public:
        raise CertError("OpenSSL printed no public key")
    fields = _parse_fields(out[:public.start()])
    body = out[public.end():]
    extensions, extension_names = _parse_extensions(body)
    signature = re.search(r"Signature Algorithm: (\S+)", body)
    try:
        not_before = datetime.strptime(fields["notBefore"], DATE_FORMAT)
        not_after = datetime.strptime(fields["notAfter"], DATE_FORMAT)
    except (KeyError, ValueError) as exc:
        raise CertError("OpenSSL printed no readable validity dates (%s)" % exc) from None
    # PEM is base64 of the DER, so the fingerprint needs no parser.
    der = base64.b64decode(b"".join(pem.strip().splitlines()[1:-1]))
    return Cert(subject=fields.get("subject", ""), issuer=fields.get("issuer", ""),
                serial=fields.get("serial", ""), not_before=not_before, not_after=not_after,
                key_algorithm=_key_label(body),
                signature_algorithm=signature[1] if signature else "unknown",
                extensions=extensions, sha512=hashlib.sha512(der).hexdigest(),
                public_key=public.group(0), pem=pem, extension_names=extension_names)


def parse_certificates(openssl: str, text: str | bytes) -> list:
    data = text.encode() if isinstance(text, str) else text
    blocks = PEM_CERT.findall(data)
    if data.count(CERT_BEGIN) != len(blocks):
        raise CertError("a CERTIFICATE block without its END line, which no check can read")
    return [parse_certificate(openssl, block + b"\n") for block in blocks]


def public_key_of(openssl: str, key_pem: bytes) -> str:
    """The public half of a private key, or "" when OpenSSL cannot read it."""
    proc = run_openssl(openssl, ["pkey", "-pubout", "-passin", "pass:"], key_pem)
    return proc.stdout.decode().strip() if proc.returncode == 0 else ""


def key_algorithm_of(openssl: str, key_pem: bytes) -> str:
    """The algorithm `pkey -text` names in its first line, or ""."""
    proc = run_openssl(openssl, ["pkey", "-noout", "-text", "-passin", "pass:"], key_pem)
    found = re.match(r"(\S+) Private-Key:", proc.stdout.decode(errors="replace"))
    return found[1] if proc.returncode == 0 and found else ""


def is_seed_only(openssl: str, key_pem: bytes) -> bool:
    """The key as stored equals OpenSSL's seed-only encoding of it: no expanded key beside it."""
    proc = run_openssl(openssl, ["pkey", "-provparam", "ml-dsa.output_formats=seed-only",
                                 "-outform", "DER", "-passin", "pass:"], key_pem)
    try:
        stored = base64.b64decode(b"".join(key_pem.strip().splitlines()[1:-1]), validate=True)
    except binascii.Error:
        return False
    return proc.returncode == 0 and proc.stdout == stored


def verify(openssl: str, cert: Cert, anchors: list, untrusted: list, purpose: str = "",
           partial: bool = False, strict: bool = True, check_anchor: bool = True) -> str:
    """"" when the chain verifies, else OpenSSL's first error. The clock is never read."""
    with tempfile.TemporaryDirectory() as tmp:
        ca_file = Path(tmp, "anchors.pem")
        ca_file.write_bytes(b"".join(c.pem for c in anchors))
        args = ["verify", "-no_check_time", "-CAfile", str(ca_file)]
        if strict:
            args.append("-x509_strict")
        # OpenSSL trusts a CAfile entry as it stands unless told to check its own signature.
        if check_anchor:
            args.append("-check_ss_sig")
        # Only for an anchor that is not self-signed: it would also accept a broken root.
        if partial:
            args.append("-partial_chain")
        if untrusted:
            Path(tmp, "untrusted.pem").write_bytes(b"".join(c.pem for c in untrusted))
            args += ["-untrusted", str(Path(tmp, "untrusted.pem"))]
        if purpose:
            args += ["-purpose", purpose]
        Path(tmp, "cert.pem").write_bytes(cert.pem)
        proc = run_openssl(openssl, args + [str(Path(tmp, "cert.pem"))])
    return "" if proc.returncode == 0 else _first_error(proc)


def chain_to_listed(openssl: str, cert: Cert, cas: list, pool: list) -> str | None:
    """None when OpenSSL finds no path from cert to a listed CA; "" when a client trusting
    them accepts it; else OpenSSL's first error on a path it did build."""
    if not cas:
        return None
    # What a client accepts: no strict mode, no check of its anchor's own signature.
    error = verify(openssl, cert, cas, pool, partial=True, strict=False, check_anchor=False)
    found = re.match(r"error (\d+) ", error)
    return None if found and int(found[1]) in NO_PATH_ERRORS else error


# --- names --------------------------------------------------------------------------------


def _mask_prefix(mask: str) -> int:
    value = int(ipaddress.ip_address(mask))
    width = 32 if "." in mask else 128
    prefix = bin(value).count("1")
    if value != ((1 << width) - 1) ^ ((1 << (width - prefix)) - 1):
        raise ValueError("netmask %s is not contiguous" % mask)
    return prefix


def parse_general_name(text: str, network: bool = False) -> tuple:
    """("DNS", name) or ("IP", address or network) from OpenSSL's printed form."""
    kind, _, value = text.partition(":")
    kind = "IP" if kind in ("IP", "IP Address") else kind
    if kind == "DNS":
        return "DNS", value.lower().rstrip(".")
    if kind == "IP" and network:
        address, _, mask = value.rpartition("/")
        net = ipaddress.ip_network("%s/%d" % (address, _mask_prefix(mask)))
        return "IP", str(net)
    if kind == "IP":
        return "IP", str(ipaddress.ip_address(value))
    return kind, value


def dns_within(name: str, base: str) -> bool:
    if base.startswith("."):
        return name.endswith(base)
    return name == base or name.endswith("." + base)


def _name_allowed(kind: str, value: str, nc: dict) -> bool:
    """RFC 5280: a type with no permitted subtree is unconstrained, apart from exclusions."""
    if kind == "DNS":
        permitted = nc["permitted_dns"]
        allowed = not permitted or any(dns_within(value, b) for b in permitted)
        return allowed and not any(dns_within(value, b) for b in nc["excluded_dns"])
    address = ipaddress.ip_address(value)
    nets = [ipaddress.ip_network(n) for n in nc["permitted_ip"]]
    excluded = [ipaddress.ip_network(n) for n in nc["excluded_ip"]]
    if any(address in n for n in excluded if n.version == address.version):
        return False
    return not nets or any(address in n for n in nets if n.version == address.version)


def _describe(items) -> str:
    return " and ".join("%s %s" % pair for pair in sorted(items))


def _set_difference(prefix: str, cert_side: set, list_side: set) -> str:
    parts = []
    if cert_side - list_side:
        parts.append("certificate %s %s" % (prefix, _describe(cert_side - list_side)))
    if list_side - cert_side:
        parts.append("list %s %s" % (prefix, _describe(list_side - cert_side)))
    return ", ".join(parts)


# --- the list -----------------------------------------------------------------------------


def _relpath(value, where: str, errors: list) -> str:
    path = PurePosixPath(str(value))
    if not isinstance(value, str) or not value or path.is_absolute() or ".." in path.parts:
        errors.append("%s must be a relative path inside the repository" % where)
        return ""
    return value


def _strings(row: dict, key: str, rid: str, errors: list) -> list:
    value = row.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        errors.append("%s: %s must be a list of strings" % (rid, key))
        return []
    return value


def _check_keys(row: dict, allowed: set, required: set, where: str, errors: list) -> None:
    unknown = sorted(set(row) - allowed)
    if unknown:
        errors.append("%s: unknown key(s) %s" % (where, ", ".join(unknown)))
    missing = sorted(required - set(row))
    if missing:
        errors.append("%s: missing key(s) %s" % (where, ", ".join(missing)))


def _name_constraints(row: dict, rid: str, errors: list) -> dict:
    raw = row.get("name_constraints")
    keys = ("permitted_dns", "excluded_dns", "permitted_ip", "excluded_ip")
    if not isinstance(raw, dict):
        errors.append("%s: name_constraints must be a mapping" % rid)
        return {k: [] for k in keys}
    _check_keys(raw, set(keys), set(), "%s: name_constraints" % rid, errors)
    nc = {}
    for key in keys:
        values = _strings(raw, key, rid, errors)
        if key.endswith("_dns"):
            nc[key] = [v.lower().rstrip(".") for v in values]
            for v in values:
                if not DNS_RE.fullmatch(v.lower()):
                    errors.append("%s: %r is not a DNS name" % (rid, v))
            continue
        nets = []
        for v in values:
            try:
                nets.append(str(ipaddress.ip_network(v)))
            except ValueError:
                errors.append("%s: %r is not a network" % (rid, v))
        nc[key] = nets
    return nc


def _location(row: dict, rid: str, errors: list) -> str:
    loc = row.get("key_location")
    if loc is None:
        return ""
    if isinstance(loc, str) and (SECRET_RE.fullmatch(loc) or (
            loc.startswith("/") and ".." not in PurePosixPath(loc).parts
            and not re.search(r"\s", loc))):
        return loc
    errors.append("%s: key_location %r is neither namespace/name nor an absolute path"
                  % (rid, loc))
    return ""


ROW_KEYS = {
    "cas": ({"id", "profile", "issuer", "cert", "name_constraints", "description"},
            {"id", "profile", "name_constraints"}),
    "leaves": ({"id", "profile", "class", "issuer", "lifetime_days", "dns", "ip", "anchors",
                "key_location", "consumers", "cert", "verifiers", "description"},
               {"id", "profile", "class", "issuer", "lifetime_days", "anchors"}),
    "trust_files": ({"id", "certs", "key_location", "consumers", "description"},
                    {"id", "certs", "key_location"}),
    "classical": ({"id", "cert", "description"}, {"id"}),
}


def load_list(path: Path, repo_root: Path) -> CaList:
    """Read and validate the list; ListError carries every problem found."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ListError("cannot read %s: %s" % (path, exc)) from None
    except yaml.YAMLError as exc:
        raise ListError("%s is not valid YAML: %s" % (path, str(exc).splitlines()[0])) from None
    errors: list = []
    if not isinstance(raw, dict):
        raise ListError("%s: the list must be a mapping" % path)
    _check_keys(raw, {"version", "known_answer_keys", *ROW_KEYS}, {"version"}, "list", errors)
    if type(raw.get("version")) is not int or raw["version"] != 1:
        errors.append("list: version must be 1")
    base = path.parent
    rows: dict = {}
    sections: dict = {}
    locations: dict = {}
    for section, (allowed, required) in ROW_KEYS.items():
        sections[section] = []
        entries = raw.get(section, [])
        if not isinstance(entries, list):
            errors.append("list: %s must be a list" % section)
            continue
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                errors.append("list: %s entry %d is not a mapping" % (section, index))
                continue
            rid = entry.get("id")
            if not isinstance(rid, str) or not ID_RE.fullmatch(rid):
                errors.append("list: %s entry %d: id %r must match %s"
                              % (section, index, rid, ID_RE.pattern))
                continue
            if rid in rows:
                errors.append("list: duplicate id %r" % rid)
                continue
            _check_keys(entry, allowed, required, rid, errors)
            row = dict(entry, section=section)
            if "cert" in entry:
                rel = _relpath(entry["cert"], "%s: cert" % rid, errors)
                if rel and not (base / rel).is_file():
                    errors.append("%s: cert %s does not exist" % (rid, rel))
                row["cert"] = rel
            row["key_location"] = _location(entry, rid, errors)
            if row["key_location"]:
                if row["key_location"] in locations:
                    errors.append("list: duplicate key_location %r" % row["key_location"])
                locations[row["key_location"]] = rid
            row["consumers"] = [_relpath(c, "%s: consumers entry %r" % (rid, c), errors)
                                for c in _strings(entry, "consumers", rid, errors)]
            if row["consumers"] and not row["key_location"]:
                errors.append("%s: consumers need a key_location to look for" % rid)
            rows[rid] = row
            sections[section].append(row)
    for row in sections["cas"]:
        _validate_ca(row, rows, errors)
    for row in sections["leaves"]:
        _validate_leaf(row, rows, errors)
    for row in sections["trust_files"]:
        certs = _strings(row, "certs", row["id"], errors)
        if not certs:
            errors.append("%s: certs must name at least one CA" % row["id"])
        for cid in certs:
            if _row_kind(rows, cid)[0] != "cas":
                errors.append("%s: certs entry %r is not a CA row" % (row["id"], cid))
    kat = []
    for entry in _strings(raw, "known_answer_keys", "list", errors):
        rel = _relpath(entry, "known_answer_keys entry %r" % entry, errors)
        if rel and not (base / rel).is_file():
            errors.append("list: known_answer_keys entry %s does not exist" % rel)
        elif rel:
            kat.append((base / rel).resolve())
    if errors:
        raise ListError("\n".join(errors))
    return CaList(path, repo_root, rows, sections, kat)


def _row_kind(rows: dict, rid) -> tuple:
    """(section, profile) of the row an id names, or ("", "")."""
    row = rows.get(rid) if isinstance(rid, str) else None
    return (row["section"], row.get("profile")) if row else ("", "")


def _validate_ca(row: dict, rows: dict, errors: list) -> None:
    rid = row["id"]
    if row.get("profile") not in ("root", "issuing"):
        errors.append("%s: profile must be one of issuing, root" % rid)
        return
    if row["profile"] == "root" and "issuer" in row:
        errors.append("%s: a root has no issuer" % rid)
    if row["profile"] == "issuing" and _row_kind(rows, row.get("issuer")) != ("cas", "root"):
        errors.append("%s: issuer %r is not a root row" % (rid, row.get("issuer")))
    row["nc"] = _name_constraints(row, rid, errors)


def _validate_leaf(row: dict, rows: dict, errors: list) -> None:
    rid = row["id"]
    if row.get("profile") not in ("server", "client"):
        errors.append("%s: profile must be one of client, server" % rid)
    if _row_kind(rows, row.get("issuer")) != ("cas", "issuing"):
        errors.append("%s: issuer %r is not an issuing row" % (rid, row.get("issuer")))
    _validate_class(row, errors)
    days = row.get("lifetime_days")
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        errors.append("%s: lifetime_days must be a positive whole number" % rid)
    names = []
    for value in _strings(row, "dns", rid, errors):
        if not DNS_RE.fullmatch(value.lower()) or value.startswith("."):
            errors.append("%s: %r is not a DNS name" % (rid, value))
        names.append(("DNS", value.lower().rstrip(".")))
    for value in _strings(row, "ip", rid, errors):
        try:
            names.append(("IP", str(ipaddress.ip_address(value))))
        except ValueError:
            errors.append("%s: %r is not an address" % (rid, value))
    if not names:
        errors.append("%s: needs at least one DNS name or address" % rid)
    row["names"] = set(names)
    anchors = _strings(row, "anchors", rid, errors)
    if not anchors:
        errors.append("%s: anchors must name at least one CA" % rid)
    for aid in anchors:
        if _row_kind(rows, aid)[0] != "cas":
            errors.append("%s: anchors entry %r is not a CA row" % (rid, aid))


def _validate_class(row: dict, errors: list) -> None:
    """The class fixes the lifetime, so it must agree with where the key lives."""
    rid, klass, location = row["id"], row.get("class"), row["key_location"]
    if klass not in CLASS_MAX_DAYS:
        errors.append("%s: class must be one of %s" % (rid, ", ".join(sorted(CLASS_MAX_DAYS))))
    elif klass == "cluster" and not SECRET_RE.fullmatch(location):
        errors.append("%s: class cluster needs a namespace/name key_location" % rid)
    elif klass in ("node", "console") and not location.startswith("/"):
        errors.append("%s: class %s needs an absolute key_location path" % (rid, klass))
    elif klass == "third-party" and location:
        errors.append("%s: class third-party has no key_location" % rid)
    wanted = {"console": "server", "third-party": "client"}.get(klass)
    if wanted and row.get("profile") != wanted:
        errors.append("%s: class %s is for a %s leaf" % (rid, klass, wanted))


# --- list policy, without certificates ---------------------------------------------------


def list_findings(ca_list: CaList) -> list:
    out = []
    rows = ca_list.rows
    for row in ca_list.sections["cas"]:
        nc = row["nc"]
        if not nc["permitted_dns"]:
            out.append("%s: no permitted DNS name, so DNS names are unconstrained" % row["id"])
        # Some clients judge IPv4 and IPv6 apart, so each family is closed explicitly.
        for family, everything in ((4, "0.0.0.0/0"), (6, "::/0")):
            if everything not in nc["excluded_ip"] and not any(
                    ipaddress.ip_network(n).version == family for n in nc["permitted_ip"]):
                out.append("%s: IPv%d addresses are neither permitted nor excluded, so they are "
                           "unconstrained" % (row["id"], family))
        if row["profile"] == "issuing":
            out += _issuing_inside_root(row, rows[row["issuer"]])
    for row in ca_list.sections["leaves"]:
        rid = row["id"]
        limit = CLASS_MAX_DAYS[row["class"]]
        if row["lifetime_days"] > limit:
            out.append("%s: lifetime_days %d is above the %s maximum of %d"
                       % (rid, row["lifetime_days"], row["class"], limit))
        issuer = rows[row["issuer"]]
        for kind, value in sorted(row["names"]):
            for ca in (issuer, rows[issuer["issuer"]]):
                if not _name_allowed(kind, value, ca["nc"]):
                    out.append("%s: %s %s is outside %s's name constraints"
                               % (rid, kind, value, ca["id"]))
                    break
        if not {issuer["id"], issuer["issuer"]} & set(row["anchors"]):
            out.append("%s: anchors %s do not include %s or the CA above it"
                       % (rid, ", ".join(row["anchors"]), issuer["id"]))
    return out


def _issuing_inside_root(row: dict, root: dict) -> list:
    """Permits no more than its root, and keeps every exclusion of it: a client that ignores
    its anchor's own constraints still meets the root's."""
    out = []
    nc, rid, top = row["nc"], row["id"], root["nc"]
    for name in nc["permitted_dns"] if top["permitted_dns"] else []:
        if not any(dns_within(name, b) for b in top["permitted_dns"]):
            out.append("%s: permits DNS %s, outside %s's permitted names" % (rid, name, root["id"]))
    for net in map(ipaddress.ip_network, nc["permitted_ip"] if top["permitted_ip"] else []):
        if not any(net.version == r.version and net.subnet_of(r)
                   for r in map(ipaddress.ip_network, top["permitted_ip"])):
            out.append("%s: permits IP %s, outside %s's permitted addresses"
                       % (rid, net, root["id"]))
    for name in top["excluded_dns"]:
        if not any(dns_within(name, e) for e in nc["excluded_dns"]):
            out.append("%s: does not exclude DNS %s, which %s excludes" % (rid, name, root["id"]))
    for net in map(ipaddress.ip_network, top["excluded_ip"]):
        if not any(net.version == e.version and net.subnet_of(e)
                   for e in map(ipaddress.ip_network, nc["excluded_ip"])):
            out.append("%s: does not exclude IP %s, which %s excludes" % (rid, net, root["id"]))
    return out


# --- certificates against their profiles -------------------------------------------------


def add_months(when: datetime, months: int) -> datetime:
    index = when.month - 1 + months
    year, month = when.year + index // 12, index % 12 + 1
    day = min(when.day, calendar.monthrange(year, month)[1])
    return when.replace(year=year, month=month, day=day)


def _span(delta: timedelta) -> str:
    hours, rest = divmod(delta.seconds, 3600)
    parts = ["%d day%s" % (delta.days, "" if delta.days == 1 else "s")]
    if hours:
        parts.append("%d hour%s" % (hours, "" if hours == 1 else "s"))
    if rest:
        parts.append("%d second%s" % (rest, "" if rest == 1 else "s"))
    return " ".join(parts)


def _stamp(when: datetime) -> str:
    return when.strftime(DATE_FORMAT)


def lifetime_findings(cert: Cert, profile: str, row: dict | None, issuer: Cert | None) -> list:
    out = []
    window = "%s to %s" % (_stamp(cert.not_before), _stamp(cert.not_after))
    if cert.not_after <= cert.not_before:
        return ["notAfter is not later than notBefore (%s)" % window]
    if profile == "root" and cert.not_after > add_months(cert.not_before, ROOT_MAX_MONTHS):
        out.append("valid for more than 15 years (%s)" % window)
    if profile == "issuing" and cert.not_after > add_months(cert.not_before, ISSUING_MAX_MONTHS):
        out.append("valid for more than %d months (%s)" % (ISSUING_MAX_MONTHS, window))
    if profile in ("server", "client") and row is not None:
        allowed = timedelta(days=row["lifetime_days"])
        if cert.not_after - cert.not_before > allowed + LEAF_BACKDATE:
            out.append("valid for %s, the list allows %s"
                       % (_span(cert.not_after - cert.not_before), _span(allowed)))
    if issuer is not None and profile in ("server", "client"):
        limit = issuer.not_after - ISSUER_MARGIN
        if cert.not_after > limit:
            out.append("notAfter %s is later than %s's notAfter less 30 days (%s)"
                       % (_stamp(cert.not_after), row["issuer"] if row else "its issuer",
                          _stamp(limit)))
    if issuer is not None and profile == "issuing" and cert.not_after > issuer.not_after:
        out.append("notAfter %s outlives its root (%s)"
                   % (_stamp(cert.not_after), _stamp(issuer.not_after)))
    if issuer is not None and profile == "issuing" and cert.not_before < issuer.not_before:
        out.append("notBefore %s is earlier than its root's (%s)"
                   % (_stamp(cert.not_before), _stamp(issuer.not_before)))
    return out


def _extension(cert: Cert, name: str) -> dict | None:
    return cert.extensions.get(name)


def _usage(ext: dict | None) -> tuple:
    if not ext:
        return ()
    return tuple(v.strip() for v in ", ".join(ext["values"]).split(",") if v.strip())


def cert_name_constraints(cert: Cert) -> tuple[dict, list]:
    """The certificate's constraints in the list's shape, and entries the list cannot hold."""
    nc = {"permitted_dns": set(), "excluded_dns": set(), "permitted_ip": set(),
          "excluded_ip": set()}
    other = []
    mode = ""
    for line in _extension(cert, "Name Constraints")["values"]:
        if line in ("Permitted:", "Excluded:"):
            mode = line[:-1].lower()
            continue
        kind, value = parse_general_name(line, network=True)
        if kind in ("DNS", "IP") and mode:
            nc["%s_%s" % (mode, kind.lower())].add(value)
        else:
            other.append(line)
    return nc, other


def profile_findings(cert: Cert, profile: str, row: dict | None) -> list:
    """Everything about one certificate that its profile and its list row fix."""
    spec = PROFILES[profile]
    out = []
    if cert.key_algorithm != spec.key:
        out.append("public key is %s, the %s profile needs %s"
                   % (cert.key_algorithm, profile, spec.key))
    if cert.signature_algorithm != spec.signature:
        out.append("signed with %s, the %s profile needs %s"
                   % (cert.signature_algorithm, profile, spec.signature))
    # Exactly the profile's extensions: no policy, no CRL or OCSP pointer, nothing private.
    extra = sorted(set(cert.extension_names) - spec.extensions)
    if extra:
        out.append("carries extensions outside the %s profile: %s" % (profile, ", ".join(extra)))
    basic = _extension(cert, "Basic Constraints")
    value = ", ".join(basic["values"]) if basic else "absent"
    if value != spec.basic:
        out.append("basic constraints are %r, the profile needs %r" % (value, spec.basic))
    elif not basic["critical"]:
        out.append("basic constraints are not critical")
    usage = _extension(cert, "Key Usage")
    if set(_usage(usage)) != set(spec.key_usage):
        out.append("key usage is %r, the profile needs %r"
                   % (", ".join(_usage(usage)) or "absent", ", ".join(spec.key_usage)))
    elif not usage["critical"]:
        out.append("key usage is not critical")
    eku = _usage(_extension(cert, "Extended Key Usage"))
    if set(eku) != set(spec.eku):
        out.append("extended key usage is %r, the profile needs %r"
                   % (", ".join(eku) or "absent", ", ".join(spec.eku) or "none"))
    nc_ext = _extension(cert, "Name Constraints")
    if spec.name_constraints and not nc_ext:
        out.append("no name constraints")
    elif not spec.name_constraints and nc_ext:
        out.append("carries name constraints, a leaf carries none")
    elif nc_ext:
        if not nc_ext["critical"]:
            out.append("name constraints are not critical")
        try:
            have, other = cert_name_constraints(cert)
        except ValueError as exc:
            have, other = None, ["unreadable: %s" % exc]
        for entry in other:
            out.append("name constraints carry %s, which the list cannot hold" % entry)
        if have is not None and row is not None:
            out += _nc_difference(have, row["nc"])
    if profile in ("server", "client"):
        out += _leaf_findings(cert, profile, row)
    return out


def _nc_difference(have: dict, want: dict) -> list:
    parts = []
    for key, prefix in (("permitted_dns", "permits"), ("permitted_ip", "permits"),
                        ("excluded_dns", "excludes"), ("excluded_ip", "excludes")):
        kind = "DNS" if key.endswith("dns") else "IP"
        text = _set_difference(prefix, {(kind, v) for v in have[key]},
                               {(kind, v) for v in want[key]})
        if text:
            parts.append(text)
    return ["name constraints differ from the list: %s" % ", ".join(parts)] if parts else []


def cert_names(cert: Cert) -> set:
    """The subject alternative names, in the list's (type, value) shape."""
    san = _extension(cert, "Subject Alternative Name")
    have = set()
    for item in ", ".join(san["values"]).split(", ") if san else []:
        try:
            have.add(parse_general_name(item.strip()))
        except ValueError:
            have.add(("unreadable", item.strip()))
    return have


def subject_cns(subject: str) -> list:
    """The CN values of an RFC 2253 subject, unescaped."""
    parts = (p.strip() for p in re.split(r"(?<!\\)[,+]", subject))
    return [re.sub(r"\\(.)", r"\1", p[3:]) for p in parts if p.startswith("CN=")]


def _leaf_findings(cert: Cert, profile: str, row: dict | None) -> list:
    out = []
    for name in ("Subject Key Identifier", "Authority Key Identifier"):
        if not _extension(cert, name):
            out.append("no %s" % name.lower())
    serial_bytes = (int(cert.serial or "0", 16).bit_length() + 7) // 8
    if serial_bytes < MIN_SERIAL_BYTES:
        out.append("serial is %d byte(s), a leaf needs a random serial of at least %d"
                   % (serial_bytes, MIN_SERIAL_BYTES))
    have = cert_names(cert)
    if row is not None and have != row["names"]:
        out.append("names differ from the list: %s" % _set_difference("has", have, row["names"]))
    # Mutual-TLS servers match the client's subject CN, which a request could otherwise set.
    if row is not None and profile == "client":
        cns = subject_cns(cert.subject)
        if len(cns) != 1 or ("DNS", cns[0].lower()) not in row["names"]:
            out.append("subject CN %s is not one of the row's DNS names"
                       % (", ".join(cns) or "absent"))
    return out


# --- the static check ---------------------------------------------------------------------


def _row_cert(ca_list: CaList, row: dict, openssl: str) -> Cert:
    path = ca_list.path.parent / row["cert"]
    try:
        data = path.read_bytes()
        certs = parse_certificates(openssl, data)
    except (OSError, CertError) as exc:
        raise ListError("%s: %s: %s" % (row["id"], row["cert"], exc)) from None
    if not certs:
        raise ListError("%s: %s holds no certificate" % (row["id"], row["cert"]))
    if len(certs) > 1:
        raise ListError("%s: %s holds %d certificates, a row's file holds one"
                        % (row["id"], row["cert"], len(certs)))
    # OpenSSL loads TRUSTED and X509 CERTIFICATE blocks too: nothing may ride beside the one.
    other = sorted(set(PEM_BEGIN.findall(data)) - {b"CERTIFICATE"})
    if other or PEM_CERT.sub(b"", data).strip():
        raise ListError("%s: %s holds %s; a row's file holds one CERTIFICATE block and nothing "
                        "else" % (row["id"], row["cert"], "a PEM block labelled %r"
                                  % other[0].decode() if other else "bytes outside it"))
    return certs[0]


def load_row_certs(ca_list: CaList, openssl: str) -> dict:
    return {rid: _row_cert(ca_list, row, openssl)
            for rid, row in sorted(ca_list.rows.items()) if row.get("cert")}


def _signed_by(openssl: str, cert: Cert, cas: dict, rows: dict) -> tuple[str, list]:
    """(the one listed issuing CA under whose key OpenSSL verifies the certificate, []), else
    ("", why not). Two issuing CAs share a name during a rotation, so a name decides nothing."""
    ids = [cid for cid, ca in sorted(cas.items()) if rows[cid]["profile"] == "issuing"
           and not verify(openssl, cert, [ca], [], partial=True, strict=False,
                          check_anchor=False)]
    if len(ids) == 1:
        return ids[0], []
    if ids:
        return "", ["its signature verifies under each of %s, so its issuing CA is ambiguous"
                    % ", ".join(ids)]
    return "", ["its signature verifies under no listed issuing CA"]


def _is_ca(cert: Cert) -> bool:
    basic = _extension(cert, "Basic Constraints")
    return bool(basic) and ", ".join(basic["values"]).startswith("CA:TRUE")


def shared_keys(holders: list) -> list:
    """(holder, the others) for each holder whose public key another holder has too."""
    by_key: dict = {}
    for holder, key in holders:
        by_key.setdefault(key, set()).add(holder)
    return sorted((h, sorted(group - {h})) for group in by_key.values() if len(group) > 1
                  for h in group)


def check_static(ca_list: CaList, openssl: str, scan_dirs: list) -> tuple[list, int]:
    """(findings, certificates read)."""
    rows = ca_list.rows
    certs = load_row_certs(ca_list, openssl)
    cas = {rid: c for rid, c in certs.items() if rows[rid]["section"] == "cas"}
    out = list_findings(ca_list)
    for rid, cert in sorted(certs.items()):
        row = rows[rid]
        if row["section"] == "classical":
            continue
        issuer_id = row.get("issuer", "")
        found = profile_findings(cert, row["profile"], row)
        if row["section"] == "leaves":
            # Its anchors may hold another issuing CA of the same name, which a chain accepts.
            signer, unknown = _signed_by(openssl, cert, cas, rows)
            if signer and signer != issuer_id:
                unknown.append("is signed by %s, its row names %s" % (signer, issuer_id))
            found += unknown
            issuer_id = signer or issuer_id
        found += lifetime_findings(cert, row["profile"], dict(row, issuer=issuer_id),
                                   certs.get(issuer_id))
        found += _chain_findings(cert, row, certs, rows, openssl)
        out += ["%s: %s" % (rid, f) for f in found]
    # One key per link and role: a stolen leaf key then reaches one link only.
    out += ["%s: holds the same public key as %s" % (h, ", ".join(others))
            for h, others in shared_keys([(rid, c.public_key) for rid, c in certs.items()])]
    out += _consumer_findings(ca_list)
    scanned, strays = _scan(ca_list, openssl, scan_dirs, certs)
    out += scanned
    # "Under R or I" is OpenSSL's answer, with every certificate found as a possible link.
    listed = [cas[cid] for cid in sorted(cas)]
    pool = list(certs.values()) + [c for _, c in strays]
    for rid in sorted(rid for rid in certs if rows[rid]["section"] == "classical"):
        if chain_to_listed(openssl, certs[rid], listed, pool) is not None:
            out.append("%s: a classical certificate under a listed CA" % rid)
    for rel, cert in strays:
        out += ["%s: %s" % (rel, f)
                for f in _stray_findings(cert, ca_list, cas, listed, pool, openssl)]
    return out, len(certs) + len(strays)


def _chain_findings(cert: Cert, row: dict, certs: dict, rows: dict, openssl: str) -> list:
    if row["profile"] == "root":
        out = []
        if cert.issuer != cert.subject:
            out.append("is not self-issued: issuer %s, subject %s" % (cert.issuer, cert.subject))
        # No -partial_chain: the root must verify by its own key, its signature included.
        error = verify(openssl, cert, [cert], [])
        return out + (["does not verify as a self-signed root: %s" % error] if error else [])
    # A missing CA file must not let an issued certificate pass unchecked.
    missing = sorted({row["issuer"], *row.get("anchors", [])} - set(certs))
    out = ["cannot verify: no committed certificate for %s" % ", ".join(missing)] \
        if missing else []
    issuer = certs.get(row["issuer"])
    if row["profile"] == "issuing":
        error = issuer and verify(openssl, cert, [issuer], [])
        return out + (["does not chain to %s: %s" % (row["issuer"], error)] if error else [])
    anchors = [a for a in row["anchors"] if a in certs]
    if issuer and anchors:
        error = verify(openssl, cert, [certs[a] for a in anchors], [issuer],
                       PURPOSE[row["profile"]],
                       partial=any(rows[a]["profile"] != "root" for a in anchors))
        if error:
            out.append("does not chain to its anchors %s: %s" % (", ".join(row["anchors"]), error))
    return out


def _stray_findings(cert: Cert, ca_list: CaList, cas: dict, listed: list, pool: list,
                    openssl: str) -> list:
    """A certificate no row names may sit under a listed CA only as an earlier certificate of
    a leaf row that still meets that row: a session commits each one it issues."""
    error = chain_to_listed(openssl, cert, listed, pool)
    if error is None:
        return []
    if error:
        return ["chains to a listed CA but does not verify: %s" % error]
    if _is_ca(cert):
        return ["a CA certificate under a listed CA that no row lists"]
    if cert.key_algorithm != ML_DSA:
        return ["chains to a listed CA but its public key is %s" % cert.key_algorithm]
    names = cert_names(cert)
    rows = [r for r in ca_list.sections["leaves"] if r["names"] == names]
    if not rows:
        return ["a certificate under a listed CA whose names no row lists: %s" % _describe(names)]
    signer, unknown = _signed_by(openssl, cert, cas, ca_list.rows)
    first = []
    for row in rows:
        issuer_id = signer or row["issuer"]
        found = unknown + profile_findings(cert, row["profile"], row) + lifetime_findings(
            cert, row["profile"], dict(row, issuer=issuer_id), cas.get(issuer_id))
        if not found:
            return []
        first = first or ["an earlier certificate of %s: %s" % (row["id"], "; ".join(found))]
    return first


def _consumer_findings(ca_list: CaList) -> list:
    out = []
    for rid, row in sorted(ca_list.rows.items()):
        location = row.get("key_location", "")
        token = location if location.startswith("/") else location.rpartition("/")[2]
        # The name must stand whole: web-tls-old or old-web-tls is another Secret.
        named = re.compile(r"(?<![\w.-])%s(?![\w.-])" % re.escape(token))
        for rel in row.get("consumers", []):
            path = ca_list.repo_root / rel
            if not path.is_file():
                out.append("%s: consumer %s does not exist" % (rid, rel))
            elif not named.search(path.read_text(encoding="utf-8", errors="replace")):
                out.append("%s: consumer %s does not name %s" % (rid, rel, token))
    return out


def _scan(ca_list: CaList, openssl: str, scan_dirs: list, certs: dict) -> tuple[list, list]:
    """(findings about the scanned files, (path, certificate) for each no row names)."""
    out, strays = [], []
    listed = {c.sha512 for c in certs.values()}
    seen = set()
    for top in scan_dirs:
        for path in _tree(top):
            where = path.parent.resolve() / path.name
            if where in seen:
                continue
            seen.add(where)
            rel = path.relative_to(top).as_posix()
            # Git commits the link, not its target, which may sit outside the tree or vary by host.
            if path.is_symlink():
                out.append("%s: %s" % (rel, LINK))
                continue
            if not path.is_file():
                continue
            data = path.read_bytes()
            if path.resolve() in ca_list.known_answer_keys:
                out += ["%s: %s" % (rel, f) for f in _known_answer_findings(data, openssl, certs)]
            elif not _is_text(data):
                # Fail closed: DER, encrypted PKCS#8 or PKCS#12 would hide from every check.
                out.append("%s: %s" % (rel, "a private key" if _is_der_key(openssl, data)
                                       else BINARY))
            elif PEM_KEY_MARK.search(data):
                out.append("%s: a private key" % rel)
            elif _encoded_key(data):
                out.append("%s: a private key, base64-encoded" % rel)
            else:
                out += ["%s: a PEM block labelled %r; the scanned tree holds CERTIFICATE, "
                        "CERTIFICATE REQUEST and PUBLIC KEY blocks only" % (rel, label.decode())
                        for label in sorted(set(PEM_BEGIN.findall(data)) - SCAN_LABELS)]
                try:
                    found = parse_certificates(openssl, data)
                except CertError as exc:
                    raise ListError("%s: %s" % (path, exc)) from None
                strays += [(rel, c) for c in found if c.sha512 not in listed]
    return out, strays


def _tree(top: Path) -> list:
    """Every path under top, sorted; a linked directory is listed but never entered."""
    def unreadable(exc: OSError) -> None:
        # Exit 2: a directory the walk cannot list hides its files from every check.
        raise ListError("--scan %s: cannot read %s: %s" % (top, exc.filename, exc.strerror))
    return sorted(Path(parent, name) for parent, dirs, files in os.walk(top, onerror=unreadable)
                  for name in dirs + files)


def _is_text(data: bytes) -> bool:
    if b"\0" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _is_der_key(openssl: str, data: bytes) -> bool:
    """OpenSSL reads the bytes as an unencrypted private key."""
    proc = run_openssl(openssl, ["pkey", "-inform", "DER", "-noout", "-passin", "pass:"], data)
    return proc.returncode == 0


def _encoded_key(data: bytes) -> bool:
    """A PEM private key inside base64 text, as `kubectl create secret -o yaml` writes one."""
    for run in B64_RUN.findall(B64_WRAP.sub(b"", data)):
        # The run may start mid-quantum where text ran into it: try every alignment.
        for skip in range(4):
            chunk = run[skip:len(run) - (len(run) - skip) % 4]
            if PEM_KEY_MARK.search(base64.b64decode(chunk)):
                return True
    return False


def _known_answer_findings(data: bytes, openssl: str, certs: dict) -> list:
    """A known-answer self-test signs with a throwaway SLH-DSA key that no certificate holds."""
    public = public_key_of(openssl, data)
    if not public:
        return ["a known-answer key OpenSSL cannot read"]
    out = []
    algorithm = key_algorithm_of(openssl, data)
    if not algorithm.startswith("SLH-DSA-"):
        out.append("a known-answer key that is %s, not SLH-DSA" % (algorithm or "another type"))
    owners = sorted(rid for rid, c in certs.items() if c.public_key == public)
    if owners:
        out.append("a known-answer key that is the key of %s" % ", ".join(owners))
    return out


# --- list-owned Secrets -------------------------------------------------------------------


def _secret_blobs(secret: dict) -> tuple[list, list, list]:
    """(certificate PEM blocks, private key PEM blocks, anything else) across the data."""
    cert_blocks, key_blocks, other = [], [], []
    for key, value in sorted((secret.get("data") or {}).items()):
        try:
            raw = base64.b64decode(str(value), validate=True)
        except (binascii.Error, ValueError):
            raise CertError("data key %s is not base64" % key) from None
        for block in PEM_BLOCK.finditer(raw):
            label = block.group(1)
            if label == b"CERTIFICATE":
                cert_blocks.append(block.group(0) + b"\n")
            elif PRIVATE_LABEL.fullmatch(label):
                key_blocks.append(block.group(0) + b"\n")
            else:
                # OpenSSL would load a TRUSTED CERTIFICATE block as one more anchor.
                other.append("data key %s holds a PEM block labelled %r"
                             % (key, label.decode(errors="replace")))
        rest = PEM_BLOCK.sub(b"", raw)
        # An unterminated key block still counts, so a trust file cannot hide one.
        key_blocks += [b""] * len(PEM_KEY_MARK.findall(rest))
        if rest.strip():
            other.append("data key %s holds bytes outside PEM blocks" % key)
    return cert_blocks, key_blocks, other


def _judge_leaf(row: dict, cert_blocks: list, key_blocks: list, cas: dict, rows: dict,
                openssl: str) -> tuple[list, str]:
    """(findings, the leaf's public key or "")."""
    # Every certificate first: one OpenSSL cannot read exits 2 whatever else is wrong.
    parsed = [parse_certificate(openssl, b) for b in cert_blocks]
    if len(key_blocks) != 1:
        return ["holds %d private keys, a leaf Secret needs exactly one" % len(key_blocks)], ""
    ca_hashes = {c.sha512 for c in cas.values()}
    leaves = [c for c in parsed if c.sha512 not in ca_hashes]
    if len(leaves) != 1:
        return ["holds %d leaf certificates, a leaf Secret needs exactly one" % len(leaves)], ""
    leaf = leaves[0]
    # A leaf may still come from the previous issuing CA while a rotation is under way.
    signer, out = _signed_by(openssl, leaf, cas, rows)
    issuer_id = signer or row["issuer"]
    out += profile_findings(leaf, row["profile"], row)
    out += lifetime_findings(leaf, row["profile"], dict(row, issuer=issuer_id),
                             cas.get(issuer_id))
    missing = [a for a in row["anchors"] if a not in cas]
    if missing:
        out.append("cannot verify: no committed certificate for %s" % ", ".join(missing))
    anchors = [a for a in row["anchors"] if a in cas]
    issuing = [c for cid, c in sorted(cas.items()) if rows[cid]["profile"] == "issuing"]
    error = anchors and verify(openssl, leaf, [cas[a] for a in anchors], issuing,
                               PURPOSE[row["profile"]],
                               partial=any(rows[a]["profile"] != "root" for a in anchors))
    if error:
        out.append("does not chain to its anchors %s: %s" % (", ".join(row["anchors"]), error))
    if public_key_of(openssl, key_blocks[0]) != leaf.public_key:
        out.append("the private key does not match the certificate")
    elif leaf.key_algorithm == ML_DSA and not is_seed_only(openssl, key_blocks[0]):
        out.append("the private key is not seed-only")
    return out, leaf.public_key


def _judge_trust(row: dict, cert_blocks: list, key_blocks: list, cas: dict,
                 openssl: str) -> list:
    present = {parse_certificate(openssl, b).sha512 for b in cert_blocks}
    if key_blocks:
        return ["a trust file holds a private key"]
    missing_cert = [cid for cid in row["certs"] if cid not in cas]
    if missing_cert:
        return ["cannot be matched: %s has no committed certificate" % ", ".join(missing_cert)]
    wanted = {cas[cid].sha512: cid for cid in row["certs"]}
    parts = []
    missing = sorted(cid for digest, cid in wanted.items() if digest not in present)
    if missing:
        parts.append("missing %s" % ", ".join(missing))
    extra = len(present - set(wanted))
    if extra:
        parts.append("%d not in the list" % extra)
    return ["certificates differ from the list's: %s" % ", ".join(parts)] if parts else []


def judge_secrets(secrets: list, ca_list: CaList, openssl: str) -> tuple[set, list]:
    """(namespace/name of every list-owned Secret that matches its row, findings)."""
    rows = ca_list.rows
    certs = load_row_certs(ca_list, openssl)
    cas = {rid: c for rid, c in certs.items() if rows[rid]["section"] == "cas"}
    by_location = {r["key_location"]: r for r in rows.values()
                   if r["section"] in ("leaves", "trust_files")
                   and r["key_location"] and not r["key_location"].startswith("/")}
    owned: set = set()
    # Each Secret is judged against its row, so the rows are held to the list policy first.
    out: list = list_findings(ca_list)
    live: set = set()
    holders = [(cid, c.public_key) for cid, c in sorted(cas.items())]
    for secret in secrets:
        meta = secret.get("metadata") or {}
        ref = "%s/%s" % (meta.get("namespace", ""), meta.get("name", "?"))
        live.add(ref)
        label = (meta.get("labels") or {}).get(LABEL)
        if label is None:
            if ref in by_location:
                out.append("%s: list row %s names it but its %s label is missing"
                           % (ref, by_location[ref]["id"], LABEL))
            continue
        row = rows.get(label)
        if row is None or row["section"] not in ("leaves", "trust_files"):
            out.append("%s: labelled %s=%s but no list row has that id" % (ref, LABEL, label))
            continue
        if row["key_location"] != ref:
            out.append("%s: labelled %s=%s but row %s is at %s"
                       % (ref, LABEL, label, label, row["key_location"] or "no Secret"))
            continue
        try:
            cert_blocks, key_blocks, found = _secret_blobs(secret)
            if row["section"] == "leaves":
                judged, public = _judge_leaf(row, cert_blocks, key_blocks, cas, rows, openssl)
                holders += [(ref, public)] if public else []
            else:
                judged = _judge_trust(row, cert_blocks, key_blocks, cas, openssl)
        except CertError as exc:
            # Exit 2: what could not be inspected must never read as a finding.
            raise ListError("%s: %s" % (ref, exc)) from None
        found += judged
        if found:
            out += ["%s: %s" % (ref, f) for f in found]
        else:
            owned.add(ref)
    for holder, others in shared_keys(holders):
        if holder in live:
            out.append("%s: holds the same public key as %s" % (holder, ", ".join(others)))
            owned.discard(holder)
    for location, row in sorted(by_location.items()):
        expected = row.get("cert") if row["section"] == "leaves" \
            else all(c in cas for c in row["certs"])
        if expected and location not in live:
            out.append("%s: list row %s names it but the Secret does not exist"
                       % (location, row["id"]))
    return owned, sorted(out)


# --- entry point --------------------------------------------------------------------------


def _read_secrets() -> list:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        raise ListError("cannot parse stdin as JSON: %s. Empty input usually means the kubectl "
                        "on the left of the pipe failed." % exc) from None
    items = payload.get("items") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise ListError("stdin is not a Secret list (expected `kubectl get secrets -A -o json`)")
    if not items:
        raise ListError("no Secrets on stdin: a gate that checks nothing is not a gate")
    return [s for s in items if isinstance(s, dict)]


def _run(argv: list | None) -> int:
    parser = argparse.ArgumentParser(
        description="Check a private CA's list and certificates against the CA profiles.")
    parser.add_argument("--list", type=Path, required=True, help="the certificate list (YAML)")
    parser.add_argument("--repo-root", type=Path, default=Path("."),
                        help="where consumer paths are resolved (default: the current directory)")
    parser.add_argument("--scan", type=Path, action="append",
                        help="directory to scan for private keys and stray certificates; "
                             "repeatable (default: the list's directory)")
    parser.add_argument("--openssl", default="openssl", help="OpenSSL 3.5 or later")
    parser.add_argument("--secrets", action="store_true",
                        help="judge the list-owned Secrets of `kubectl get secrets -A -o json` "
                             "on stdin instead of the repository")
    parser.add_argument("--status-command", default="",
                        help="with --secrets: the command that shows what each consumer serves, "
                             "named first in the remedy (default: none)")
    args = parser.parse_args(argv)
    ca_list = load_list(args.list, args.repo_root)
    problem = openssl_problem(args.openssl)
    if problem:
        raise ListError(problem)
    if args.secrets:
        secrets = _read_secrets()
        owned, findings = judge_secrets(secrets, ca_list, args.openssl)
        if findings:
            print("ERROR: the CA list breaks the profiles or list-owned Secrets do not match it:")
            print("\n".join("  %s" % f for f in findings))
            if args.status_command:
                print("First run: %s" % args.status_command)
            print(REMEDY)
            return 1
        print("list-owned Secrets OK: %d Secret(s) match their list rows (%d Secret(s) read)"
              % (len(owned), len(secrets)))
        return 0
    scan = args.scan or [args.list.parent]
    for top in scan:
        if not top.is_dir():
            raise ListError("--scan %s is not a directory" % top)
    findings, count = check_static(ca_list, args.openssl, scan)
    if findings:
        print("ERROR: the CA list or its certificates break the CA profiles:")
        print("\n".join("  %s" % f for f in sorted(findings)))
        return 1
    print("CA list OK: %d row(s), %d certificate(s) checked, no private key under %s"
          % (len(ca_list.rows), count, ", ".join(str(s) for s in scan)))
    return 0


def main(argv: list | None = None) -> int:
    # Exit 1 is a finding, which a drift job allows to fail, so a crash must exit 2.
    try:
        return _run(argv)
    except ListError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print("ERROR: internal error: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
