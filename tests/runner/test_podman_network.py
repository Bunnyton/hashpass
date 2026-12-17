import os
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from hashpass.runner.podman_network import (
    _confirmed,
    _guest_ports,
    _listeners,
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
22/tcp -> 0.0.0.0:22
80/tcp -> 0.0.0.0:45123
80/tcp -> 0.0.0.0:65536
80/tcp -> 192.0.2.1:8082
"""
    assert _published_ports(published, 45123) == {("tcp", 8080), ("udp", 5353)}


@pytest.mark.tier1
def test_poweroff_while_monitor_holds_proc_directory():
    with subprocess.Popen(["sleep", "30"]) as proc:
        fd = os.open(f"/proc/{proc.pid}", os.O_DIRECTORY)
        try:
            proc.terminate()
            proc.wait()
            assert _listeners(Path(f"/proc/self/fd/{fd}/net")) == set()
        finally:
            os.close(fd)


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
def test_busy_host_port_warns_once_and_is_retried(tmp_path, capsys, monkeypatch):
    errors = {"error": {"desc": "bad request: add_hostfwd: slirp_add_hostfwd failed"}}
    api = Mock(side_effect=[errors, errors, {"return": {"id": 9}}])
    monkeypatch.setattr("hashpass.runner.podman_network._api", api)
    forwarded = {}
    warned = set()
    for _ in range(3):
        _sync(tmp_path / "api", forwarded, {("tcp", 8080)}, warned)
    assert capsys.readouterr().err.count("127.0.0.1:8080") == 1
    assert forwarded == {("tcp", 8080): 9}


@pytest.mark.tier1
def test_failed_query_keeps_previous_socket_but_not_its_replacement():
    previous = {("tcp", 8080, "101"), ("tcp", 8081, "102")}
    listeners = {("tcp", 8080, "101"), ("tcp", 8081, "103")}
    assert _confirmed(listeners, previous, None) == {("tcp", 8080, "101")}
    assert _confirmed(listeners, previous, set()) == set()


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
@pytest.mark.parametrize("docker", [True, False])
def test_query_selected_engine(tmp_path, docker, monkeypatch):
    def executable(name: str, script: str) -> Path:
        path = tmp_path / name
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(0o755)
        return path

    engine = tmp_path / "docker.sock"
    engine.touch()
    public = tmp_path / "public"
    if docker:
        public.symlink_to(engine)
    podman = executable("podman", 'echo "80/tcp -> 0.0.0.0:8001"')
    cli = executable("docker", 'case "$1" in ps) echo abc;; port) echo "80/tcp -> 0.0.0.0:8002";; esac')
    run = subprocess.run

    def guest(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        query = argv[-1].replace("/run/docker.sock", os.fspath(public)).replace(
            "/run/user/1000/docker.sock", os.fspath(engine))
        query = query.replace("/usr/bin/docker", os.fspath(cli)).replace("/usr/bin/podman", os.fspath(podman))
        return run(["/bin/sh", "-c", query], **kwargs)

    monkeypatch.setattr(subprocess, "run", guest)
    assert _guest_ports("hp-test", 45000) == {("tcp", 8002 if docker else 8001)}
