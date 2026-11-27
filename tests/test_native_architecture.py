import json

import pytest

from hashpass import architecture, cli, student_cli
from hashpass.emulation import nspawn_emulation_args
from hashpass.imagestore.store import ImageStore

pytestmark = pytest.mark.tier1


def test_arm_host_reads_its_own_store_without_translation(tmp_path, monkeypatch):
    monkeypatch.setattr(architecture.platform, "machine", lambda: "aarch64")
    env = cli.Home(tmp_path)
    assert env.images == tmp_path / "images-arm64"
    assert env.base_tar.name == "rootfs-arm64.tar"
    assert nspawn_emulation_args(machine=lambda: "aarch64") == []
    with architecture.target_arch("amd64"):
        assert env.images == tmp_path / "images"
    assert env.work.name == "work-arm64"


def test_legacy_metadata_is_only_valid_for_amd64(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    store = ImageStore(tmp_path / "store", architecture="amd64")
    image = store.save("tool", "1", src, ())
    path = image.layer.parent / "meta.json"
    meta = json.loads(path.read_text())
    assert meta.pop("architecture") == "amd64"
    path.write_text(json.dumps(meta))
    assert store.get("tool:1").architecture == "amd64"
    wrong = ImageStore(store.root, architecture="arm64")
    assert not wrong.exists("tool:1")
    with pytest.raises(ValueError, match="amd64"):
        wrong.get("tool:1")


@pytest.mark.parametrize("host", ["amd64", "arm64"])
def test_default_build_dispatches_same_recipe_for_both_targets(tmp_path, monkeypatch, host):
    monkeypatch.setattr(architecture.platform, "machine", lambda: host)
    seen = []
    env = cli.Home(tmp_path)

    def build(env, taskfile, tag, *, auto_push: bool) -> int:
        assert not auto_push
        seen.append((architecture.current_arch(), env.images.name, taskfile, tag))
        return 0

    monkeypatch.setattr(cli, "cmd_build", build)
    monkeypatch.setattr(cli, "_build_ref", lambda *_args: "user/lab:2")
    monkeypatch.setattr(cli, "_uses_local_service", lambda _env: False)
    args = student_cli.build_parser().parse_args(["build", "example", "-t", "lab:2"])
    assert student_cli.dispatch_author(env, args) == 0
    expected = [("amd64", "images", "example", "lab:2"), ("arm64", "images-arm64", "example", "lab:2")]
    assert seen == (expected if host == "amd64" else list(reversed(expected)))
    seen.clear()
    args = student_cli.build_parser().parse_args(["build", "example", "--arch", "arm64"])
    assert student_cli.dispatch_author(env, args) == 0
    assert seen == [("arm64", "images-arm64", "example", None)]


def test_failed_second_arch_cannot_publish_a_partial_build(tmp_path, monkeypatch):
    env = cli.Home(tmp_path)
    ref = "user/tool:1"
    src = tmp_path / "layer"
    src.mkdir()
    for arch in architecture.SUPPORTED_ARCHES:
        with architecture.target_arch(arch):
            ImageStore(env.images).save("user/tool", "1", src, ())
    monkeypatch.setattr(cli, "_build_ref", lambda *_args: ref)
    monkeypatch.setattr(cli, "cmd_build", lambda *_a, **_kw: int(architecture.current_arch() == "arm64"))
    assert cli.build_targets(env, "Taskfile", None, None) == 1
    with pytest.raises(RuntimeError, match="не завершена"):
        cli.cmd_push(env, ref, visibility="private")
