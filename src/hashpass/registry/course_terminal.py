"""Authenticated course terminals. Each WebSocket owns one private ttyd and one course run."""
import contextlib
import functools
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Collection, Iterator
from http import HTTPStatus
from http.client import HTTPConnection
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from flask import Flask, Response, abort, current_app, g, request, url_for

from hashpass.host_docker import is_docker_lesson
from hashpass.registry.access import can
from hashpass.registry.courses import Course, task_waiting
from hashpass.registry.web import _env

if TYPE_CHECKING:
    from hashpass.registry.server import PoolServer

_ROUTE = "/c/<owner>/<name>/terminal/<path:ref>"


@contextlib.contextmanager
def _ttyd(directory: Path, command: list[str]) -> Iterator[str]:
    path = str(directory / "tty.sock")
    options = ["-t", "fontSize=15", "-t", "disableResizeOverlay=true", "-t", "disableReconnect=true",
               "-t", 'theme={"background":"#101820","foreground":"#e2ebeb","cursor":"#80dfcc"}']
    with subprocess.Popen(["ttyd", "-i", path, "-W", "-m", "1", "-s", "SIGINT", *options, "--", *command]) as process:
        try:
            deadline = time.monotonic() + 5
            while not Path(path).is_socket():
                if process.poll() is not None or time.monotonic() >= deadline:
                    msg = "Не удалось запустить ttyd"
                    raise OSError(msg)
                time.sleep(0.02)
            yield path
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


@functools.lru_cache(maxsize=1)
def _index() -> bytes:
    # Serve the frontend distributed with the installed ttyd; a page view never boots a lab.
    with (tempfile.TemporaryDirectory() as directory, _ttyd(Path(directory), ["true"]) as path,
          socket.socket(socket.AF_UNIX) as sock):
        sock.settimeout(5)
        sock.connect(path)
        http = HTTPConnection("localhost")
        http.sock = sock
        http.request("GET", "/")
        reply = http.getresponse()
        if reply.status != HTTPStatus.OK:
            msg = "ttyd не отдал страницу терминала"
            raise OSError(msg)
        return reply.read()


def _relay(source: socket.socket, target: socket.socket) -> None:
    """Copy the upgraded connection until either endpoint closes, waking the other reader."""
    try:
        while chunk := source.recv(65536):
            target.sendall(chunk)
    except OSError:
        pass
    finally:
        for endpoint in (source, target):
            with contextlib.suppress(OSError):
                endpoint.shutdown(socket.SHUT_RDWR)


def terminal_allowed(course: Course, ref: str, grants: Collection[str]) -> bool:
    """Docker lessons run locally even when their course or task has a grant."""
    return (course.ref != "bunnyton/docker" and not is_docker_lesson(ref)
            and (f"course:{course.id}" in grants or f"task:{ref}" in grants))


def playable_tasks(course: Course, passed: set[str], grants: Collection[str]) -> Iterator[tuple[str, dict]]:
    """Yield the course tasks open to a learner who has passed these prerequisites."""
    for block, task in course.tasks():
        ref = f"{task['repo']}:{task['tag']}"
        if not terminal_allowed(course, ref, grants):
            continue
        if block.get("open", True) and not task.get("hidden") and not task_waiting(course, block, task, passed):
            yield ref, task


class CourseTerminal:
    """Serve ttyd through the pool's authenticated course routes."""

    def __init__(self, server: "PoolServer") -> None:
        """Use the pool catalog and its signed-in viewer for each launch."""
        self.server = server

    def playable(self, course: Course, user: str) -> set[str]:
        if not self.server.web_terminal:
            return set()
        grants = self.server.pool_settings().terminal_grants()
        return {ref for ref, _ in playable_tasks(course, self.server.passed_refs(user), grants)}

    def register(self, app: Flask) -> None:
        app.add_url_rule("/web/pool/terminal", "terminal_settings", self.settings, methods=["GET", "PUT", "DELETE"])
        if not self.server.web_terminal:
            return
        app.add_url_rule(_ROUTE + "/", "course_terminal", self.index)
        app.add_url_rule(_ROUTE + "/token", "terminal_token", self.token)
        app.add_url_rule(_ROUTE + "/ws", "terminal_ws", self.stream, websocket=True)
        app.before_request(self.check_access)

    def settings(self) -> Response:
        """Manage the pool-wide allowlist with the pool's content permission."""
        user, error = self.server._auth_perm("content")  # noqa: SLF001
        if error is not None:
            abort(error)
        settings = self.server.pool_settings()
        courses = self.server.course_api.courses.all_fresh()
        choices = {f"course:{c.id}": f"Курс · {c.ref}" for c in courses if c.ref != "bunnyton/docker"}
        refs = {f"{t['repo']}:{t['tag']}" for c in courses for _, t in c.tasks()}
        refs.update(f"{repo['name']}:{tag['tag']}" for repo in self.server.people.repos(user, "")
                    for tag in repo["tags"] if tag["task"])
        choices.update({f"task:{ref}": f"Задание · {ref}" for ref in sorted(refs) if not is_docker_lesson(ref)})
        if request.method in ("GET", "HEAD"):
            grants = settings.terminal_grants()
            return Response(_env.get_template("terminal_settings.html.j2").render(
                title="Веб-терминал — hashpass", nav=True, choices=choices, grants=grants, enabled=self.server.web_terminal),
                mimetype="text/html")
        data = request.get_json(silent=True)
        key = data.get("key") if isinstance(data, dict) else None
        if not isinstance(key, str) or (request.method == "PUT" and key not in choices):
            abort(HTTPStatus.BAD_REQUEST)
        settings.set_terminal_grant(key, choices[key] if request.method == "PUT" else None)
        return Response("{}", mimetype="application/json")

    def check_access(self) -> None:
        if request.endpoint not in ("course_terminal", "terminal_token", "terminal_ws"):
            return
        user = self.server._session_user()  # noqa: SLF001
        if not user:
            abort(HTTPStatus.UNAUTHORIZED)
        args = request.view_args
        course = self.server.course_api.courses.get(f"{args['owner']}/{args['name']}")
        if (not course or not can(user, self.server.pool_perms(user), course, "play")
                or args["ref"] not in self.playable(course, user)):
            abort(HTTPStatus.NOT_FOUND)
        if request.endpoint == "terminal_ws":
            origin = urlsplit(request.headers.get("Origin", ""))
            if origin.scheme not in ("http", "https") or origin.netloc != request.host:
                abort(HTTPStatus.FORBIDDEN)

    @staticmethod
    def index(owner: str, name: str, ref: str) -> Response:
        if "run" not in request.args:
            return Response(_env.get_template("course_terminal.html.j2").render(
                ref=ref, course=f"{owner}/{name}", course_url=url_for("web_course", owner=owner, name=name),
                run=secrets.token_hex(16)), mimetype="text/html")
        try:
            return Response(_index(), mimetype="text/html")
        except OSError as exc:
            current_app.logger.exception("Cannot load ttyd frontend")
            missing = isinstance(exc, FileNotFoundError) and exc.filename == "ttyd"
            reason = "missing" if missing else "startup"
            return Response(f'<body data-terminal-error="{reason}">Терминал недоступен.</body>',
                            status=HTTPStatus.SERVICE_UNAVAILABLE, mimetype="text/html")

    @staticmethod
    def token(**_route: str) -> dict:
        return {"token": ""}  # ttyd's client asks for this; the pool authenticates via its session cookie.

    def stream(self, owner: str, name: str, ref: str) -> Response:
        run = request.args.get("run", "")
        if not re.fullmatch(r"[a-f0-9]{32}", run):
            abort(HTTPStatus.BAD_REQUEST)
        browser = request.environ["werkzeug.socket"]

        course = f"{owner}/{name}"
        identity = hashlib.sha256(f"{g.hp_user}\0{course}".encode()).hexdigest()
        home = self.server.store.root.parent / ".web-runs" / identity
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as directory:
            launch = Path(directory) / "run.json"
            launch.write_text(json.dumps({"home": str(home), "pool": self.server.terminal_pool_url,
                                          "certificate": self.server.terminal_certificate,
                                          "run": run, "course": course, "ref": ref, "user": g.hp_user,
                                          "token": request.cookies["hp_session"]}))
            cmd = [sys.executable, "-m", "hashpass.registry.course_terminal", str(launch)]
            try:
                with _ttyd(Path(directory), cmd) as path, socket.socket(socket.AF_UNIX) as upstream:
                    upstream.connect(path)
                    # ttyd negotiates the WebSocket and handles its frames. Only pass the
                    # handshake; cookies, request query arguments and arbitrary headers stay here.
                    http = HTTPConnection("localhost")
                    http.sock = upstream
                    http.request("GET", "/ws", headers={
                        "Connection": "Upgrade", "Upgrade": "websocket",
                        "Sec-WebSocket-Version": request.headers.get("Sec-WebSocket-Version", ""),
                        "Sec-WebSocket-Key": request.headers.get("Sec-WebSocket-Key", ""),
                        "Sec-WebSocket-Protocol": "tty",
                    })
                    sender = threading.Thread(target=_relay, args=(upstream, browser), daemon=True)
                    sender.start()
                    _relay(browser, upstream)
                    sender.join()
            except OSError:
                abort(HTTPStatus.SERVICE_UNAVAILABLE)
        return Response(status=HTTPStatus.NO_CONTENT)


def _run(data: dict) -> tuple[int, str]:
    from hashpass import cli  # noqa: PLC0415
    from hashpass.imagestore.store import ImageStore  # noqa: PLC0415
    from hashpass.registry.remote import RemoteRegistry, trust_terminal_listener, use_course  # noqa: PLC0415

    # No desktop resources from the pool service should be mounted in a guest.
    os.environ["HASHPASS_WEB_RUN"] = "1"
    for key in ("PULSE_SERVER", "XDG_RUNTIME_DIR"):
        os.environ.pop(key, None)
    env = cli.build_env({"HASHPASS_HOME": data["home"]})
    if data["certificate"]:
        trust_terminal_listener(data["pool"], data["certificate"])
    use_course(data["pool"], data["course"])
    client = RemoteRegistry(data["pool"], token=data["token"])
    store = ImageStore(env.images)
    entry = next((row for row in client.catalog(token=data["token"])
                  if row["ref"] == data["ref"] and row["available"] and row.get("web_run") is True), None)
    if entry is None:
        print("Задание недоступно.")
        return 1, "unavailable"
    io = cli._default_io()  # noqa: SLF001
    cli.replay_pending(env, data["pool"], data["user"], data["token"])
    with store.running():
        ref = cli._fetch_pool_task(client, data["ref"], store, entry)  # noqa: SLF001
        rc, solved = cli._play_course_task(env, client, data["user"], data["token"], ref, entry, io, online=True)  # noqa: SLF001
    if solved:
        credited = cli._credited_on_pool(client, data["token"], data["user"], data["ref"])  # noqa: SLF001
        return rc, "passed" if credited else "unconfirmed"
    return rc, "error" if rc and solved is None else "unfinished"


if __name__ == "__main__":
    launch = Path(sys.argv[1])
    data = json.loads(launch.read_text())
    launch.unlink()
    outcome = "error"
    try:
        code, outcome = _run(data)
    except KeyboardInterrupt:
        code, outcome = 130, "unfinished"
    finally:
        # xterm OSC 2 updates the title. Only the worker and its own tab know this run marker.
        # The lab's ordinary shell titles and output cannot complete another attempt.
        print(f"\033]2;hashpass.{data['run']}.{outcome}\007", end="", flush=True)
    raise SystemExit(code)
