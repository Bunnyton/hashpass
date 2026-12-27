"""The Docker course operates on the student's host alongside existing projects."""
import re
import shlex
import subprocess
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


LAST_USE = {
    "docker-ports": ["hp-course/wiki:new"],
    "docker-db": ["hp-course/redis"],
    "docker-build": ["hp-course/greeter"],
    "docker-layers": ["hp-course/shop", "hp-course/wiki"],
    "docker-debug": ["hp-course/billing"],
    "docker-multistage": ["hp-course/site"],
    "docker-registry": ["localhost:5000/hp-course/stock:1.0"],
    "docker-limits": ["hp-course/thumbs", "hp-course/cruncher"],
    "docker-caps": ["hp-course/pinger", "hp-course/files"],
    "compose-health": ["hp-course/orders-db", "hp-course/orders-app"],
    "compose-config": ["hp-course/blog"],
    "compose-scale": ["hp-course/stock", "hp-course/shopfront"],
}


@pytest.mark.parametrize("lesson", LESSONS, ids=lambda path: path.name)
def test_final_image_cleanup_matches_last_use(lesson):
    stages = parse_task(lesson).stages
    expected = LAST_USE.get(lesson.name, [])
    for i, stage in enumerate(stages):
        removed = [tag for line in stage.solve if line.startswith("docker rmi ")
                   for tag in shlex.split(line)[2:]]
        if i == len(stages) - 1:
            assert sorted(removed) == sorted(expected)
        elif removed:
            assert lesson.name == "docker-registry" and removed == expected

    # Containers are gone. Only the original stock tag survives the registry lesson.
    if expected:
        docker = (
            'docker() { [ "$1 $2" = "image ls" ] && return 0; [ "$1 $2" = "image inspect" ] && '
            '{ [ "$3" = "$remaining" ] || [ "$3" = "$keep" ]; }; }\n'
        )
        keep = "hp-course/stock:latest" if lesson.name == "docker-registry" else ""
        for remaining in ["", *expected]:
            rc = subprocess.run(["sh", "-c", docker + stages[-1].check_live],
                                env={"keep": keep, "remaining": remaining}, check=False).returncode
            assert (rc == 0) == (remaining == ""), remaining

        offline = "docker() { return 1; }\n" + stages[-1].check_live
        assert subprocess.run(["sh", "-c", offline], check=False).returncode != 0
