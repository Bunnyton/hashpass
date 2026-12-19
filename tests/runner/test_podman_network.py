import subprocess
from unittest.mock import Mock

import pytest

from hashpass.runner.podman_network import (
    _guest_ports,
    _preview,
    _published_ports,
    _stop_helper,
    _sync,
    run_podman_console,
)


@pytest.mark.tier1
def test_preview_uses_only_published_external_ports():
    published = """\
9babdc0868e6	80/tcp -> 0.0.0.0:8080
53/udp -> 0.0.0.0:5353
80/tcp -> 127.0.0.1:8070
80/tcp -> 0.0.0.0:80
1/tcp -> 0.0.0.0:0
80/tcp -> 0.0.0.0:45123
80/tcp -> 0.0.0.0:65536
80/tcp -> 192.0.2.1:8082
"""
    assert _published_ports(published, 45123) == {("tcp", 80), ("tcp", 8080), ("udp", 5353)}


@pytest.mark.tier1
def test_busy_guest_leaves_preview_for_a_later_poll(monkeypatch):
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired("machinectl", 10)))
    assert _guest_ports("hp-test", 45123) is None


@pytest.mark.tier1
def test_cleanup_reaps_helper_through_its_exit_pipe():
    with subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as helper:
        _stop_helper(helper, "hpn-test")
        assert helper.returncode == 0


@pytest.mark.tier1
def test_wedged_helper_cleanup_has_a_deadline():
    helper = Mock()
    helper.poll.return_value = None
    helper.wait.side_effect = subprocess.TimeoutExpired("systemd-nspawn", 3)
    with pytest.raises(RuntimeError, match="hpn-test"):
        _stop_helper(helper, "hpn-test")


@pytest.mark.tier1
def test_disappearing_slirp_socket_does_not_interrupt_console(tmp_path):
    forwarded = {("tcp", 8080): 3}
    _sync(tmp_path / "gone", forwarded, set(), set())
    assert forwarded == {("tcp", 8080): 3}


@pytest.mark.tier1
@pytest.mark.parametrize("guest_port", [80, 8080])
def test_unavailable_or_low_port_gets_a_loopback_preview(tmp_path, capsys, monkeypatch, guest_port):
    error = {"error": {"desc": "bad request: add_hostfwd: slirp_add_hostfwd failed"}}
    success = {"return": {"id": 9}}
    responses = [error, success] if guest_port == 8080 else [success]  # noqa: PLR2004
    api = Mock(side_effect=responses)
    monkeypatch.setattr("hashpass.runner.podman_network._api", api)
    forwarded = {}
    for _ in range(2):
        _sync(tmp_path / "api", forwarded, {("tcp", guest_port)}, set())
    host_port = api.call_args.kwargs["host_port"]
    assert host_port >= 1024 and host_port != guest_port  # noqa: PLR2004
    assert api.call_args.kwargs["host_addr"] == "127.0.0.1"
    assert api.call_args.kwargs["guest_port"] == guest_port
    assert capsys.readouterr().err.count(f"http://127.0.0.1:{host_port}/") == 1
    assert forwarded == {("tcp", guest_port): 9}


@pytest.mark.tier1
def test_web_console_does_not_query_or_forward_published_ports(monkeypatch):
    console = Mock()
    console.poll.side_effect = [None, 0]
    helper = Mock()
    helper.poll.return_value = None
    ports = Mock()
    api = Mock()
    monkeypatch.setattr("hashpass.runner.podman_network._guest_ports", ports)
    monkeypatch.setattr("hashpass.runner.podman_network._api", api)
    monkeypatch.setattr("hashpass.runner.podman_network.time.sleep", Mock())
    _preview(console, helper, machine="hp-test", grade_port=41234, api=None)
    ports.assert_not_called()
    api.assert_not_called()


@pytest.mark.tier1
def test_interruption_before_registration_reaps_foreground_process(monkeypatch, tmp_path):
    proc = subprocess.Popen(["sleep", "30"])
    try:
        monkeypatch.setattr(subprocess, "Popen", Mock(return_value=proc))
        monkeypatch.setattr("hashpass.runner.podman_network._leader", Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            run_podman_console(["systemd-nspawn", "-D", str(tmp_path)], "hp-test", tmp_path, 45123)
        assert proc.returncode is not None
    finally:
        proc.terminate()
        proc.wait()


@pytest.mark.tier1
def test_guest_queries_podman_for_student_ports(monkeypatch):
    query = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="80/tcp -> 0.0.0.0:8001"))
    monkeypatch.setattr(subprocess, "run", query)

    assert _guest_ports("hp-test", 45000) == {("tcp", 8001)}
    assert query.call_args.args[0] == [
        "sudo", "machinectl", "shell", "student@hp-test", "/usr/bin/podman", "--remote",
        "--url", "unix:///run/docker.sock", "port", "--all",
    ]
