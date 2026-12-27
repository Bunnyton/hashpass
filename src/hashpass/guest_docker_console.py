"""Run Docker lessons in their Debian machine against the student's local Engine."""
import os
import shlex
import tempfile
from pathlib import Path

from hashpass.runner.nspawn import NspawnRunner

_SOCKET = Path("/run/docker.sock")
_GUEST = "/usr/local/share/hp-docker/console"
_PACKAGE = Path(__file__).parent


def _environment(directory: Path, env: dict[str, str]) -> dict[str, str]:
    return {"HP_WORKDIR": str(directory), "DOCKER_HOST": "unix:///run/docker.sock",
            **{key: env[key] for key in ("COMPOSE_PROJECT_NAME", "HP_LESSON_NAME") if key in env}}


def _bashrc(directory: Path, env: dict[str, str]) -> str:
    exports = _environment(directory, env)
    return ('[ -z "${__HP_LOADED-}" ] || return\n'
            + "".join(f"export {key}={shlex.quote(value)}\n" for key, value in exports.items())
            + "export HP_HOST_CONSOLE=1\n"
            + 'if [[ -z ${HP_GREETED-} && -n ${HP_PORT-} ]]; then cd -- "$HP_WORKDIR" || exit 1; fi\n'
            + (_PACKAGE / "runtime/etc/hp-bashrc").read_text()
            + (_PACKAGE / "docker-prompt.bash").read_text())


def docker_lesson_console(runner: NspawnRunner, directory: Path, grade_port: int, *,
                          env: dict[str, str], socket_path: Path | None) -> None:
    """Boot the lesson's own systemd with its normal graded login on the foreground PTY."""
    from hashpass.cli import _interactive_console  # noqa: PLC0415

    uid = os.getuid()
    if not uid:
        msg = "Запустите курс Docker от обычного пользователя хоста."
        raise PermissionError(msg)
    bind = str(directory).replace("\\", "\\\\").replace(":", r"\:")
    args = [f"--bind={bind}:{bind}"]
    user = "root" if env.get("HP_LESSON_NAME") == "docker-install" else "student"
    if socket_path is not None:
        args.append(f"--bind={socket_path}:{_SOCKET}")

    with tempfile.TemporaryDirectory(prefix="hashpass-docker-console-") as temp:
        config = Path(temp)
        (config / "bashrc").write_text(_bashrc(directory, env))
        args.append(f"--bind-ro={config}/bashrc:/etc/hp-bashrc")
        if user == "student":
            # Match the student's uid to their private bind-mounted workspace before login.
            setup = f'set -eu\n[ "$(id -u student)" = {uid} ] || usermod -u {uid} student\n'
            if socket_path is not None:
                gid = socket_path.stat().st_gid
                setup += (f'group=$(getent group {gid} | cut -d: -f1)\n'
                          f'if [ -z "$group" ]; then group=hp-docker-socket; groupadd -g {gid} "$group"; fi\n'
                          'usermod -aG "$group" student\n')
            (config / "prepare").write_text(setup)
            (config / "login.conf").write_text(f"[Service]\nExecStartPre=/bin/sh {_GUEST}/prepare\n")
            args += [f"--bind-ro={config}/prepare:{_GUEST}/prepare",
                     f"--bind-ro={config}/login.conf:/etc/systemd/system/console-getty.service.d/hp-docker.conf"]
        _interactive_console(runner, user=user, sudo=False, grade_port=grade_port,
                             extra_args=args, share_sound=False)


def docker_lesson_check(runner: NspawnRunner, directory: Path, command: str, *, env: dict[str, str]) -> int:
    """Run a live check as the lesson user in the same machine and Compose project."""
    if not runner.live_machine:
        return 1
    exports = _environment(directory, env)
    user = "root" if env.get("HP_LESSON_NAME") == "docker-install" else "student"
    argv = ["runuser", "-u", user, "--", "env", *(f"{k}={v}" for k, v in exports.items()),
            "sh", "-c", 'cd -- "$HP_WORKDIR" || exit 1\n' + command]
    return runner.check_live(shlex.join(argv))
