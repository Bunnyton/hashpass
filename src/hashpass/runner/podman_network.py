"""User-mode network for the isolated Podman console, with published ports on host loopback."""

import contextlib
import json
import os
import re
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from hashpass import machines
from hashpass.lab.model import UPLINK_CIDR, UPLINK_DNS
from hashpass.lab.runtime import _leader

_MIN_HOST_PORT = 1024
_MAX_PORT = 65535
_MAPPING = re.compile(r"(?:[a-f0-9]{12,64}\s+)?\d+/(tcp|udp) -> 0\.0\.0\.0:(\d{1,5})")
_FOLLOW_UPS = (2.0, 4.0, 8.0)  # asked again this long after the previous ask while things settle
_IDLE_WATCH = 5.0    # an idle machine is only checked for having gone, this often
_ASK_TIMEOUT = 10.0  # an emulated guest can be busy building an image
_SESSION_RETRY = 300.0  # a session that did not come up is tried again after this, not on every ask
_READY = b"hp-ready"  # the guest loop's first line: from here on nothing eats the request
# The guest side of the port session: it says it is ready once its login is through, then answers
# one `podman port --all` per line read, closed by a lone «.».
_LOOP = f'printf "{_READY.decode()}\\n"; while IFS= read -r line; do "$@"; printf ".\\n"; done'
_PODMAN_PORTS = ("/usr/bin/podman", "--remote", "--url", "unix:///run/docker.sock", "port", "--all")

# Set by the grade server after every command of the console: a port is published by a command.
_command_ran = threading.Event()


def command_ran() -> None:
    """Tell the preview a command ran: it asks for ports at once, then backs off again."""
    _command_ran.set()


def _published_ports(output: str, grade_port: int) -> set[tuple[str, int]]:
    ports = set()
    for line in output.splitlines():
        match = _MAPPING.fullmatch(line.strip())
        if match and 0 < (port := int(match[2])) <= _MAX_PORT and port != grade_port:
            ports.add((match[1], port))
    return ports


def _login(machine: str) -> list[str]:
    return ["sudo", "machinectl", "shell", f"student@{machine}"]


def _ask_argv(machine: str) -> list[str]:
    return [*_login(machine), "/bin/sh", "-c", _LOOP, "sh", *_PODMAN_PORTS]


def _fresh_ask(machine: str) -> str | None:
    """Ask once through a fresh login: how the preview always worked before the session was kept open."""
    try:
        found = subprocess.run([*_login(machine), *_PODMAN_PORTS], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, errors="replace", check=False, timeout=_ASK_TIMEOUT)
    except subprocess.TimeoutExpired:  # an emulated guest can be busy building an image
        return None
    return found.stdout if found.returncode == 0 else None


class _PortAsker:
    """
    Return the published ports of the running machine, asked over ONE login session.

    `machinectl shell` logs in through PAM every time it is called, and that login was half of
    what each poll cost the guest: 97 ms of its CPU every 2 s whatever the student did -- five
    percent of a core on a fast machine, far more on a slow or emulated one (2026-12-20), all of
    it competing with the console's own hooks. The session is opened once and `podman port`
    answers on request. One that hangs or dies is closed and opened again on the next ask.
    `ready` says whether the last one logged in at all: the session was tried live on one
    systemd + sudo pair only, and a machine where it never comes up is asked through a fresh
    login instead (`_fresh_ask`) -- at once, once a session has just failed to come up; it is
    tried again after `_SESSION_RETRY`, not on every ask.
    """

    def __init__(self, machine: str) -> None:
        self._argv = _ask_argv(machine)
        self._proc: subprocess.Popen[bytes] | None = None
        self.ready = False
        self._retry_at = 0.0

    def _open(self) -> subprocess.Popen[bytes]:
        self._proc = subprocess.Popen(self._argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL)
        return self._proc

    def answer(self) -> str | None:
        """`podman port --all` as the student sees it; None when the guest did not answer in time."""
        self.ready = False
        if self._proc is None and time.monotonic() < self._retry_at:
            return None                         # a session did not come up just now on this machine
        try:
            if self._proc is None:
                # A request written while the login is still running is swallowed by it: the
                # guest loop announces itself, and only then is it asked.
                try:
                    self._read(self._open(), _READY)
                except TimeoutError:            # logged in, but never said so: not this machine's way
                    self._retry_at = time.monotonic() + _SESSION_RETRY
                    raise
            self.ready = True
            self._proc.stdin.write(b"\n")
            self._proc.stdin.flush()
            return self._read(self._proc, b".")
        except (OSError, TimeoutError):
            self.close()
            return None

    def _read(self, proc: subprocess.Popen[bytes], last: bytes) -> str:
        """Return what the session prints up to the line `last`."""
        buf = bytearray()
        deadline = time.monotonic() + _ASK_TIMEOUT
        fd = proc.stdout.fileno()
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                msg = "the port session did not answer"
                raise TimeoutError(msg)
            chunk = os.read(fd, 65536)
            if not chunk:
                msg = "the port session is gone"
                raise OSError(msg)
            buf += chunk
            lines = buf.split(b"\n")
            # `sudo` may relay the pipes through a pty (use_pty): its line discipline may echo
            # the request and may end lines with CR.
            for index, line in enumerate(lines[:-1]):
                if line.strip() == last:
                    return b"\n".join(lines[:index]).decode("utf-8", errors="replace")

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        with contextlib.suppress(OSError):
            proc.stdin.close()                    # EOF ends the guest loop, and the session with it
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


def _api(path: Path, command: str, **args: str | int) -> dict:
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(2)
            sock.connect(str(path))
            sock.sendall(json.dumps({"execute": command, "arguments": args}).encode())
            sock.shutdown(socket.SHUT_WR)
            with sock.makefile("rb") as reply:
                return json.load(reply)
    except (OSError, json.JSONDecodeError):  # helper socket is starting up or shutting down
        return {}


def _sync(path: Path, forwarded: dict, ports: set[tuple[str, int]], warned: set) -> None:
    for key in forwarded.keys() - ports:
        if "return" in _api(path, "remove_hostfwd", id=forwarded[key]):
            del forwarded[key]
    warned.intersection_update(ports)
    for proto, port in ports - forwarded.keys():
        key = (proto, port)
        host_port = port
        kwargs = {"proto": proto, "host_addr": "127.0.0.1", "guest_port": port}
        reply = _api(path, "add_hostfwd", **kwargs, host_port=port) if port >= _MIN_HOST_PORT else {}
        if port < _MIN_HOST_PORT or "slirp_add_hostfwd failed" in reply.get("error", {}).get("desc", ""):
            # slirp requires a nonzero port. If another process claims this
            # ephemeral port first, the next poll chooses a new one.
            try:
                with socket.socket(type=socket.SOCK_STREAM if proto == "tcp" else socket.SOCK_DGRAM) as probe:
                    probe.bind(("127.0.0.1", 0))
                    host_port = probe.getsockname()[1]
                reply = _api(path, "add_hostfwd", **kwargs, host_port=host_port)
            except OSError:
                reply = {"error": {}}
        if "return" in reply:
            forwarded[key] = reply["return"]["id"]
            address = f"127.0.0.1:{host_port}"
            location = f"http://{address}/ (для HTTP)" if proto == "tcp" else address
            print(f"HashPass: порт {proto.upper()} {port} доступен на компьютере по адресу {location}",
                  file=sys.stderr, flush=True)
        elif "error" in reply and key not in warned:
            warned.add(key)
            print(f"HashPass: не удалось открыть локальный порт для {proto.upper()} {port}. "
                  "Следующая попытка — через несколько секунд.", file=sys.stderr, flush=True)


def _stop_nspawn(proc: subprocess.Popen, name: str) -> None:
    if proc.poll() is not None:
        return
    # sudo forwards TERM even before machined registration. The second TERM tells nspawn
    # to stop immediately if the guest ignored the first, orderly shutdown request.
    for delay in (2, 5):
        proc.terminate()
        try:
            proc.wait(timeout=delay)
        except subprocess.TimeoutExpired:
            continue
        return
    proc.kill()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired as exc:
        msg = f"Не удалось остановить процесс учебной машины {name}"
        raise RuntimeError(msg) from exc


def _stop_helper(helper: subprocess.Popen, name: str) -> None:
    helper.stdin.close()  # slirp exits on EOF regardless of machined registration
    try:
        helper.wait(timeout=3)
    except subprocess.TimeoutExpired:
        _stop_nspawn(helper, name)


def _preview(console: subprocess.Popen, helper: subprocess.Popen, *, machine: str, grade_port: int,  # noqa: PLR0913
             api: Path | None, activity: threading.Event | None = None) -> None:
    """
    Forward the machine's published ports to host loopback while the console lives.

    The ports are asked for right after a command of the student's (a container with a published
    port is started by one) and then 2, 4 and 8 s later while things settle. After that the
    machine is left alone until the next command: every ask is a Podman process inside it, and
    before the Podman consoles nothing at all ran in a machine that was only being read
    (2026-12-21: «неделю назад всё функционировало, до коммитов с podman»).
    """
    forwarded = {}
    warned = set()
    woke = activity if activity is not None else _command_ran
    asker = _PortAsker(machine)
    follow = _FOLLOW_UPS          # the waits still to be made before the machine is left alone
    try:
        while console.poll() is None:
            if helper.poll() is not None:
                msg = "Сетевой помощник slirp4netns завершился до выхода из консоли"
                raise RuntimeError(msg)
            if api is None:
                time.sleep(0.5)
                continue
            if not follow:                       # idle: nothing is asked until a command
                if not woke.wait(timeout=_IDLE_WATCH):
                    continue
                follow = _FOLLOW_UPS
            # Netavark also publishes with NAT and may create no listening socket.
            # Withdraw unconfirmed forwards if the engine is unavailable.
            woke.clear()                        # a command that lands during the ask counts
            answer = asker.answer()
            if answer is None and not asker.ready:
                answer = _fresh_ask(machine)   # this machine cannot keep a login open
            ports = _published_ports(answer, grade_port) if answer is not None else set()
            _sync(api, forwarded, ports, warned)
            follow = _FOLLOW_UPS if woke.wait(timeout=follow[0]) else follow[1:]
    finally:
        asker.close()


def run_podman_console(argv: list[str], machine: str, base: Path, grade_port: int) -> int:
    """Run foreground nspawn on its terminal and attach slirp from the immutable Debian base."""
    with tempfile.TemporaryDirectory(prefix="hp-net-") as temp, contextlib.ExitStack() as stack:
        path = Path(temp)
        control = path / "control"
        control.mkdir()
        control.chmod(0o703)  # helper uid 0 has no host capabilities; parent directory is 0700
        resolver = path / "resolv.conf"
        resolver.write_text(f"nameserver {UPLINK_DNS}\n")
        args = argv.copy()
        index = args.index("-D")
        args[index:index] = ["--resolv-conf=off", f"--bind-ro={resolver}:/etc/resolv.conf"]
        console = subprocess.Popen(args)
        stack.callback(_stop_nspawn, console, machine)
        deadline = time.monotonic() + 30
        while (pid := _leader(machine)) is None:
            if console.poll() is not None:
                return console.returncode
            if time.monotonic() >= deadline:
                msg = "Не удалось найти сетевое пространство учебной машины"
                raise RuntimeError(msg)
            time.sleep(0.1)
        proc_fd = os.open(f"/proc/{pid}", os.O_DIRECTORY | os.O_RDONLY)
        stack.callback(os.close, proc_fd)
        leader = Path(f"/proc/{os.getpid()}/fd/{proc_fd}")
        name = machines.helper_name()
        log = stack.enter_context(tempfile.TemporaryFile())
        api = None if os.environ.get("HASHPASS_NO_PORT_PREVIEW") == "1" else control / "api"
        helper = subprocess.Popen([
            "sudo", "systemd-nspawn", "-q", "--console=pipe", "--register=yes", "-M", name,
            "--read-only", "--drop-capability=all", "--no-new-privileges=yes", "--bind=/dev/net/tun",
            f"--bind-ro={leader}/ns/user:/run/netns/owner",
            f"--bind-ro={leader}/ns/net:/run/netns/console", f"--bind={control}:/run/hp-net",
            "-D", str(base), "/bin/sh", "-c", 'umask 000; exec "$@"', "sh", "/usr/bin/slirp4netns",
            "--configure", "--disable-host-loopback", f"--cidr={UPLINK_CIDR}", "--netns-type=path",
            "--exit-fd=0", "--userns-path=/run/netns/owner",
            *(["--api-socket=/run/hp-net/api"] if api is not None else []), "/run/netns/console", "tap0",
        ], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log)
        try:
            _preview(console, helper, machine=machine, grade_port=grade_port, api=api)
        except RuntimeError as exc:
            # Keep normal slirp diagnostics out of the student's terminal; show the cause on failure.
            log.seek(max(0, log.tell() - 1500))
            msg = f"{exc}: {log.read().decode(errors='replace').strip()}"
            raise RuntimeError(msg) from exc
        finally:
            _stop_helper(helper, name)
        return console.wait()


def launch_console(argv: list[str], machine: str, network_base: Path | None, grade_port: int | None) -> None:
    if network_base is None:
        subprocess.run(argv, check=False)
        return
    if grade_port is None:
        msg = "Для изолированной консоли требуется порт приёмки"
        raise ValueError(msg)
    status = run_podman_console(argv, machine, network_base, grade_port)
    if status:
        msg = f"Учебная машина Podman завершилась с кодом {status}"
        raise RuntimeError(msg)
