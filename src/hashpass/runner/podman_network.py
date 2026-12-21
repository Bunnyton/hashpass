"""User-mode network for the isolated Podman console, with the task's declared ports on host loopback."""

import contextlib
import json
import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from hashpass import machines
from hashpass.lab.model import UPLINK_CIDR, UPLINK_DNS
from hashpass.lab.runtime import _leader
from hashpass.recipe.model import PublishedPort

_HELPER_START = 30.0  # seconds the network helper may take to answer: an emulated host is slow
_HELPER_GONE = "Сетевой помощник slirp4netns завершился до выхода из консоли"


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


def _reserve(ports: tuple[PublishedPort, ...]) -> None:
    """
    Refuse to boot on a declared port of the computer that is already taken, as docker does.

    Checked before anything starts: a machine that came up without its port would leave the student
    to find out from a stranger's site answering at the address.
    """
    for port in ports:
        kind = socket.SOCK_STREAM if port.proto == "tcp" else socket.SOCK_DGRAM
        with socket.socket(type=kind) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # as slirp binds: a listener counts, TIME_WAIT does not
            try:
                probe.bind(("127.0.0.1", port.host))
            except OSError as exc:
                msg = (f"Порт {port.host} на этом компьютере уже занят, а задание открывает на нём порт "
                       f"{port.guest} учебной машины. Освободите порт или запустите задание с --unstricked "
                       "— без проброса портов.")
                raise RuntimeError(msg) from exc


def _publish(api: Path, ports: tuple[PublishedPort, ...], helper: subprocess.Popen) -> None:
    """
    Open the task's declared ports on host loopback, once: they live exactly as long as the console.

    Nothing is asked of the machine afterwards (2026-12-21: the port preview used to run a Podman
    process inside it every few seconds to learn what to forward).
    """
    for port in ports:
        deadline = time.monotonic() + _HELPER_START
        while True:
            if helper.poll() is not None:
                raise RuntimeError(_HELPER_GONE)
            reply = _api(api, "add_hostfwd", proto=port.proto, host_addr="127.0.0.1",
                         host_port=port.host, guest_port=port.guest)
            if "return" in reply:
                break
            if "error" in reply:
                msg = f"Не удалось открыть на компьютере порт {port.host} для порта {port.guest} учебной машины"
                raise RuntimeError(msg)
            if time.monotonic() >= deadline:
                msg = (f"Сетевой помощник не ответил за {_HELPER_START:.0f} с: порт {port.guest} учебной "
                       f"машины не открыт на компьютере как {port.host}")
                raise RuntimeError(msg)
            time.sleep(0.1)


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


def _watch(console: subprocess.Popen, helper: subprocess.Popen) -> None:
    """Wait for the console to end; a helper that goes first takes the machine's network with it."""
    while console.poll() is None:
        if helper.poll() is not None:
            raise RuntimeError(_HELPER_GONE)
        time.sleep(0.5)


def _helper_argv(leader: Path, control: Path, base: Path, name: str,
                 ports: tuple[PublishedPort, ...]) -> list[str]:
    """slirp4netns in a throwaway container: attached to the console's namespaces, run from the base."""
    return [
        "sudo", "systemd-nspawn", "-q", "--console=pipe", "--register=yes", "-M", name,
        "--read-only", "--drop-capability=all", "--no-new-privileges=yes", "--bind=/dev/net/tun",
        f"--bind-ro={leader}/ns/user:/run/netns/owner",
        f"--bind-ro={leader}/ns/net:/run/netns/console", f"--bind={control}:/run/hp-net",
        "-D", str(base), "/bin/sh", "-c", 'umask 000; exec "$@"', "sh", "/usr/bin/slirp4netns",
        "--configure", "--disable-host-loopback", f"--cidr={UPLINK_CIDR}", "--netns-type=path",
        "--exit-fd=0", "--userns-path=/run/netns/owner",
        *(["--api-socket=/run/hp-net/api"] if ports else []), "/run/netns/console", "tap0",
    ]


def run_podman_console(argv: list[str], machine: str, base: Path,
                       ports: tuple[PublishedPort, ...] = ()) -> int:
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
        helper = subprocess.Popen(_helper_argv(leader, control, base, name, ports),
                                  stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log)
        try:
            if ports:
                _publish(control / "api", ports, helper)
            _watch(console, helper)
        except RuntimeError as exc:
            # Keep normal slirp diagnostics out of the student's terminal; show the cause on failure.
            log.seek(max(0, log.tell() - 1500))
            msg = f"{exc}: {log.read().decode(errors='replace').strip()}"
            raise RuntimeError(msg) from exc
        finally:
            _stop_helper(helper, name)
        return console.wait()


def launch_console(argv: list[str], machine: str, network_base: Path | None,
                   ports: tuple[PublishedPort, ...] = ()) -> None:
    """Boot the console on its terminal; on the base's isolated network when the task grades over a socket."""
    if network_base is None:
        # A lab (its machines have their own network), or a base without the grade service: the
        # machine shares the computer's network, and its ports are reachable as they are.
        subprocess.run(argv, check=False)
        return
    _reserve(ports)
    status = run_podman_console(argv, machine, network_base, ports)
    if status:
        msg = f"Учебная машина Podman завершилась с кодом {status}"
        raise RuntimeError(msg)
