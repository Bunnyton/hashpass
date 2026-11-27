"""Run foreign build steps with a translator confined to the nspawn user namespace."""
import os
from pathlib import Path

from hashpass.architecture import native_arch, normalize_arch
from hashpass.emulation import binfmt_ready, x86_emulator

_BINFMT = Path("/proc/sys/fs/binfmt_misc")
_QEMU = {"amd64": ("x86_64", r"\x3e"), "arm64": ("aarch64", r"\xb7")}
_EMULATOR = "/run/hp-build-qemu"
_INTERPRETER = "/run/hp-build-binfmt-P"
# Match 64-bit little-endian ELF, ET_EXEC/ET_DYN and the target e_machine.
_MAGIC = r"\x7fELF\x02\x01\x01" + r"\x00" * 9 + r"\x02\x00"
_MASK = r"\xff" * 7 + r"\x00" * 9 + r"\xfe\xff\xff\xff"
# Before registration, even mkdir and mount are foreign executables. The fixed
# interpreter stays open across chroots. Everything lives on nspawn's /run.
_BOOTSTRAP = r"""
set -eu
fail() { echo "HashPass: $1" >&2; exit 1; }
q=/run/hp-build-qemu
formats=/run/hp-build-formats
[ "$("$q" /usr/bin/readlink /proc/self/ns/user)" != "$1" ] || fail 'нужно отдельное пространство имён пользователей'
"$q" /usr/bin/mkdir "$formats"
"$q" /usr/bin/mount -t binfmt_misc binfmt_misc "$formats" || fail 'ядро сборщика не поддерживает частный binfmt_misc'
for entry in "$formats"/*; do
    case "$entry" in "$formats/register"|"$formats/status") ;; *) fail 'binfmt_misc уже занят' ;; esac
done
printf '%s\n' "$2" > "$formats/register"
user=$3
shift 3
if [ -n "$user" ]; then
    account=$(getent passwd "$user") || fail "пользователь $user не найден"
    IFS=: read -r USER unused uid gid gecos HOME shell <<EOF
$account
EOF
    export HOME USER LOGNAME="$USER"
    exec setpriv --reuid="$uid" --regid="$gid" --init-groups -- "$@"
fi
exec "$@"
"""


def _registered(arch: str) -> bool:
    try:
        enabled = (_BINFMT / "status").read_text().strip() == "enabled"
    except OSError:
        return False
    if arch == "amd64":
        return enabled and x86_emulator() is not None
    return enabled and binfmt_ready(_BINFMT / "qemu-aarch64")


def _static_executable(path: Path) -> bool:
    """Check that QEMU can start without a host dynamic loader inside the foreign root."""
    if not path.is_file() or not os.access(path, os.X_OK):
        return False
    with path.open("rb") as binary:
        header = binary.read(64)
        if len(header) != 64 or not header.startswith(b"\x7fELF\x02\x01"):  # noqa: PLR2004
            return False
        offset = int.from_bytes(header[32:40], "little")
        size = int.from_bytes(header[54:56], "little")
        count = int.from_bytes(header[56:58], "little")
        if size != 56 or not count or offset + size * count > path.stat().st_size:  # noqa: PLR2004
            return False
        binary.seek(offset)
        return all(binary.read(size)[:4] != b"\x03\x00\x00\x00" for _ in range(count))  # PT_INTERP


def build_nspawn(options: list[str], command: list[str], *, arch: str | None = None,
                 user: str | None = None) -> list[str]:
    """Compose a build invocation. Native or already registered targets use ordinary nspawn."""
    if arch is None or (target := normalize_arch(arch)) == native_arch() or _registered(target):
        return [*options, *([f"--user={user}"] if user else []), *command]
    machine, elf_machine = _QEMU[target]
    variable = f"HASHPASS_QEMU_{machine.upper()}"
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    candidates = ([Path(os.environ[variable])] if os.environ.get(variable) else
                  [Path(f"/usr/bin/qemu-{machine}-static"), Path(f"/usr/bin/qemu-{machine}"),
                   data_home / "hashpass/build-tools" / f"qemu-{machine}"])
    emulator = next((path.resolve() for path in candidates if _static_executable(path)), None)
    if emulator is None:
        msg = (f"Для сборки {target} требуется статический qemu-{machine}. "
               f"Установите qemu-user (на старых системах qemu-user-static) или укажите путь в {variable}.")
        raise RuntimeError(msg)
    register = f":hp-{machine}:M::{_MAGIC}{elf_machine}\\x00:{_MASK}:{_INTERPRETER}:POCF"
    return [
        *options, "--private-users=identity", "--private-users-ownership=off",
        f"--bind-ro={emulator}:{_EMULATOR}", f"--bind-ro={emulator}:{_INTERPRETER}",
        _EMULATOR, "/bin/sh", "-c", _BOOTSTRAP, "hp-cross-build",
        str(Path("/proc/self/ns/user").readlink()), register, user or "", *command,
    ]
