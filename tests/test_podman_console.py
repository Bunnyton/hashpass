import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from hashpass import cli
from hashpass.cli import _default_io, _run_task

_PRIVATE_DIR = 0o700
_GUEST_SOCKET = 0o666


@pytest.mark.tier1
@pytest.mark.parametrize(("private", "pinned"), [(False, None), (True, None), (True, "bunnyton/debian:trixie_v7"),
                                                  (True, "qa/custom:1")])
def test_task_console_grades_over_its_own_socket(tmp_path, monkeypatch, private, pinned):
    root = tmp_path / "root"
    if private:
        unit = root / "etc/systemd/system/hp-grade.service"
        unit.parent.mkdir(parents=True)
        unit.touch()
    session = SimpleNamespace(
        student=SimpleNamespace(rootfs=root),
        meta=SimpleNamespace(settings=SimpleNamespace(user="student", sudo=True), readme=None),
        teardown=lambda: None,
    )
    base = tmp_path / "base"
    official = tmp_path / "official"
    store = SimpleNamespace(get=lambda _: SimpleNamespace(base=pinned))
    monkeypatch.setattr(cli, "_local_base_layer", lambda _: official)
    monkeypatch.setattr(cli, "ensure_base_image", lambda *_args, **_kw: base)
    monkeypatch.setattr(cli, "run_task", lambda *_args, **_kw: session)
    monkeypatch.setattr(cli, "_reset_workdir", lambda *_args: None)
    relays = []

    def interrupt_console(_student, *, network_base, extra_args, grade_port, **_kwargs: object) -> None:
        assert grade_port > 0
        if private:
            assert network_base == (official if pinned == "qa/custom:1" else base)
            private_network, bind = extra_args
            assert private_network == "--private-network"
            source, dest = bind.removeprefix("--bind-ro=").split(":")
            relay = Path(source)
            assert dest == "/run/hp-grade.sock"
            assert relay.is_socket()
            assert stat.S_IMODE(relay.parent.stat().st_mode) == _PRIVATE_DIR
            assert stat.S_IMODE(relay.stat().st_mode) == _GUEST_SOCKET
            relays.append(relay)
        else:
            assert network_base is None
            assert extra_args == []
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_interactive_console", interrupt_console)
    with pytest.raises(KeyboardInterrupt):
        _run_task(SimpleNamespace(work=tmp_path), "qa/task:1", store, _default_io())
    assert all(not relay.parent.exists() for relay in relays)
