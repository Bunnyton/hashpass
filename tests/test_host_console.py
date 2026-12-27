"""Exercise the local lesson console with the actual Bash hooks and loopback transport."""

import os
import pty
import select
import socketserver
import subprocess
import sys
import termios
import threading

import pytest

from hashpass.cli import _parse_cmd_cwd, _parse_cmd_request
from hashpass.host_console import host_console


@pytest.mark.tier1
def test_root_does_not_get_a_host_lesson_shell(monkeypatch, tmp_path):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(PermissionError, match="root"):
        host_console(tmp_path, 1, env={})


@pytest.mark.tier1
@pytest.mark.skipif(os.geteuid() == 0, reason="host lessons require an ordinary user")
def test_host_console_grades_interactive_commands(tmp_path):
    work = tmp_path / "рабочая папка"
    work.mkdir()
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
            launch = (
                "import os, sys; from pathlib import Path; "
                "from hashpass.host_console import host_console; "
                "host_console(Path(sys.argv[1]), int(sys.argv[2]), env=dict(os.environ))"
            )
            master, slave = pty.openpty()
            termios.tcsetwinsize(slave, (24, 180))
            with (
                os.fdopen(master, "r+b", buffering=0) as tty,
                os.fdopen(slave, "r+b", buffering=0) as console,
                subprocess.Popen(
                    [sys.executable, "-c", launch, str(work), str(grader.server_address[1])],
                    stdin=console,
                    stdout=console,
                    stderr=subprocess.STDOUT,
                    env={
                        **os.environ,
                        "HOME": str(home),
                        "TERM": "xterm",
                        "COMPOSE_PROJECT_NAME": "course-123",
                        "HP_GREETED": "1",
                    },
                ) as child,
            ):

                def until(marker: str) -> bytes:
                    output = bytearray()
                    while marker.encode() not in output:
                        assert select.select([tty], [], [], 5)[0], output
                        chunk = tty.read(4096)
                        assert chunk, output
                        output.extend(chunk)
                    return bytes(output)

                try:
                    assert b"welcome to the lesson" in until("❯")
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
                        until(marker)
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
    assert [row[3] for row in parsed] == [0, 0, 0, 0, 1]
    assert parsed[0][0] == "test -t 0 && test -t 1"
    assert parsed[3][0].strip() == pipeline.strip()
    assert parsed[3][1].strip() == "курс"
    assert parsed[2][0] == 'echo "$answer / $COMPOSE_PROJECT_NAME"'
    assert parsed[2][1].strip() == "private-answer / course-123"
    assert [_parse_cmd_cwd(req) for req in attempts] == [str(work)] * len(attempts)
    assert not (home / ".bash_history").exists()
    assert list(work.iterdir()) == []
