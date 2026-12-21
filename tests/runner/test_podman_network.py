import socket
import subprocess
from pathlib import Path
from unittest.mock import Mock, call

import pytest

import hashpass.runner.podman_network as network
from hashpass.recipe.model import PublishedPort
from hashpass.runner.podman_network import (
    _helper_argv,
    _publish,
    _reserve,
    _stop_helper,
    run_podman_console,
)

_WEB = (PublishedPort(host=3000, guest=3000), PublishedPort(host=1053, guest=53, proto="udp"))


def _alive() -> Mock:
    """Stand in for a network helper that is up and not going anywhere."""
    return Mock(**{"poll.return_value": None})


@pytest.mark.tier1
def test_declared_ports_are_opened_on_loopback_once(monkeypatch):
    # 2026-12-21: «просто в Taskfile добавь директиву проброса портов … как в docker». The ports a
    # task declares are opened on the student's computer when the console starts and never asked
    # for again: nothing runs in the machine between two commands of the student's. (The port
    # preview of 12.12–20.12 ran a Podman process there every few seconds to learn the ports.)
    monkeypatch.setattr(network.time, "sleep", Mock())
    api = Mock(side_effect=[{}, {"return": {"id": 9}}, {"return": {"id": 10}}])   # the helper is still starting
    monkeypatch.setattr(network, "_api", api)
    _publish(Path("api"), _WEB, _alive())
    assert api.call_args_list == [
        call(Path("api"), "add_hostfwd", proto="tcp", host_addr="127.0.0.1", host_port=3000, guest_port=3000),
        call(Path("api"), "add_hostfwd", proto="tcp", host_addr="127.0.0.1", host_port=3000, guest_port=3000),
        call(Path("api"), "add_hostfwd", proto="udp", host_addr="127.0.0.1", host_port=1053, guest_port=53),
    ]


@pytest.mark.tier1
def test_a_refused_forward_stops_the_console_and_names_the_port(monkeypatch):
    refused = {"error": {"desc": "bad request: add_hostfwd: slirp_add_hostfwd failed"}}
    monkeypatch.setattr(network, "_api", Mock(return_value=refused))
    with pytest.raises(RuntimeError, match="3000"):
        _publish(Path("api"), _WEB[:1], _alive())


@pytest.mark.tier1
def test_a_helper_that_died_is_not_waited_for(monkeypatch):
    helper = Mock()
    helper.poll.return_value = 1
    monkeypatch.setattr(network, "_api", Mock(return_value={}))
    sleep = Mock()
    monkeypatch.setattr(network.time, "sleep", sleep)
    with pytest.raises(RuntimeError, match="помощник"):
        _publish(Path("api"), _WEB[:1], helper)
    sleep.assert_not_called()


@pytest.mark.tier1
def test_a_helper_that_never_answers_gives_up_after_its_deadline(monkeypatch):
    monkeypatch.setattr(network, "_HELPER_START", 0.2)
    monkeypatch.setattr(network, "_api", Mock(return_value={}))
    monkeypatch.setattr(network.time, "sleep", Mock())
    with pytest.raises(RuntimeError, match="не ответил"):
        _publish(Path("api"), _WEB[:1], _alive())


@pytest.mark.tier1
def test_a_taken_port_stops_the_run_before_anything_boots():
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        busy = taken.getsockname()[1]
        with pytest.raises(RuntimeError, match="--unstricked") as caught:
            _reserve((PublishedPort(host=busy, guest=3000),))
        assert str(busy) in str(caught.value) and "3000" in str(caught.value)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free = probe.getsockname()[1]
    _reserve((PublishedPort(host=free, guest=3000),))       # a free one is nobody's business


@pytest.mark.tier1
@pytest.mark.parametrize("ports", [(), _WEB])
def test_the_helper_gets_an_api_socket_only_when_a_task_declares_ports(ports):
    argv = _helper_argv(Path("owner"), Path("control"), Path("base"), "hpn-test", ports)
    assert ("--api-socket=/run/hp-net/api" in argv) == bool(ports)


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
def test_interruption_before_registration_reaps_foreground_process(monkeypatch, tmp_path):
    proc = subprocess.Popen(["sleep", "30"])
    try:
        monkeypatch.setattr(subprocess, "Popen", Mock(return_value=proc))
        monkeypatch.setattr("hashpass.runner.podman_network._leader", Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            run_podman_console(["systemd-nspawn", "-D", str(tmp_path)], "hp-test", tmp_path)
        assert proc.returncode is not None
    finally:
        proc.terminate()
        proc.wait()
