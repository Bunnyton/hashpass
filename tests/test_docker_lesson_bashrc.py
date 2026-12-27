"""Exercise the Debian Docker lesson bashrc using a local PTY and the grading protocol."""

import os
import pty
import select
import shlex
import socketserver
import subprocess
import termios
import threading
from pathlib import Path

import pytest

from hashpass.cli import _parse_cmd_cwd, _parse_cmd_request
from hashpass.guest_docker_console import _bashrc


def _until(tty, marker: str) -> bytes:
    output = bytearray()
    while marker.encode() not in output:
        assert select.select([tty], [], [], 5)[0], output
        chunk = tty.read(4096)
        assert chunk, output
        output.extend(chunk)
    return bytes(output)


@pytest.mark.tier1
def test_docker_lesson_bashrc_grades_interactive_commands(tmp_path):  # noqa: PLR0915
    work = tmp_path / "рабочая папка"
    work.mkdir()
    nested = work / r"shop $HOME [1]\w"
    nested.mkdir()
    sibling = tmp_path / (work.name + "-копия")
    sibling.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").write_text("exit 77\n", encoding="utf-8")
    requests = []

    class Grader(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            request = self.rfile.readline().decode().rstrip("\n")
            requests.append(request)
            if request == "hello":
                self.wfile.write(b"welcome to the lesson\n")

    with socketserver.TCPServer(("127.0.0.1", 0), Grader) as grader:
        thread = threading.Thread(target=grader.serve_forever, daemon=True)
        thread.start()
        try:
            bashrc = tmp_path / "bashrc"
            bashrc.write_text(_bashrc(work, {"COMPOSE_PROJECT_NAME": "course-123", "HP_LESSON_NAME": "docker-network"}))
            transcript = tmp_path / "typescript"
            master, slave = pty.openpty()
            termios.tcsetwinsize(slave, (24, 180))
            with (
                os.fdopen(master, "r+b", buffering=0) as tty,
                os.fdopen(slave, "r+b", buffering=0) as console,
                subprocess.Popen(
                    ["script", "-qefc", f"exec bash --noprofile --rcfile {shlex.quote(str(bashrc))} -i", str(transcript)],
                    stdin=console,
                    stdout=console,
                    stderr=subprocess.STDOUT,
                    env={
                        **os.environ,
                        "HOME": str(home),
                        "TERM": "xterm",
                        "SHELL": "/bin/sh",
                        "HP_PORT": str(grader.server_address[1]),
                        "HP_IO_CLIENT": str(Path(__file__).resolve().parents[1] / "src/hashpass/runtime/usr/local/bin/hp-io"),
                        "HISTFILE": str(tmp_path / "history"),
                        "HISTCONTROL": "",
                        "HP_TRANSCRIPT": str(transcript),
                    },
                ) as child,
            ):

                try:
                    welcome = _until(tty, "❯")
                    assert b"welcome to the lesson" in welcome
                    assert b"\x1b[94mdocker-network\x1b[0m" in welcome
                    pipeline = '  printf "%s\\n" "$(printf курс)" | cat'
                    for command, marker in [
                        ("test -t 0 && test -t 1", "❯"),
                        ('read -rsp "Input: " answer', "\x07\x02Input: "),
                        ("private-answer", "❯"),
                        ('echo "$answer / $COMPOSE_PROJECT_NAME"', "❯"),
                        (pipeline, "❯"),
                        ("false", "❯"),
                    ]:
                        tty.write((command + "\n").encode())
                        _until(tty, marker)
                    for target, label in [(nested, f"docker-network/{nested.name}"), (sibling, str(sibling))]:
                        tty.write(f"cd {shlex.quote(str(target))}\n".encode())
                        assert f"\x1b[94m{label}\x1b[0m".encode() in _until(tty, "❯")
                    tty.write(b"exit\n")
                    child.wait(timeout=5)
                finally:
                    child.kill()
        finally:
            grader.shutdown()
            thread.join()
    assert requests.count("hello") == 1
    attempts = [req for req in requests if req.startswith("cmd ")]
    parsed = [_parse_cmd_request(req) for req in attempts]
    assert [row[3] for row in parsed] == [0, 0, 0, 0, 1, 0, 0]
    assert parsed[0][0] == "test -t 0 && test -t 1"
    assert parsed[3][0].strip() == pipeline.strip()
    assert parsed[3][1].strip() == "курс"
    assert parsed[2][0] == 'echo "$answer / $COMPOSE_PROJECT_NAME"'
    assert parsed[2][1].strip() == "private-answer / course-123"
    assert [_parse_cmd_cwd(req) for req in attempts] == [str(work)] * 6 + [str(nested)]
    assert not (home / ".bash_history").exists()
    assert list(work.iterdir()) == [nested]
