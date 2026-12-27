"""The Docker course operates on the student's host alongside existing projects."""
import re
from pathlib import Path

import pytest

from tests.content.recipes import parse_task

TASKS = Path(__file__).resolve().parents[2] / "content/tasks"
LESSONS = sorted([*TASKS.glob("docker-*"), *TASKS.glob("compose-*")])
pytestmark = pytest.mark.tier1


def test_install_precedes_every_host_docker_lesson():
    layout = (TASKS / "deploy.sh").read_text()
    assert "bunnyton/docker | Docker: docker-install docker-run" in layout
    for lesson in LESSONS:
        recipe = parse_task(lesson)
        seen = set()
        while recipe.name != "docker-install":
            assert recipe.name not in seen and len(recipe.parents) == 1, lesson.name
            seen.add(recipe.name)
            recipe = parse_task(TASKS / recipe.parents[0].split(":")[0])
    assert "host-course" in (TASKS / "docker-install/Taskfile").read_text()
    install = parse_task(TASKS / "docker-install")
    checks = [stage.check_live for stage in install.stages if stage.check_live]
    assert any("docker version" in check for check in checks)
    assert any("docker compose version" in check for check in checks)


@pytest.mark.parametrize("lesson", LESSONS, ids=lambda path: path.name)
def test_host_solves_and_checks_can_run_outside_the_guest(lesson):
    for stage in parse_task(lesson).stages:
        for command in [*stage.solve, stage.check_live or ""]:
            assert "/home/student" not in command and "/usr/local/lib/hp-" not in command
            assert not re.search(r"docker (container|system|image|volume) prune", command)


def test_scale_uses_native_published_port_range():
    recipe = parse_task(TASKS / "compose-scale")
    assert "8081-8083:80" in "\n".join(recipe.stages[0].solve)
    assert not (TASKS / "compose-scale/data/shop/gateway.sh").exists()


def test_host_course_accepts_normal_foreground_docker_commands():
    for lesson in LESSONS:
        for stage in parse_task(lesson).stages:
            assert not any(rule.base in ("docker", "docker-compose") for rule in stage.blocks)
