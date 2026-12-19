"""Student pool client: pool.json config, URL resolution, number->ref, and parallel pull_new."""
import pytest

from hashpass import cli, my_courses
from hashpass.course_cache import CourseCatalog
from hashpass.imagestore.store import ImageStore
from hashpass.pool import POOL_URL
from hashpass.registry.catalog import Catalog
from hashpass.registry.creds import CredentialCache
from hashpass.registry.remote import RemoteRegistry


class _FakeClient:
    def __init__(self, entries) -> None:
        self._entries = entries

    def catalog(self, *, token) -> list:  # noqa: ARG002
        return self._entries


@pytest.mark.tier1
def test_pool_config_roundtrip(tmp_path):
    env = cli.build_env({"HASHPASS_HOME": str(tmp_path / "h")}, default_home=tmp_path)
    assert cli.load_pool(env) == {}
    cli.save_pool(env, "http://pool", "alice")
    assert cli.load_pool(env) == {"url": "http://pool", "user": "alice"}


@pytest.mark.tier1
def test_config_pool_ignores_saved_address_and_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("HASHPASS_POOL", "https://other.example")
    env = cli.Home(tmp_path)
    cli.save_pool(env, "http://old", "alice")
    out: list[str] = []
    io = cli.Io(read=lambda _p: None, write=out.append, clock=lambda: "")
    assert cli.cmd_config_pool(env, io=io) == 0
    assert out == [f"текущий пул: {POOL_URL}\n"]
    assert cli._pool_url(env) == POOL_URL  # noqa: SLF001


@pytest.mark.tier1
def test_migrate_pool_preserves_session_and_current_course(tmp_path):
    env = cli.Home(tmp_path)
    previous = "https://135.106.177.228:8080"
    cli.save_pool(env, previous, "alice")
    cache = CredentialCache(env.creds)
    cache.save(previous, "token", 4_000_000_000)
    my_courses.choose(env.root, previous, "alice/linux")
    old_catalog = CourseCatalog(env.root, previous, "alice").path
    old_catalog.parent.mkdir(parents=True)
    old_catalog.write_text('{"entries":[{"ref":"alice/lab:1","number":1}]}', encoding="utf-8")

    cli.migrate_pool(env)
    cli.migrate_pool(env)

    assert cli.load_pool(env) == {"url": POOL_URL, "user": "alice"}
    assert cache.cached_token(POOL_URL, now=0) == "token"
    assert cache.cached_token(previous, now=0) is None
    assert my_courses.activate(env.root, POOL_URL) == "alice/linux"
    assert CourseCatalog(env.root, POOL_URL, "alice").cached() == [{"ref": "alice/lab:1", "number": 1}]
    my_courses.use_course(POOL_URL, None)


@pytest.mark.tier1
def test_resolve_pool_ref_number_and_passthrough():
    client = _FakeClient([{"number": 1, "ref": "a:1"}, {"number": 2, "ref": "b:1"}])
    assert cli._resolve_pool_ref(client, "tok", "2") == "b:1"  # noqa: SLF001
    assert cli._resolve_pool_ref(client, "tok", "x:9") == "x:9"  # noqa: SLF001  (non-numeric passthrough)
    with pytest.raises(RuntimeError, match="нет задания"):
        cli._resolve_pool_ref(client, "tok", "9")  # noqa: SLF001


def _make_task_dir(root, marker="0") -> None:
    (root / "bundle").mkdir(parents=True)
    (root / "bundle" / "c.json").write_text(f'{{"s":[{marker}]}}', encoding="utf-8")
    (root / "task-meta.json").write_text('{"image_ref":"x"}', encoding="utf-8")


def _seed_image(store, tmp_path, name) -> None:
    src = tmp_path / f"src-{name}"
    src.mkdir(exist_ok=True)
    (src / "f").write_text("x", encoding="utf-8")
    store.save(name, "1", src, ())


@pytest.mark.tier2
def test_pull_new_fetches_catalog_tasks_and_is_idempotent(registry, tmp_path):
    registry.users.add("author1", "pw", role="admin")   # pushes un-namespaced refs
    ac = RemoteRegistry(registry.base_url)
    atok = ac.login("author1", "pw")
    for i, name in enumerate(["lab1", "lab2"], 1):
        local = ImageStore(tmp_path / f"loc{i}")
        _seed_image(local, tmp_path, name)
        ac.push(local, f"{name}:1", token=atok)
        td = tmp_path / f"t{i}"
        td.mkdir()
        _make_task_dir(td, marker=str(i))
        ac.push_task(td, name, "1", publish=True, token=atok)
        Catalog(registry.catalog_path).set_task_hidden(f"{name}:1", hidden=False)   # published hidden

    env = cli.build_env({"HASHPASS_HOME": str(tmp_path / "stud")}, default_home=tmp_path)
    sc = RemoteRegistry(registry.base_url, cache=CredentialCache(env.creds))
    stok = sc.register("stud", "pass123!", group="G")

    expected = 2
    layers, tasks = cli.pull_new(env, registry.base_url, stok)
    assert tasks == expected
    assert layers >= expected  # each image's layer (plus any shared closure)
    store = ImageStore(env.images)
    assert store.exists("lab1:1")
    assert store.exists("lab2:1")
    assert cli.task_dir("lab1:1", store).exists()

    assert cli.pull_new(env, registry.base_url, stok) == (0, 0)  # nothing new the second time


@pytest.mark.tier2
def test_pull_new_refreshes_a_re_pushed_task_image(registry, tmp_path):
    registry.users.add("author1", "pw", role="admin")   # pushes an un-namespaced ref
    ac = RemoteRegistry(registry.base_url)
    atok = ac.login("author1", "pw")
    local = ImageStore(tmp_path / "loc")
    _seed_image(local, tmp_path, "lab")
    ac.push(local, "lab:1", token=atok)
    td = tmp_path / "t"
    td.mkdir()
    _make_task_dir(td, marker="1")
    ac.push_task(td, "lab", "1", publish=True, token=atok)
    Catalog(registry.catalog_path).set_task_hidden("lab:1", hidden=False)   # published hidden → show

    env = cli.build_env({"HASHPASS_HOME": str(tmp_path / "stud")}, default_home=tmp_path)
    sc = RemoteRegistry(registry.base_url, cache=CredentialCache(env.creds))
    stok = sc.register("stud", "pass123!", group="G")
    assert cli.pull_new(env, registry.base_url, stok) == (1, 1)
    assert cli.pull_new(env, registry.base_url, stok) == (0, 0)           # nothing new

    # The author re-publishes the SAME ref with a changed layer (no version bump).
    (tmp_path / "src-lab" / "f").write_text("changed", encoding="utf-8")
    local.save("lab", "1", tmp_path / "src-lab", ())
    ac.push(local, "lab:1", token=atok, force=True)
    layers, tasks = cli.pull_new(env, registry.base_url, stok)
    assert layers == 1 and tasks == 1          # a new revision: its image and its task/ come down
    got = ImageStore(env.images).get("lab:1")
    assert (got.layer / "f").read_text(encoding="utf-8") == "changed"
