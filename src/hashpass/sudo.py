"""
Get sudo up front, in the plain terminal, before anything runs `sudo` with captured output.

hashpass calls `sudo tar/rsync/systemd-nspawn/machinectl` with captured output -- in the TUI
also from a background download thread, and a Podman console asks its ports over `machinectl
shell` every few seconds while the student types. Without a cached sudo credential the password
prompt then lands under the full-screen UI (or nowhere) and the run just hangs; under a running
console it is worse: sudo reads the password from the very terminal the student types into, and
their keystrokes disappear into the invisible prompt («нажатие срабатывает с 10-15 раза»,
2026-12-22). So the student CLI asks ONCE at start (`sudo -v`, a normal visible prompt) and
keeps the credential fresh while it runs.
"""
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable

_KEEPALIVE = 60.0      # seconds between `sudo -n -v` refreshes (sudo's default timeout is 15 min)
_BACKGROUND = ("systemd-nspawn", "machinectl")   # run with captured output while a console owns the terminal
_PROBES = tuple(["sudo", "-n", command, "--version"] for command in _BACKGROUND)   # scoped NOPASSWD, command by command
_CREDENTIAL = ["sudo", "-n", "true"]              # full NOPASSWD / a cached credential
_started = threading.Event()


def _quiet(argv: list[str]) -> bool:
    return subprocess.run(argv, capture_output=True, check=False).returncode == 0


def _ready() -> bool:
    """
    Whether sudo asks nothing from now on.

    A credential covers every command; without one, each command a run calls in the background
    must be passwordless on its own. `systemd-nspawn` alone was taken for enough (until
    2026-12-22): a passwordless nspawn with no credential for `machinectl` started every Podman
    console, and its port session then asked its question under the student's console. Only the
    password asked here, in the plain terminal, covers that.
    """
    return _quiet(_CREDENTIAL) or all(_quiet(probe) for probe in _PROBES)


def _say_what_is_missing(write: Callable[[str], object]) -> None:
    """No credential: the tasks themselves will not run, or only the part beyond nspawn."""
    if _quiet(_PROBES[0]):     # `systemd-nspawn` is passwordless on its own
        write("\x1b[33m⚠ machinectl без пароля недоступен — задания запустятся, но порты Docker-заданий "
              "на компьютере не откроются и проверки живой системы не сработают\x1b[0m\n")
    else:
        write("\x1b[33m⚠ sudo не получен — каталог открою, но задания запускаться не будут\x1b[0m\n")


def _keepalive() -> None:
    while True:
        time.sleep(_KEEPALIVE)
        _quiet(["sudo", "-n", "-v"])


def _start_keepalive() -> None:
    if not _started.is_set():
        _started.set()
        threading.Thread(target=_keepalive, daemon=True, name="sudo-keepalive").start()


def ensure_sudo(write: Callable[[str], object]) -> bool:
    """
    Make sure `sudo` works without a prompt from now on; return whether it does.

    Root, a passwordless rule for everything a run calls, or a cached credential -> True at once.
    Otherwise, on a terminal, ask for the password with a visible `sudo -v`. Never raises: on
    failure it explains and the caller carries on (the catalog still works; a run will fail with
    sudo's own message).
    """
    if os.geteuid() == 0:
        return True
    if shutil.which("sudo") is None:
        write("\x1b[33m⚠ нет sudo — задания запускаются в контейнере systemd-nspawn, "
              "ему нужны права root\x1b[0m\n")
        return False
    if _ready():
        _start_keepalive()
        return True
    if not sys.stdin.isatty():
        write("\x1b[33m⚠ hashpass нужен sudo без пароля (или запустите его в терминале — "
              "он спросит пароль)\x1b[0m\n")
        return False
    write("hashpass запускает задания в контейнере (systemd-nspawn), для этого нужен sudo.\n")
    ok = subprocess.run(["sudo", "-v", "-p", "[sudo] пароль для %u: "], check=False).returncode == 0
    if not ok:
        _say_what_is_missing(write)
        return False
    _start_keepalive()
    return True
