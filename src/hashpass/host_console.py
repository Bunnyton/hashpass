"""Run the graded interactive Bash console as the calling Linux user."""

import os
import shlex
import subprocess
import tempfile
from pathlib import Path

_RUNTIME = Path(__file__).resolve().with_name("runtime")


def host_console(directory: Path, grade_port: int, *, env: dict[str, str]) -> None:
    """Start a real terminal in the lesson directory, using the existing grade hooks."""
    if os.geteuid() == 0:
        msg = "Запустите задание от обычного пользователя (root is not supported)."
        raise PermissionError(msg)
    with tempfile.TemporaryDirectory(prefix="hashpass-console-") as temp:
        transcript = str(Path(temp) / "typescript")
        shell_env = {
            **env,
            "SHELL": "/bin/bash",
            "BASH_ENV": "/dev/null",
            "HISTCONTROL": "",
            "HISTIGNORE": "",
            "HP_HOST_CONSOLE": "1",
            "HISTFILE": str(Path(temp) / "history"),
            "HP_PORT": str(grade_port),
            "HP_GREETED": "",
            "HP_IO_CLIENT": str(_RUNTIME / "usr/local/bin/hp-io"),
            "HP_TRANSCRIPT": transcript,
        }
        command = shlex.join(
            ["/bin/bash", "--noprofile", "--rcfile", str(_RUNTIME.with_name("host-bashrc")), "-i"]
        )
        # util-linux script supplies a controlling PTY for sudo, editors and Docker -it.
        # A nonzero exit is valid when the student leaves the shell after a failed command.
        subprocess.run(
            ["script", "-qefc", command, transcript], cwd=directory, env=shell_env, check=False
        )
