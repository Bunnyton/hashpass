"""Prepare the official Docker lessons for the local Docker Engine."""
import os
import pwd
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from hashpass import guest_docker_console
from hashpass.imagestore.store import ImageStore, registry_key
from hashpass.pool import POOL_URL
from hashpass.registry.refs import closure_refs
from hashpass.taskdigest import task_digest

DOCKER_SOCKET = Path("/run/docker.sock")
_PUBLIC_IMAGES = ("alpine", "busybox", "soxoj/maigret:web")
_LESSONS = {
    "docker-install": (), "docker-intro": ("soxoj/maigret:web",), "docker-run": (),
    "docker-web": ("wiki",), "docker-ports": ("wiki", "wiki:new"), "docker-volume": ("wiki",),
    "docker-db": ("redis",), "docker-build": ("busybox",), "docker-layers": ("wiki", "busybox"),
    "docker-debug": ("billing",), "docker-network": ("stock", "shopfront", "busybox"),
    "docker-compose": ("stock", "shopfront"), "docker-multistage": ("busybox",),
    "docker-registry": ("busybox",), "docker-inside": ("alpine",),
    "docker-limits": ("thumbs", "cruncher"), "docker-caps": ("pinger", "files"),
    "compose-health": ("orders-db", "orders-app"), "compose-config": ("busybox",),
    "compose-scale": ("stock", "shopfront"),
}
_ASSETS = "usr/local/share/hp-docker"


def is_docker_lesson(ref: str) -> bool:
    """Identify a bundled host lesson, including versioned references in course copies."""
    return ref.partition(":")[0].rsplit("/", 1)[-1] in _LESSONS


def record_host_grader(store: ImageStore, ref: str, origin: str, digest: str) -> None:
    """Remember the grader authorized by the public pool separately from a downloaded image."""
    if digest and origin.rstrip("/") == POOL_URL and ref.startswith("bunnyton/") and is_docker_lesson(ref):
        store.set_meta_field(ref, "host_grader", digest)


def _trusted_lesson(store: ImageStore, ref: str) -> bool:
    image = store.get(ref)
    if image.taskfile_path and image.build_key:
        return True
    if not ref.startswith("bunnyton/") or not image.host_grader:
        return False
    if image.host_grader != task_digest(image.layer.parent / "task"):
        return False
    for parent in closure_refs(ref, store):
        layer = store.get(parent)
        if not layer.pool_digest or layer.pool_digests.get(registry_key(POOL_URL)) != layer.pool_digest:
            return False
    return True


@dataclass
class HostLesson:
    """One Debian lesson machine with access to the authorized local Docker socket."""

    runner: object
    directory: Path
    env: dict[str, str]
    socket_bound: bool = False

    @classmethod
    def open(cls, ref: str, runner: object, directory: Path, store: ImageStore) -> "HostLesson | None":
        """Grant host Engine access only to the official locally running Docker lessons."""
        rootfs = Path(runner.rootfs)
        if not (rootfs / _ASSETS / "guest-course").is_file():
            if ((rootfs / _ASSETS / "host-course").is_file()
                    or (rootfs / "etc/systemd/system/hp-docker-host.service").is_file()):
                msg = "Установлена старая редакция задания Docker. Обновите задание для запуска в Debian."
                raise RuntimeError(msg)
            return None
        if (not is_docker_lesson(ref) or os.environ.get("HASHPASS_WEB_RUN") == "1"
                or not _trusted_lesson(store, ref)):
            msg = "Доступ к Docker Engine хоста разрешён только локально для заданий официального курса Docker."
            raise RuntimeError(msg)
        if os.geteuid() == 0:
            msg = "Запустите курс Docker от обычного пользователя хоста."
            raise RuntimeError(msg)
        return cls(runner, directory, prepare_host_lesson(rootfs, directory, ref.partition(":")[0].rsplit("/", 1)[-1]))

    def console(self, port: int) -> None:
        path = DOCKER_SOCKET if _socket_accessible() else None
        if path is None and self.env["HP_LESSON_NAME"] != "docker-install":
            msg = "Нет доступа к Docker Engine хоста. Выполните команды из задания docker-install."
            raise RuntimeError(msg)
        self.socket_bound = path is not None
        guest_docker_console.docker_lesson_console(self.runner, self.directory, port, env=self.env,
                                                  socket_path=path)

    def ensure_socket(self) -> None:
        """Attach a newly installed Engine before the next interactive command runs."""
        if self.socket_bound or not self.runner.live_machine or not _socket_accessible():
            return
        result = subprocess.run(["sudo", "-n", "machinectl", "bind", "--mkdir", self.runner.live_machine,
                                 str(DOCKER_SOCKET), "/run/docker.sock"], capture_output=True, check=False)
        self.socket_bound = result.returncode == 0

    def check(self, script: str) -> int:
        return guest_docker_console.docker_lesson_check(self.runner, self.directory, script, env=self.env)

    def image_hints(self) -> list[str]:
        pulls = []
        builds = []
        for name in _LESSONS[self.env["HP_LESSON_NAME"]]:
            if name in _PUBLIC_IMAGES:
                pulls.append(name)
            elif self.check(f"docker image inspect {name} >/dev/null 2>&1") != 0:
                pulls.append("redis:7-alpine" if name == "redis" else "busybox")
                builds.append(f"docker build -t {name} course-images/{name.replace(':', '-')}")
        return [f"docker pull {tag}" for tag in dict.fromkeys(pulls)
                if self.check(f"docker image inspect {tag} >/dev/null 2>&1") != 0] + builds


def _socket_accessible() -> bool:
    try:
        info = DOCKER_SOCKET.stat()
    except FileNotFoundError:
        return False
    if not stat.S_ISSOCK(info.st_mode):
        return False
    if os.access(DOCKER_SOCKET, os.W_OK):
        return True
    # The installer may have added the user to docker since this terminal was opened.
    user = pwd.getpwuid(os.getuid())
    return bool(info.st_mode & stat.S_IWGRP and info.st_gid in os.getgrouplist(user.pw_name, user.pw_gid))


def prepare_host_lesson(rootfs: Path, directory: Path, lesson: str) -> dict[str, str]:
    """Copy exercise files and offer recovery commands for missing images."""
    directory.mkdir(mode=0o700, parents=True)
    env = {"DOCKER_HOST": "unix:///var/run/docker.sock", "HP_LESSON_NAME": lesson,
           "HP_WORKDIR": str(directory), "COMPOSE_PROJECT_NAME": f"hp-{directory.parent.name}"}
    home = rootfs / "home/student"
    # The image's student may have another uid and a private home.
    copy = ["rsync", "-rltp", "--safe-links", "--chmod=u+rwX", "--include=/.hp-checks/***", "--exclude=/.*"]
    if not os.access(home, os.R_OK | os.X_OK):
        copy = ["sudo", *copy, "--owner", "--group", f"--chown={os.getuid()}:{os.getgid()}"]
    subprocess.run([*copy, str(home) + "/", str(directory) + "/"], check=True)
    for name in _LESSONS[lesson]:
        if name not in _PUBLIC_IMAGES:
            # Resolve in the lesson filesystem. The client sends this context to the host Engine.
            source = Path("/") / _ASSETS / "build" / (name if ":" in name else f"{name}:latest")
            contexts = directory / "course-images"
            contexts.mkdir(exist_ok=True)
            (contexts / name.replace(":", "-")).symlink_to(source)
    return env
