"""Docker exercises use a registered course machine for commands and live checks."""
from types import SimpleNamespace

import pytest

from hashpass import cli
from hashpass.guest_docker_console import docker_lesson_check, docker_lesson_console

pytestmark = pytest.mark.tier1
PORT = 1234
CHECK_STATUS = 42


@pytest.mark.parametrize(("name", "user"), [("docker-run", "student"), ("docker-install", "root")])
def test_console_uses_the_course_root_with_only_its_shared_workspace(tmp_path, monkeypatch, name, user):
    monkeypatch.setattr("hashpass.guest_docker_console.os.getuid", lambda: 1000)
    root = tmp_path / "rootfs"
    lesson = tmp_path / "lesson"
    lesson.mkdir()
    runner = SimpleNamespace(rootfs=root)
    observed = []

    def launch(student: object, **options: object) -> None:
        assert student is runner
        assert options["user"] == user
        assert options["grade_port"] == PORT
        assert f"--bind={lesson}:{lesson}" in options["extra_args"]
        assert not any("/usr/bin/docker" in arg for arg in options["extra_args"])
        observed.append(True)

    monkeypatch.setattr(cli, "_interactive_console", launch)
    docker_lesson_console(runner, lesson, PORT, env={"HP_LESSON_NAME": name}, socket_path=None)
    assert observed


def test_checks_require_a_running_machine_and_use_the_students_directory(tmp_path):
    scripts = []
    runner = SimpleNamespace(live_machine=None, check_live=lambda cmd: scripts.append(cmd) or CHECK_STATUS)
    env = {"COMPOSE_PROJECT_NAME": "hp-test"}
    assert docker_lesson_check(runner, tmp_path, "exit 42", env=env) != 0
    assert not scripts
    runner.live_machine = "hp-test"
    assert docker_lesson_check(runner, tmp_path, "exit 42", env=env) == CHECK_STATUS
    assert "student" in scripts[0] and str(tmp_path) in scripts[0] and "hp-test" in scripts[0]
