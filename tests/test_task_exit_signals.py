"""A closed terminal releases the lesson mount before HashPass exits."""
import signal
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from hashpass import cli
from hashpass.cli import _default_io, _run_task, _task_exit_signals

pytestmark = pytest.mark.tier1


@pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGTERM])
def test_termination_releases_task_and_restores_handler(tmp_path, monkeypatch, signum):
    cleaned = []
    session = SimpleNamespace(student=SimpleNamespace(rootfs=tmp_path), meta=SimpleNamespace(readme=None),
                              teardown=lambda: cleaned.append("unmount"))
    grader = SimpleNamespace(start=lambda: None, is_alive=lambda: True)
    monkeypatch.setattr(cli, "ensure_base_image", lambda *_args, **_kw: tmp_path)
    monkeypatch.setattr(cli, "run_task", lambda *_args, **_kw: session)
    monkeypatch.setattr(cli, "_grade_server", lambda *_args, **_kw: (1234, grader))
    monkeypatch.setattr(cli, "_reset_workdir", lambda path: cleaned.append(path.parent))

    def hang_up(*_args: object) -> None:
        assert callable(signal.getsignal(signum))  # Keep the pytest process alive on regression.
        signal.raise_signal(signum)

    monkeypatch.setattr(cli, "_launch_task_console", hang_up)
    previous = signal.signal(signum, signal.SIG_DFL)
    try:
        with pytest.raises(SystemExit) as exc:
            _run_task(SimpleNamespace(work=tmp_path), "test/lesson:1", None, _default_io())
        assert exc.value.code == 128 + signum
        assert cleaned == ["unmount", tmp_path / "run"]
        assert signal.getsignal(signum) == signal.SIG_DFL
    finally:
        signal.signal(signum, previous)


def test_termination_leaves_ignored_signals_and_worker_threads_alone():
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with _task_exit_signals(threading.Event()):
            assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, previous)

    def run_in_worker() -> None:
        with _task_exit_signals(threading.Event()):
            assert signal.getsignal(signal.SIGHUP) == previous

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(run_in_worker).result()
