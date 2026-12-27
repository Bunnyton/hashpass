"""Prepare the official Docker lessons for the local Docker Engine."""
import json
import os
import shutil
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path

from hashpass import host_console
from hashpass.architecture import native_arch
from hashpass.imagestore.store import ImageStore, registry_key
from hashpass.pool import POOL_URL
from hashpass.registry.refs import closure_refs
from hashpass.taskdigest import task_digest

_LESSONS = frozenset({
    "docker-install", "docker-run", "docker-web", "docker-ports", "docker-volume", "docker-db",
    "docker-build", "docker-layers", "docker-debug", "docker-network", "docker-compose",
    "docker-multistage", "docker-registry", "docker-inside", "docker-limits", "docker-caps",
    "compose-health", "compose-config", "compose-scale",
})
_ASSETS = "usr/local/share/hp-docker"


def _show_install_docs(directory: Path) -> None:
    pages = sorted(directory.glob("*.md"))
    pager = shutil.which("less") or shutil.which("more")
    if not pages or not pager or not sys.stdin.isatty():
        return
    labels = {"binaries": "Установка из бинарных файлов", "linux-postinstall": "После установки"}
    while True:
        print("\nDocker Docs — выбери инструкцию для своего хоста")
        for index, page in enumerate(pages, 1):
            with page.open(encoding="utf-8") as source:
                title = source.readline().strip().removeprefix("# Install Docker Engine on ")
            print(f"{index}. {labels.get(page.stem, title)}")
        print("Enter — перейти к проверке. В инструкции: пробел — дальше, q — назад.")
        try:
            choice = input("Выбор: ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if not choice:
            return
        if choice in {str(n) for n in range(1, len(pages) + 1)}:
            subprocess.run([pager, str(pages[int(choice) - 1])], check=False)
        else:
            print("Введи номер из списка.")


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


def _install_image(archive: Path, env: dict[str, str], arch: str) -> None:
    name = archive.name.removesuffix(".tar.gz")
    tag = {"wiki-new": "wiki:new", "registry": "registry:2"}.get(name, f"{name}:latest")
    if subprocess.run(["docker", "image", "inspect", tag], env=env, capture_output=True, check=False).returncode == 0:
        return
    with tarfile.open(archive) as tar:
        [manifest] = json.load(tar.extractfile("manifest.json"))
        tags = [value.removeprefix("docker.io/library/") for value in manifest["RepoTags"]]
        config = tar.extractfile(manifest["Config"]).read()
        if tags != [tag] or json.loads(config)["architecture"] != arch:
            msg = f"{archive.name}: ожидался учебный образ {tag} для {arch}"
            raise ValueError(msg)
    subprocess.run(["docker", "load", "--input", str(archive)], env=env, check=True)


@dataclass
class HostLesson:
    """The host directory and Docker environment shared by the console and live checks."""

    directory: Path
    env: dict[str, str]
    install: bool = False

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
        install = ref.partition(":")[0].rsplit("/", 1)[-1] == "docker-install"
        return cls(directory, prepare_host_lesson(rootfs, directory, store.get(ref).layer), install)

    def console(self, port: int) -> None:
        if self.install:
            _show_install_docs(self.directory / "docker-docs")
        host_console.host_console(self.directory, port, env=self.env)

    def check(self, script: str) -> int:
        return subprocess.run(["sh", "-c", script], cwd=self.directory, env=self.env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, check=False).returncode


def prepare_host_lesson(rootfs: Path, directory: Path, layer: Path) -> dict[str, str]:
    """Copy the exercise files and load native images using the student's local daemon."""
    directory.mkdir(mode=0o700, parents=True)
    env = {**os.environ, "DOCKER_HOST": "unix:///var/run/docker.sock",
           "HP_WORKDIR": str(directory), "COMPOSE_PROJECT_NAME": f"hp-{directory.parent.name}"}
    for key in ("DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "DOCKER_DEFAULT_PLATFORM"):
        env.pop(key, None)
    home = rootfs / "home/student"
    # The image's student may have another uid and a private home.
    copy = ["rsync", "-rltp", "--safe-links", "--chmod=u+rwX", "--include=/.hp-checks/***", "--exclude=/.*"]
    if not os.access(home, os.R_OK | os.X_OK):
        copy = ["sudo", *copy, "--owner", "--group", f"--chown={os.getuid()}:{os.getgid()}"]
    subprocess.run([*copy, str(home) + "/", str(directory) + "/"], check=True)
    archives = sorted((layer / _ASSETS / "images").glob("*.tar.gz"))
    if archives:
        msg = "Docker Engine хоста недоступен. Сначала пройдите задание docker-install."
        try:
            version = subprocess.run(["docker", "version", "--format", "{{range .Server.Components}}{{println .Name}}{{end}}"],
                                     env=env, capture_output=True, text=True, check=False)
        except FileNotFoundError as exc:
            raise RuntimeError(msg) from exc
        if version.returncode or "Engine" not in version.stdout.splitlines():
            raise RuntimeError(msg)
        for archive in archives:
            _install_image(archive, env, native_arch())
    return env
