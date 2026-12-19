"""Publish ports with Podman's packaged rootlessport in the lab network namespace."""

import json
import os
from pathlib import Path
import re
import select
import socket
import struct
import subprocess

ROOT = Path("/run/hp-published-ports")


def start(exit_path, payload, netns, ip):
    # A zero-length Unix datagram gives the native helper EOF on its exit fd.
    # Teardown can close the forward after Podman's socket-activated API restarts.
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as control, os.fdopen(os.memfd_create("port-log"), "w+b") as log:
        control.bind(str(exit_path))
        reader, writer = os.pipe()
        try:
            config = {"Mappings": payload["port_mappings"], "NetNSPath": netns, "ChildIP": ip,
                      "ExitFD": control.fileno(), "ReadyFD": writer, "TmpDir": str(ROOT),
                      "RootlessCNI": True, "ContainerID": payload["container_id"]}
            proc = subprocess.Popen(["/usr/libexec/podman/rootlessport"], stdin=subprocess.PIPE,
                                    stdout=log, stderr=log, start_new_session=True,
                                    pass_fds=(control.fileno(), writer))
            os.close(writer)
            writer = None
            try:
                with proc.stdin:
                    proc.stdin.write(json.dumps(config).encode())
                if not select.select([reader], [], [], 10)[0] or os.read(reader, 1) != b"1":
                    log.seek(0)
                    raise RuntimeError("rootlessport startup failed: " + log.read().decode(errors="replace")[-800:])
            except BaseException:
                proc.terminate()
                proc.wait()
                raise
        except BaseException:
            exit_path.unlink(missing_ok=True)
            raise
        finally:
            os.close(reader)
            if writer is not None:
                os.close(writer)


def sync_ports(op, netns, payload):
    if not payload.get("port_mappings"):
        return
    ident = payload["container_id"]
    if re.fullmatch("[0-9a-f]{64}", ident) is None:
        raise ValueError("invalid container ID for published ports")
    ROOT.mkdir(mode=0o700, exist_ok=True)
    exit_path = ROOT / ident
    state = ROOT / (ident + ".ip")
    # rootlessport's Unix packet API changes the child IP without moving its
    # listening sockets to another namespace or publishing extra host addresses.
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as api:
        api.settimeout(10)
        try:
            api.connect(str(ROOT / "rp" / ident))
        except (ConnectionRefusedError, FileNotFoundError):
            running = False
            state.unlink(missing_ok=True)
            exit_path.unlink(missing_ok=True)
        else:
            running = True
        if not running and op == "teardown":
            return

        addresses = {}
        if netns and Path(netns).exists():
            output = subprocess.check_output(["/usr/bin/nsenter", "--net=" + netns, "ip", "-j", "addr"])
            addresses = {address["local"]: row["ifname"] for row in json.loads(output)
                         for address in row["addr_info"] if address["scope"] == "global" and row["ifname"] != "lo"}
        if running:
            if addresses:
                if state.read_text() not in addresses:
                    ip = next(iter(addresses))
                    api.sendall(json.dumps(ip).encode() + b"\n")
                    reply = api.recv(1024)
                    if reply != b"OK":
                        raise RuntimeError(f"rootlessport reload failed: {reply!r}")
                    state.write_text(ip)
                return
            # Wait through process exit so the next run can bind the same port.
            pid = struct.unpack("3i", api.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
            pidfd = os.pidfd_open(pid)
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                    sender.sendto(b"", str(exit_path))
                if not select.select([pidfd], [], [], 10)[0]:
                    raise RuntimeError("rootlessport did not release its ports")
            finally:
                os.close(pidfd)
            state.unlink(missing_ok=True)
            exit_path.unlink(missing_ok=True)
        elif addresses and set(addresses.values()) <= {v["interface_name"] for v in payload["networks"].values()}:
            # On hot-connect to a container created by native Netavark its
            # existing network already owns the published ports.
            ip = next(iter(addresses))
            state.write_text(ip)
            try:
                start(exit_path, payload, netns, ip)
            except BaseException:
                state.unlink(missing_ok=True)
                raise
