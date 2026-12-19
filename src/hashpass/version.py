"""Version + self-update on launch: track the `main` branch of the GitHub repo by commit."""
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from importlib import metadata
from pathlib import Path

__version__ = "0.3.8"  # informational; updates follow the commit on `main`, not this number
_ARCHIVE_COMMIT = "$Format:%H$"  # git archive stamps source tarballs, including the offline wheel

_REPO = "Bunnyton/hashpass"
_REPO_URL = f"https://github.com/{_REPO}"
_BRANCH = "main"
_ENV_NO_UPDATE = "HASHPASS_NO_UPDATE"
_ENV_UPDATED = "HASHPASS_JUST_UPDATED"   # set across the re-exec so one launch updates at most once
_LS_REMOTE_TIMEOUT = 15.0   # measured up to 5.7 s on a slow link; a timeout reads as «offline»
_ARCHIVE_SHA = re.compile(r"/archive/([0-9a-f]{40})\.tar\.gz$")
_ARCHIVE_ANY = re.compile(r"/archive/(?:refs/heads/)?([^/]+)\.tar\.gz$")


def archive_url(commit: str) -> str:
    """One commit's source tarball: a few MB, vs. a `git+` clone of the whole (heavy) history."""
    return f"{_REPO_URL}/archive/{commit}.tar.gz"


def installed_commit() -> str | None:
    """
    Return the commit this copy was pip-installed from, else None.

    pip records the source in the dist-info's `direct_url.json`: the commit tarball URL
    (`…/archive/<sha>.tar.gz`, current installer) or `vcs_info` (older `git+…@main` installs).
    An editable/local install (a developer checkout) has neither -> None, so it is never
    replaced behind the developer's back. A hand install from a branch tarball
    (`…/archive/main.tar.gz`) names no commit: its branch name is returned, which never equals a
    sha, so the next check reinstalls it by commit and from then on updates by commit.
    """
    try:
        info = json.loads(metadata.distribution("hashpass").read_text("direct_url.json") or "")
    except (metadata.PackageNotFoundError, ValueError, OSError):
        return None
    url = str(info.get("url", ""))
    if _REPO.lower() not in url.lower():
        return None
    if m := _ARCHIVE_SHA.search(url) or _ARCHIVE_ANY.search(url):
        return m.group(1)
    vcs = info.get("vcs_info") or {}
    return str(vcs.get("commit_id") or "") or None


def display_version() -> str:
    """Identify the running checkout or commit-pinned package without contacting the pool."""
    root = Path(__file__).resolve().parents[2]
    revision = None
    if re.fullmatch(r"[0-9a-f]{40}", _ARCHIVE_COMMIT):
        revision = _ARCHIVE_COMMIT[:12]
    elif (root / ".git").exists():
        with suppress(OSError, subprocess.CalledProcessError):
            revision = subprocess.check_output(
                ["git", "describe", "--always", "--match=", "--dirty", "--abbrev=12"],
                cwd=root, text=True, stderr=subprocess.DEVNULL,
            ).strip()
    elif (commit := installed_commit()) and re.fullmatch(r"[0-9a-f]{40}", commit):
        revision = commit[:12]
    return f"{__version__} ({revision or 'ревизия неизвестна'})"


def remote_commit(timeout: float = _LS_REMOTE_TIMEOUT) -> str | None:
    """Return the current commit of `main` on GitHub (`git ls-remote`), or None offline."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        out = subprocess.run(["git", "ls-remote", _REPO_URL, f"refs/heads/{_BRANCH}"],
                             capture_output=True, text=True, timeout=timeout, check=True,
                             env=env).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    sha = out.split()[0] if out.split() else ""
    return sha if len(sha) == 40 else None   # noqa: PLR2004  (a full git sha)


def _pip_install(commit: str) -> bool:
    pip = [sys.executable, "-m", "pip", "install", "--quiet", "--upgrade",
           "--force-reinstall", "--no-deps", "--no-cache-dir"]
    try:
        if sys.prefix == sys.base_prefix:
            pip.append("--user")
            helptext = subprocess.run([*pip[:4], "--help"], capture_output=True, text=True,
                                      timeout=60, check=False).stdout
            if "--break-system-packages" in helptext:     # PEP 668 distros; old pip lacks the flag
                pip.append("--break-system-packages")
        subprocess.run([*pip, archive_url(commit)], check=True, timeout=600)
    except (subprocess.SubprocessError, OSError):
        return False
    return True


def _updates_disabled(argv: list[str]) -> bool:
    return bool(os.environ.get(_ENV_NO_UPDATE) or os.environ.get(_ENV_UPDATED) or "--no-update" in argv)


@contextmanager
def student_session_update(module: str, argv: list[str]) -> Iterator[None]:
    """Check GitHub in the background and install a discovered update after the console closes."""
    current = None if _updates_disabled(argv) else installed_commit()
    if not current:
        yield
        return
    latest = None

    def check() -> None:
        nonlocal latest
        latest = remote_commit()

    worker = threading.Thread(target=check, daemon=True)
    worker.start()
    yield
    if not worker.is_alive() and latest:
        check_and_update(module, argv, fetch=lambda: latest, reexec=False)


def check_and_update(module: str, argv: list[str], *,  # noqa: PLR0913
                     fetch: Callable[[], str | None] = remote_commit,
                     installed: Callable[[], str | None] = installed_commit,
                     write: Callable[[str], object] = sys.stderr.write,
                     reexec: bool = True) -> bool:
    """
    On every launch: if `main` moved past the installed commit, pip-install it and re-exec.

    Best-effort: offline, a non-git install, or a failed pip leaves the current copy running.
    Disabled by `--no-update` or HASHPASS_NO_UPDATE. Returns True when an update was installed.
    """
    if _updates_disabled(argv):
        return False
    current = installed()
    if current is None:
        return False
    latest = fetch()
    if not latest or latest == current:
        return False
    write(f"\x1b[36mобновляю {module} ({current[:7]} → {latest[:7]})…\x1b[0m\n")
    if not _pip_install(latest):
        write("\x1b[33mобновить не удалось — работаю на текущей версии\x1b[0m\n")
        return False
    write(f"\x1b[32m{module} обновлён\x1b[0m\n")
    if reexec:
        os.environ[_ENV_UPDATED] = "1"
        argv = [a for a in argv if a != "--no-update"]
        os.execv(sys.executable, [sys.executable, "-m", module, *argv])  # noqa: S606
    return True


_WATCH_EVERY = 600.0          # a running pool checks `main` every 10 minutes
_IDLE_POLL = 1.0
_IDLE_PATIENCE = 3600.0       # a pool that never looks idle restarts anyway after an hour
_NEVER_REPEAT = ("--reset-admin",)   # a restart must not regenerate the admin password


def _restart(module: str, argv: list[str]) -> None:
    os.environ[_ENV_UPDATED] = "1"                # the fresh process skips its launch check
    os.execv(sys.executable, [sys.executable, "-m", module, *argv])  # noqa: S606


def watch_for_updates(module: str, argv: list[str], *,  # noqa: PLR0913
                      every: float = _WATCH_EVERY, rounds: int | None = None,
                      sleep: Callable[[float], object] = time.sleep,
                      fetch: Callable[[], str | None] = remote_commit,
                      installed: Callable[[], str | None] = installed_commit,
                      install: Callable[[str], bool] = _pip_install,
                      idle: Callable[[], bool] = lambda: True,
                      restart: Callable[[list[str]], object] | None = None,
                      write: Callable[[str], object] = sys.stderr.write,
                      monotonic: Callable[[], float] = time.monotonic) -> None:
    """
    Keep a long-running process (the pool, `hashpass serve`) on the latest `main`.

    Every `every` seconds: if `main` moved past the installed commit, pip-install it, wait until
    `idle()` (no request in flight -- a student's download is never cut) and restart in place
    with the same arguments minus --reset-admin. A developer checkout (no installed commit) and
    HASHPASS_NO_UPDATE are left alone; a failed install just waits for the next round. If the
    pool never looks idle for an hour (a stuck connection), it restarts anyway: a new `main`
    installed but never running is worse than one cut download.
    """
    if "--no-update" in argv or os.environ.get(_ENV_NO_UPDATE):
        return
    running = installed()
    if running is None:
        return
    # Another command can replace the package while the pool is live. Keep the revision
    # loaded by this process, even if pip's metadata already points to the new commit.
    if re.fullmatch(r"[0-9a-f]{40}", _ARCHIVE_COMMIT):
        running = _ARCHIVE_COMMIT
    argv = [a for a in argv if a not in _NEVER_REPEAT]
    done = 0
    while rounds is None or done < rounds:
        done += 1
        sleep(every)
        if os.environ.get(_ENV_NO_UPDATE):
            return
        latest = fetch()
        if not latest or latest == running:
            continue
        current = installed()
        if current is None:
            continue
        write(f"\x1b[36mобновляю {module} ({running[:7]} → {latest[:7]})…\x1b[0m\n")
        if current != latest and not install(latest):
            write("\x1b[33mобновить не удалось — попробую позже\x1b[0m\n")
            continue
        since = monotonic()
        while not idle() and monotonic() - since < _IDLE_PATIENCE:
            sleep(_IDLE_POLL)
        write(f"\x1b[32m{module} обновлён — перезапускаюсь\x1b[0m\n")
        (restart or (lambda a: _restart(module, a)))(argv)
        return
