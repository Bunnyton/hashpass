"""Tier2: HTTPS pool certificates are verified; a self-signed one is trusted only via HASHPASS_TLS_CAFILE."""
import shutil
import socket
import ssl
import subprocess
import threading
import urllib.request
from http import HTTPStatus
from pathlib import Path

import pytest

from hashpass.imagestore.store import ImageStore
from hashpass.registry import remote
from hashpass.registry.passwords import UserStore
from hashpass.registry.remote import PoolUnavailableError, RemoteRegistry
from hashpass.registry.server import make_server


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _self_signed(tmp_path: Path, san: str = "DNS:localhost,IP:127.0.0.1") -> tuple[Path, Path]:
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(   # a throwaway self-signed cert for the test
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
         "-out", str(cert), "-days", "1", "-subj", "/CN=localhost",
         "-addext", f"subjectAltName={san}"],
        check=True, capture_output=True)
    return cert, key


@pytest.mark.tier2
@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")
def test_pinned_cafile_https_pool_is_used_and_scheme_is_detected(tmp_path, monkeypatch):
    # With the pool cert pinned explicitly (HASHPASS_TLS_CAFILE) the client reaches it, and figures
    # out the scheme so a bare host:port (and even a wrong http://) still reaches the HTTPS pool.
    cert, key = _self_signed(tmp_path)
    monkeypatch.setenv("HASHPASS_TLS_CAFILE", str(cert))
    ctx = ssl.create_default_context(cafile=str(cert))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         urllib.request.HTTPSHandler(context=ctx))
    monkeypatch.setattr(remote, "_DIRECT", opener)   # the opener is built at import time
    port = _free_port()
    users = UserStore(tmp_path / "users.json")
    users.add("admin", "pass123!", role="admin")
    server = make_server(ImageStore(tmp_path / "store"), users, b"0" * 32,
                         host="127.0.0.1", port=port, certfile=cert, keyfile=key)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert RemoteRegistry(f"https://127.0.0.1:{port}").login("admin", "pass123!")  # explicit https
        assert RemoteRegistry(f"127.0.0.1:{port}").login("admin", "pass123!")          # no scheme -> https
        assert RemoteRegistry(f"http://127.0.0.1:{port}").login("admin", "pass123!")   # http -> https fallback
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.mark.tier2
@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")
def test_silent_tcp_client_does_not_block_other_https_requests(tmp_path):
    # A client that opens TCP and never starts the TLS handshake (port scanners, half-open mobile
    # connections -- routine on a public IP) must not stall the accept loop: with the handshake
    # done in `accept()` on the serving thread, ONE such client froze the whole pool (accept
    # backlog full, every login timing out) until it went away.
    cert, key = _self_signed(tmp_path)
    port = _free_port()
    server = make_server(ImageStore(tmp_path / "store"), UserStore(tmp_path / "users.json"),
                         b"0" * 32, host="127.0.0.1", port=port, certfile=cert, keyfile=key)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    silent = socket.create_connection(("127.0.0.1", port))   # TCP only, never a ClientHello
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                             urllib.request.HTTPSHandler(context=ctx))
        with opener.open(f"https://127.0.0.1:{port}/", timeout=5) as resp:   # anonymous page
            assert resp.status == HTTPStatus.OK
    finally:
        silent.close()          # first: frees a pre-fix accept loop so shutdown() can return
        server.shutdown()
        thread.join(timeout=5)


@pytest.mark.tier2
@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")
def test_self_signed_https_pool_is_rejected_without_explicit_trust(tmp_path, monkeypatch):
    # С1: an unverifiable cert must NOT be silently trusted (password/token/image would go to a MITM).
    monkeypatch.delenv("HASHPASS_TLS_CAFILE", raising=False)
    cert, key = _self_signed(tmp_path)
    port = _free_port()
    users = UserStore(tmp_path / "users.json")
    users.add("admin", "pass123!", role="admin")
    server = make_server(ImageStore(tmp_path / "store"), users, b"0" * 32,
                         host="127.0.0.1", port=port, certfile=cert, keyfile=key)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(PoolUnavailableError, match="CERTIFICATE_VERIFY_FAILED"):
            RemoteRegistry(f"https://127.0.0.1:{port}").login("admin", "pass123!")
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.mark.tier2
@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")
def test_terminal_worker_trusts_only_this_listener_without_public_dns(tmp_path, monkeypatch):
    cert, key = _self_signed(tmp_path, "DNS:labs.example.test")
    leaf = cert.read_text()
    other = tmp_path / "other"
    other.mkdir()
    wrong_cert, _ = _self_signed(other, "DNS:labs.example.test")
    cert.write_text(leaf + wrong_cert.read_text())  # fullchain: extra certificates are not worker trust anchors
    monkeypatch.setenv("HASHPASS_TERMINAL_POOL_URL", "https://old-domain.invalid")
    users = UserStore(tmp_path / "users.json")
    users.add("student", "pass123!", role="student")
    server = make_server(ImageStore(tmp_path / "store"), users, b"0" * 32,
                         certfile=cert, keyfile=key, web_terminal=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = server.pool.terminal_pool_url
        assert url == f"https://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(remote, "_terminal_openers", {})
        assert server.pool.terminal_certificate.strip() == leaf.strip()
        remote.trust_terminal_listener(url, wrong_cert.read_text())
        with pytest.raises(PoolUnavailableError, match="CERTIFICATE_VERIFY_FAILED"):
            RemoteRegistry(url).login("student", "pass123!")
        remote.trust_terminal_listener(url, server.pool.terminal_certificate)
        token = RemoteRegistry(url).login("student", "pass123!")
        assert isinstance(RemoteRegistry(url).catalog(token=token), list)
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
