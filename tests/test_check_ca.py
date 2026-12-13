"""Tests for scripts/check-ca.py, on a CA tree the OpenSSL on PATH makes in the run.

Every certificate carries documentation names only. OpenSSL must be 3.5 or later;
under $CI a missing or older one fails the suite instead of skipping it.
"""
from __future__ import annotations

import base64
import copy
import dataclasses
import errno
import io
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from script_loader import load_script

mod = load_script("check-ca.py", register=True)

T0 = datetime(2026, 1, 1)
ROOT_NC = {
    "permitted_dns": ["example.org", "cluster.local"],
    "permitted_ip": ["192.0.2.0/24", "198.51.100.0/24"],
    "excluded_ip": ["::/0"],
}
ISSUING_NC = {
    "permitted_dns": ["example.org", "cluster.local"],
    "permitted_ip": ["192.0.2.0/25"],
    "excluded_ip": ["::/0"],
}
WEB_DNS = ["web.example.org", "web.apps.svc.cluster.local"]
WEB_IP = ["192.0.2.5"]
# How the gate names each key type the tests make.
LABELS = {"ML-DSA-87": "ML-DSA-87", "ML-DSA-65": "ML-DSA-65",
          "SLH-DSA-SHAKE-128f": "SLH-DSA-SHAKE-128f", "EC": "ECDSA P-384"}


def _openssl_or_skip() -> str:
    path = shutil.which("openssl")
    problem = ""
    if not path:
        problem = "openssl is not on PATH"
    else:
        out = subprocess.run([path, "version"], capture_output=True, text=True).stdout
        found = re.match(r"OpenSSL (\d+)\.(\d+)\.", out)
        if not found or (int(found[1]), int(found[2])) < (3, 5):
            problem = "%s cannot make ML-DSA or SLH-DSA certificates" % out.strip()
    if problem:
        if os.environ.get("CI"):
            pytest.fail("%s: the check-ca.py suite needs OpenSSL 3.5 or later in the job" % problem)
        pytest.skip(problem)
    return path


def _nc_lines(nc: dict, section: str) -> list[str]:
    lines = ["[%s]" % section]
    for kind, key in (("permitted", "permitted_dns"), ("excluded", "excluded_dns")):
        lines += ["%s;DNS.%d = %s" % (kind, i, n) for i, n in enumerate(nc.get(key, []))]
    for kind, key in (("permitted", "permitted_ip"), ("excluded", "excluded_ip")):
        for i, net in enumerate(nc.get(key, [])):
            address, _, prefix = net.partition("/")
            if ":" in address:
                mask = "::" if prefix == "0" else net
                lines.append("%s;IP.%d = %s/%s" % (kind, i, address, mask))
            else:
                lines.append("%s;IP.%d = %s/%s" % (kind, i, address, _netmask(int(prefix))))
    return lines


def _netmask(prefix: int) -> str:
    value = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF
    return ".".join(str((value >> s) & 0xFF) for s in (24, 16, 8, 0))


def root_ext(nc=ROOT_NC, bc="critical, CA:TRUE", nc_critical=True) -> list[str]:
    lines = ["basicConstraints = %s" % bc, "keyUsage = critical, keyCertSign, cRLSign",
             "subjectKeyIdentifier = hash"]
    if nc is not None:
        lines.append("nameConstraints = %s@nc" % ("critical, " if nc_critical else ""))
    return lines


def issuing_ext(nc=ISSUING_NC, bc="critical, CA:TRUE, pathlen:0", nc_critical=True) -> list[str]:
    return root_ext(nc, bc, nc_critical) + [
        "extendedKeyUsage = serverAuth, clientAuth",
        "authorityKeyIdentifier = keyid:always",
    ]


def leaf_ext(dns=WEB_DNS, ip=WEB_IP, eku="serverAuth", ku="critical, digitalSignature",
             bc="critical, CA:FALSE", key_ids=True) -> list[str]:
    san = ", ".join(["DNS:%s" % n for n in dns] + ["IP:%s" % a for a in ip])
    # OpenSSL 3.5 adds both identifiers unless told "none"; 4.1 adds neither.
    ids = ("hash", "keyid:always") if key_ids else ("none", "none")
    return ["basicConstraints = %s" % bc, "keyUsage = %s" % ku,
            "extendedKeyUsage = %s" % eku, "subjectAltName = %s" % san,
            "subjectKeyIdentifier = %s" % ids[0], "authorityKeyIdentifier = %s" % ids[1]]


def _stamp(when: datetime) -> str:
    return when.strftime("%Y%m%d%H%M%SZ")


def _der(pem: bytes) -> bytes:
    return base64.b64decode(b"".join(pem.strip().splitlines()[1:-1]))


def _pem(der: bytes, label: str = "CERTIFICATE") -> bytes:
    body = base64.encodebytes(der).replace(b"\n", b"")
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return b"-----BEGIN %s-----\n%s\n-----END %s-----\n" % (
        label.encode(), b"\n".join(lines), label.encode())


class Pki:
    """Keys and certificates made with the OpenSSL under test, cached by name."""

    def __init__(self, openssl: str, workdir: Path):
        self.openssl = openssl
        self.dir = workdir
        self.certs: dict[str, Path] = {}
        self.keys: dict[str, Path] = {}

    def _run(self, *args: str) -> None:
        proc = subprocess.run([self.openssl, *args], capture_output=True, text=True)
        assert proc.returncode == 0, "openssl %s: %s" % (args[0], proc.stderr)

    def key(self, name: str, algorithm: str) -> Path:
        if name not in self.keys:
            path = self.dir / ("%s.key" % name)
            extra = {
                "EC": ["-pkeyopt", "ec_paramgen_curve:P-384"],
                "ML-DSA-87": ["-provparam", "ml-dsa.output_formats=seed-only"],
            }.get(algorithm, [])
            self._run("genpkey", "-algorithm", algorithm, *extra, "-out", str(path))
            self.keys[name] = path
        return self.keys[name]

    def cert(self, name: str, key: Path, cn: str, ext: list[str], nc: dict | None = None,
             issuer: str | None = None, not_before: datetime = T0,
             not_after: datetime = T0 + timedelta(days=90), serial: str = "") -> Path:
        if name in self.certs:
            return self.certs[name]
        conf = self.dir / ("%s.cnf" % name)
        body = ["[req]", "distinguished_name = dn", "[dn]", "[ext]", *ext]
        if nc is not None:
            body += _nc_lines(nc, "nc")
        conf.write_text("\n".join(body) + "\n")
        out = self.dir / ("%s.pem" % name)
        # A random 128-bit serial whose first nibble is set, so its length never varies.
        serial = serial or "0x4" + os.urandom(16).hex()[1:]
        dates = ["-not_before", _stamp(not_before), "-not_after", _stamp(not_after)]
        subject = "/O=Example/CN=%s" % cn
        if issuer is None:
            self._run("req", "-x509", "-new", "-key", str(key), "-config", str(conf),
                      "-extensions", "ext", "-subj", subject, "-set_serial", serial,
                      *dates, "-out", str(out))
        else:
            csr = self.dir / ("%s.csr" % name)
            self._run("req", "-new", "-key", str(key), "-config", str(conf), "-subj", subject,
                      "-out", str(csr))
            self._run("x509", "-req", "-in", str(csr), "-CA", str(self.certs[issuer]),
                      "-CAkey", str(self.keys[issuer]), "-extfile", str(conf), "-extensions",
                      "ext", "-set_serial", serial, *dates, "-out", str(out))
        self.certs[name] = out
        return out

    # The tree every test starts from.
    def root(self) -> Path:
        return self.cert("root-1", self.key("root-1", "SLH-DSA-SHAKE-256s"), "Example Root",
                         root_ext(), ROOT_NC, not_after=datetime(2041, 1, 1), serial="0x01")

    def issuing(self) -> Path:
        self.root()
        return self.cert("issuing-1", self.key("issuing-1", "ML-DSA-87"), "Example Issuing",
                         issuing_ext(), ISSUING_NC, issuer="root-1",
                         not_after=datetime(2028, 7, 1), serial="0x02")

    def leaf(self, name: str = "web", algorithm: str = "ML-DSA-87", issuer: str = "issuing-1",
             **kwargs) -> Path:
        if issuer == "issuing-1":
            self.issuing()
        ext_kwargs = {k: kwargs.pop(k) for k in ("dns", "ip", "eku", "ku", "bc", "key_ids")
                      if k in kwargs}
        kwargs.setdefault("not_before", T0 + timedelta(days=31) - timedelta(hours=1))
        kwargs.setdefault("not_after", T0 + timedelta(days=31 + 90))
        key = kwargs.pop("key", None) or self.key(name, algorithm)
        return self.cert(name, key, kwargs.pop("cn", name), leaf_ext(**ext_kwargs),
                         issuer=issuer, **kwargs)

    def client(self, name: str = "client", cn: str = "client.example.org") -> Path:
        return self.leaf(name, dns=["client.example.org"], ip=[], eku="clientAuth", cn=cn,
                         not_after=T0 + timedelta(days=31 + 365))

    def legacy(self) -> Path:
        key = self.key("legacy", "EC")
        return self.cert("legacy", key, "legacy.example.org",
                         ["basicConstraints = critical, CA:FALSE",
                          "subjectAltName = DNS:legacy.example.org"],
                         not_after=T0 + timedelta(days=760))

    def issuing_65(self) -> Path:
        """An issuing CA on the smaller ML-DSA parameter set, under the real root."""
        self.root()
        return self.cert("issuing-65", self.key("issuing-65", "ML-DSA-65"), "Example Issuing",
                         issuing_ext(), ISSUING_NC, issuer="root-1",
                         not_after=datetime(2028, 7, 1))

    def rogue(self) -> Path:
        """A self-signed ML-DSA-87 CA wearing the issuing CA's name."""
        return self.cert("rogue", self.key("rogue", "ML-DSA-87"), "Example Issuing",
                         issuing_ext(), ISSUING_NC, not_after=datetime(2028, 7, 1))

    def twin_root(self) -> Path:
        """A second SLH-DSA-SHAKE-256s root wearing the root's name, with its own key."""
        return self.cert("root-twin", self.key("root-twin", "SLH-DSA-SHAKE-256s"),
                         "Example Root", root_ext(), ROOT_NC, not_after=datetime(2041, 1, 1),
                         serial="0x03")

    def der(self, source: Path, name: str, *args: str) -> Path:
        """`openssl <args> -outform DER` of a PEM file, kept beside the others."""
        out = self.dir / name
        if not out.exists():
            self._run(*args, "-in", str(source), "-outform", "DER", "-out", str(out))
        return out


@pytest.fixture(scope="session")
def pki(tmp_path_factory) -> Pki:
    return Pki(_openssl_or_skip(), tmp_path_factory.mktemp("pki"))


def base_list() -> dict:
    return {
        "version": 1,
        "known_answer_keys": ["kat/kat.key"],
        "cas": [
            {"id": "root-1", "profile": "root", "cert": "root-1.pem",
             "name_constraints": copy.deepcopy(ROOT_NC)},
            {"id": "issuing-1", "profile": "issuing", "issuer": "root-1", "cert": "issuing-1.pem",
             "name_constraints": copy.deepcopy(ISSUING_NC)},
        ],
        "leaves": [
            {"id": "web", "profile": "server", "class": "cluster", "issuer": "issuing-1",
             "lifetime_days": 90, "dns": list(WEB_DNS), "ip": list(WEB_IP),
             "anchors": ["root-1"], "key_location": "apps/web-tls",
             "consumers": ["manifests/web.yaml"], "cert": "leaves/web.pem"},
            {"id": "client", "profile": "client", "class": "third-party", "issuer": "issuing-1",
             "lifetime_days": 365, "dns": ["client.example.org"],
             "anchors": ["root-1", "issuing-1"], "cert": "leaves/client.pem"},
        ],
        "trust_files": [
            {"id": "anchors", "certs": ["root-1", "issuing-1"],
             "key_location": "apps/ca-anchors", "consumers": ["manifests/web.yaml"]},
        ],
        "classical": [{"id": "legacy", "cert": "classical/legacy.pem"}],
    }


class Tree:
    """A consumer checkout: the list, its certificates and one consumer file."""

    def __init__(self, root: Path, pki: Pki):
        self.root = root
        self.pki = pki
        self.ca_dir = root / "pki" / "ca"
        self.list = base_list()
        self.files: dict[str, Path] = {
            "root-1.pem": pki.root(),
            "issuing-1.pem": pki.issuing(),
            "leaves/web.pem": pki.leaf(),
            "leaves/client.pem": pki.client(),
            "classical/legacy.pem": pki.legacy(),
            "kat/kat.key": pki.key("kat", "SLH-DSA-SHAKE-128f"),
        }
        self.consumer = "volumes:\n  - secret:\n      secretName: web-tls\n" \
                        "  - secret:\n      secretName: ca-anchors\n"

    def row(self, section: str, row_id: str) -> dict:
        return next(r for r in self.list[section] if r["id"] == row_id)

    def write(self) -> list[str]:
        if self.ca_dir.exists():
            shutil.rmtree(self.ca_dir)
        self.ca_dir.mkdir(parents=True)
        for rel, src in self.files.items():
            dest = self.ca_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
        (self.ca_dir / "certs.yaml").write_text(yaml.safe_dump(self.list, sort_keys=False))
        manifests = self.root / "manifests"
        manifests.mkdir(exist_ok=True)
        (manifests / "web.yaml").write_text(self.consumer)
        return ["--list", str(self.ca_dir / "certs.yaml"), "--repo-root", str(self.root),
                "--openssl", self.pki.openssl]

    def run(self, capsys) -> tuple[int, str, str]:
        rc = mod.main(self.write())
        out, err = capsys.readouterr()
        return rc, out, err


@pytest.fixture
def tree(tmp_path, pki) -> Tree:
    return Tree(tmp_path, pki)


def secret(ns: str, name: str, data: dict[str, bytes], label: str | None = None) -> dict:
    meta: dict = {"namespace": ns, "name": name}
    if label is not None:
        meta["labels"] = {mod.LABEL: label}
    return {"kind": "Secret", "metadata": meta, "type": "Opaque",
            "data": {k: base64.b64encode(v).decode() for k, v in data.items()}}


def web_secret(pki: Pki, **overrides) -> dict:
    chain = pki.leaf().read_bytes() + pki.issuing().read_bytes()
    data = overrides.pop("data", {"tls.crt": chain, "tls.key": pki.keys["web"].read_bytes()})
    return secret(overrides.pop("ns", "apps"), overrides.pop("name", "web-tls"), data,
                  overrides.pop("label", "web"))


def anchors_secret(pki: Pki, pems: bytes | None = None, label: str = "anchors") -> dict:
    pems = pems if pems is not None else pki.root().read_bytes() + pki.issuing().read_bytes()
    return secret("apps", "ca-anchors", {"ca.crt": pems}, label)


def web2(tree: Tree, pki: Pki) -> None:
    """A second leaf row whose certificate reuses the web leaf's key."""
    pki.leaf()
    tree.list["leaves"].append(
        {"id": "web-2", "profile": "server", "class": "cluster", "issuer": "issuing-1",
         "lifetime_days": 90, "dns": ["web2.example.org"], "anchors": ["root-1"],
         "key_location": "apps/web-2-tls", "cert": "leaves/web-2.pem"})
    tree.files["leaves/web-2.pem"] = pki.leaf("web-2", key=pki.keys["web"],
                                              dns=["web2.example.org"], ip=[])


def run_secrets(tree: Tree, items, capsys, monkeypatch, extra=()) -> tuple[int, str, str]:
    args = tree.write() + ["--secrets", *extra]
    payload = items if isinstance(items, str) else json.dumps({"kind": "List", "items": items})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    rc = mod.main(args)
    out, err = capsys.readouterr()
    return rc, out, err


# --- the clean tree ----------------------------------------------------------------------


def test_the_clean_tree_passes(tree, capsys):
    rc, out, err = tree.run(capsys)
    assert (rc, err) == (0, ""), out
    assert "CA list OK" in out and "5 certificate(s)" in out


def test_the_output_is_deterministic(tree, capsys):
    tree.row("leaves", "web")["lifetime_days"] = 30
    tree.row("leaves", "web")["consumers"] = ["manifests/missing.yaml"]
    first = tree.run(capsys)
    assert first[0] == 1
    assert tree.run(capsys) == first


def test_a_list_with_nothing_issued_yet_passes(tree, capsys):
    """The list and profiles merge before the creation session makes any key."""
    for section in ("cas", "leaves", "classical"):
        for row in tree.list[section]:
            row.pop("cert", None)
    tree.files = {"kat/kat.key": tree.files["kat/kat.key"]}
    rc, out, _ = tree.run(capsys)
    assert rc == 0, out
    assert "0 certificate(s)" in out


def test_an_empty_list_passes(tree, capsys):
    tree.list = {"version": 1}
    tree.files = {}
    assert tree.run(capsys)[0] == 0


# --- algorithms: the root, the issuing CA and the leaves, no weaker fallback ---------------


@pytest.mark.parametrize("algorithm", ["ML-DSA-87", "SLH-DSA-SHAKE-128f", "EC"])
def test_a_root_on_another_algorithm_is_refused(tree, pki, capsys, algorithm):
    name = "root-%s" % algorithm.lower()
    tree.files["root-1.pem"] = pki.cert(name, pki.key(name, algorithm), "Example Root",
                                        root_ext(), ROOT_NC, not_after=datetime(2041, 1, 1))
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert re.search(r"root-1: public key is %s, the root profile needs SLH-DSA-SHAKE-256s"
                     % re.escape(LABELS[algorithm]), out), out


def test_an_issuing_ca_on_ml_dsa_65_is_refused(tree, pki, capsys):
    tree.files["issuing-1.pem"] = pki.issuing_65()
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "issuing-1: public key is ML-DSA-65, the issuing profile needs ML-DSA-87" in out


def test_a_leaf_signed_on_a_weaker_parameter_set_is_refused(tree, pki, capsys):
    """A chain that verifies end to end, but one link signs with ML-DSA-65."""
    tree.files["issuing-1.pem"] = pki.issuing_65()
    tree.files["leaves/web.pem"] = pki.leaf("web-under-65", issuer="issuing-65")
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: signed with ML-DSA-65, the server profile needs ML-DSA-87" in out
    assert "web: does not chain" not in out


@pytest.mark.parametrize("algorithm", ["ML-DSA-65", "EC"])
def test_a_leaf_on_a_weaker_or_classical_key_is_refused(tree, pki, capsys, algorithm):
    tree.files["leaves/web.pem"] = pki.leaf("web-%s" % algorithm.lower(), algorithm)
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: public key is %s, the server profile needs ML-DSA-87" \
        % LABELS[algorithm] in out


def test_a_classical_certificate_anywhere_under_the_issuing_ca_is_refused(tree, pki, capsys):
    """An unlisted file counts too: nothing classical may sit under R or I."""
    tree.files["leaves/old/stray.pem"] = pki.leaf("stray-ec", "EC")
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "leaves/old/stray.pem: chains to a listed CA but its public key is ECDSA P-384" \
        in out, out


def test_a_classical_row_issued_by_a_listed_ca_is_refused(tree, pki, capsys):
    tree.files["classical/legacy.pem"] = pki.leaf("legacy-under-i", "EC")
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "legacy: a classical certificate under a listed CA" in out


def test_a_classical_certificate_two_levels_down_is_refused(tree, pki, capsys):
    """OpenSSL decides "under R": an unlisted CA below the root, an EC leaf below that."""
    pki.issuing_65()
    tree.files["old/sub-ca.pem"] = pki.issuing_65()
    tree.files["old/ec.pem"] = pki.leaf("ec-under-65", "EC", issuer="issuing-65")
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "old/sub-ca.pem: a CA certificate under a listed CA that no row lists" in out, out
    assert "old/ec.pem: chains to a listed CA but its public key is ECDSA P-384" in out, out


def _case_twin_leaf(pki: Pki) -> Path:
    """An EC leaf the issuing CA's key signed under its name in other letter case."""
    out = pki.dir / "ec-case.pem"
    if out.exists():
        return out
    pki.issuing()
    conf = pki.dir / "twin.cnf"
    conf.write_text("[req]\ndistinguished_name = dn\n[dn]\n[ext]\n"
                    "basicConstraints = critical, CA:TRUE\nkeyUsage = critical, keyCertSign\n"
                    "subjectKeyIdentifier = hash\n")
    twin = pki.dir / "twin.pem"
    pki._run("req", "-x509", "-new", "-key", str(pki.keys["issuing-1"]), "-config", str(conf),
             "-extensions", "ext", "-subj", "/O=example/CN=example issuing", "-out", str(twin))
    csr = pki.dir / "ec-case.csr"
    pki._run("req", "-new", "-key", str(pki.key("ec-case", "EC")), "-subj", "/CN=case",
             "-config", str(conf), "-out", str(csr))
    ext = pki.dir / "ec-case.ext"
    ext.write_text("[ext]\n%s\n" % "\n".join(leaf_ext()))
    pki._run("x509", "-req", "-in", str(csr), "-CA", str(twin), "-CAkey",
             str(pki.keys["issuing-1"]), "-extfile", str(ext), "-extensions", "ext",
             "-set_serial", "0x" + "33" * 16, "-out", str(out))
    return out


@pytest.mark.parametrize("rel, needle", [
    ("leaves/old/ec-case.pem",
     "leaves/old/ec-case.pem: chains to a listed CA but its public key is ECDSA P-384"),
    ("classical/legacy.pem", "legacy: a classical certificate under a listed CA"),
])
def test_a_classical_certificate_under_a_case_folded_issuer_name_is_refused(tree, pki, capsys,
                                                                            rel, needle):
    tree.files[rel] = _case_twin_leaf(pki)
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert needle in out, out


# --- extensions, names and constraints ---------------------------------------------------


def test_an_issuing_ca_without_pathlen_zero_is_refused(tree, pki, capsys):
    pki.root()
    tree.files["issuing-1.pem"] = pki.cert(
        "issuing-nopath", pki.key("issuing-1", "ML-DSA-87"), "Example Issuing",
        issuing_ext(bc="critical, CA:TRUE"), ISSUING_NC, issuer="root-1",
        not_after=datetime(2028, 7, 1))
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "issuing-1: basic constraints are 'CA:TRUE', the profile needs " \
        "'CA:TRUE, pathlen:0'" in out


def test_non_critical_name_constraints_are_refused(tree, pki, capsys):
    pki.root()
    tree.files["issuing-1.pem"] = pki.cert(
        "issuing-nccrit", pki.key("issuing-1", "ML-DSA-87"), "Example Issuing",
        issuing_ext(nc_critical=False), ISSUING_NC, issuer="root-1",
        not_after=datetime(2028, 7, 1))
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "issuing-1: name constraints are not critical" in out


def test_a_root_without_name_constraints_is_refused(tree, pki, capsys):
    tree.files["root-1.pem"] = pki.cert("root-nonc", pki.key("root-nonc", "ML-DSA-87"),
                                        "Example Root", root_ext(nc=None), None,
                                        not_after=datetime(2041, 1, 1))
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "root-1: no name constraints" in out


def test_name_constraints_that_differ_from_the_list_are_refused(tree, capsys):
    tree.row("cas", "issuing-1")["name_constraints"]["permitted_ip"] = ["192.0.2.0/26"]
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "issuing-1: name constraints differ from the list: certificate permits IP " \
        "192.0.2.0/25, list permits IP 192.0.2.0/26" in out


@pytest.mark.parametrize("key, value, needle", [
    ("permitted_dns", "example.net", "permits DNS example.net, outside root-1's permitted names"),
    ("permitted_ip", "203.0.113.0/24",
     "permits IP 203.0.113.0/24, outside root-1's permitted addresses"),
])
def test_issuing_constraints_wider_than_the_root_are_refused(tree, capsys, key, value, needle):
    tree.row("cas", "issuing-1")["name_constraints"][key].append(value)
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "issuing-1: %s" % needle in out


@pytest.mark.parametrize("key, value, needle", [
    ("excluded_dns", ["internal.example.org"],
     "issuing-1: does not exclude DNS internal.example.org, which root-1 excludes"),
    ("excluded_ip", ["::/0", "192.0.2.128/25"],
     "issuing-1: does not exclude IP 192.0.2.128/25, which root-1 excludes"),
])
def test_an_issuing_ca_keeps_every_exclusion_of_its_root(tree, capsys, key, value, needle):
    """A client that ignores its anchor's own constraints still meets the root's exclusions."""
    tree.row("cas", "root-1")["name_constraints"][key] = value
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert needle in out, out


@pytest.mark.parametrize("nc, needle", [
    ({"permitted_ip": ["192.0.2.0/24"], "excluded_ip": ["::/0"]},
     "no permitted DNS name, so DNS names are unconstrained"),
    ({"permitted_dns": ["example.org"]},
     "IPv4 addresses are neither permitted nor excluded, so they are unconstrained"),
    ({"permitted_dns": ["example.org"], "permitted_ip": ["192.0.2.0/24"]},
     "IPv6 addresses are neither permitted nor excluded, so they are unconstrained"),
])
def test_constraints_that_leave_a_name_type_open_are_refused(tree, capsys, nc, needle):
    tree.row("cas", "root-1")["name_constraints"] = nc
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "root-1: %s" % needle in out, out


def test_a_leaf_name_outside_the_constraints_is_refused(tree, capsys):
    tree.row("leaves", "web")["dns"].append("web.example.net")
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: DNS web.example.net is outside issuing-1's name constraints" in out


def test_a_leaf_whose_names_differ_from_the_list_is_refused(tree, capsys):
    tree.row("leaves", "web")["ip"] = ["192.0.2.6"]
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: names differ from the list: certificate has IP 192.0.2.5, list has " \
        "IP 192.0.2.6" in out


@pytest.mark.parametrize("kwargs, needle", [
    ({"ku": "critical, digitalSignature, keyEncipherment"},
     "key usage is 'Digital Signature, Key Encipherment', the profile needs 'Digital Signature'"),
    ({"ku": "digitalSignature"}, "key usage is not critical"),
    ({"eku": "clientAuth"}, "extended key usage is 'TLS Web Client Authentication', the "
                            "profile needs 'TLS Web Server Authentication'"),
    ({"bc": "critical, CA:TRUE"}, "basic constraints are 'CA:TRUE', the profile needs 'CA:FALSE'"),
    ({"bc": "CA:FALSE"}, "basic constraints are not critical"),
    ({"key_ids": False}, "no subject key identifier"),
    ({"key_ids": False}, "no authority key identifier"),
])
def test_a_leaf_outside_its_profile_is_refused(tree, pki, capsys, kwargs, needle):
    label = re.sub(r"\W+", "-", "-".join(map(str, kwargs.values()))).strip("-").lower()
    tree.files["leaves/web.pem"] = pki.leaf("web-%s" % label, **kwargs)
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: %s" % needle in out, out
    # Its issuing CA is still found by its signature alone, outside the profile as it is.
    assert "its signature verifies under" not in out, out


def test_a_leaf_with_name_constraints_is_refused(tree, pki, capsys):
    pki.issuing()
    tree.files["leaves/web.pem"] = pki.cert(
        "web-nc", pki.key("web-nc", "ML-DSA-87"), "web",
        leaf_ext() + ["nameConstraints = critical, @nc"], ISSUING_NC, issuer="issuing-1",
        not_before=T0 + timedelta(days=31) - timedelta(hours=1),
        not_after=T0 + timedelta(days=31 + 90))
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: carries name constraints, a leaf carries none" in out, out


def test_extensions_outside_the_leaf_profile_are_refused(tree, pki, capsys):
    """Exactly the profile's extensions: no policy, CRL or OCSP pointer, nothing private."""
    pki.issuing()
    tree.files["leaves/web.pem"] = pki.cert(
        "web-extra", pki.key("web-extra", "ML-DSA-87"), "web", leaf_ext() + [
            "certificatePolicies = critical, 1.3.6.1.4.1.32473.1",
            "crlDistributionPoints = URI:http://crl.example.org/i.crl",
            "authorityInfoAccess = OCSP;URI:http://ocsp.example.org/",
            "tlsfeature = status_request",
            "1.3.6.1.4.1.32473.7 = ASN1:UTF8String:unlisted",
        ], issuer="issuing-1", not_before=T0 + timedelta(days=31) - timedelta(hours=1),
        not_after=T0 + timedelta(days=31 + 90))
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: carries extensions outside the server profile: 1.3.6.1.4.1.32473.7, " \
        "Authority Information Access, TLS Feature, X509v3 CRL Distribution Points, " \
        "X509v3 Certificate Policies" in out, out


def test_extensions_outside_the_issuing_profile_are_refused(tree, pki, capsys):
    pki.root()
    tree.files["issuing-1.pem"] = pki.cert(
        "issuing-extra", pki.key("issuing-1", "ML-DSA-87"), "Example Issuing",
        issuing_ext() + ["policyConstraints = critical, requireExplicitPolicy:5",
                         "inhibitAnyPolicy = critical, 5",
                         "crlDistributionPoints = URI:http://crl.example.org/r.crl"],
        ISSUING_NC, issuer="root-1", not_after=datetime(2028, 7, 1), serial="0x0d")
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "issuing-1: carries extensions outside the issuing profile: " \
        "X509v3 CRL Distribution Points, X509v3 Inhibit Any Policy, X509v3 Policy Constraints" \
        in out, out


@pytest.mark.parametrize("extension, code", [("subjectKeyIdentifier", 86),
                                             ("authorityKeyIdentifier", 85)])
def test_an_issuing_ca_without_a_key_identifier_does_not_chain(tree, pki, capsys, extension,
                                                               code):
    """-x509_strict needs both on a CA below the root; a self-signed root may omit its
    authority key identifier (RFC 5280 4.2.1.1), as this suite's root does."""
    pki.issuing()
    ext = ["%s = none" % extension if line.startswith(extension) else line
           for line in issuing_ext()]
    tree.files["issuing-1.pem"] = pki.cert(
        "issuing-no-%s" % extension.lower(), pki.keys["issuing-1"], "Example Issuing", ext,
        ISSUING_NC, issuer="root-1", not_after=datetime(2028, 7, 1), serial="0x07")
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert re.search(r"issuing-1: does not chain to root-1: error %d " % code, out), out


@pytest.mark.parametrize("aki", ["", "keyid:always"], ids=["omitted", "carried"])
def test_a_root_may_carry_or_omit_its_authority_key_identifier(tree, pki, capsys, aki):
    """The profile allows both key identifiers on the root and requires neither: RFC 5280
    4.2.1.1 lets a self-signed certificate omit the authority key identifier."""
    if aki:
        tree.files["root-1.pem"] = pki.cert(
            "root-aki", pki.key("root-1", "SLH-DSA-SHAKE-256s"), "Example Root",
            root_ext() + ["authorityKeyIdentifier = %s" % aki], ROOT_NC,
            not_after=datetime(2041, 1, 1), serial="0x01")
    root = mod.parse_certificate(pki.openssl, tree.files["root-1.pem"].read_bytes())
    assert ("Authority Key Identifier" in root.extensions) == bool(aki)
    rc, out, _ = tree.run(capsys)
    assert rc == 0, out


@pytest.mark.parametrize("serial, size", [("0x2a", 1), ("0x7f" + "ab" * 13, 14)])
def test_a_short_serial_is_refused(tree, pki, capsys, serial, size):
    """A random 128-bit serial is shorter than 15 bytes 1 time in 65,536."""
    tree.files["leaves/web.pem"] = pki.leaf("web-serial-%d" % size, serial=serial)
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: serial is %d byte(s), a leaf needs a random serial of at least 15" % size \
        in out, out


def test_a_client_subject_naming_another_link_is_refused(tree, pki, capsys):
    """Mutual-TLS servers match the client's subject CN, which comes from the request."""
    tree.files["leaves/client.pem"] = pki.client("client-cn", cn="other.example.org")
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "client: subject CN other.example.org is not one of the row's DNS names" in out, out


# --- lifetimes ----------------------------------------------------------------------------


def test_a_leaf_longer_than_its_row_is_refused(tree, capsys):
    tree.row("leaves", "web")["lifetime_days"] = 30
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: valid for 90 days 1 hour, the list allows 30 days" in out


def test_the_backdating_allowance_is_one_hour(tree, pki, capsys):
    """90 days and one hour passes (the clean tree); a second hour does not."""
    tree.files["leaves/web.pem"] = pki.leaf(
        "web-long", not_after=T0 + timedelta(days=31 + 90, hours=1))
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: valid for 90 days 2 hours, the list allows 90 days" in out


@pytest.mark.parametrize("row_id, days, needle", [
    ("web", 91, "web: lifetime_days 91 is above the cluster maximum of 90"),
    ("web", 365, "web: lifetime_days 365 is above the cluster maximum of 90"),
    ("client", 400, "client: lifetime_days 400 is above the third-party maximum of 365"),
])
def test_a_row_lifetime_beyond_its_class_maximum_is_refused(tree, capsys, row_id, days, needle):
    tree.row("leaves", row_id)["lifetime_days"] = days
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert needle in out, out


def test_the_class_maxima_follow_the_design():
    assert mod.CLASS_MAX_DAYS == {"cluster": 90, "node": 90, "console": 180, "third-party": 365}


def test_a_leaf_ending_inside_the_issuing_cas_last_30_days_is_refused(tree, pki, capsys):
    tree.files["leaves/web.pem"] = pki.leaf("web-late", not_before=datetime(2028, 5, 1),
                                            not_after=datetime(2028, 6, 15))
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: notAfter 2028-06-15 00:00:00Z is later than issuing-1's notAfter less " \
        "30 days (2028-06-01 00:00:00Z)" in out


def _cert(pki: Pki, path: Path):
    return mod.parse_certificates(pki.openssl, path.read_text())[0]


@pytest.mark.parametrize("profile, extra, needle", [
    ("root", {"years": 15, "days": 1}, "valid for more than 15 years"),
    ("issuing", {"months": 30, "days": 1}, "valid for more than 30 months"),
])
def test_a_ca_beyond_its_lifetime_is_refused(pki, profile, extra, needle):
    cert = _cert(pki, pki.root() if profile == "root" else pki.issuing())
    late = mod.add_months(cert.not_before, 12 * extra.get("years", 0) + extra.get("months", 0))
    cert = dataclasses.replace(cert, not_after=late + timedelta(days=extra["days"]))
    assert any(needle in f for f in mod.lifetime_findings(cert, profile, None, None))
    on_time = dataclasses.replace(cert, not_after=late)
    assert not mod.lifetime_findings(on_time, profile, None, None)


def test_an_issuing_ca_outliving_its_root_is_refused(pki):
    root = _cert(pki, pki.root())
    issuing = _cert(pki, pki.issuing())
    late = dataclasses.replace(issuing, not_before=root.not_after - timedelta(days=400),
                               not_after=root.not_after + timedelta(days=1))
    assert any("outlives its root" in f
               for f in mod.lifetime_findings(late, "issuing", None, root))
    assert not mod.lifetime_findings(issuing, "issuing", None, root)


def test_an_issuing_ca_starting_before_its_root_is_refused(pki):
    """Its 30 months sit inside the root's validity at the start as at the end."""
    root = _cert(pki, pki.root())
    early = dataclasses.replace(_cert(pki, pki.issuing()),
                                not_before=root.not_before - timedelta(days=1))
    assert "notBefore 2025-12-31 00:00:00Z is earlier than its root's (2026-01-01 00:00:00Z)" \
        in mod.lifetime_findings(early, "issuing", None, root)


def test_add_months_clamps_to_the_end_of_the_month():
    assert mod.add_months(datetime(2026, 8, 31), 30) == datetime(2029, 2, 28)
    assert mod.add_months(datetime(2028, 2, 29), 180) == datetime(2043, 2, 28)


# --- chains -------------------------------------------------------------------------------


def test_a_leaf_signed_by_a_look_alike_ca_does_not_chain(tree, pki, capsys):
    pki.rogue()
    tree.files["leaves/web.pem"] = pki.leaf("web-rogue", issuer="rogue")
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert re.search(r"web: does not chain to its anchors root-1: .*unable to get local "
                     r"issuer certificate", out), out


def test_a_root_with_a_corrupted_signature_is_refused(tree, pki, capsys):
    """OpenSSL trusts a CAfile entry as it stands unless asked to check its signature."""
    der = bytearray(_der(pki.root().read_bytes()))
    der[-5] ^= 0xFF
    bad = pki.dir / "root-badsig.pem"
    bad.write_bytes(_pem(bytes(der)))
    tree.files["root-1.pem"] = bad
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert re.search(r"root-1: does not verify as a self-signed root: error 7 ", out), out


def test_a_root_that_another_ca_issued_is_refused(tree, pki, capsys):
    pki.issuing()
    tree.files["root-1.pem"] = pki.cert("root-issued", pki.keys["root-1"], "Example Root",
                                        root_ext(), ROOT_NC, issuer="issuing-1",
                                        not_after=datetime(2041, 1, 1), serial="0x0a")
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "root-1: is not self-issued: issuer CN=Example Issuing,O=Example, subject " \
        "CN=Example Root,O=Example" in out, out
    assert "root-1: does not verify as a self-signed root" in out, out


def test_an_issuing_ca_under_a_look_alike_root_does_not_chain(tree, pki, capsys):
    """Right after the creation session only R and I1 are listed: this is the one chain."""
    pki.issuing()
    pki.twin_root()
    tree.files["issuing-1.pem"] = pki.cert(
        "issuing-twin", pki.keys["issuing-1"], "Example Issuing", issuing_ext(), ISSUING_NC,
        issuer="root-twin", not_after=datetime(2028, 7, 1), serial="0x04")
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "issuing-1: does not chain to root-1" in out, out


@pytest.mark.parametrize("unissued, needles", [
    (["root-1"], ["issuing-1: cannot verify: no committed certificate for root-1",
                  "web: cannot verify: no committed certificate for root-1"]),
    (["root-1", "issuing-1"],
     ["web: cannot verify: no committed certificate for issuing-1, root-1"]),
])
def test_an_issued_certificate_whose_ca_has_none_is_refused(tree, pki, capsys, unissued,
                                                            needles):
    """A leaf from a look-alike CA must not pass because the real CA's file is missing."""
    pki.rogue()
    tree.files["leaves/web.pem"] = pki.leaf("web-rogue", issuer="rogue")
    for rid in unissued:
        tree.row("cas", rid).pop("cert")
        del tree.files["%s.pem" % rid]
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    for needle in needles:
        assert needle in out, out


def test_a_leaf_verifies_against_the_anchors_that_have_a_certificate(tree, pki, capsys):
    """client trusts root-1 and issuing-1; with root-1 unissued it is still checked."""
    tree.row("cas", "root-1").pop("cert")
    del tree.files["root-1.pem"]
    pki.rogue()
    tree.files["leaves/client.pem"] = pki.leaf("client-rogue", issuer="rogue",
                                               dns=["client.example.org"], ip=[],
                                               eku="clientAuth", cn="client.example.org",
                                               not_after=T0 + timedelta(days=31 + 365))
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "client: does not chain to its anchors root-1, issuing-1" in out, out


def test_a_leaf_whose_verifiers_trust_the_issuing_ca_alone_passes(tree, pki, capsys,
                                                                  monkeypatch):
    """A client holding only the issuing CA ends the chain there, below any self-signed root."""
    tree.row("leaves", "web")["anchors"] = ["issuing-1"]
    rc, out, err = tree.run(capsys)
    assert (rc, err) == (0, ""), out
    rc, out, err = run_secrets(tree, [web_secret(pki), anchors_secret(pki)], capsys, monkeypatch)
    assert (rc, err) == (0, ""), out


def test_anchors_outside_the_issuers_chain_are_refused(tree, pki, capsys):
    tree.list["cas"].append({"id": "root-2", "profile": "root",
                             "name_constraints": copy.deepcopy(ROOT_NC)})
    tree.row("leaves", "web")["anchors"] = ["root-2"]
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: anchors root-2 do not include issuing-1 or the CA above it" in out


def test_two_rows_holding_one_key_are_refused(tree, pki, capsys):
    """One key per link and role: a stolen leaf key reaches one link only."""
    web2(tree, pki)
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: holds the same public key as web-2" in out, out
    assert "web-2: holds the same public key as web" in out, out


# --- the issuing CA a leaf's last 30 days count from ---------------------------------------


LATE = ("notAfter 2028-06-15 00:00:00Z is later than issuing-1's notAfter less 30 days "
        "(2028-06-01 00:00:00Z)")


def second_issuing(tree: Tree, pki: Pki, name: str = "issuing-0", key: str = "issuing-0") -> None:
    """issuing-0: a second issuing CA under issuing-1's name, outliving it, as in a rotation.
    It sorts first, so a choice by name alone takes it for every leaf of issuing-1."""
    pki.issuing()
    cert = pki.cert(name, pki.key(key, "ML-DSA-87"), "Example Issuing", issuing_ext(),
                    ISSUING_NC, issuer="root-1", not_before=datetime(2027, 1, 1),
                    not_after=datetime(2029, 7, 1), serial="0x05")
    tree.list["cas"].append({"id": "issuing-0", "profile": "issuing", "issuer": "root-1",
                             "cert": "issuing-0.pem", "name_constraints": copy.deepcopy(ISSUING_NC)})
    tree.files["issuing-0.pem"] = cert


def mid_rotation(tree: Tree, pki: Pki) -> None:
    """web's row has moved to issuing-0 and holds its leaf; issuing-1's leaf may still serve."""
    second_issuing(tree, pki)
    tree.row("leaves", "web")["issuer"] = "issuing-0"
    tree.files["leaves/web.pem"] = pki.leaf("web-next", issuer="issuing-0")


def late_leaf(pki: Pki) -> Path:
    """A leaf of issuing-1 inside issuing-1's last 30 days and well before issuing-0's."""
    return pki.leaf("web-late", not_before=datetime(2028, 5, 1), not_after=datetime(2028, 6, 15))


def test_a_secret_leaf_counts_its_last_30_days_from_the_ca_that_signed_it(tree, pki, capsys,
                                                                          monkeypatch):
    mid_rotation(tree, pki)
    chain = late_leaf(pki).read_bytes() + pki.issuing().read_bytes()
    items = [web_secret(pki, data={"tls.crt": chain, "tls.key": pki.keys["web-late"].read_bytes()}),
             anchors_secret(pki)]
    rc, out, _ = run_secrets(tree, items, capsys, monkeypatch)
    assert rc == 1, out
    assert "apps/web-tls: %s" % LATE in out, out


def test_a_row_leaf_counts_its_last_30_days_from_the_ca_that_signed_it(tree, pki, capsys):
    """The row names issuing-0, but its anchors also hold issuing-1, which signed it."""
    second_issuing(tree, pki)
    tree.row("leaves", "web").update(issuer="issuing-0", anchors=["root-1", "issuing-1"])
    tree.files["leaves/web.pem"] = late_leaf(pki)
    rc, out, _ = tree.run(capsys)
    assert rc == 1, out
    assert "web: %s" % LATE in out, out
    assert "web: is signed by issuing-1, its row names issuing-0" in out, out


def test_an_earlier_certificate_counts_its_last_30_days_from_the_ca_that_signed_it(tree, pki,
                                                                                   capsys):
    mid_rotation(tree, pki)
    tree.files["leaves/old/web-late.pem"] = late_leaf(pki)
    rc, out, _ = tree.run(capsys)
    assert rc == 1, out
    assert "leaves/old/web-late.pem: an earlier certificate of web: %s" % LATE in out, out


def test_a_leaf_that_two_listed_cas_verify_is_refused(tree, pki, capsys, monkeypatch):
    """issuing-1's key certified twice under one name: no signature tells which one issued it."""
    second_issuing(tree, pki, name="issuing-0-again", key="issuing-1")
    rc, out, _ = run_secrets(tree, [web_secret(pki), anchors_secret(pki)], capsys, monkeypatch)
    assert rc == 1, out
    assert "apps/web-tls: its signature verifies under each of issuing-0, issuing-1, so its " \
        "issuing CA is ambiguous" in out, out


# --- certificates under a listed CA that no row names --------------------------------------


def test_an_earlier_certificate_of_a_row_passes(tree, pki, capsys):
    """A session commits each public certificate it issues; last cycle's stays in the tree."""
    tree.files["leaves/old/web-previous.pem"] = pki.leaf("web-previous")
    rc, out, _ = tree.run(capsys)
    assert rc == 0, out
    assert "6 certificate(s)" in out


@pytest.mark.parametrize("kwargs, needle", [
    ({"dns": ["other.example.org"], "ip": []},
     "a certificate under a listed CA whose names no row lists: DNS other.example.org"),
    ({"dns": ["evil.example.net"], "ip": ["203.0.113.9"]},
     "chains to a listed CA but does not verify: error 47 "),
    ({"not_after": datetime(2036, 1, 1)}, "an earlier certificate of web: valid for "),
])
def test_a_stray_certificate_under_a_listed_ca_is_refused(tree, pki, capsys, kwargs, needle):
    label = re.sub(r"\W+", "-", "-".join(map(str, kwargs.values()))).strip("-").lower()
    tree.files["leaves/old/stray.pem"] = pki.leaf("stray-%s" % label, **kwargs)
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "leaves/old/stray.pem: %s" % needle in out, out


# --- private keys under the scanned tree --------------------------------------------------


def test_a_private_key_in_the_tree_is_refused(tree, pki, capsys):
    tree.files["leaves/web.key"] = pki.keys["web"]
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "leaves/web.key: a private key" in out


def test_a_der_private_key_in_the_tree_is_refused(tree, pki, capsys):
    der = pki.dir / "web.der"
    subprocess.run([pki.openssl, "pkey", "-in", str(pki.keys["web"]), "-outform", "DER",
                    "-out", str(der)], check=True, capture_output=True)
    tree.files["leaves/web.bin"] = der
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "leaves/web.bin: a private key" in out


def test_binary_files_in_the_tree_are_refused(tree, pki, capsys):
    """Signing outputs are PEM: a DER certificate, encrypted PKCS#8 or PKCS#12 hides from the
    certificate and key checks, so any binary file is a finding."""
    pki.leaf()
    p12 = pki.dir / "web.p12"
    if not p12.exists():
        pki._run("pkcs12", "-export", "-in", str(pki.leaf()), "-inkey", str(pki.keys["web"]),
                 "-passout", "pass:x", "-out", str(p12))
    tree.files.update({
        "leaves/old/stray.der": pki.der(pki.leaf("stray-ec", "EC"), "stray-ec.der", "x509"),
        "leaves/old/web.p8": pki.der(pki.keys["web"], "web-enc.der", "pkcs8", "-topk8",
                                     "-v2", "aes-256-cbc", "-passout", "pass:x"),
        "leaves/old/web.p12": p12,
    })
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    for rel in ("stray.der", "web.p8", "web.p12"):
        assert "leaves/old/%s: a binary file, which these checks cannot read" % rel in out, out


@pytest.mark.parametrize("rel, target", [
    ("leaves/notes.txt", lambda t: t.root / "outside" / "notes.txt"),
    ("leaves/web.key", lambda t: t.root / "outside" / "web.key"),
    ("leaves/elsewhere", lambda t: t.root / "outside"),
    ("leaves/gone.pem", lambda t: t.root / "nowhere.pem"),
    ("leaves/zz-web.pem", lambda t: t.ca_dir / "leaves" / "web.pem"),
], ids=["file-outside", "key-outside", "directory", "dangling", "file-inside"])
def test_a_symbolic_link_in_the_tree_is_refused_and_never_followed(tree, pki, capsys, rel,
                                                                   target):
    """Git keeps the link, not what it names, and the target may lie outside the tree or
    differ by host: the scan reports the link and reads none of it."""
    outside = tree.root / "outside"
    outside.mkdir()
    (outside / "notes.txt").write_text("a note\n")
    shutil.copyfile(pki.keys["web"], outside / "web.key")
    args = tree.write()
    (tree.ca_dir / rel).symlink_to(target(tree))
    rc = mod.main(args)
    out, _ = capsys.readouterr()
    assert rc == 1, out
    assert "%s: a symbolic link, which these checks never follow" % rel in out, out
    assert "a private key" not in out, out


def test_a_directory_the_scan_cannot_read_exits_two(tree, pki, capsys, monkeypatch):
    """What the walk cannot list hides from every check, so it must not read as a clean tree.
    os.scandir refuses the directory here, because root, as in CI, reads it whatever its mode."""
    tree.files["leaves/old/web.key"] = pki.keys["web"]
    args = tree.write()
    hidden = str(tree.ca_dir / "leaves" / "old")
    real = os.scandir

    def scandir(path="."):
        # shutil.rmtree, under tempfile's cleanup, lists by file descriptor.
        if not isinstance(path, int) and os.fspath(path) == hidden:
            raise PermissionError(errno.EACCES, "Permission denied", hidden)
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    rc = mod.main(args)
    out, err = capsys.readouterr()
    assert rc == 2, out
    assert "cannot read %s: Permission denied" % hidden in err, err


@pytest.mark.parametrize("wrap", [0, 76])
def test_a_base64_encoded_key_in_the_tree_is_refused(tree, pki, capsys, wrap):
    """`kubectl create secret --dry-run=client -o yaml` writes the key base64-encoded."""
    cert = pki.leaf().read_bytes()
    # Blank lines put the key's BEGIN line across a wrapped line break.
    cert += b"\n" * ((40 - len(cert)) % 57 if wrap else 0)
    blob = base64.b64encode(cert + pki.keys["web"].read_bytes()).decode()
    if wrap:
        blob = "|\n" + "\n".join("    " + blob[i:i + wrap] for i in range(0, len(blob), wrap))
    manifest = pki.dir / ("secret-%d.yaml" % wrap)
    manifest.write_text("apiVersion: v1\nkind: Secret\nmetadata:\n  name: web-tls\n"
                        "data:\n  tls.crt: %s\n" % blob)
    tree.files["leaves/web-secret.yaml"] = manifest
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "leaves/web-secret.yaml: a private key, base64-encoded" in out, out


@pytest.mark.parametrize("label", ["TRUSTED CERTIFICATE", "X509 CERTIFICATE", "PKCS7"])
def test_a_pem_block_that_hides_a_certificate_is_refused(tree, pki, capsys, label):
    """OpenSSL loads TRUSTED and X509 CERTIFICATE blocks from a CA file; this check would not."""
    hidden = pki.dir / ("hidden-%s.pem" % label.replace(" ", "-").lower())
    hidden.write_bytes(_pem(_der(pki.leaf("stray-ec", "EC").read_bytes()), label))
    tree.files["leaves/old/hidden.pem"] = hidden
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "leaves/old/hidden.pem: a PEM block labelled %r" % label in out, out


def _cut(pem: bytes) -> bytes:
    """The PEM without its END line."""
    return pem.rstrip().rsplit(b"\n", 1)[0] + b"\n"


@pytest.mark.parametrize("rel, followed", [
    ("leaves/old/cut.pem", False), ("leaves/old/cut.pem", True), ("leaves/web.pem", True)])
def test_a_certificate_block_without_its_end_line_exits_two(tree, pki, capsys, rel, followed):
    """Followed by a whole block, OpenSSL reads the cut one and swallows the whole one, here a
    classical certificate under the issuing CA, so neither may pass uninspected."""
    data = _cut(pki.leaf().read_bytes())
    if followed:
        data += pki.leaf("stray-ec", "EC").read_bytes()
    cut = pki.dir / ("cut-%s-%s.pem" % (rel.replace("/", "-"), followed))
    cut.write_bytes(data)
    tree.files[rel] = cut
    rc, out, err = tree.run(capsys)
    assert rc == 2, out
    assert "a CERTIFICATE block without its END line" in err, err


@pytest.mark.parametrize("label", ["X509 CERTIFICATE", "TRUSTED CERTIFICATE"])
def test_a_row_file_with_a_second_block_exits_two(tree, pki, capsys, label):
    both = pki.dir / ("root-plus-%s.pem" % label.replace(" ", "-").lower())
    both.write_bytes(pki.root().read_bytes() + _pem(_der(pki.legacy().read_bytes()), label))
    tree.files["root-1.pem"] = both
    rc, _, err = tree.run(capsys)
    assert rc == 2
    assert "root-1: root-1.pem holds a PEM block labelled %r; a row's file holds one " \
        "CERTIFICATE block and nothing else" % label in err, err


def test_committed_requests_and_public_keys_pass(tree, pki, capsys):
    """Sessions commit each request they sign; neither a request nor a public key is a
    certificate OpenSSL would load from a CA file."""
    csr = pki.dir / "web-request.csr"
    if not csr.exists():
        pki._run("req", "-new", "-key", str(pki.keys["web"]), "-subj", "/CN=web",
                 "-out", str(csr))
    old_label = pki.dir / "web-request-new.csr"
    old_label.write_bytes(_pem(_der(csr.read_bytes()), "NEW CERTIFICATE REQUEST"))
    public = pki.dir / "web-public.pem"
    if not public.exists():
        pki._run("pkey", "-in", str(pki.keys["web"]), "-pubout", "-out", str(public))
    tree.files.update({"requests/web.csr": csr, "requests/web-new.csr": old_label,
                       "requests/web.pub": public})
    rc, out, err = tree.run(capsys)
    assert (rc, err) == (0, ""), out


def test_a_known_answer_key_that_belongs_to_a_certificate_is_refused(tree, pki, capsys):
    tree.files["kat/kat.key"] = pki.keys["client"]
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "kat/kat.key: a known-answer key that is the key of client" in out


def test_a_known_answer_key_that_is_not_slh_dsa_is_refused(tree, pki, capsys):
    """The known-answer test signs with a throwaway SLH-DSA key; no other key may hide there."""
    tree.files["kat/kat.key"] = pki.key("kat-ml-dsa", "ML-DSA-44")
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "kat/kat.key: a known-answer key that is ML-DSA-44, not SLH-DSA" in out, out


def test_a_key_outside_the_known_answer_list_is_refused(tree, capsys):
    tree.list["known_answer_keys"] = []
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "kat/kat.key: a private key" in out


# --- consumer references ------------------------------------------------------------------


def test_a_missing_consumer_file_is_refused(tree, capsys):
    tree.row("trust_files", "anchors")["consumers"] = ["manifests/gone.yaml"]
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "anchors: consumer manifests/gone.yaml does not exist" in out


@pytest.mark.parametrize("names", ["ca-anchors", "web-tls-old\n      secretName: ca-anchors",
                                   "old-web-tls\n      secretName: ca-anchors"])
def test_a_consumer_that_does_not_name_the_secret_is_refused(tree, capsys, names):
    """The name must stand whole: web-tls-old is another Secret."""
    tree.consumer = "volumes:\n  - secret:\n      secretName: %s\n" % names
    rc, out, _ = tree.run(capsys)
    assert rc == 1
    assert "web: consumer manifests/web.yaml does not name web-tls" in out, out


def test_a_consumer_outside_the_repository_is_a_list_error(tree, capsys):
    tree.row("leaves", "web")["consumers"] = ["../elsewhere.yaml"]
    rc, _, err = tree.run(capsys)
    assert rc == 2
    assert "web: consumers entry '../elsewhere.yaml' must be a relative path inside the " \
        "repository" in err


# --- the list itself: malformed is an operator error --------------------------------------


@pytest.mark.parametrize("mutate, needle", [
    (lambda lst: lst.update(version=2), "version must be 1"),
    (lambda lst: lst.update(extra=1), "unknown key(s) extra"),
    (lambda lst: lst["cas"][1].update(profile="intermediate"), "issuing-1: profile must be one of"),
    (lambda lst: lst["cas"][1].update(issuer="nope"), "issuing-1: issuer 'nope' is not a root row"),
    (lambda lst: lst["leaves"][0].update(issuer="root-1"),
     "web: issuer 'root-1' is not an issuing row"),
    (lambda lst: lst["leaves"][1].update(id="web"), "duplicate id 'web'"),
    (lambda lst: lst["leaves"][1].update(key_location="apps/web-tls"),
     "duplicate key_location 'apps/web-tls'"),
    (lambda lst: lst["leaves"][0].update(key_location="web-tls"),
     "web: key_location 'web-tls' is neither namespace/name nor an absolute path"),
    (lambda lst: lst["leaves"][0].update(cert="leaves/none.pem"),
     "web: cert leaves/none.pem does not exist"),
    (lambda lst: lst["leaves"][0].update(ip=["192.0.2.300"]), "web: '192.0.2.300' is not an address"),
    (lambda lst: lst["leaves"][0].update(dns=[], ip=[]), "web: needs at least one DNS name or address"),
    (lambda lst: lst["leaves"][0].update(anchors=[]), "web: anchors must name at least one CA"),
    (lambda lst: lst["trust_files"][0].update(certs=["web"]),
     "anchors: certs entry 'web' is not a CA row"),
    (lambda lst: lst["cas"][0].update(id="Root_1"), "id 'Root_1' must match"),
    (lambda lst: lst.update(known_answer_keys=["kat/none.key"]),
     "known_answer_keys entry kat/none.key does not exist"),
    (lambda lst: lst["leaves"][0].pop("class"), "web: missing key(s) class"),
    (lambda lst: lst["leaves"][0].update({"class": "edge"}),
     "web: class must be one of cluster, console, node, third-party"),
    (lambda lst: lst["leaves"][0].update({"class": "node"}),
     "web: class node needs an absolute key_location path"),
    (lambda lst: lst["leaves"][0].update({"class": "third-party"}),
     "web: class third-party has no key_location"),
    (lambda lst: lst["leaves"][1].update({"class": "cluster"}),
     "client: class cluster needs a namespace/name key_location"),
    (lambda lst: lst["leaves"][1].update({"class": "console", "key_location": "/etc/x.pem"}),
     "client: class console is for a server leaf"),
    (lambda lst: lst["leaves"][1].update(profile="server"),
     "client: class third-party is for a client leaf"),
    (lambda lst: lst["leaves"][1].update(consumers=["manifests/web.yaml"]),
     "client: consumers need a key_location to look for"),
    (lambda lst: lst.update(cas={}), "list: cas must be a list"),
    (lambda lst: lst.update(leaves=""), "list: leaves must be a list"),
    (lambda lst: lst.update(classical=None), "list: classical must be a list"),
])
def test_a_malformed_list_exits_two(tree, capsys, mutate, needle):
    mutate(tree.list)
    rc, _, err = tree.run(capsys)
    assert rc == 2
    assert needle in err, err


def test_a_list_that_is_not_yaml_exits_two(tree, capsys):
    args = tree.write()
    (tree.ca_dir / "certs.yaml").write_text("cas: [unclosed\n")
    assert mod.main(args) == 2
    assert "not valid YAML" in capsys.readouterr().err


def test_a_missing_list_exits_two(tmp_path, capsys):
    assert mod.main(["--list", str(tmp_path / "certs.yaml")]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_an_unparseable_certificate_exits_two(tree, capsys):
    args = tree.write()
    (tree.ca_dir / "root-1.pem").write_text(
        "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n")
    assert mod.main(args) == 2
    assert "root-1.pem: OpenSSL cannot read the certificate" in capsys.readouterr().err


def test_a_cert_file_with_no_certificate_exits_two(tree, capsys):
    args = tree.write()
    (tree.ca_dir / "root-1.pem").write_text("not a certificate\n")
    assert mod.main(args) == 2
    assert "root-1: root-1.pem holds no certificate" in capsys.readouterr().err


# --- the OpenSSL it runs ------------------------------------------------------------------


def _fake_openssl(tmp_path: Path, version: str) -> str:
    stub = tmp_path / "openssl"
    stub.write_text("#!/bin/sh\necho '%s'\n" % version)
    stub.chmod(0o755)
    return str(stub)


@pytest.mark.parametrize("version", ["OpenSSL 3.4.1 11 Feb 2025", "LibreSSL 3.3.6"])
def test_an_openssl_older_than_3_5_exits_two(tmp_path, capsys, version):
    args = ["--list", str(tmp_path / "certs.yaml"), "--openssl", _fake_openssl(tmp_path, version)]
    (tmp_path / "certs.yaml").write_text("version: 1\n")
    assert mod.main(args) == 2
    assert "OpenSSL 3.5 or later" in capsys.readouterr().err


def test_a_missing_openssl_exits_two(tmp_path, capsys):
    (tmp_path / "certs.yaml").write_text("version: 1\n")
    rc = mod.main(["--list", str(tmp_path / "certs.yaml"),
                   "--openssl", str(tmp_path / "no-such-openssl")])
    assert rc == 2
    assert "OpenSSL 3.5 or later" in capsys.readouterr().err


def test_an_unexpected_exception_exits_two(tree, capsys, monkeypatch):
    """Exit 1 is a finding, which a drift job allows to fail; a crash must not read as one."""
    def boom(*_args, **_kwargs):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(mod, "check_static", boom)
    rc, _, err = tree.run(capsys)
    assert rc == 2
    assert "internal error: RuntimeError: synthetic" in err


# --- --secrets: list-owned Secrets in a live cluster -------------------------------------


def test_list_owned_secrets_pass(tree, pki, capsys, monkeypatch):
    items = [web_secret(pki), anchors_secret(pki),
             secret("other", "unrelated", {"token": b"x"})]
    rc, out, err = run_secrets(tree, items, capsys, monkeypatch)
    assert (rc, err) == (0, ""), out
    assert "list-owned Secrets OK: 2 Secret(s) match their list rows (3 Secret(s) read)" in out


def test_judge_secrets_names_the_owned_secrets(tree, pki):
    tree.write()
    ca_list = mod.load_list(tree.ca_dir / "certs.yaml", tree.root)
    owned, findings = mod.judge_secrets([web_secret(pki), anchors_secret(pki)], ca_list,
                                        pki.openssl)
    assert (owned, findings) == ({"apps/web-tls", "apps/ca-anchors"}, [])


def test_a_key_that_does_not_match_its_certificate_is_refused(tree, pki, capsys, monkeypatch):
    chain = pki.leaf().read_bytes()
    items = [web_secret(pki, data={"tls.crt": chain, "tls.key": pki.keys["client"].read_bytes()}),
             anchors_secret(pki)]
    rc, out, _ = run_secrets(tree, items, capsys, monkeypatch)
    assert rc == 1
    assert "apps/web-tls: the private key does not match the certificate" in out


def test_a_foreign_consistent_pair_is_refused(tree, pki, capsys, monkeypatch):
    """Right name, right label, a key that matches: but not issued by a listed CA."""
    pki.rogue()
    rogue_leaf = pki.leaf("web-rogue", issuer="rogue")
    items = [web_secret(pki, data={"tls.crt": rogue_leaf.read_bytes(),
                                   "tls.key": pki.keys["web-rogue"].read_bytes()}),
             anchors_secret(pki)]
    rc, out, _ = run_secrets(tree, items, capsys, monkeypatch)
    assert rc == 1
    assert re.search(r"apps/web-tls: does not chain to its anchors root-1", out), out
    assert "apps/web-tls: its signature verifies under no listed issuing CA" in out, out


def test_a_secret_leaf_outside_its_profile_is_refused(tree, pki, capsys, monkeypatch):
    other = pki.leaf("web-names", dns=["other.example.org"], ip=[])
    items = [web_secret(pki, data={"tls.crt": other.read_bytes(),
                                   "tls.key": pki.keys["web-names"].read_bytes()}),
             anchors_secret(pki)]
    rc, out, _ = run_secrets(tree, items, capsys, monkeypatch)
    assert rc == 1
    assert "apps/web-tls: names differ from the list" in out


@pytest.mark.parametrize("change, needle", [
    ({"label": "nope"}, "apps/web-tls: labelled %s=nope but no list row has that id"),
    ({"name": "web-tls-2"}, "apps/web-tls-2: labelled %s=web but row web is at apps/web-tls"),
])
def test_a_labelled_secret_without_its_row_is_refused(tree, pki, capsys, monkeypatch, change,
                                                       needle):
    rc, out, _ = run_secrets(tree, [web_secret(pki, **change), anchors_secret(pki)],
                             capsys, monkeypatch)
    assert rc == 1
    assert needle % mod.LABEL in out


def test_an_unlabelled_secret_at_a_row_is_refused(tree, pki, capsys, monkeypatch):
    unlabelled = web_secret(pki)
    del unlabelled["metadata"]["labels"]
    rc, out, _ = run_secrets(tree, [unlabelled, anchors_secret(pki)], capsys, monkeypatch)
    assert rc == 1
    assert "apps/web-tls: list row web names it but its %s label is missing" % mod.LABEL in out


def test_an_issued_row_whose_secret_is_gone_is_refused(tree, pki, capsys, monkeypatch):
    rc, out, _ = run_secrets(tree, [anchors_secret(pki)], capsys, monkeypatch)
    assert rc == 1
    assert "apps/web-tls: list row web names it but the Secret does not exist" in out


def test_a_secret_leaf_whose_anchor_has_no_certificate_is_refused(tree, pki, capsys,
                                                                  monkeypatch):
    tree.row("cas", "root-1").pop("cert")
    del tree.files["root-1.pem"]
    rc, out, _ = run_secrets(tree, [web_secret(pki)], capsys, monkeypatch)
    assert rc == 1
    assert "apps/web-tls: cannot verify: no committed certificate for root-1" in out, out


def test_a_row_not_yet_issued_may_have_no_secret(tree, pki, capsys, monkeypatch):
    tree.row("leaves", "web").pop("cert")
    del tree.files["leaves/web.pem"]
    rc, out, _ = run_secrets(tree, [anchors_secret(pki)], capsys, monkeypatch)
    assert rc == 0, out


@pytest.mark.parametrize("pems, needle", [
    (lambda p: p.root().read_bytes(), "certificates differ from the list's: missing issuing-1"),
    (lambda p: p.root().read_bytes() + p.issuing().read_bytes() + p.rogue().read_bytes(),
     "certificates differ from the list's: 1 not in the list"),
    (lambda p: p.root().read_bytes() + p.keys["web"].read_bytes(),
     "a trust file holds a private key"),
])
def test_a_trust_file_secret_must_hold_exactly_the_listed_cas(tree, pki, capsys, monkeypatch,
                                                              pems, needle):
    rc, out, _ = run_secrets(tree, [web_secret(pki), anchors_secret(pki, pems(pki))],
                             capsys, monkeypatch)
    assert rc == 1
    assert "apps/ca-anchors: %s" % needle in out, out


def test_a_leaf_secret_with_no_key_is_refused(tree, pki, capsys, monkeypatch):
    items = [web_secret(pki, data={"tls.crt": pki.leaf().read_bytes()}), anchors_secret(pki)]
    rc, out, _ = run_secrets(tree, items, capsys, monkeypatch)
    assert rc == 1
    assert "apps/web-tls: holds 0 private keys, a leaf Secret needs exactly one" in out


def test_a_secret_leaf_longer_than_its_row_is_refused(tree, pki, capsys, monkeypatch):
    tree.row("leaves", "web")["lifetime_days"] = 30
    rc, out, _ = run_secrets(tree, [web_secret(pki), anchors_secret(pki)], capsys, monkeypatch)
    assert rc == 1
    assert "apps/web-tls: valid for 90 days 1 hour, the list allows 30 days" in out, out


def test_a_secret_under_a_row_beyond_its_class_maximum_is_refused(tree, pki, capsys,
                                                                  monkeypatch):
    """A Secret is judged against its row, so the rows meet the list policy first: a 365-day
    cluster row and the 365-day leaf it names would otherwise pass."""
    long_leaf = pki.leaf("web-365", not_after=T0 + timedelta(days=31 + 365))
    tree.row("leaves", "web")["lifetime_days"] = 365
    tree.files["leaves/web.pem"] = long_leaf
    chain = long_leaf.read_bytes() + pki.issuing().read_bytes()
    items = [web_secret(pki, data={"tls.crt": chain,
                                   "tls.key": pki.keys["web-365"].read_bytes()}),
             anchors_secret(pki)]
    rc, out, _ = run_secrets(tree, items, capsys, monkeypatch)
    assert rc == 1, out
    assert "web: lifetime_days 365 is above the cluster maximum of 90" in out, out


def test_a_secret_leaf_key_that_is_not_seed_only_is_refused(tree, pki, capsys, monkeypatch):
    """The same key, written in OpenSSL's expanded form."""
    expanded = subprocess.run([pki.openssl, "pkey", "-in", str(pki.keys["web"]), "-provparam",
                               "ml-dsa.output_formats=priv-only"], capture_output=True,
                              check=True).stdout
    chain = pki.leaf().read_bytes() + pki.issuing().read_bytes()
    items = [web_secret(pki, data={"tls.crt": chain, "tls.key": expanded}), anchors_secret(pki)]
    rc, out, _ = run_secrets(tree, items, capsys, monkeypatch)
    assert rc == 1
    assert "apps/web-tls: the private key is not seed-only" in out, out
    assert "does not match" not in out, out


def test_two_secrets_holding_one_key_are_refused(tree, pki, capsys, monkeypatch):
    web2(tree, pki)
    chain = pki.certs["web-2"].read_bytes() + pki.issuing().read_bytes()
    second = web_secret(pki, name="web-2-tls", label="web-2",
                        data={"tls.crt": chain, "tls.key": pki.keys["web"].read_bytes()})
    rc, out, _ = run_secrets(tree, [web_secret(pki), second, anchors_secret(pki)], capsys,
                             monkeypatch)
    assert rc == 1
    assert "apps/web-tls: holds the same public key as apps/web-2-tls" in out, out
    assert "apps/web-2-tls: holds the same public key as apps/web-tls" in out, out


@pytest.mark.parametrize("extra, needle", [
    (lambda p: _pem(_der(p.legacy().read_bytes()), "TRUSTED CERTIFICATE"),
     "data key ca.crt holds a PEM block labelled 'TRUSTED CERTIFICATE'"),
    (lambda p: _pem(_der(p.legacy().read_bytes()), "X509 CERTIFICATE"),
     "data key ca.crt holds a PEM block labelled 'X509 CERTIFICATE'"),
    (lambda p: b"# a note\n", "data key ca.crt holds bytes outside PEM blocks"),
])
def test_a_trust_secret_holding_anything_else_is_refused(tree, pki, capsys, monkeypatch, extra,
                                                         needle):
    """OpenSSL would load a TRUSTED CERTIFICATE block as one more anchor."""
    pems = pki.root().read_bytes() + pki.issuing().read_bytes() + extra(pki)
    rc, out, _ = run_secrets(tree, [web_secret(pki), anchors_secret(pki, pems)], capsys,
                             monkeypatch)
    assert rc == 1
    assert "apps/ca-anchors: %s" % needle in out, out


def test_a_secret_certificate_block_without_its_end_line_is_refused(tree, pki, capsys,
                                                                   monkeypatch):
    """OpenSSL reads the cut leaf and swallows the whole block after it, a second leaf on the
    same key: the Secret holds two leaves, not the one the check would judge."""
    pki.rogue()
    second = pki.leaf("web-rogue-key", issuer="rogue", key=pki.keys["web"])
    chain = _cut(pki.leaf().read_bytes()) + second.read_bytes() + pki.issuing().read_bytes()
    items = [web_secret(pki, data={"tls.crt": chain, "tls.key": pki.keys["web"].read_bytes()}),
             anchors_secret(pki)]
    rc, out, _ = run_secrets(tree, items, capsys, monkeypatch)
    assert rc == 1, out
    assert "apps/web-tls: data key tls.crt holds bytes outside PEM blocks" in out, out


@pytest.mark.parametrize("items", [
    lambda p, bad: [web_secret(p, data={"tls.crt": bad}), anchors_secret(p)],
    lambda p, bad: [web_secret(p), anchors_secret(p, p.root().read_bytes() + bad
                                                   + p.keys["web"].read_bytes())],
], ids=["leaf-without-a-key", "trust-file-with-a-key"])
def test_an_unreadable_secret_certificate_beside_another_fault_exits_two(tree, pki, capsys,
                                                                        monkeypatch, items):
    """Another fault in the same Secret must not end its inspection before every certificate
    is read: what could not be read exits 2, never 1."""
    broken = b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
    rc, out, err = run_secrets(tree, items(pki, broken), capsys, monkeypatch)
    assert rc == 2, out
    assert "OpenSSL cannot read the certificate" in err, err


def test_a_secret_certificate_openssl_cannot_read_exits_two(tree, pki, capsys, monkeypatch):
    """Nothing that failed to inspect may exit 1, the code a drift job lets fail."""
    broken = b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
    items = [web_secret(pki, data={"tls.crt": broken, "tls.key": pki.keys["web"].read_bytes()}),
             anchors_secret(pki)]
    rc, out, err = run_secrets(tree, items, capsys, monkeypatch)
    assert rc == 2, out
    assert "apps/web-tls: OpenSSL cannot read the certificate" in err, err


@pytest.mark.parametrize("extra", [(), ("--status-command", "task pki:status")])
def test_the_remedy_names_the_status_command_when_given(tree, pki, capsys, monkeypatch, extra):
    rc, out, _ = run_secrets(tree, [anchors_secret(pki)], capsys, monkeypatch, extra)
    assert rc == 1
    assert "Never delete a list-owned Secret" in out
    assert ("First run: task pki:status" in out) == bool(extra), out


@pytest.mark.parametrize("payload, needle", [
    ("", "cannot parse stdin as JSON"),
    ('{"kind": "List", "items": []}', "no Secrets on stdin"),
    ('{"kind": "List"}', "stdin is not a Secret list"),
])
def test_unreadable_secrets_input_exits_two(tree, capsys, monkeypatch, payload, needle):
    rc, _, err = run_secrets(tree, payload, capsys, monkeypatch)
    assert rc == 2
    assert needle in err


def test_a_malformed_list_exits_two_in_secrets_mode(tree, pki, capsys, monkeypatch):
    tree.list["leaves"][0]["issuer"] = "nope"
    rc, _, err = run_secrets(tree, [web_secret(pki)], capsys, monkeypatch)
    assert rc == 2
    assert "web: issuer 'nope' is not an issuing row" in err


def test_secrets_mode_crash_exits_two(tree, pki, capsys, monkeypatch):
    def boom(*_args, **_kwargs):
        raise KeyError("synthetic")
    monkeypatch.setattr(mod, "judge_secrets", boom)
    rc, _, err = run_secrets(tree, [web_secret(pki)], capsys, monkeypatch)
    assert rc == 2
    assert "internal error: KeyError" in err


# --- the shipped example ------------------------------------------------------------------


def test_the_shipped_example_list_loads_and_keeps_its_own_rules(tmp_path):
    """examples/ca-certs.example.yaml: every section, no certificate yet, no finding."""
    example = Path(__file__).resolve().parent.parent / "examples" / "ca-certs.example.yaml"
    ca_list = mod.load_list(example, tmp_path)
    assert {k: len(v) for k, v in ca_list.sections.items()} == {
        "cas": 2, "leaves": 4, "trust_files": 2, "classical": 1}
    assert not any(row.get("cert") for row in ca_list.rows.values())
    assert mod.list_findings(ca_list) == []


# --- helpers ------------------------------------------------------------------------------


@pytest.mark.parametrize("text, expected", [
    ("IP:192.0.2.0/255.255.255.0", ("IP", "192.0.2.0/24")),
    ("IP:0:0:0:0:0:0:0:0/0:0:0:0:0:0:0:0", ("IP", "::/0")),
    ("IP:2001:DB8:0:0:0:0:0:0/FFFF:FFFF:0:0:0:0:0:0", ("IP", "2001:db8::/32")),
    ("DNS:Example.ORG.", ("DNS", "example.org")),
])
def test_constraint_entries_normalise(text, expected):
    assert mod.parse_general_name(text, network=True) == expected


def test_a_non_contiguous_netmask_is_refused():
    with pytest.raises(ValueError):
        mod.parse_general_name("IP:192.0.2.0/255.0.255.0", network=True)
