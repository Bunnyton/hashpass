from pathlib import Path
from types import SimpleNamespace

import pytest

from hashpass import cli
from hashpass.cli import _default_io, _run_task

pytestmark = pytest.mark.tier1


def test_install_lesson_uses_host_console_and_host_checks(tmp_path, monkeypatch):
    monkeypatch.setattr("hashpass.host_docker.os.geteuid", lambda: 1000)
    root = tmp_path / "image"
    assets = root / "usr/local/share/hp-docker"
    assets.mkdir(parents=True)
    (assets / "host-course").touch()
    (root / "home/student").mkdir(parents=True)
    (root / "home/student/lesson.txt").write_text("on host")
    session = SimpleNamespace(
        student=SimpleNamespace(rootfs=root), lab=None, progress=SimpleNamespace(statuses=[]),
        meta=SimpleNamespace(settings=SimpleNamespace(user="student", sudo=True), readme=None),
        teardown=lambda: None,
    )
    monkeypatch.setattr(cli, "ensure_base_image", lambda *_args, **_kw: root)
    monkeypatch.setattr(cli, "run_task", lambda *_args, **_kw: session)
    monkeypatch.setattr(cli, "_advance_and_announce", lambda *_: False)
    monkeypatch.setattr(cli, "_reset_workdir", lambda *_: None)
    observed = []

    def console(directory: Path, grade_port: int, *, env: dict) -> None:
        assert grade_port > 0
        assert (directory / "lesson.txt").read_text() == "on host"
        assert env["HP_WORKDIR"] == str(directory)
        assert env["COMPOSE_PROJECT_NAME"].startswith("hp-")
        assert session.host_check('test "$HP_WORKDIR" = "$PWD" && test -f lesson.txt') == 0
        observed.append(directory)

    monkeypatch.setattr("hashpass.host_console.host_console", console)
    monkeypatch.setattr(cli, "_interactive_console", lambda *_args, **_kw: pytest.fail("guest console"))
    local = SimpleNamespace(get=lambda _: SimpleNamespace(taskfile_path="Taskfile", build_key="built", layer=root))
    _run_task(SimpleNamespace(work=tmp_path), "bunnyton/docker-install:1", local, _default_io())
    assert len(observed) == 1


def test_web_terminal_cannot_open_host_lesson(tmp_path, monkeypatch):
    monkeypatch.setenv("HASHPASS_WEB_RUN", "1")
    with pytest.raises(RuntimeError, match="локальн"):
        _run_task(SimpleNamespace(work=tmp_path), "bunnyton/compose-scale:1_v3", None, _default_io())


@pytest.mark.parametrize("old_source", [None, "/old/checkout/Taskfile"])
def test_foreign_image_cannot_request_host_execution(tmp_path, old_source):
    from hashpass.host_docker import HostLesson  # noqa: PLC0415

    marker = tmp_path / "usr/local/share/hp-docker/host-course"
    marker.parent.mkdir(parents=True)
    marker.touch()
    store = SimpleNamespace(get=lambda _: SimpleNamespace(taskfile_path=old_source, build_key=None))
    with pytest.raises(RuntimeError, match="официального курса"):
        HostLesson.open("student/docker-build:1", tmp_path, tmp_path / "lesson", store)
    assert not (tmp_path / "lesson").exists()


@pytest.mark.parametrize(("online", "allowed"), [(False, True), (True, False)])
def test_cli_web_run_requires_current_platform_permission(tmp_path, monkeypatch, online, allowed):
    from hashpass.cli import _run_pool_task  # noqa: PLC0415

    monkeypatch.setenv("HASHPASS_WEB_RUN", "1")
    entry = {"number": 1, "ref": "teacher/git:1", "available": True, "web_run": allowed}
    monkeypatch.setattr(cli.course_cache.CourseCatalog, "fetch", lambda *_args: ([entry], online))
    with pytest.raises(RuntimeError, match="Веб-запуск"):
        _run_pool_task(cli.Home(tmp_path), "http://pool", "student", "token", "1", _default_io())


def test_cli_web_run_never_executes_an_older_offline_grader(tmp_path, monkeypatch):
    from hashpass.cli import _run_pool_task  # noqa: PLC0415

    monkeypatch.setenv("HASHPASS_WEB_RUN", "1")
    entry = {"number": 1, "ref": "teacher/git:1", "available": True, "web_run": True}
    monkeypatch.setattr(cli.course_cache.CourseCatalog, "fetch", lambda *_args: ([entry], True))
    monkeypatch.setattr(cli, "replay_pending", lambda *_args: None)
    monkeypatch.setattr(cli, "_prepare_course_run", lambda *_args, **_kw: ("teacher/git:1_v1", False))
    monkeypatch.setattr(cli, "_play_course_task", lambda *_args, **_kw: pytest.fail("offline execution"))
    with pytest.raises(RuntimeError, match="офлайн"):
        _run_pool_task(cli.Home(tmp_path), "http://pool", "student", "token", "1", _default_io())


def test_host_preparation_rejects_an_incompatible_socket(tmp_path, monkeypatch):
    from hashpass.host_docker import prepare_host_lesson  # noqa: PLC0415

    root = tmp_path / "image"
    (root / "home/student").mkdir(parents=True)
    archives = root / "usr/local/share/hp-docker/images"
    archives.mkdir(parents=True)
    (archives / "alpine.tar.gz").touch()
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\necho "Podman Engine"\n')
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + ":/usr/bin:/bin")
    with pytest.raises(RuntimeError, match="Docker Engine"):
        prepare_host_lesson(root, tmp_path / "lesson", "docker-multistage")


def test_foreign_pool_cannot_enable_host_mode_using_the_official_name(tmp_path):
    from hashpass.host_docker import HostLesson  # noqa: PLC0415
    from hashpass.imagestore.store import ImageStore  # noqa: PLC0415

    store = ImageStore(tmp_path / "store")
    root = tmp_path / "root"
    (root / "usr/local/share/hp-docker").mkdir(parents=True)
    (root / "usr/local/share/hp-docker/host-course").touch()
    store.save("bunnyton/docker-install", "1", root, ())
    store.set_pool_digest("bunnyton/docker-install:1", "foreign", registry="https://another.example")
    with pytest.raises(RuntimeError, match="официального курса"):
        HostLesson.open("bunnyton/docker-install:1", root, tmp_path / "lesson", store)


def test_host_lesson_uses_only_the_grader_verified_for_its_image(tmp_path, monkeypatch):
    from hashpass.cli import _pull_grader  # noqa: PLC0415
    from hashpass.host_docker import HostLesson  # noqa: PLC0415
    from hashpass.imagestore.store import ImageStore  # noqa: PLC0415
    from hashpass.pool import POOL_URL  # noqa: PLC0415
    from hashpass.taskdigest import task_digest  # noqa: PLC0415

    monkeypatch.setattr("hashpass.host_docker.os.geteuid", lambda: 1000)
    store = ImageStore(tmp_path / "store")
    root = tmp_path / "root"
    (root / "home/student").mkdir(parents=True)
    (root / "usr/local/share/hp-docker").mkdir(parents=True)
    (root / "usr/local/share/hp-docker/host-course").touch()
    image = store.save("bunnyton/docker-install", "1_v1", root, ())
    ref = "bunnyton/docker-install:1_v1"
    store.set_pool_digest(ref, "verified", registry=POOL_URL)
    grader = image.layer.parent / "task"
    grader.mkdir()
    (grader / "task-meta.json").write_text("approved checks")
    _pull_grader(SimpleNamespace(base_url=POOL_URL), ref, store, {"digest": task_digest(grader)})
    assert HostLesson.open(ref, root, tmp_path / "lesson", store)
    (grader / "task-meta.json").write_text("replacement checks")
    with pytest.raises(RuntimeError, match="официального курса"):
        HostLesson.open(ref, root, tmp_path / "another-lesson", store)


@pytest.mark.parametrize("case", [
    ("docker-multistage", "", ["docker pull busybox"]),
    ("docker-multistage", "busybox", []),
    ("docker-ports", "hp-course/wiki busybox", ["docker build -t hp-course/wiki:new course-images/wiki-new"]),
    ("docker-db", "", ["docker pull redis:7-alpine", "docker build -t hp-course/redis course-images/redis"]),
    ("compose-scale", "stock hp-course/shopfront", []),
    ("docker-debug", "", ["docker load -i course-images/billing.tar.gz"]),
    ("docker-network", "busybox hp-course/shopfront", ["docker build -t stock course-images/stock"]),
    ("docker-registry", "", ["docker pull busybox"]),
    ("docker-run", "", []),
])
def test_host_preflight_only_offers_missing_lesson_images(tmp_path, monkeypatch, case):
    from hashpass.host_docker import prepare_host_lesson  # noqa: PLC0415

    lesson, installed, expected = case
    root = tmp_path / "root"
    (root / "home/student").mkdir(parents=True)
    assets = root / "usr/local/share/hp-docker/build"
    for name in ("wiki", "wiki-new", "redis", "stock:latest", "shopfront"):
        (assets / name).mkdir(parents=True)
        (assets / name / "Dockerfile").write_text("FROM busybox")
    legacy = root / "usr/local/share/hp-docker/images"
    legacy.mkdir()
    (legacy / "billing.tar.gz").write_bytes(b"fixture")
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\ncase "$1 $2" in\n'
        '  "version --format") echo Engine;;\n'
        '  "image inspect") case " $INSTALLED " in *" $3 "*) exit 0;; *) exit 1;; esac;;\n'
        '  *) touch "$UNEXPECTED"; exit 1;;\nesac\n'
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + ":/usr/bin:/bin")
    monkeypatch.setenv("INSTALLED", installed)
    monkeypatch.setenv("UNEXPECTED", str(tmp_path / "unexpected"))
    work = tmp_path / "lesson"
    env = prepare_host_lesson(root, work, lesson)
    message = env.get("HP_IMAGE_HINT", "")
    assert message.splitlines()[1:] == expected
    for cmd in expected:
        if cmd.startswith("docker build"):
            assert (work / cmd.split()[-1] / "Dockerfile").is_file()
        elif cmd.startswith("docker load"):
            assert (work / cmd.split()[-1]).read_bytes() == b"fixture"
    assert not (tmp_path / "unexpected").exists()
