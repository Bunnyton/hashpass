"""Prepare the official Docker lessons for the local Docker Engine."""
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from hashpass import host_console
from hashpass.imagestore.store import ImageStore, registry_key
from hashpass.pool import POOL_URL
from hashpass.registry.refs import closure_refs
from hashpass.taskdigest import task_digest

_PUBLIC_IMAGES = ("alpine", "busybox")
_LESSONS = {
    "docker-install": (), "docker-run": (),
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
    """The host directory and Docker environment shared by the console and live checks."""

    directory: Path
    env: dict[str, str]

    @classmethod
    def open(cls, ref: str, rootfs: Path, directory: Path, store: ImageStore) -> "HostLesson | None":
        """Choose host execution only for the Docker curriculum supplied by its trusted author."""
        rootfs = Path(rootfs)
        if not (rootfs / _ASSETS / "host-course").is_file():
            if (rootfs / "etc/systemd/system/hp-docker-host.service").is_file():
                msg = "Установлена старая редакция задания Docker. Обновите задание до версии для Docker хоста."
                raise RuntimeError(msg)
            return None
        if (not is_docker_lesson(ref) or os.environ.get("HASHPASS_WEB_RUN") == "1"
                or not _trusted_lesson(store, ref)):
            msg = "Запуск на хосте доступен только локально для заданий официального курса Docker."
            raise RuntimeError(msg)
        if os.geteuid() == 0:
            msg = "Запустите курс Docker от обычного пользователя хоста."
            raise RuntimeError(msg)
        return cls(directory, prepare_host_lesson(rootfs, directory, ref.partition(":")[0].rsplit("/", 1)[-1]))

    def console(self, port: int) -> None:
        host_console.host_console(self.directory, port, env=self.env)

    def check(self, script: str) -> int:
        return subprocess.run(["sh", "-c", script], cwd=self.directory, env=self.env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, check=False).returncode


def prepare_host_lesson(rootfs: Path, directory: Path, lesson: str) -> dict[str, str]:
    """Copy exercise files and offer recovery commands for missing images."""
    directory.mkdir(mode=0o700, parents=True)
    env = {**os.environ, "DOCKER_HOST": "unix:///var/run/docker.sock",
           "HP_WORKDIR": str(directory), "COMPOSE_PROJECT_NAME": f"hp-{directory.parent.name}"}
    env["HP_LESSON_NAME"] = lesson
    for key in ("DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "DOCKER_DEFAULT_PLATFORM"):
        env.pop(key, None)
    home = rootfs / "home/student"
    # The image's student may have another uid and a private home.
    copy = ["rsync", "-rltp", "--safe-links", "--chmod=u+rwX", "--include=/.hp-checks/***", "--exclude=/.*"]
    if not os.access(home, os.R_OK | os.X_OK):
        copy = ["sudo", *copy, "--owner", "--group", f"--chown={os.getuid()}:{os.getgid()}"]
    subprocess.run([*copy, str(home) + "/", str(directory) + "/"], check=True)
    env.pop("HP_IMAGE_HINT", None)
    if lesson == "docker-install":
        return env
    msg = "Docker Engine хоста недоступен. Сначала пройдите задание docker-install."
    try:
        version = subprocess.run(["docker", "version", "--format", "{{range .Server.Components}}{{println .Name}}{{end}}"],
                                 env=env, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise RuntimeError(msg) from exc
    if version.returncode or "Engine" not in version.stdout.splitlines():
        raise RuntimeError(msg)

    hints = _image_hints(rootfs / _ASSETS, directory, env, lesson)
    if hints:
        env["HP_IMAGE_HINT"] = "\n".join(["Для задания нужны образы. Выполните в этом терминале:", *hints])
    return env


def _image_hints(assets: Path, directory: Path, env: dict[str, str], lesson: str) -> list[str]:
    def installed(tag: str) -> bool:
        return subprocess.run(["docker", "image", "inspect", tag], env=env, capture_output=True, check=False).returncode == 0

    pulls = []
    commands = []
    for name in _LESSONS[lesson]:
        if name in _PUBLIC_IMAGES:
            pulls.append(name)
            continue
        slug = name.replace(":", "-")
        source = assets / "build" / slug
        # Older published exercises use short tags and ship docker save archives.
        build = (source / "Dockerfile").is_file()
        tag = f"hp-course/{name}" if build else name
        # A context named for the complete tag builds a plain local image.
        plain = assets / "build" / (name if ":" in name else f"{name}:latest")
        if plain.is_dir():
            source, tag, build = plain, name, True
        if installed(tag):
            continue
        local = Path("course-images") / slug
        if build:
            pulls.append("redis:7-alpine" if name == "redis" else "busybox")
            commands.append(f"docker build -t {tag} {local}")
        else:
            local = local.with_suffix(".tar.gz")
            source = assets / "images" / local.name
            if not source.is_file():
                commands.append(f"Обновите задание: отсутствуют файлы для образа {tag}.")
                continue
            commands.append(f"docker load -i {local}")
        (directory / local.parent).mkdir(exist_ok=True)
        (directory / local).symlink_to(source.resolve())
    return [f"docker pull {tag}" for tag in dict.fromkeys(pulls) if not installed(tag)] + commands
