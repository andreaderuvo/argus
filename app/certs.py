"""An https address beside the http one, with a certificate authority of the person's own.

Over plain http to a network address a browser refuses the microphone (and installing as an app,
and push): only a secure context may ask for it. A certificate signed by nobody makes every browser
complain, and argus-bridge's window refuses it outright; a public one needs a domain and the internet.
So Argus makes a small authority of its own (ten years), and with it a certificate for this machine's
names and addresses. The authority's *public* certificate is installed once on each device — then
Chrome, Safari, an iPhone and argus-bridge's window trust the https address with no warning. Its
private key never leaves `https/` beside the config.

The http address keeps working: `https_listen` adds a second one (main.serve_both), so no device has
to sign in again until it moves over (2026-12-15: "is there no way to trust a browser, a self-signed
certificate or something like that?").

The server certificate lasts 397 days (Apple refuses longer ones) and is made again at start when it
has under 30 days left, or when the machine's names changed.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import socket
from pathlib import Path

CA_DAYS = 3650
LEAF_DAYS = 397
RENEW_BEFORE = dt.timedelta(days=30)
CA_NAME = "Argus local authority"


def folder(config_path: Path) -> Path:
    return config_path.parent / "https"


def paths(config_path: Path) -> dict[str, Path]:
    d = folder(config_path)
    return {"ca_cert": d / "argus-ca.crt", "ca_key": d / "argus-ca.key",
            "cert": d / "argus.crt", "key": d / "argus.key", "names": d / "names.json"}


def machine_names(addresses: list[str] | None = None) -> list[str]:
    """What a device may type to reach this machine: its names, its addresses, and loopback."""
    names = {"localhost", "127.0.0.1"}
    for n in (socket.gethostname(), socket.getfqdn()):
        if n:
            names.add(n)
            names.add(n.split(".")[0])
    for a in addresses or []:
        names.add(a)
    return sorted(n for n in names if n and n != "localhost.localdomain")


def _key():
    from cryptography.hazmat.primitives.asymmetric import rsa
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _write_key(path: Path, key) -> None:
    from cryptography.hazmat.primitives import serialization
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                       serialization.NoEncryption()))
    path.chmod(0o600)


def _load(cert_path: Path, key_path: Path):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    return (x509.load_pem_x509_certificate(cert_path.read_bytes()),
            serialization.load_pem_private_key(key_path.read_bytes(), password=None))


def make_ca(p: dict[str, Path]):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import NameOID
    key = _key()
    host = socket.gethostname().split(".")[0] or "this machine"
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{CA_NAME} ({host})"),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Argus")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=CA_DAYS))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                                         key_encipherment=False, data_encipherment=False, key_agreement=False,
                                         encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    _write_key(p["ca_key"], key)
    p["ca_cert"].write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert, key


def make_leaf(p: dict[str, Path], names: list[str], ca_cert, ca_key) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    key = _key()
    alt = []
    for n in names:
        try:
            alt.append(x509.IPAddress(ipaddress.ip_address(n)))
        except ValueError:
            alt.append(x509.DNSName(n))
    now = dt.datetime.now(dt.timezone.utc)
    first = next((n for n in names if not n[0].isdigit() and n != "localhost"), names[0])
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, first)]))
            .issuer_name(ca_cert.subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=LEAF_DAYS))
            .add_extension(x509.SubjectAlternativeName(alt), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=True, content_commitment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                         crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    _write_key(p["key"], key)
    # The chain: the server's certificate, then the authority's.
    p["cert"].write_bytes(cert.public_bytes(serialization.Encoding.PEM) + ca_cert.public_bytes(serialization.Encoding.PEM))
    p["names"].write_text(json.dumps(names))


def ensure(config_path: Path, addresses: list[str] | None = None) -> dict[str, Path]:
    """The authority (made once) and a current certificate for this machine's names; what was made, said."""
    from cryptography import x509
    p = paths(config_path)
    folder(config_path).mkdir(mode=0o700, parents=True, exist_ok=True)
    if p["ca_cert"].is_file() and p["ca_key"].is_file():
        ca_cert, ca_key = _load(p["ca_cert"], p["ca_key"])
    else:
        ca_cert, ca_key = make_ca(p)
    names = machine_names(addresses)
    stale = True
    if p["cert"].is_file() and p["key"].is_file():
        try:
            leaf = x509.load_pem_x509_certificate(p["cert"].read_bytes())
            had = json.loads(p["names"].read_text()) if p["names"].is_file() else []
            left = leaf.not_valid_after_utc - dt.datetime.now(dt.timezone.utc)
            stale = left < RENEW_BEFORE or not set(names) <= set(had) or leaf.issuer != ca_cert.subject
        except (ValueError, OSError):
            stale = True
    if stale:
        make_leaf(p, names, ca_cert, ca_key)
    return p


def ca_fingerprint(ca_cert_path: Path) -> str:
    """SHA-256 of the authority, as an iPhone or a Mac shows it: to check the file installed is this one."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
    raw = cert.fingerprint(hashes.SHA256()).hex().upper()
    return " ".join(raw[i:i + 2] for i in range(0, len(raw), 2))
