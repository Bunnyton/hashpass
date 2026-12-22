import base64
import contextlib
import subprocess
import time
import uuid
from pathlib import Path

from hashpass import apparmor
from hashpass.architecture import current_arch
from hashpass.crossbuild import build_nspawn
from hashpass.machines import machine_name
from hashpass.overlay import overlay_mount, overlay_umount

from .base import RunResult

# `check live` status files inside the student's machine (root-written, read host-side)
_LIVE_DIR = "var/lib/hp-live"
_LIVE_TRIES = 3
_LIVE_RETRY_PAUSE = 0.5


class NspawnRunner:
    """Run commands in a real systemd-nspawn container (production driver)."""

    def __init__(
        self,
        workdir: Path,
        *,
        base_tar: Path | None = None,
        base_dir: Path | None = None,
        shared_lower: Path | None = None,
    ) -> None:
        """
        Initialize with a work directory and a base rootfs source.

        Args:
            workdir: Path to the work directory (holds lower/upper/work/mnt).
            base_tar: Optional tarball to extract as the base rootfs layer.
            base_dir: Optional directory to copy as the base rootfs layer.
            shared_lower: Completed immutable base snapshot for repeated derivations of one task.

        """
        self._wd = Path(workdir)
        self._base_tar, self._base_dir = base_tar, base_dir
        self._lower = shared_lower or self._wd / "lower"
        self._upper = self._wd / "upper"
        self._work = self._wd / "work"
        self._mnt = self._wd / "mnt"
        self._proc: subprocess.Popen | None = None
        self._machine: str | None = None
        self._hp = 0                      # per-handler fresh-overlay counter
        # Set by the foreground console while it runs: that machine holds the student mount, so
        # a live change (`apply`) must go INSIDE it -- a second `nspawn -D` on the mount is refused.
        self.live_machine: str | None = None

    def prepare(self, lowers: list[Path]) -> None:
        """
        Extract the base rootfs and mount the overlay stack.

        Args:
            lowers: Extra read-only layers, topmost first. The extracted/copied
                base rootfs is appended below them as the bottommost layer.

        """
        for d in (self._lower, self._upper, self._work, self._mnt):
            d.mkdir(parents=True, exist_ok=True)
        if self._base_tar:
            subprocess.run(
                ["sudo", "tar", "-xpf", str(self._base_tar), "-C", str(self._lower)],
                check=True,
            )
        elif self._base_dir:
            subprocess.run(
                ["sudo", "rsync", "-a", str(self._base_dir) + "/", str(self._lower) + "/"],
                check=True,
            )
        stack = [Path(p) for p in lowers] + [self._lower]  # first = top
        overlay_mount(stack, self._upper, self._work, self._mnt, sudo=True, root_like=self._lower)

    def run(self, argv: list[str], *, binds: list[tuple[str, str]] | None = None,
            setenv: dict[str, str] | None = None, user: str | None = None) -> RunResult:
        """
        Run a single command inside the container via systemd-nspawn.

        Args:
            argv: Command and arguments to run.
            binds: Optional (host, dst) pairs bound rw into THIS run's mount-ns only (e.g.
                the hidden `/hp` layer). A bind run executes on a FRESH throwaway overlay
                stacked over the student's mount (see `_run_bound`) -- so `/hp` is visible
                only to that handler (invisibility-by-namespace, §4.2) and it never contends
                for `-D <student mnt>`, which a live foreground console holds. A `binds=None`
                run has no `/hp` and executes on the student mount directly.
            setenv: Optional environment variables set inside the container.
            user: Optional container-side user (nspawn `--user=<user>`); default is root.
                Build passes `settings.user` here so a `solve` derives against the SAME user
                the live console will run under -- otherwise `whoami` / `$USER` / `id` all
                bake `root`-flavoured references the student can never match.

        Returns:
            RunResult with stdout, stderr, and exit code.

        """
        if binds:
            return self._run_bound(argv, binds, setenv or {}, user=user)
        p = subprocess.run(
            # --console=pipe: connect the command's stdio to our pipes directly. Without it nspawn
            # defaults to --console=interactive and ALLOCATES A PTY per run; derivation does dozens
            # of these per build, so the ptys pile up against the global kernel.pty.max and later
            # starve the interactive console's script(1) ("No space left on device").
            build_nspawn(["sudo", "systemd-nspawn", "-q", "--console=pipe", "--register=no", "-M", machine_name(),
                          "-D", str(self._mnt)], argv, arch=current_arch(), user=user),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            stdin=subprocess.DEVNULL,
        )
        return RunResult(p.stdout, p.stderr, p.returncode)

    def run_live(self, argv: list[str]) -> RunResult:
        """
        Run in the student's LIVE system (root): inside the console's machine while it is up.

        Without a console (build/derivation) it is a plain `run` on the student mount.
        `machinectl shell` does not relay stdout, so only the exit code comes back. systemd expands
        `${VAR}` in its arguments (`${at}a` arrived as `a`), so a script travels base64-encoded:
        no `$` reaches systemd, and the machine's /bin/sh decodes and runs it verbatim.
        """
        if self.live_machine is None:
            return self.run(argv)
        if argv[:2] == ["sh", "-c"]:
            b64 = base64.b64encode(argv[2].encode("utf-8")).decode("ascii")
            argv = ["/bin/sh", "-c", f"echo {b64} | base64 -d | /bin/sh"]
        # `-n`: the console owns the terminal while this runs, and a sudo that asks would read
        # its password from it -- the student's own keystrokes (2026-12-22). No right -> a
        # failure at once; the password is asked by ensure_sudo, in the plain terminal.
        p = subprocess.run(
            ["sudo", "-n", "machinectl", "shell", self.live_machine, *argv],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", check=False,
        )
        return RunResult("", p.stderr, p.returncode)

    def check_live(self, script: str) -> int:
        """
        Run a `check live` shell command (root) in the student's LIVE system; return its exit code.

        `machinectl shell` always exits 0, so the wrapped script writes `$?` under the machine's
        root and the host reads it back from the student mount -- the console boots that very
        mount. No answer (the machine is gone or wedged) fails closed. Without a console
        (build, tests) it is a plain `run` on the student mount.
        """
        if self.live_machine is None:
            return self.run(["sh", "-c", script]).exit_code
        token = uuid.uuid4().hex
        rc_file = self._mnt / _LIVE_DIR / f"{token}.rc"
        wrapped = (f"mkdir -p /{_LIVE_DIR}; ( {script}\n) >/dev/null 2>&1 </dev/null; "
                   f"echo $? > /{_LIVE_DIR}/{token}.rc")
        for _ in range(_LIVE_TRIES):
            self.run_live(["sh", "-c", wrapped])
            try:
                rc = int(rc_file.read_text(encoding="utf-8").strip() or "1")
            except (OSError, ValueError):
                time.sleep(_LIVE_RETRY_PAUSE)     # a fresh machinectl session is flaky: retry
                continue
            with contextlib.suppress(OSError):
                rc_file.unlink()
            if rc_file.exists():                  # root-owned: the next check sweeps it
                self.run_live(["sh", "-c", f"rm -f /{_LIVE_DIR}/{token}.rc"])
            return rc
        return 1

    def _run_bound(self, argv: list[str], binds: list[tuple[str, str]],
                   setenv: dict[str, str], *, user: str | None = None) -> RunResult:
        """
        Run a bind (/hp handler) on a FRESH throwaway overlay stacked over the student mount.

        Stacking the student's merged mount as a read-only lower gives the handler the
        student's CURRENT files while its own writes land in a throwaway upper (discarded);
        `/hp` is bound only here, so the student never sees it, and there is no `-D <student
        mnt>` contention -- which matters because the interactive console boots the student
        mount and holds it. The per-handler mount is unmounted afterwards, leaving no trace.
        """
        self._hp += 1
        hp = self._wd / f"hp{self._hp}"
        upper, work, mnt = hp / "upper", hp / "work", hp / "mnt"
        for d in (upper, work, mnt):
            d.mkdir(parents=True, exist_ok=True)
        overlay_mount([self._mnt], upper, work, mnt, sudo=True, root_like=self._mnt)
        try:
            extra = [f"--bind={host}:{dst}" for host, dst in binds]
            # Same locale as the student's console (hp-console exports C.UTF-8), so references
            # derived here match what `wc -m`/`grep -i` print there on Cyrillic data.
            extra += [f"--setenv={key}={val}" for key, val in {"LANG": "C.UTF-8", **setenv}.items()]
            p = subprocess.run(
                # --console=pipe: no per-run pty (see the note in run()); handlers run dozens of
                # times too, so this keeps them off the kernel.pty.max budget.
                build_nspawn(["sudo", "systemd-nspawn", "-q", "--console=pipe", "--register=no", "-M", machine_name(),
                              *extra, "-D", str(mnt)], argv, arch=current_arch(), user=user),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                stdin=subprocess.DEVNULL,
            )
        finally:
            overlay_umount(mnt, sudo=True)
        return RunResult(p.stdout, p.stderr, p.returncode)

    def boot(self, machine: str, extra_args: tuple[str, ...] | list[str] = ()) -> None:
        """
        Boot the container in the background as a registered machine.

        Args:
            machine: Machine name to register with systemd-machined.
            extra_args: More nspawn options (a lab node: its network namespace, hostname).

        Raises:
            RuntimeError: If the machine does not register within 30 seconds.

        """
        # A background machine must never read the terminal: with it as stdin nspawn runs an
        # interactive console there and takes the keys typed into the student's console (a lab
        # node swallowed `curl`, 2026-11-02). No console at all: nobody sits at it.
        self._proc = subprocess.Popen(
            [*apparmor.nspawn_cmd(), "-b", "-q", "--console=passive", "-M", machine, *extra_args,
             "-D", str(self._mnt)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._machine = machine
        for _ in range(30):
            if (
                subprocess.run(
                    ["sudo", "machinectl", "status", machine],
                    capture_output=True,
                    check=False,
                ).returncode
                == 0
            ):
                return
            time.sleep(1)
        msg = "machine did not register"
        raise RuntimeError(msg)

    def poweroff(self) -> None:
        """
        Terminate the booted machine (clean machined deregistration) and reap the process.

        No-op if the machine was never booted.

        """
        if self._proc is None:
            return
        # terminate (not poweroff): immediate kill + clean deregistration from machined. A
        # graceful poweroff often hangs on container shutdown, and killing it then leaks the
        # machine scope -- machined degrades after many machines and new boots fail to register.
        subprocess.run(["sudo", "machinectl", "terminate", self._machine], check=False)
        try:
            self._proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self._proc.terminate()
            self._proc.wait(timeout=5)
        self._proc = None
        self._machine = None

    @property
    def rootfs(self) -> Path:
        """Composed overlay mountpoint (what the container sees as /)."""
        return self._mnt

    @property
    def rootfs_upper(self) -> Path:
        """Writable upperdir where persisted changes land."""
        return self._upper

    def teardown(self) -> None:
        """Power off the machine (if booted) and unmount the overlay stack."""
        self.poweroff()
        overlay_umount(self._mnt, sudo=True)
