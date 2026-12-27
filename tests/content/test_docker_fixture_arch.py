"""
Check the bundled Docker payloads offline.

The same lesson tags are available offline on each supported architecture.
"""
import json
import tarfile
from pathlib import Path

import pytest

TASKS = Path(__file__).resolve().parents[2] / "content" / "tasks"
ARCHIVES = sorted(p for task in [*TASKS.glob("docker-*"), *TASKS.glob("compose-*")]
                  for p in task.rglob("*.tar.gz") if "arm64" not in p.parts)


def _check_archive(path: Path, architecture: str) -> None:
    machines = {"amd64": 62, "arm64": 183}
    with tarfile.open(path) as archive:
        [manifest] = json.load(archive.extractfile("manifest.json"))
        config = json.load(archive.extractfile(manifest["Config"]))
        assert (config["os"], config["architecture"]) == ("linux", architecture)
        found = False
        for layer in manifest["Layers"]:
            with tarfile.open(fileobj=archive.extractfile(layer), mode="r|*") as contents:
                for member in contents:
                    if member.isfile():
                        header = contents.extractfile(member).read(20)
                        if header.startswith(b"\x7fELF"):
                            assert header[4:6] == b"\x02\x01", member.name
                            assert int.from_bytes(header[18:20], "little") == machines[architecture], member.name
                            found = True
        assert found, f"no executable payload in {path.name}"


@pytest.mark.tier1
@pytest.mark.parametrize("source", ARCHIVES, ids=lambda path: path.stem)
def test_vendored_docker_image(source: Path):
    _check_archive(source, "amd64")


@pytest.mark.tier1
@pytest.mark.parametrize("source", ARCHIVES, ids=lambda path: path.stem)
def test_vendored_arm64_docker_image(source: Path):
    arm = TASKS / source.relative_to(TASKS).parts[0] / "data/arm64" / source.name
    _check_archive(arm, "arm64")
