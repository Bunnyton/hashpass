"""Tier1: replacing a stored layer never fails on files the user cannot delete."""
import multiprocessing
import os
import subprocess
from pathlib import Path

import pytest

from hashpass.imagestore.store import ImageStore

_OPEN = 0o755


def _layer(tmp_path: Path, tag: str) -> Path:
    src = tmp_path / f"src-{tag}"
    (src / "home" / "student").mkdir(parents=True)
    (src / "home" / "student" / "f.txt").write_text(tag, encoding="utf-8")
    return src


def _open_all(top: Path) -> None:
    for root, dirs, _files in os.walk(top):
        for d in dirs:
            (Path(root) / d).chmod(_OPEN)


@pytest.mark.tier1
def test_a_new_layer_replaces_one_with_undeletable_files(tmp_path: Path, monkeypatch) -> None:
    # User (2026-10-13, a screenshot): «[Errno 13] Permission denied:
    # '/home/chistborw/.hashpass/images/bunnyton/find-2/1/layer/h…'». The old layer held files of
    # another uid (the container's student, 1000 -- not this user); a plain rmtree of it failed
    # and the new layer never landed. Now the old layer is moved aside first, the new one goes
    # live, and the old one is removed -- via `sudo rsync --delete` when a plain delete fails.
    store = ImageStore(tmp_path / "store")
    store.save("t", "1", _layer(tmp_path, "OLD"), ())
    (store.get("t:1").layer / "home").chmod(0o555)      # «not mine»: its entries cannot go
    calls: list[list[str]] = []
    real = subprocess.run

    def fake_run(argv: list[str], *a: object, **k: object) -> subprocess.CompletedProcess:
        if argv[:2] == ["sudo", "rsync"]:               # sudo is not ours to call in a test
            calls.append(argv)
            _open_all(Path(argv[-1]))
            return real(["rsync", "-a", "--delete", *argv[4:]], *a, **k)
        return real(argv, *a, **k)

    monkeypatch.setattr(subprocess, "run", fake_run)
    try:
        store.save("t", "1", _layer(tmp_path, "NEW"), ())
        layer = store.get("t:1").layer
        assert (layer / "home" / "student" / "f.txt").read_text(encoding="utf-8") == "NEW"
        assert calls, "the stuck old layer is removed with sudo rsync"
        assert not list(layer.parent.glob("layer.old-*"))
    finally:
        _open_all(tmp_path)


@pytest.mark.tier1
def test_prune_keeps_revisions_used_by_aliases_courses_and_physical_builds(tmp_path):
    store = ImageStore(tmp_path / "store")
    layer = _layer(tmp_path, "sample")
    for n in range(1, 8):
        ref = f"app:1_v{n}"
        store.save("app", f"1_v{n}", layer, ())
        if ref != "app:1_v5":
            store.set_pool_digest(ref, f"digest{n}", registry="https://pool")
    store.set_alias("app:1", "app:1_v7")
    store.set_alias("app:workshop", "app:1_v1")
    store.save("local", "1", layer, ("app:1_v2",))
    store.set_meta_field("local:1", "base", "app:1_v3")
    store.set_alias("local:1", "app:1_v7")   # the hidden local build still needs its parents
    store.prune_revisions(["app:1"], retained_refs={"app:1_v4"})
    assert store.list() == ["app:1_v1", "app:1_v2", "app:1_v3", "app:1_v4", "app:1_v5",
                            "app:1_v7", "local:1"]


@pytest.mark.tier1
def test_course_rollback_collects_the_superseded_newer_revision(tmp_path):
    store = ImageStore(tmp_path / "store")
    layer = _layer(tmp_path, "sample")
    for version in ("one_v2", "one_v3"):
        store.save("lab", version, layer, ())
        store.set_pool_digest(f"lab:{version}", version, registry="https://pool")
    store.set_alias("lab:one", "lab:one_v2")
    store.prune_revisions(["lab:one"])
    assert store.list() == ["lab:one_v2"]


def _collect_from_second_process(root: Path) -> None:
    store = ImageStore(root)
    with store.running():    # other containers can start while the first one is open
        pass
    store.prune_revisions(["lab:one"])


@pytest.mark.tier1
def test_active_run_keeps_lower_layers_until_it_exits(tmp_path):
    store = ImageStore(tmp_path / "store")
    layer = _layer(tmp_path, "sample")
    for version in ("one_v1", "one_v2"):
        store.save("lab", version, layer, ())
        store.set_pool_digest(f"lab:{version}", version, registry="https://pool")
    store.set_alias("lab:one", "lab:one_v1")
    with store.running():
        active_layer = store.get("lab:one").layer
        store.set_alias("lab:one", "lab:one_v2")
        collector = multiprocessing.get_context("spawn").Process(
            target=_collect_from_second_process, args=(store.root,))
        collector.start()
        try:
            collector.join(timeout=5)
            assert collector.exitcode == 0, "a run and a cleanup attempt must both return"
        finally:
            if collector.is_alive():
                collector.kill()
                collector.join()
        assert (active_layer / "home/student/f.txt").read_text(encoding="utf-8") == "sample"
    store.prune_revisions(["lab:one"])
    assert store.list() == ["lab:one_v2"]
