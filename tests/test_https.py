"""The https address beside the http one, with an authority of Argus's own (app/certs.py)."""

from __future__ import annotations

import os
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

from app import certs

ROOT = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def listening_socket_is_close_on_exec(pid: int, port: int) -> bool:
    """The socket listening on `port` in process `pid` carries O_CLOEXEC (read from /proc)."""
    inodes = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        for line in Path(table).read_text().splitlines()[1:]:
            f = line.split()
            if f[3] == "0A" and int(f[1].rsplit(":", 1)[1], 16) == port:
                inodes.add(f[9])
    found = False
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        try:
            target = os.readlink(fd)
        except OSError:
            continue
        if target.startswith("socket:[") and target[8:-1] in inodes:
            found = True
            flags = next(int(x.split()[1], 8) for x in (Path(f"/proc/{pid}/fdinfo/{fd.name}").read_text().splitlines()) if x.startswith("flags:"))
            if not flags & 0o2000000:
                return False
    return found


def test_the_authority_signs_a_certificate_for_the_machine_s_names(tmp_path):
    cfg = tmp_path / "config.yaml"
    p = certs.ensure(cfg, ["192.0.2.7"])
    for key in ("ca_cert", "ca_key", "cert", "key"):
        assert p[key].is_file()
    assert oct(p["ca_key"].stat().st_mode & 0o777) == "0o600" and oct(p["key"].stat().st_mode & 0o777) == "0o600"
    from cryptography import x509
    leaf = x509.load_pem_x509_certificate(p["cert"].read_bytes())
    alt = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "localhost" in alt.get_values_for_type(x509.DNSName)
    assert [str(a) for a in alt.get_values_for_type(x509.IPAddress)] >= ["127.0.0.1"]
    assert "192.0.2.7" in {str(a) for a in alt.get_values_for_type(x509.IPAddress)}
    # Short enough for Apple (398 days at most).
    assert (leaf.not_valid_after_utc - leaf.not_valid_before_utc).days <= 398
    # Signed by the authority, which a client trusting that one file accepts.
    ctx = ssl.create_default_context(cafile=str(p["ca_cert"]))
    assert ctx.cert_store_stats()["x509_ca"] == 1
    assert len(certs.ca_fingerprint(p["ca_cert"]).split()) == 32


def test_it_is_made_once_and_again_only_when_the_names_change(tmp_path):
    cfg = tmp_path / "config.yaml"
    p = certs.ensure(cfg, ["192.0.2.7"])
    ca, leaf = p["ca_cert"].read_bytes(), p["cert"].read_bytes()
    certs.ensure(cfg, ["192.0.2.7"])
    assert p["cert"].read_bytes() == leaf, "nothing changed, nothing made"
    certs.ensure(cfg, ["192.0.2.8"])
    assert p["cert"].read_bytes() != leaf, "a new address: a new certificate"
    assert p["ca_cert"].read_bytes() == ca, "the authority installed on the devices stays the same"


def test_https_is_turned_on_and_off_beside_http_without_a_restart(tmp_path):
    http, https = free_port(), free_port()
    token = "t" * 32
    sock = f"argus-https-{os.getpid()}"
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"token": token, "listen": f"127.0.0.1:{http}", "roots": [str(tmp_path)], "tmux_socket": sock}))
    env = dict(os.environ, HOME=str(tmp_path), ARGUS_OLD_TOOLS="off")
    proc = subprocess.Popen([sys.executable, "-m", "app.main", "--config", str(cfg), "--socket", sock], env=env, cwd=ROOT,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    h = {"authorization": f"Bearer {token}"}
    base = f"http://127.0.0.1:{http}"
    try:
        for _ in range(150):
            try:
                if httpx.get(f"{base}/api/https", headers=h).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        assert httpx.get(f"{base}/argus-ca.crt").status_code == 404, "no authority before https is on"
        said = httpx.post(f"{base}/api/https", headers=h, json={"on": True, "port": https}, timeout=60).json()
        assert said["running"] and said["port"] == https and said["fingerprint"]
        ca = httpx.get(f"{base}/argus-ca.crt")          # public: a device fetches it before it trusts anything
        assert ca.status_code == 200 and b"BEGIN CERTIFICATE" in ca.content
        (tmp_path / "ca.pem").write_bytes(ca.content)
        trusted = ssl.create_default_context(cafile=str(tmp_path / "ca.pem"))
        assert httpx.get(f"https://localhost:{https}/api/https", headers=h, verify=trusted).status_code == 200
        assert httpx.get(f"https://localhost:{https}/api/https", verify=trusted).status_code == 401, "the same gate"
        assert f"https_listen: 127.0.0.1:{https}" in cfg.read_text()
        # Not handed down to what Argus starts: a terminal's tmux client kept the port open after it was off.
        assert listening_socket_is_close_on_exec(proc.pid, https)
        # The http address never stopped.
        assert httpx.get(f"{base}/api/https", headers=h).status_code == 200
        # Off: the address goes, the line is cleared.
        assert not httpx.post(f"{base}/api/https", headers=h, json={"on": False}).json()["running"]
        # Really gone: the port refuses (it once went on accepting connections nobody answered).
        time.sleep(0.3)
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", https)) != 0, "the port still listens"
        with pytest.raises(httpx.HTTPError):
            httpx.get(f"https://localhost:{https}/", verify=trusted, timeout=3)
        assert "https_listen: ''" in cfg.read_text()
        # A port already taken is said, and nothing breaks.
        with socket.socket() as held:
            held.bind(("127.0.0.1", https))
            held.listen()
            r = httpx.post(f"{base}/api/https", headers=h, json={"on": True, "port": https}, timeout=60)
            assert r.status_code == 409 and "not free" in r.text
        assert httpx.get(f"{base}/api/https", headers=h).status_code == 200
        # On again, and a restart brings it back by itself.
        httpx.post(f"{base}/api/https", headers=h, json={"on": True, "port": https}, timeout=60)
    finally:
        proc.terminate()
        proc.wait(timeout=20)
    proc = subprocess.Popen([sys.executable, "-m", "app.main", "--config", str(cfg), "--socket", sock], env=env, cwd=ROOT,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(150):
            try:
                if httpx.get(f"https://localhost:{https}/api/https", headers=h, verify=trusted).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        else:
            pytest.fail("https did not come back after a restart")
    finally:
        proc.terminate()
        proc.wait(timeout=20)
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)


def test_the_command_line_turns_it_on_for_a_run(tmp_path):
    http, https = free_port(), free_port()
    token = "t" * 32
    sock = f"argus-httpscli-{os.getpid()}"
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"token": token, "listen": f"127.0.0.1:{http}", "roots": [str(tmp_path)], "tmux_socket": sock}))
    env = dict(os.environ, HOME=str(tmp_path), ARGUS_OLD_TOOLS="off")
    proc = subprocess.Popen([sys.executable, "-m", "app.main", "--config", str(cfg), "--socket", sock, "--https", str(https)],
                            env=env, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(150):
            try:
                said = httpx.get(f"https://localhost:{https}/api/https", headers={"authorization": f"Bearer {token}"}, verify=False)
                break
            except httpx.HTTPError:
                time.sleep(0.2)
        else:
            pytest.fail("no https from --https")
        assert said.json()["running"] and said.json()["port"] == https
        assert "https_listen" not in cfg.read_text(), "the command line is for this run; Settings keeps a choice"
    finally:
        proc.terminate()
        proc.wait(timeout=20)
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)
