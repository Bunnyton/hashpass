import subprocess
import threading
import time
from unittest.mock import Mock, call

import pytest

import hashpass.runner.podman_network as network
from hashpass.runner.podman_network import (
    _FOLLOW_UPS,
    _IDLE_WATCH,
    _LOOP,
    _ask_argv,
    _PortAsker,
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


def _local_session(answer: str) -> Mock:
    """Stand in for `sudo machinectl shell`: the guest's loop, run by a local shell."""
    return Mock(return_value=["/bin/sh", "-c", _LOOP, "sh", "/bin/sh", "-c", f"printf '{answer}'"])


@pytest.mark.tier1
def test_ports_are_asked_over_one_login_session(monkeypatch):
    # 2026-12-20: `machinectl shell` opens a PAM session each time -- half of what every poll
    # cost the guest (97 ms of its CPU every 2 s, a machine busy five percent of a core while the
    # student just reads). One session is opened and answers every ask.
    banner = "Connected to machine hp-test.\\n80/tcp -> 0.0.0.0:8001\\n"
    monkeypatch.setattr(network, "_ask_argv", _local_session(banner))
    opened = []
    real_popen = subprocess.Popen

    def popen(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        opened.append(argv)
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(network.subprocess, "Popen", popen)
    asker = _PortAsker("hp-test")
    try:
        answer = asker.answer()                       # the login banner is not a port line
        assert _published_ports(answer, 45123) == {("tcp", 8001)}
        assert _published_ports(asker.answer(), 45123) == {("tcp", 8001)}
    finally:
        asker.close()
    assert len(opened) == 1


@pytest.mark.tier1
def test_the_marker_survives_a_relay_that_echoes_and_adds_carriage_returns(monkeypatch):
    # `sudo use_pty` relays a piped session through a pty: the request may come back echoed and
    # the lines may end in CR. The answer is read all the same.
    relayed = 'printf "hp-ready\\r\\n"; while IFS= read -r line; do printf "\\r\\n"; "$@"; printf ".\\r\\n"; done'
    monkeypatch.setattr(network, "_ask_argv", Mock(return_value=[
        "/bin/sh", "-c", relayed, "sh", "printf", "80/tcp -> 0.0.0.0:8001\\r\\n"]))
    asker = _PortAsker("hp-test")
    try:
        assert _published_ports(asker.answer(), 45000) == {("tcp", 8001)}
    finally:
        asker.close()


@pytest.mark.tier1
def test_the_session_is_asked_only_once_its_login_is_through(monkeypatch):
    # 2026-12-20, live: a request written while `machinectl shell` was still logging in came
    # back as a bare echo and was never answered -- every ask timed out. The guest loop speaks
    # first; the ask follows. The stand-in eats what is written during its «login», as the real
    # one does.
    login = 0.6
    # `cat` swallows whatever arrives during the «login»; then the real guest loop speaks and serves
    argv = Mock(return_value=["/bin/sh", "-c", f"sleep {login} & login=$!; cat >/dev/null & drain=$!; "
                                                    f"wait $login; kill $drain; " + _LOOP,
                              "sh", "/bin/sh", "-c", "printf '80/tcp -> 0.0.0.0:8001\\n'"])
    monkeypatch.setattr(network, "_ask_argv", argv)
    asker = _PortAsker("hp-test")
    try:
        started = time.monotonic()
        assert _published_ports(asker.answer(), 45000) == {("tcp", 8001)}
        assert time.monotonic() - started > login / 2            # it did wait for the login
    finally:
        asker.close()


@pytest.mark.tier1
def test_the_session_runs_podman_port_as_the_student():
    assert _ask_argv("hp-test") == [
        "sudo", "machinectl", "shell", "student@hp-test", "/bin/sh", "-c", _LOOP, "sh",
        "/usr/bin/podman", "--remote", "--url", "unix:///run/docker.sock", "port", "--all",
    ]


@pytest.mark.tier1
def test_a_hung_or_dead_session_is_closed_and_asked_again_later(monkeypatch):
    # An emulated guest can be busy building an image, and a session can die between two asks:
    # the ask gives up, the session is closed, and the next ask opens a fresh one.
    monkeypatch.setattr(network, "_ASK_TIMEOUT", 0.3)
    hung = ["/bin/sh", "-c", 'printf "hp-ready\\n"; IFS= read -r line; sleep 30']
    scripts = iter([hung, ["true"]])
    monkeypatch.setattr(network, "_ask_argv", lambda _machine: next(scripts))
    sessions = []
    real_popen = subprocess.Popen

    def popen(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        sessions.append(real_popen(argv, **kwargs))
        return sessions[-1]

    monkeypatch.setattr(network.subprocess, "Popen", popen)
    asker = _PortAsker("hp-test")
    assert asker.answer() is None                      # logged in, but `podman port` never came back
    assert asker.ready
    assert sessions[0].poll() is not None              # ... and the session was closed
    assert asker.answer() is None                      # `true` is gone at once: dead
    assert len(sessions) == 2  # noqa: PLR2004
    asker.close()


def _preview_turns(monkeypatch, session_argv: list[str], turns: int) -> tuple[Mock, Mock, Mock]:
    """
    Run `turns` of the preview over a machine whose port session runs `session_argv`.

    Returns the sync, the fresh one-shot asks and the sessions opened.
    """
    monkeypatch.setattr(network, "_ASK_TIMEOUT", 0.3)
    monkeypatch.setattr(network, "_ask_argv", lambda _machine: session_argv)
    fresh = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="80/tcp -> 0.0.0.0:8001"))
    monkeypatch.setattr(network.subprocess, "run", fresh)
    sessions = Mock(wraps=subprocess.Popen)
    monkeypatch.setattr(network.subprocess, "Popen", sessions)
    sync = Mock()
    monkeypatch.setattr(network, "_sync", sync)
    console, helper = Mock(), Mock()
    console.poll.side_effect = [None] * turns + [0]
    helper.poll.return_value = None
    asked = threading.Event()
    asked.wait = Mock(return_value=True)
    _preview(console, helper, machine="hp-test", grade_port=41234, api=Mock(), activity=asked)
    return sync, fresh, sessions


@pytest.mark.tier1
def test_a_machine_that_cannot_keep_a_login_open_is_asked_through_a_fresh_one(monkeypatch):
    # The kept-open session was tried live on one systemd + sudo pair only. Where a machine's
    # `machinectl shell` cannot keep one open (it never says it is ready, or dies at once), the
    # ports are still asked for the way they always were: a fresh login per ask.
    sync, fresh, sessions = _preview_turns(monkeypatch, ["sleep", "30"], turns=3)   # never says «hp-ready»
    assert sync.call_args.args[2] == {("tcp", 8001)}
    assert fresh.call_args.args[0][:5] == ["sudo", "machinectl", "shell", "student@hp-test",
                                            "/usr/bin/podman"]
    assert (fresh.call_count, sessions.call_count) == (3, 1)   # each turn asked; the session tried once


@pytest.mark.tier1
def test_a_busy_guest_is_not_asked_twice(monkeypatch):
    # Logged in fine, but `podman port` did not come back (an emulated guest building an image):
    # a fresh login would wait just as long.
    hung = ["/bin/sh", "-c", 'printf "hp-ready\\n"; IFS= read -r line; sleep 30']
    sync, fresh, _sessions = _preview_turns(monkeypatch, hung, turns=1)
    assert sync.call_args.args[2] == set()
    fresh.assert_not_called()


@pytest.mark.tier1
def test_preview_asks_right_after_a_command_and_stays_quiet_until_the_next_one(monkeypatch):
    # 2026-12-21, «неделю назад всё функционировало, до коммитов с podman»: before the Podman
    # consoles nothing ran in a machine whose student was only reading. A port is published by a
    # command the student runs (`docker run -p`, `compose up`) and the grade server sees every
    # command: ask right after one, then 2, 4 and 8 s later while things settle -- and then not at
    # all until the next command. (Until 20.12 it asked every 2 s whatever happened, then every
    # 15 s for as long as the console lived: each ask is a Podman process inside the machine.)
    console = Mock()
    console.poll.side_effect = [None] * 6 + [0]
    helper = Mock()
    helper.poll.return_value = None
    sync = Mock()
    monkeypatch.setattr(network, "_sync", sync)
    monkeypatch.setattr(_PortAsker, "answer", lambda _self: "")
    asked = threading.Event()
    asked.wait = Mock(side_effect=[True, False, False, False, True, False, False])
    _preview(console, helper, machine="hp-test", grade_port=41234, api=Mock(), activity=asked)
    idle = _IDLE_WATCH
    assert [call.kwargs["timeout"] for call in asked.wait.call_args_list] == [2.0, 2.0, 4.0, 8.0, idle, 2.0, 4.0]
    assert sync.call_count == 6  # noqa: PLR2004                           # four asks, idle, then two more


@pytest.mark.tier1
def test_an_idle_machine_is_not_asked_at_all(monkeypatch):
    # Once the follow-ups after a command are through (14 s later), the console is only watched
    # for having exited: no Podman process is started in a machine nobody types into.
    console = Mock()
    console.poll.side_effect = [None] * 8 + [0]
    helper = Mock()
    helper.poll.return_value = None
    sync = Mock()
    monkeypatch.setattr(network, "_sync", sync)
    monkeypatch.setattr(_PortAsker, "answer", lambda _self: "")
    asked = threading.Event()
    asked.wait = Mock(side_effect=[False] * 8)
    _preview(console, helper, machine="hp-test", grade_port=41234, api=Mock(), activity=asked)
    assert sync.call_count == len(_FOLLOW_UPS)                      # at once, +2 s, +6 s -- then silence
    assert asked.wait.call_args_list[3:] == [call(timeout=_IDLE_WATCH)] * 5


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
    monkeypatch.setattr(_PortAsker, "answer", ports)
    monkeypatch.setattr(network, "_api", api)
    monkeypatch.setattr(network.time, "sleep", Mock())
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

