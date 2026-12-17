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

_MIN_PORT = 1024
_MAX_PORT = 65535
_MAPPING = re.compile(r"(?:[a-f0-9]{12,64}\s+)?\d+/(tcp|udp) -> 0\.0\.0\.0:(\d{1,5})")


def _published_ports(output: str, grade_port: int) -> set[tuple[str, int]]:
    ports = set()
    for line in output.splitlines():
        match = _MAPPING.fullmatch(line.strip())
        if match and _MIN_PORT <= (port := int(match[2])) <= _MAX_PORT and port != grade_port:
            ports.add((match[1], port))
    return ports


def _listeners(net: Path) -> set[tuple[str, int, str]]:
    """Keep the inode so a new socket reusing a previous port triggers a new Podman query."""
    result = set()
    for table in ("tcp", "tcp6", "udp", "udp6"):
        proto = table.removesuffix("6")
        try:
            lines = (net / table).read_text().splitlines()[1:]
        except (FileNotFoundError, ProcessLookupError):  # IPv6 disabled, or console powered off
            continue
        for line in lines:
            fields = line.split()
            addr, number = fields[1].split(":")
            if fields[7] == "1000" and fields[3] == ("0A" if proto == "tcp" else "07") and int(addr, 16) == 0:
                result.add((proto, int(number, 16), fields[9]))
    return result


def _guest_ports(machine: str, grade_port: int) -> set[tuple[str, int]] | None:
    # Docker's CLI lists ports per container. Podman has a native batch query.
    query = """
if [ /run/docker.sock -ef /run/user/1000/docker.sock ]; then
    ids=$(/usr/bin/docker ps --quiet) || exit 1
    for id in $ids; do /usr/bin/docker port "$id" || exit 1; done
else
    exec /usr/bin/podman port --all
fi"""
    try:
        found = subprocess.run(["sudo", "machinectl", "shell", f"student@{machine}",
                                "/bin/sh", "-c", query], stdin=subprocess.DEVNULL,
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
    for proto, port in ports - forwarded.keys():
        reply = _api(path, "add_hostfwd", proto=proto, host_addr="127.0.0.1", host_port=port, guest_port=port)
        key = (proto, port)
        if "return" in reply:
            forwarded[key] = reply["return"]["id"]
        elif "error" in reply and key not in warned:
            warned.add(key)
            hint = f"Для HTTP выполните curl http://localhost:{port}/ в учебной консоли." if proto == "tcp" else "Проверьте сервис внутри учебной консоли."
            print(f"HashPass: порт {proto.upper()} 127.0.0.1:{port} на компьютере недоступен для просмотра. "
                  f"Там может отвечать другое приложение. {hint}",
                  file=sys.stderr, flush=True)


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


def _confirmed(listeners: set, previous: set, published: set | None) -> set:
    if published is None:
        return listeners & previous  # transient failure: retain only the same kernel sockets
    return {entry for entry in listeners if entry[:2] in published}


def _preview(console: subprocess.Popen, helper: subprocess.Popen, *, machine: str, grade_port: int,  # noqa: PLR0913
             net: Path, api: Path) -> None:
    previous = set()
    confirmed = set()
    forwarded = {}
    warned = set()
    refresh = 0.0
    while console.poll() is None:
        if helper.poll() is not None:
            msg = "Сетевой помощник slirp4netns завершился до выхода из консоли"
            raise RuntimeError(msg)
        listeners = _listeners(net)
        if listeners != previous or (listeners and time.monotonic() >= refresh):
            previous = listeners
            published = _guest_ports(machine, grade_port) if listeners else set()
            confirmed = _confirmed(listeners, confirmed, published)
            # During startup the socket can appear before the port mapping.
            refresh = time.monotonic() + (30 if published is not None and confirmed == listeners else 2)
        _sync(api, forwarded, {entry[:2] for entry in confirmed}, warned)
        time.sleep(0.5)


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
        helper = subprocess.Popen([
            "sudo", "systemd-nspawn", "-q", "--console=pipe", "--register=yes", "-M", name,
            "--read-only", "--drop-capability=all", "--no-new-privileges=yes", "--bind=/dev/net/tun",
            f"--bind-ro={leader}/ns/user:/run/netns/owner",
            f"--bind-ro={leader}/ns/net:/run/netns/console", f"--bind={control}:/run/hp-net",
            "-D", str(base), "/bin/sh", "-c", 'umask 000; exec "$@"', "sh", "/usr/bin/slirp4netns",
            "--configure", "--disable-host-loopback", f"--cidr={UPLINK_CIDR}", "--netns-type=path",
            "--exit-fd=0", "--userns-path=/run/netns/owner", "--api-socket=/run/hp-net/api", "/run/netns/console", "tap0",
        ], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log)
        try:
            _preview(console, helper, machine=machine, grade_port=grade_port, net=leader / "net", api=control / "api")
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
