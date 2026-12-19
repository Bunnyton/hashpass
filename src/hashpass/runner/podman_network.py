"""User-mode network for the isolated Podman console, with published ports on host loopback."""

import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from hashpass import machines
from hashpass.lab.model import UPLINK_CIDR, UPLINK_DNS
from hashpass.lab.runtime import _leader

_MIN_HOST_PORT = 1024
_MAX_PORT = 65535
_MAPPING = re.compile(r"(?:[a-f0-9]{12,64}\s+)?\d+/(tcp|udp) -> 0\.0\.0\.0:(\d{1,5})")


def _published_ports(output: str, grade_port: int) -> set[tuple[str, int]]:
    ports = set()
    for line in output.splitlines():
        match = _MAPPING.fullmatch(line.strip())
        if match and 0 < (port := int(match[2])) <= _MAX_PORT and port != grade_port:
            ports.add((match[1], port))
    return ports


def _guest_ports(machine: str, grade_port: int) -> set[tuple[str, int]] | None:
    try:
        found = subprocess.run(["sudo", "machinectl", "shell", f"student@{machine}",
                                "/usr/bin/podman", "--remote", "--url", "unix:///run/docker.sock",
                                "port", "--all"], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, errors="replace", check=False, timeout=10)
    except subprocess.TimeoutExpired:  # an emulated guest can be busy building an image
        return None
    return _published_ports(found.stdout, grade_port) if found.returncode == 0 else None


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


def _preview(console: subprocess.Popen, helper: subprocess.Popen, *, machine: str, grade_port: int,
             api: Path | None) -> None:
    forwarded = {}
    warned = set()
    while console.poll() is None:
        if helper.poll() is not None:
            msg = "Сетевой помощник slirp4netns завершился до выхода из консоли"
            raise RuntimeError(msg)
        if api is not None:
            # Netavark also publishes with NAT and may create no listening socket.
            # Withdraw unconfirmed forwards if the engine is unavailable.
            _sync(api, forwarded, _guest_ports(machine, grade_port) or set(), warned)
        time.sleep(2 if api is not None else 0.5)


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
