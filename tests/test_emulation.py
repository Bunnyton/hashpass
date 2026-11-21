"""Tier1: on an ARM machine hashpass makes the kernel run x86 programs (qemu) before a task boots."""
from pathlib import Path

import pytest

from hashpass.emulation import binfmt_ready, ensure_x86_emulation


def _say() -> tuple[list[str], object]:
    said: list[str] = []
    return said, said.append


@pytest.mark.tier1
def test_an_x86_machine_needs_nothing() -> None:
    said, write = _say()
    calls: list[list[str]] = []
    assert ensure_x86_emulation(write, machine=lambda: "x86_64", ready=lambda: False,
                                run=lambda a, **_k: calls.append(a)) is True
    assert calls == [] and said == []


@pytest.mark.tier1
def test_arm_installs_qemu_when_missing_and_checks_again() -> None:
    # User (2026-10-13): a student on ARM got «execv(/usr/lib/systemd/systemd…) failed: Exec format
    # error» -- the base is x86_64. «hashpass пусть устанавливает при запуске, если нужно».
    said, write = _say()
    calls: list[list[str]] = []
    state = {"ready": False}

    def run(argv: list[str], **_k: object) -> object:
        calls.append(argv)
        if "apt-get" in argv:
            state["ready"] = True
        return type("R", (), {"returncode": 0})()

    assert ensure_x86_emulation(write, machine=lambda: "aarch64", ready=lambda: state["ready"],
                                run=run, has_apt=lambda: True) is True
    assert any("apt-get" in c and "qemu-user-static" in c for c in calls)
    assert "aarch64" in "".join(said)


@pytest.mark.tier1
def test_arm_without_apt_says_what_to_do() -> None:
    said, write = _say()
    assert ensure_x86_emulation(write, machine=lambda: "aarch64", ready=lambda: False,
                                run=lambda _a, **_k: None, has_apt=lambda: False) is False
    assert "qemu-user-static" in "".join(said)


@pytest.mark.tier1
def test_binfmt_ready_wants_an_enabled_entry_with_the_fix_binary_flag(tmp_path) -> None:
    # In a container the interpreter must be opened in advance (flag F), or nspawn cannot use it.
    entry = tmp_path / "qemu-x86_64"
    assert binfmt_ready(entry) is False
    entry.write_text("enabled\ninterpreter /usr/libexec/qemu-binfmt/x86_64-binfmt-P\nflags: POCF\n")
    assert binfmt_ready(entry) is True
    entry.write_text("disabled\nflags: POCF\n")
    assert binfmt_ready(entry) is False
    entry.write_text("enabled\nflags: PO\n")
    assert binfmt_ready(entry) is False


def _policy(available: set[str]):  # noqa: ANN202
    """Fake `apt-cache policy` for a system where only `available` can be installed."""
    def out(pkgs: list[str]) -> str:
        return "".join(f"{p}:\n  Installed: (none)\n  Candidate: {'1.0' if p in available else '(none)'}\n"
                       for p in pkgs)
    return out


@pytest.mark.tier1
@pytest.mark.parametrize(("available", "want"), [
    ({"qemu-user", "qemu-user-binfmt"}, ["qemu-user", "qemu-user-binfmt"]),       # Debian 13, new Ubuntu
    ({"qemu-user-static", "binfmt-support"}, ["qemu-user-static", "binfmt-support"]),  # older
])
def test_arm_installs_the_package_set_this_system_has(available: set[str], want: list[str]) -> None:
    # A student: «E: Для пакета «qemu-user-static» не найден кандидат на установку» -- newer
    # releases split it into qemu-user + qemu-user-binfmt.
    _said, write = _say()
    calls: list[list[str]] = []
    state = {"ready": False}
    policy = _policy(available)

    def run(argv: list[str], **_k: object) -> object:
        calls.append(argv)
        if argv[:2] == ["apt-cache", "policy"]:
            return type("R", (), {"returncode": 0, "stdout": policy(argv[2:])})()
        if "install" in argv:
            state["ready"] = True
        return type("R", (), {"returncode": 0, "stdout": ""})()

    assert ensure_x86_emulation(write, machine=lambda: "aarch64", ready=lambda: state["ready"],
                                run=run, has_apt=lambda: True) is True
    installs = [c for c in calls if "install" in c]
    assert installs == [["sudo", "apt-get", "install", "-y", *want]]


@pytest.mark.tier1
def test_arm_refreshes_package_lists_when_nothing_is_found() -> None:
    _said, write = _say()
    calls: list[list[str]] = []
    state = {"updated": False, "ready": False}

    def run(argv: list[str], **_k: object) -> object:
        calls.append(argv)
        if argv[:2] == ["apt-cache", "policy"]:
            avail = {"qemu-user", "qemu-user-binfmt"} if state["updated"] else set()
            return type("R", (), {"returncode": 0, "stdout": _policy(avail)(argv[2:])})()
        if argv[-1] == "update":
            state["updated"] = True
        if "install" in argv:
            state["ready"] = True
        return type("R", (), {"returncode": 0, "stdout": ""})()

    assert ensure_x86_emulation(write, machine=lambda: "aarch64", ready=lambda: state["ready"],
                                run=run, has_apt=lambda: True) is True
    assert ["sudo", "apt-get", "update"] in calls


@pytest.mark.tier1
def test_an_emulated_console_gets_no_seccomp_and_a_relaxed_sandbox_for_every_service() -> None:
    """ARM MacBook, 2026-10-23: «запускается, но часть сервисов failed» -- qemu-user vs sandboxes."""
    from hashpass.emulation import nspawn_emulation_args  # noqa: PLC0415
    assert nspawn_emulation_args(machine=lambda: "x86_64") == []
    args = nspawn_emulation_args(machine=lambda: "aarch64")
    assert "--setenv=SYSTEMD_SECCOMP=0" in args
    binds = {a.split(":", 1)[1]: a.split("=", 1)[1].split(":", 1)[0] for a in args if a.startswith("--bind-ro=")}
    assert "/etc/systemd/system/service.d/hp-emulated.conf" in binds
    assert "/etc/systemd/system/multi-user.target.d/hp-emulated-report.conf" in binds   # not .wants
    for src in binds.values():
        assert Path(src).is_file()


@pytest.mark.tier1
def test_the_failed_services_report_is_read_back(tmp_path) -> None:
    from hashpass.emulation import failed_units  # noqa: PLC0415
    log = tmp_path / "var" / "log"
    log.mkdir(parents=True)
    (log / "hp-emulated-report.txt").write_text(
        "## failed units\nsystemd-journald.service loaded failed failed Journal\n"
        "foo.service loaded failed failed Foo\n## errors\nsomething\n", encoding="utf-8")
    assert failed_units(tmp_path) == ["systemd-journald.service", "foo.service"]
    assert failed_units(tmp_path / "nope") == []


@pytest.mark.tier1
def test_man_runs_without_its_seccomp_sandbox_under_emulation(tmp_path) -> None:
    """arm64, 2026-10-23: `man man` -- Segmentation fault (man-db's seccomp sandbox under qemu-user)."""
    from hashpass.emulation import nspawn_emulation_args  # noqa: PLC0415
    rootfs = tmp_path / "run" / "mnt"
    (rootfs / "etc").mkdir(parents=True)
    (rootfs / "etc" / "hp-bashrc").write_text("# the console's bash\nPS1='> '\n", encoding="utf-8")
    args = nspawn_emulation_args(machine=lambda: "aarch64", rootfs=rootfs)
    binds = {a.split(":", 1)[1]: Path(a.split("=", 1)[1].split(":", 1)[0]) for a in args if a.startswith("--bind-ro=")}
    bashrc = binds["/etc/hp-bashrc"].read_text(encoding="utf-8")
    assert bashrc.startswith("export MAN_DISABLE_SECCOMP=1\n") and "PS1='> '" in bashrc  # every shell
    wrapper = binds["/usr/local/bin/man"]                                               # sudo man too:
    # arm64 Ubuntu, 2026-11-04 (hp-diag): the HOST's AppArmor profile for /usr/bin/man attaches to the
    # container's man by its path; its man_groff/man_filter children may not map qemu-x86_64 → troff,
    # tbl, col segfault. Started through the loader, man is not «/usr/bin/man» -- no profile attaches.
    assert ("MAN_DISABLE_SECCOMP=1 exec /lib64/ld-linux-x86-64.so.2 /usr/bin/man"
            in wrapper.read_text(encoding="utf-8"))                                      # secure_path
    assert wrapper.stat().st_mode & 0o111
    assert not any(str(p).startswith(str(rootfs)) for p in binds.values())             # host side
    assert nspawn_emulation_args(machine=lambda: "x86_64", rootfs=rootfs) == []
    bare = nspawn_emulation_args(machine=lambda: "aarch64", rootfs=tmp_path / "nothing")
    assert not any(":/etc/hp-bashrc" in a for a in bare)                                # no console rc


@pytest.mark.tier1
def test_the_report_unit_never_fails_and_checks_man() -> None:
    """arm64, 2026-10-23: «падает service hp report» -- journalctl without a journal failed the unit."""
    unit = (Path(__file__).parents[1] / "src/hashpass/emulated/hp-emulated-report.service").read_text(encoding="utf-8")
    start = next(ln for ln in unit.splitlines() if ln.startswith("ExecStart="))
    assert start.startswith("ExecStart=-")                       # a report never marks itself failed
    script = (Path(__file__).parents[1] / "src/hashpass/emulated/hp-emulated-report.sh").read_text(encoding="utf-8")
    assert "## man" in script and "MAN_DISABLE_SECCOMP=1" in script and "uname -a" in script
    assert script.rstrip().endswith("exit 0")


@pytest.mark.tier1
def test_the_report_probes_root_login_through_pam() -> None:
    """
    Every emulated report keeps the su/runuser pair visible.

    Root logging in as the console user is normally passwordless (pam_rootok); Rosetta
    broke exactly that (2026-11-20).
    """
    script = (Path(__file__).parents[1] / "src/hashpass/emulated/hp-emulated-report.sh").read_text(encoding="utf-8")
    assert "## login" in script and "su - " in script and "runuser - " in script
    assert "timeout 10" in script                     # a broken PAM must not hang the report


@pytest.mark.tier1
def test_hp_console_logs_in_without_pam_auth_under_emulation() -> None:
    """
    Under the emulation marker the console logs in with no PAM authentication.

    Mac VM with Rosetta (2026-11-20): root's su died at once with «Authentication failure»
    -- PAM broke inside the translated binary -- and hp-console powered the machine
    straight off, the student never reaching a prompt. Under the hp-emulated.conf marker
    (bind-mounted only when emulating) the console logs in through runuser (the same
    util-linux code minus pam_authenticate), with setpriv (no PAM at all) as the last
    resort; on x86 it stays su.
    """
    rt = Path(__file__).parents[1] / "src/hashpass/runtime"
    console = (rt / "usr/local/sbin/hp-console").read_text(encoding="utf-8")
    assert "su --whitelist-environment=HP_PORT,LANG" in console          # the x86 path unchanged
    marker = console.split("/etc/systemd/system/service.d/hp-emulated.conf", 1)[1]
    assert "runuser --whitelist-environment=HP_PORT,LANG" in marker     # emulation: no pam_authenticate
    assert '|| _login_direct "$user"' in marker                         # then setpriv, no PAM at all
    assert "setpriv --reuid=" in console and "env HOME=" in console     # the direct login itself
    # ...but only a login that never STARTED a session falls through to the next way: hp-bash
    # marks a real session in /run/hp/login, so the student's own `exit 1` powers off, not a
    # second login.
    assert "rm -f /run/hp/login" in console and "[ -f /run/hp/login ]" in marker
    assert "/run/hp/login" in (rt / "usr/local/sbin/hp-bash").read_text(encoding="utf-8")
    import subprocess  # noqa: PLC0415  -- a comment-only edit must never leave it unparseable
    for script in ("usr/local/sbin/hp-console", "usr/local/sbin/hp-bash"):
        subprocess.run(["sh", "-n", str(rt / script)], check=True, capture_output=True)


@pytest.mark.tier1
def test_the_report_is_kept_on_the_host_with_its_page_size(tmp_path, capsys) -> None:
    """The rootfs is gone after the console exits -- the report is copied out, host page size added."""
    from hashpass.cli import _say_failed_under_emulation  # noqa: PLC0415
    rootfs = tmp_path / "mnt"
    (rootfs / "var" / "log").mkdir(parents=True)
    (rootfs / "var/log/hp-emulated-report.txt").write_text(
        "## failed units\nfoo.service loaded failed failed Foo\n## man\nexit=139\n", encoding="utf-8")
    keep = tmp_path / "home" / "hashpass-arm-report.txt"
    _say_failed_under_emulation(rootfs, keep=keep, page_size=16384)
    text = keep.read_text(encoding="utf-8")
    assert "exit=139" in text and "## host" in text and "page size: 16384" in text
    err = capsys.readouterr().err
    assert "foo.service" in err and str(keep) in err and "16" in err     # 16K pages named
    _say_failed_under_emulation(tmp_path / "gone", keep=tmp_path / "none.txt", page_size=4096)
    assert not (tmp_path / "none.txt").exists()


@pytest.mark.tier1
def test_rosetta_in_a_utm_vm_counts_as_the_x86_emulator(tmp_path) -> None:
    """Ubuntu arm64 in UTM on macOS (2026-10-23): Rosetta runs x86 better than qemu-user."""
    from hashpass.emulation import x86_emulator  # noqa: PLC0415
    assert x86_emulator(tmp_path) is None
    (tmp_path / "rosetta").write_text("enabled\ninterpreter /media/rosetta/rosetta\nflags: CF\n")
    (tmp_path / "qemu-x86_64").write_text("enabled\ninterpreter /usr/bin/qemu-x86_64-static\nflags: F\n")
    assert x86_emulator(tmp_path) == tmp_path / "rosetta"                  # preferred
    assert binfmt_ready(binfmt_dir=tmp_path) is True
    (tmp_path / "rosetta").write_text("enabled\ninterpreter /media/rosetta/rosetta\nflags: C\n")
    assert x86_emulator(tmp_path) == tmp_path / "qemu-x86_64"              # no F: not in containers


@pytest.mark.tier1
def test_the_report_names_the_emulator_and_its_version(tmp_path) -> None:
    from hashpass.emulation import emulator_description  # noqa: PLC0415
    qemu = tmp_path / "qemu-x86_64-static"
    qemu.write_text("#!/bin/sh\necho 'qemu-x86_64 version 6.2.0 (Debian 1:6.2+dfsg-2ubuntu6)'\necho more\n")
    qemu.chmod(0o755)
    (tmp_path / "qemu-x86_64").write_text(f"enabled\ninterpreter {qemu}\nflags: F\n")
    assert emulator_description(tmp_path) == f"qemu-x86_64 ({qemu}): qemu-x86_64 version 6.2.0 (Debian 1:6.2+dfsg-2ubuntu6)"
    (tmp_path / "rosetta").write_text("enabled\ninterpreter /media/rosetta/rosetta\nflags: CF\n")
    assert emulator_description(tmp_path).startswith("rosetta (/media/rosetta/rosetta)")
    assert emulator_description(tmp_path / "none") == "эмулятор x86 не найден"


def _rosetta_env(tmp_path, *, tag: bool, vendor: str, rosetta: bool = False) -> dict:
    vfs, binfmt, dmi = tmp_path / "vfs", tmp_path / "binfmt", tmp_path / "dmi"
    (vfs / "0").mkdir(parents=True)
    binfmt.mkdir()
    dmi.mkdir()
    (vfs / "0" / "tag").write_text("rosetta\n" if tag else "share\n", encoding="utf-8")
    (dmi / "sys_vendor").write_text(vendor + "\n", encoding="utf-8")
    if rosetta:
        (binfmt / "rosetta").write_text("enabled\nflags: CF\n", encoding="utf-8")
    return {"virtiofs_dir": vfs, "binfmt_dir": binfmt, "dmi_dir": dmi}


@pytest.mark.tier1
@pytest.mark.parametrize(("machine", "tag", "vendor", "rosetta"), [
    ("x86_64", True, "Apple Inc.", False),          # native: nothing to say
    ("aarch64", True, "Apple Inc.", True),          # Rosetta already runs the tasks
    ("aarch64", False, "Raspberry Pi", False),      # not a Mac: qemu is the way
])
def test_no_rosetta_advice_where_it_does_not_apply(tmp_path, machine, tag, vendor, rosetta) -> None:
    from hashpass.emulation import rosetta_advice  # noqa: PLC0415
    said: list[str] = []
    assert rosetta_advice(said.append, machine=lambda: machine, ask=lambda _q: "", run=lambda *_a, **_k: None,
                          **_rosetta_env(tmp_path, tag=tag, vendor=vendor, rosetta=rosetta)) is False
    assert said == []


@pytest.mark.tier1
def test_a_mac_vm_without_rosetta_hears_how_to_turn_it_on(tmp_path) -> None:
    """User 2026-11-05: «рекомендации по включению rosetta при apple вынеси при запуске hashpass»."""
    from hashpass.emulation import rosetta_advice  # noqa: PLC0415
    said: list[str] = []
    rosetta_advice(said.append, machine=lambda: "aarch64", ask=lambda _q: "", run=lambda *_a, **_k: None,
                   **_rosetta_env(tmp_path, tag=False, vendor="QEMU"))
    text = "".join(said)
    assert "Rosetta" in text and "Apple Virtualization" in text and "Enable Rosetta" in text


@pytest.mark.tier1
def test_a_shared_but_idle_rosetta_is_hooked_up_when_the_user_agrees(tmp_path) -> None:
    from hashpass.emulation import rosetta_advice  # noqa: PLC0415
    env = _rosetta_env(tmp_path, tag=True, vendor="Apple Inc.")
    calls: list[list[str]] = []

    def run(argv, **_k: object) -> None:
        calls.append(list(argv))
        if argv[:3] == ["sudo", "systemctl", "restart"]:
            (env["binfmt_dir"] / "rosetta").write_text("enabled\nflags: CF\n", encoding="utf-8")
    said: list[str] = []
    assert rosetta_advice(said.append, machine=lambda: "aarch64", ask=lambda _q: "д", run=run, **env) is True
    flat = [" ".join(c) for c in calls]
    assert any("mount -t virtiofs rosetta /media/rosetta" in c for c in flat)
    assert any("tee /etc/binfmt.d/rosetta.conf" in c for c in flat)
    assert "Rosetta подключена" in "".join(said)
    calls.clear()
    assert rosetta_advice(said.append, machine=lambda: "aarch64", ask=lambda _q: "н", run=run,
                          **_rosetta_env(tmp_path / "again", tag=True, vendor="Apple Inc.")) is False
    assert calls == []
