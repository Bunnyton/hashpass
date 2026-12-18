import json
import runpy
import socket
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

MODULE = Path(__file__).resolve().parents[2] / "content/tasks/docker-run/data/docker/bin/publish_ports.py"


@pytest.mark.tier1
@pytest.mark.parametrize("existing", [False, True])
def test_rootful_port_forward_starts_only_for_a_new_network_namespace(monkeypatch, existing):
    sync_ports = runpy.run_path(str(MODULE))["sync_ports"]
    ports = sync_ports.__globals__
    payload = {"container_id": "a" * 64, "networks": {"extra": {"interface_name": "eth1"}},
               "port_mappings": [{"host_ip": "127.0.0.1", "host_port": 80, "container_port": 8080,
                                  "protocol": "tcp", "range": 1}]}
    links = [{"ifname": "eth1", "addr_info": [{"scope": "global", "local": "10.89.0.2"}]}]
    if existing:
        links.append({"ifname": "eth0", "addr_info": [{"scope": "global", "local": "10.88.0.2"}]})
    calls = []
    monkeypatch.setattr(ports["subprocess"], "check_output", lambda _cmd: json.dumps(links))
    monkeypatch.setitem(ports, "start", lambda *args: calls.append(args))
    # Keep the Unix socket path below Linux's 108-byte limit.
    with TemporaryDirectory(dir="/tmp") as directory:
        root = Path(directory)
        monkeypatch.setitem(ports, "ROOT", root)
        sync_ports("setup", "/proc/self/ns/net", payload)
        expected = [] if existing else [(root / payload["container_id"], payload, "/proc/self/ns/net", "10.89.0.2")]
        assert calls == expected


@pytest.mark.tier1
def test_forward_reloads_the_child_ip_after_disconnecting_its_network(monkeypatch):
    sync_ports = runpy.run_path(str(MODULE))["sync_ports"]
    ports = sync_ports.__globals__
    ident = "a" * 64
    payload = {"container_id": ident, "port_mappings": [{"host_port": 80, "container_port": 8080}]}
    links = [{"ifname": "eth1", "addr_info": [{"scope": "global", "local": "10.89.0.2"}]}]
    monkeypatch.setattr(ports["subprocess"], "check_output", lambda _cmd: json.dumps(links))
    with TemporaryDirectory(dir="/tmp") as directory, socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as api:
        root = Path(directory)
        monkeypatch.setitem(ports, "ROOT", root)
        state = root / (ident + ".ip")
        state.write_text("10.88.0.2")
        (root / "rp").mkdir()
        api.bind(str(root / "rp" / ident))
        api.listen()
        api.settimeout(3)

        def reply_to_reload() -> bytes:
            connection, _ = api.accept()
            with connection:
                request = connection.recv(1024)
                connection.sendall(b"OK")
                return request

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(reply_to_reload)
            sync_ports("teardown", "/proc/self/ns/net", payload)
            assert result.result() == b'"10.89.0.2"\n'
        assert state.read_text() == "10.89.0.2"
