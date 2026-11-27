import hashlib
import os
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from hashpass.crossbuild import build_nspawn

# Runtime lives INSIDE the hashpass package (src/hashpass/runtime/) so it ships with
# `pip install`.  parents[1] is the `hashpass` package root; that works both for a
# git-checkout run and for a site-packages install (which stops at
# .../python3.NN/site-packages/hashpass/, not at the whole site-packages).
_RUNTIME = Path(__file__).resolve().parents[1] / "runtime"
_SYSTEMD_INSTALL = (
    # chown 0:0 / first: the base dir is created by the unprivileged builder (uid 1000) while
    # its extracted contents are root-owned; systemd's postinst tmpfiles refuses that "unsafe
    # path transition" (/ owned by 1000 -> /etc owned by root) and aborts dpkg. Root-own / to fix.
    "chown 0:0 / "
    # The docker-exported slim rootfs strips /usr/share/man via a dpkg path-exclude. Hints
    # across the course say `man cp` / `man find`: drop the exclude, install man-db + manpages
    # and re-install the packages whose pages those hints point at, so `man X` is real.
    "&& rm -f /etc/dpkg/dpkg.cfg.d/docker /etc/dpkg/dpkg.cfg.d/docker-apt-speedup "
    "&& apt-get update "
    "&& apt-get install -y man-db manpages "
    # A student's `apt install` must never open a debconf dialog (e.g. keyboard-configuration
    # pulled in as a Recommends of kbd by cmatrix): no Recommends by default, debconf silent.
    "&& printf 'APT::Install-Recommends \"false\";\\n"
    "Dpkg::Options { \"--force-confdef\"; \"--force-confold\"; };\\n' > /etc/apt/apt.conf.d/99hp "
    "&& echo 'debconf debconf/frontend select Noninteractive' | debconf-set-selections "
    # + every package whose pages a dose names (2026-11-05: `man useradd` -- «No manual entry»)
    "&& apt-get install -y --reinstall coreutils grep findutils sudo apt dpkg bash passwd tar util-linux "
    "procps sed gzip login mount "
    # libnss-myhostname: resolve the container's own (dynamic, per-run) hostname + localhost via
    # NSS, so name lookups work regardless of the nspawn machine name. nsswitch (from runtime/)
    # references it as `hosts: files myhostname dns`.
    #
    # bash: interactive shell -- POSIX syntax (unquoted glob `find -name x*`, `.[!.]*`,
    # `[[ ]]`, `${var}`) is what every task's hint assumes.  Plain readline: fast, Cyrillic
    # input works out of the box, no external line-editor plugin (an earlier ble.sh
    # experiment lagged and mishandled multi-byte -- back to a stock shell).
    # procps: gives `ps`, referenced by several hints as a diagnostic; task pedagogy that
    # "installs procps" (proc-audit) still works with `ps` pre-installed.
    "&& apt-get install -y systemd systemd-sysv dbus bash sudo libnss-myhostname procps python3-minimal "
    # A common admin toolset, as on a real server (user, 2026-10-12). NOT curl/wget/psmisc/sl/
    # cmatrix/telnet: tasks are built on installing those (apt-add-repo starts from «curl: command
    # not found», proc-audit installs psmisc) -- tests/image/test_base_packages.py guards this.
    "&& apt-get install -y vim nano less tree file htop lsof net-tools iproute2 iputils-ping "
    "dnsutils zip unzip xz-utils "
    # labs: the switch masquerades (nft) and slirp4netns carries the lab out to the internet
    "&& apt-get install -y nftables slirp4netns "
    # root:hashpass fallback; and a non-root `student` (bash shell, sudoer, password `student`
    # for people who care).  `student` gets NOPASSWD sudo -- otherwise a `solve` that uses
    # `sudo` at build (nspawn `--user=student`, no tty) would either hang on the password
    # prompt or fail with "no tty present". The interactive console runs as the same student,
    # so this trades a real-Linux password step for a container that "just works" both when
    # authors derive references and when students play.
    "&& echo 'root:hashpass' | chpasswd "
    "&& useradd -m -s /bin/bash student "
    "&& echo 'student:student' | chpasswd "
    "&& gpasswd -a student sudo "
    "&& mkdir -p /etc/sudoers.d "
    "&& echo 'student ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/student "
    "&& chmod 440 /etc/sudoers.d/student "
    # The hashpass shell is the DEFAULT shell experience, not a one-off: every interactive bash
    # (su -, sudo -i, users the student creates) sources /etc/hp-bashrc via /etc/bash.bashrc,
    # and `useradd` gives new users bash, so grading and hints follow the student everywhere.
    "&& printf '\\n# hashpass: live grading hooks in every interactive shell\\n"
    "[ -r /etc/hp-bashrc ] && . /etc/hp-bashrc\\n' >> /etc/bash.bashrc "
    "&& useradd -D -s /bin/bash"
)


# The comfortable vim and carbonyl (user, 2026-10-15): the same scripts ship in the runtime, so
# anyone can run them on their own machine (/usr/local/share/hashpass/ in the base, or the repo).
_RELEASE_URL = "https://github.com/fathyb/carbonyl/releases/download/v0.0.3"
CARBONYL_URL = f"{_RELEASE_URL}/carbonyl.linux-amd64.zip"
CARBONYL_SHA256 = "46a902ea29bb32f773fb4ee341423705b92345a810422b8df93eaea6a1ec7ad2"
_CARBONYL_DIGEST = {
    "amd64": CARBONYL_SHA256,
    "arm64": "5b75c99138cdabe454935e2c60994adce0bd4571f16e4eecfdf867c59a1197be",
}
_CARBONYL_IN = "/tmp/carbonyl.zip"   # noqa: S108  (inside the base build, bound read-only)
_SETUP = ("/usr/local/share/hashpass/install-vim.sh "
          f"&& /usr/local/share/hashpass/install-carbonyl.sh {_CARBONYL_IN}")


def _elf_header_arch(header: bytes) -> str:
    # EI_CLASS=ELFCLASS64, EI_DATA=ELFDATA2LSB, EI_VERSION=EV_CURRENT.
    if header.startswith(b"\x7fELF\x02\x01\x01"):
        arch = {b"\x3e\x00": "amd64", b"\xb7\x00": "arm64"}.get(header[18:20])
        if arch:
            return arch
    msg = "Неизвестная архитектура ELF, ожидается amd64 или arm64"
    raise ValueError(msg)


def elf_arch(path: Path) -> str:
    """Read the Debian architecture from a target executable without running it."""
    with path.open("rb") as binary:
        return _elf_header_arch(binary.read(20))


def tar_arch(path: Path) -> str:
    """Read dpkg's ELF header from a Debian rootfs archive, regardless of the filename."""
    with tarfile.open(path, "r|*") as archive:
        for member in archive:
            if Path(member.name) == Path("usr/bin/dpkg") and member.isfile():
                binary = archive.extractfile(member)
                if binary is not None:
                    return _elf_header_arch(binary.read(20))
    msg = f"{path}: в архиве Debian нет usr/bin/dpkg"
    raise ValueError(msg)


def _sha256(path: Path) -> str:
    with path.open("rb") as contents:
        return hashlib.file_digest(contents, "sha256").hexdigest()


def carbonyl_zip(cache: Path, arch: str = "amd64") -> Path:
    """Fetch the target's pinned Carbonyl release and cache verified bytes atomically."""
    expected = _CARBONYL_DIGEST[arch]
    dest = Path(cache) / f"carbonyl.linux-{arch}.zip"
    if dest.is_file() and _sha256(dest) == expected:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as work:
        downloaded = Path(work) / dest.name
        with urllib.request.urlopen(f"{_RELEASE_URL}/{dest.name}", timeout=60) as response, downloaded.open("wb") as f:  # noqa: S310
            shutil.copyfileobj(response, f)
        got = _sha256(downloaded)
        if got != expected:
            msg = f"carbonyl: архив не тот (sha256 {got}, ждали {expected})"
            raise RuntimeError(msg)
        downloaded.replace(dest)
    return dest


def _base_version_current(dest: Path) -> bool:
    """Whether the base at `dest` was built from the CURRENT runtime (matching version stamp)."""
    try:
        return (dest / "etc" / "hp-base-version").read_text(encoding="utf-8").strip() == runtime_stamp()
    except OSError:
        return False


def runtime_stamp() -> str:
    """Return the runtime version stamp baked into every base (`etc/hp-base-version`, e.g. '18')."""
    return (_RUNTIME / "etc" / "hp-base-version").read_text(encoding="utf-8").strip()


def _wipe_tree(path: Path) -> None:
    """Empty a possibly root-owned dir tree using only granted-sudo commands (no sudo rm)."""
    empty = path.parent / f".empty-{path.name}"
    empty.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            ["sudo", "rsync", "-a", "--delete", str(empty) + "/", str(path) + "/"],
            check=True,
        )
    finally:
        empty.rmdir()


def base_complete(dest: Path, arch: str) -> bool:
    """Check the runtime is complete and its installed native tools match the target."""
    markers = ("usr/bin/hash", "usr/local/sbin/hp-console", "home/student", "usr/local/bin/hp-io")
    binaries = ("lib/systemd/systemd", "opt/carbonyl/carbonyl", "usr/bin/python3")
    try:
        return (_base_version_current(dest) and all((dest / name).exists() for name in markers)
                and os.access(dest / "usr/local/bin/carbonyl", os.X_OK)
                and all(elf_arch(dest / name) == arch for name in binaries))
    except (OSError, ValueError):
        return False


def build_base(dest: Path, *, from_tar: Path, arch: str | None = None) -> Path:
    """
    Build a base rootfs: extract a Debian rootfs, then overlay the runtime tree.

    Args:
        dest: Directory to build the base image into.
        from_tar: Rootfs tarball to extract as the image's foundation.
        arch: Required target architecture. By default it is inferred from the tarball.

    Returns:
        Path to the built base image (a directory).

    """
    dest = Path(dest)
    source_arch = tar_arch(from_tar)
    if arch is not None and source_arch != arch:
        msg = f"{from_tar}: архитектура Debian {source_arch}, требуется {arch}"
        raise ValueError(msg)
    if base_complete(dest, source_arch):
        return dest
    archive = carbonyl_zip(Path(from_tar).parent, source_arch)
    if dest.exists():
        _wipe_tree(dest)  # stale/partial tree -> clear it so the fresh tar extracts clean
    dest.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["sudo", "tar", "-xpf", str(from_tar), "-C", str(dest)],
        check=True,
    )
    # Install target-architecture packages using dpkg inside the extracted Debian.
    subprocess.run(
        # --console=pipe: no per-run pty. Without it nspawn defaults to an interactive console and
        # allocates a pty; under pty pressure (a near-full kernel.pty.max) that allocation can fail
        # and abort the base build. This command reads no stdin, so a pipe console is correct.
        build_nspawn(["sudo", "systemd-nspawn", "-q", "--console=pipe", "--register=no", "-D", str(dest)],
                     ["sh", "-c", _SYSTEMD_INSTALL], arch=source_arch),
        check=True,
        stdin=subprocess.DEVNULL,
    )
    # Runtime layer (usr/bin/hash + .hash) in a single rsync -- only granted-sudo commands.
    # --chown=0:0 --chmod=go-w: the source is the author's checkout (uid 1000, umask 002), and
    # uid 1000 is `student` in the image -- without them the student owned /, /etc, /usr/bin and
    # /etc/hosts (rsync -a also re-owns the existing directories it passes through).
    subprocess.run(
        ["sudo", "rsync", "-a", "--chown=0:0", "--chmod=go-w", str(_RUNTIME) + "/", str(dest) + "/"],
        check=True,
    )
    # The comfortable vim + carbonyl, by the scripts the runtime just brought in.
    subprocess.run(
        build_nspawn(["sudo", "systemd-nspawn", "-q", "--console=pipe", "--register=no", "-D", str(dest),
                      f"--bind-ro={archive}:{_CARBONYL_IN}"], ["sh", "-c", _SETUP], arch=source_arch),
        check=True,
        stdin=subprocess.DEVNULL,
    )
    if not base_complete(dest, source_arch):
        msg = f"{dest}: сборка базы {source_arch} не прошла проверку runtime и ELF"
        raise RuntimeError(msg)
    return dest
