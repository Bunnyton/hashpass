"""Each host Docker lesson ships buildable sources for its practice images."""
from pathlib import Path

import pytest

from hashpass.recipe.model import CopyStep
from tests.content.recipes import parse_task

TASKS = Path(__file__).resolve().parents[2] / "content/tasks"
BUILD = Path("/usr/local/share/hp-docker/build")
NEEDED = {
    "docker-web": {"wiki"},
    "docker-ports": {"wiki", "wiki-new"},
    "docker-volume": {"wiki"},
    "docker-db": {"redis"},
    "docker-layers": {"wiki"},
    "docker-debug": {"billing"},
    "docker-network": {"stock", "shopfront"},
    "docker-compose": {"stock", "shopfront"},
    "docker-registry": {"stock"},
    "docker-limits": {"thumbs", "cruncher"},
    "docker-caps": {"pinger", "files"},
    "compose-health": {"orders-db", "orders-app"},
    "compose-scale": {"stock", "shopfront"},
}
LESSONS = sorted([*TASKS.glob("docker-*"), *TASKS.glob("compose-*")])


@pytest.mark.tier1
@pytest.mark.parametrize("lesson", LESSONS, ids=lambda path: path.name)
def test_lesson_ships_build_contexts(lesson):
    required = NEEDED.get(lesson.name, set())
    available = {}
    current = lesson
    seen = set()
    while True:
        assert current not in seen, f"cycle in {lesson.name} parents"
        seen.add(current)
        recipe = parse_task(current)
        for step in recipe.steps:
            if isinstance(step, CopyStep) and Path(step.dst).parent == BUILD:
                available.setdefault(Path(step.dst).name.removesuffix(":latest"), current / step.src)
        if current.name == "docker-install":
            break
        [parent] = recipe.parents
        current = TASKS / parent.split(":")[0]

    assert required <= available.keys()
    if lesson.name in {"docker-install", "docker-run"}:
        assert not available
    for name in required:
        source = available[name]
        dockerfile = (source / "Dockerfile").read_text()
        for line in dockerfile.splitlines():
            if line.startswith("COPY "):
                for path in line.split()[1:-1]:
                    assert (source / path).exists(), (name, path)
    assert not list(lesson.rglob("*.tar.gz"))
