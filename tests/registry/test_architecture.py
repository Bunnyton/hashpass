"""The pool publishes one revision number and serves each machine its own layers and grader."""
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context
from http import HTTPStatus

import pytest

from hashpass import architecture
from hashpass.imagestore.store import ImageStore
from hashpass.registry.blob import pack_image
from hashpass.registry.remote import RemoteRegistry, use_course
from hashpass.taskdigest import task_digest
from tests.registry.test_course_api import _course, _Courses

pytestmark = pytest.mark.tier2


def _seed(store: ImageStore, name: str, parents: tuple[str, ...] = ()) -> None:
    source = store.root.parent / f"source-{store.architecture}"
    source.mkdir(exist_ok=True)
    (source / "machine").write_text(store.architecture)
    store.save(name, "1", source, parents)


def test_atomic_native_revision(registry, tmp_path, monkeypatch):
    registry.users.add("author", "pw-correct", role="admin")
    amd = RemoteRegistry(registry.base_url, architecture="amd64")
    arm = RemoteRegistry(registry.base_url, architecture="arm64")
    token = amd.login("author", "pw-correct")
    stores = {a: ImageStore(tmp_path / a, architecture=a) for a in ("amd64", "arm64")}
    for a, store in stores.items():
        _seed(store, "base")
        _seed(store, "app", ("base:1",))
        task = store.get("app:1").layer.parent / "task"
        task.mkdir()
        (task / "expected").write_text(a)

    def push() -> list[str]:
        return amd.push(stores["amd64"], "app:1", token=token, variants={"arm64": stores["arm64"]},
                        task_dir=stores["amd64"].get("app:1").layer.parent / "task")

    assert push() == ["base:1_v1", "app:1_v1"]
    with monkeypatch.context() as scoped:
        scoped.setattr(RemoteRegistry, "_put_image_file",
                       lambda *_a, **_k: pytest.fail("retransmitted an unchanged variant"))
        assert push() == []
    assert amd.image_digest("app:1") != arm.image_digest("app:1")
    for client in (amd, arm):
        dest = ImageStore(tmp_path / f"dest-{client.architecture}", architecture=client.architecture)
        assert client.pull_many(["app:1"], dest) == ["base:1_v1", "app:1_v1"]
        for ref in dest.list():
            assert (dest.get(ref).layer / "machine").read_text() == client.architecture
        assert dest.get("app:1").parents == ("base:1_v1",)
        grader = dest.get("app:1").layer.parent / "task"
        client.pull_task("app:1", grader, token=token)
        assert (grader / "expected").read_text() == client.architecture
    assert arm.submit("app:1", task_digest(grader), token=token, passed=True, free=True)["status"] == "passed"

    old = (amd.image_head("app:1"), arm.image_head("app:1"))
    source = tmp_path / "source-arm64"
    (source / "machine").write_text("new ARM64")
    stores["arm64"].save("app", "1", source, ("base:1",))
    original = RemoteRegistry._put_image_file  # noqa: SLF001

    def interrupted(client, name, *args: object, **kwargs: object) -> str | None:
        if client.architecture == "arm64" and name == "app":
            msg = "upload interrupted"
            raise OSError(msg)
        return original(client, name, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(RemoteRegistry, "_put_image_file", interrupted)
        with pytest.raises(OSError, match="upload interrupted"):
            push()
    assert (amd.image_head("app:1"), arm.image_head("app:1")) == old
    assert push() == ["app:1_v2"]
    assert amd.image_head("app:1") == ("app:1_v2", old[0][1])
    assert arm.image_head("app:1")[1] != old[1][1]


def test_arm_refuses_legacy_and_mislabelled_upload(registry, tmp_path):
    registry.users.add("author", "pw-correct", role="admin")
    amd = RemoteRegistry(registry.base_url, architecture="amd64")
    arm = RemoteRegistry(registry.base_url, architecture="arm64")
    token = amd.login("author", "pw-correct")
    local = ImageStore(tmp_path / "x", architecture="amd64")
    _seed(local, "base")
    amd.push(local, "base:1", token=token)
    assert not arm.has_image("base:1")
    dest = ImageStore(tmp_path / "arm", architecture="arm64")
    with pytest.raises(RuntimeError, match=r"base:1.*arm64"):
        arm.pull("base:1", dest)
    assert dest.list() == []
    sid = amd.begin("base", "1", token=token, paired=True)
    with pytest.raises(urllib.error.HTTPError) as exc:
        arm._request(  # noqa: SLF001
            "PUT", f"/image/base/1?staging={sid}", data=pack_image(local.get("base:1")),
            headers={"Authorization": f"Bearer {token}"},
        )
    assert exc.value.code == HTTPStatus.BAD_REQUEST
    with pytest.raises(ValueError, match="store holds amd64"):
        arm.pull("base:1", local)


def test_arm_dependency_required_before_publication(registry, tmp_path):
    registry.users.add("author", "pw-correct", role="admin")
    client = RemoteRegistry(registry.base_url, architecture="amd64")
    token = client.login("author", "pw-correct")
    amd = ImageStore(tmp_path / "amd64", architecture="amd64")
    arm = ImageStore(tmp_path / "arm64", architecture="arm64")
    _seed(amd, "base")
    client.push(amd, "base:1", token=token)
    _seed(amd, "app")
    _seed(arm, "app")
    with pytest.raises(urllib.error.HTTPError) as exc:
        client.push(amd, "app:1", variants={"arm64": arm}, token=token, base="base:1_v1")
    assert exc.value.code == HTTPStatus.CONFLICT
    assert b"arm64" in exc.value.read()
    assert not client.has_image("app:1")
    _seed(arm, "app", ("base:1_v1",))
    with pytest.raises(ValueError, match=r"base:1_v1.*arm64"):
        client.push(amd, "app:1", variants={"arm64": arm}, token=token)


def test_course_validates_the_selected_grader(registry, tmp_path):
    pool = _Courses(registry, tmp_path)
    amd = RemoteRegistry(registry.base_url, architecture="amd64")
    arm = RemoteRegistry(registry.base_url, architecture="arm64")
    ref = "bob/app:1"
    stores = {a: ImageStore(tmp_path / a, architecture=a) for a in ("amd64", "arm64")}
    tasks = {}
    for a, store in stores.items():
        _seed(store, "bob/app")
        tasks[a] = store.get(ref).layer.parent / "task"
        tasks[a].mkdir()
        (tasks[a] / "expected").write_text(a)
    amd.push(stores["amd64"], ref, variants={"arm64": stores["arm64"]}, task_dir=tasks["amd64"], token=pool.tok["bob"])
    course = _course(pool)
    block = pool.call("POST", f"{course}/blocks", "bob", {"name": "Linux"})[1]["id"]
    pool.call("POST", f"{course}/tasks", "bob", {"repo": "bob/app", "tag": "1", "block_id": block})
    pool.call("PUT", f"{course}/tasks/{ref}", "bob", {"pinned": True})
    token = pool.tok["kid"]
    old_digest = task_digest(tasks["arm64"])
    (tasks["arm64"] / "expected").write_text("updated arm64 grader")
    assert amd.push(stores["amd64"], ref, variants={"arm64": stores["arm64"]}, token=pool.tok["bob"]) == [ref + "_v2"]
    use_course(pool.url, "bob/linux")
    try:
        assert arm.catalog(token=token)[0]["digest"] == old_digest
        assert arm.submit(ref, task_digest(tasks["arm64"]), token=token, passed=True)["reason"] == "digest-mismatch"
        assert arm.submit(ref, task_digest(tasks["amd64"]), token=token, passed=True)["reason"] == "digest-mismatch"
        assert arm.submit(ref, old_digest, token=token, passed=True)["status"] == "passed"
        record = pool.call("GET", "/progress", "kid")[1]["progress"]["kid"][ref]
        assert (record["course"], record["n"]) == ("bob/linux", 1)
        pool.call("PUT", f"{course}/tasks/{ref}", "bob", {"n": 2})
        token = pool.tok["ann"]
        assert amd.submit(ref, task_digest(tasks["amd64"]), token=token, passed=True)["status"] == "passed"
        assert pool.call("GET", "/progress", "ann")[1]["progress"]["ann"][ref]["n"] == 2  # noqa: PLR2004
    finally:
        use_course(pool.url, None)


def test_legacy_pool_never_receives_paired_upload(tmp_path, monkeypatch):
    amd = RemoteRegistry("http://127.0.0.1:1", architecture="amd64")
    arm = RemoteRegistry(amd.base_url, architecture="arm64")
    stores = {a: ImageStore(tmp_path / a, architecture=a) for a in ("amd64", "arm64")}
    for store in stores.values():
        _seed(store, "app")
    seen = []

    def legacy(_client, req, *_args: object) -> None:
        seen.append((req.method, req.selector))
        raise urllib.error.HTTPError(req.full_url, HTTPStatus.NOT_FOUND, "Not Found", None, None)

    monkeypatch.setattr(RemoteRegistry, "_open_once", legacy)
    with pytest.raises(RuntimeError, match="arm64"):
        arm.pull("app:1", stores["arm64"])
    with pytest.raises(RuntimeError, match="arm64"):
        amd.push(stores["amd64"], "app:1", variants={"arm64": stores["arm64"]}, token="author")  # noqa: S106
    assert seen == [("GET", "/arch/arm64/closure/app/1?revisions=1"), ("POST", "/multi/revisions/app/1")]


def test_legacy_revision_upgrade_and_fork(registry, tmp_path, monkeypatch):
    pool = _Courses(registry, tmp_path)
    amd = RemoteRegistry(pool.url, architecture="amd64")
    arm = RemoteRegistry(pool.url, architecture="arm64")
    token = pool.tok["bob"]
    name, ref = "bob/base", "bob/base:1"
    stores = {a: ImageStore(tmp_path / a, architecture=a) for a in ("amd64", "arm64")}
    for store in stores.values():
        _seed(store, name)
    assert amd.push(stores["amd64"], ref, token=token) == [ref + "_v1"]
    assert amd.push(stores["amd64"], ref, variants={"arm64": stores["arm64"]}, token=token) == [ref + "_v2"]
    monkeypatch.setattr(architecture, "native_arch", lambda: "arm64")
    native = Context().run(RemoteRegistry, pool.url)
    assert native.architecture == "arm64" and native.image_digest(ref) == arm.image_digest(ref)
    assert not arm.has_image(ref + "_v1")
    assert amd.has_image(ref + "_v1")
    assert arm.image_head(ref)[0] == ref + "_v2"
    fork = amd.fork(ref, "eve/base", token=pool.tok["eve"])
    for client in (amd, arm):
        dest = ImageStore(tmp_path / f"fork-{client.architecture}", architecture=client.architecture)
        assert client.pull(fork, dest) == [fork]
        assert (dest.get(fork).layer / "machine").read_text() == client.architecture
    (stores["amd64"].get(ref).layer / "machine").write_text("new build")
    with pytest.raises(urllib.error.HTTPError) as exc:
        amd.push(stores["amd64"], ref, token=token, force=True)
    assert exc.value.code == HTTPStatus.CONFLICT
    assert arm.image_head(ref)[0] == amd.image_head(ref)[0] == ref + "_v2"


def test_concurrent_pushes_keep_variants_together(registry, tmp_path):
    registry.users.add("author", "pw-correct", role="admin")
    auth = RemoteRegistry(registry.base_url, architecture="amd64").login("author", "pw-correct")

    def push(generation: str) -> tuple[str, str]:
        stores = {}
        for arch in ("amd64", "arm64"):
            store = ImageStore(tmp_path / generation / arch, architecture=arch)
            layer = store.root.parent / f"source-{arch}"
            layer.mkdir(parents=True)
            (layer / "generation").write_text(generation)
            store.save("app", "1", layer, ())
            stores[arch] = store
        client = RemoteRegistry(registry.base_url, architecture="amd64")
        refs = client.push(stores["amd64"], "app:1", variants={"arm64": stores["arm64"]}, token=auth)
        return refs[0], generation

    with ThreadPoolExecutor(max_workers=2) as workers:
        published = dict(workers.map(push, ("first", "second")))
    assert set(published) == {"app:1_v1", "app:1_v2"}
    for arch in ("amd64", "arm64"):
        client = RemoteRegistry(registry.base_url, architecture=arch)
        dest = ImageStore(tmp_path / "received" / arch, architecture=arch)
        client.pull_many(list(published), dest)
        for ref, generation in published.items():
            assert (dest.get(ref).layer / "generation").read_text() == generation


def test_owner_can_reserve_a_private_repository_before_upload(registry):
    registry.users.add("author", "pw-correct", role="author")
    client = RemoteRegistry(registry.base_url)
    token = client.login("author", "pw-correct")
    name = "author/private-base"
    with pytest.raises(urllib.error.HTTPError) as missing:
        client.repo_settings(name, token=token, visibility="private")
    assert missing.value.code == HTTPStatus.NOT_FOUND
    result = client.repo_settings(name, token=token, visibility="private", create=True)
    assert result["visibility"] == "private"
    assert result["tags"] == {}
    with pytest.raises(urllib.error.HTTPError):
        client.repo_settings("other/private-base", token=token, visibility="private", create=True)


@pytest.fixture
def private_task(registry, tmp_path):
    pool = _Courses(registry, tmp_path)
    author = RemoteRegistry(pool.url, token=pool.tok["bob"], architecture="amd64")
    stores = {a: ImageStore(tmp_path / a, architecture=a) for a in ("amd64", "arm64")}
    for name in ("bob/lower", "bob/base", "bob/lab"):
        author.repo_settings(name, visibility="private", create=True)
    for store in stores.values():
        _seed(store, "bob/lower")
        _seed(store, "bob/base", ("bob/lower:1",))
        _seed(store, "bob/lab")
        for ref in ("bob/base:1", "bob/lab:1"):
            grader = store.get(ref).layer.parent / "task"
            grader.mkdir()
            (grader / "expected").write_text(store.architecture)
    arm = {"arm64": stores["arm64"]}
    author.push(stores["amd64"], "bob/base:1", variants=arm, token=pool.tok["bob"])
    author.push(stores["amd64"], "bob/lab:1", variants=arm, base="bob/base:1", token=pool.tok["bob"])
    path = _course(pool, visibility="private")
    assert pool.call("POST", f"{path}/tasks", "bob", {"repo": "bob/lab", "tag": "1"})[0] == HTTPStatus.CREATED
    assert pool.call("PUT", f"{path}/members/kid", "bob", {"role": "member"})[0] == HTTPStatus.OK
    use_course(pool.url, "bob/linux")
    try:
        yield pool
    finally:
        use_course(pool.url, None)


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
def test_member_can_pull_the_private_base_and_its_parents(private_task, tmp_path, arch):
    pool = private_task
    kid = RemoteRegistry(pool.url, token=pool.tok["kid"], architecture=arch)
    outsider = RemoteRegistry(pool.url, token=pool.tok["max"], architecture=arch)
    dest = ImageStore(tmp_path / "student", architecture=arch)
    refs = ["bob/lower:1_v1", "bob/base:1_v1", "bob/lab:1_v1"]
    assert all(not outsider.has_image(ref) for ref in refs)
    assert kid.closure("bob/lab:1") == refs
    assert kid.pull_many(["bob/lab:1"], dest) == refs
    assert (dest.get(refs[0]).layer / "machine").read_text() == arch
    kid.pull_task("bob/lab:1", tmp_path / "grader", token=pool.tok["kid"])
    assert (tmp_path / "grader" / "expected").read_text() == arch
    with pytest.raises(RuntimeError, match="bob/base"):
        kid.pull_task("bob/base:1", tmp_path / "base-grader", token=pool.tok["kid"])


def test_hidden_private_task_grants_no_image_access(private_task):
    pool = private_task
    path = "/courses/bob/linux/tasks/bob/lab:1"
    assert pool.call("PUT", path, "bob", {"hidden": True})[0] == HTTPStatus.OK
    kid = RemoteRegistry(pool.url, token=pool.tok["kid"])
    assert not kid.has_image("bob/lab:1")
    assert not kid.has_image("bob/base:1")
    assert not kid.has_image("bob/lower:1")


@pytest.mark.parametrize("kind", ["parent", "base"])
def test_private_dependencies_require_the_publisher_to_have_access(private_task, kind):
    pool = private_task
    dependency = "bob/base:1_v1"
    for user, expected in (("max", HTTPStatus.CONFLICT), ("kid", HTTPStatus.CREATED)):
        name = f"{user}/child"
        pool.call("PUT", f"/revisions/{name}", user, {"visibility": "private", "create": True})
        body = {"base": dependency} if kind == "base" else {}
        stage = pool.call("POST", f"/revisions/{name}/1", user, body)[1]["staging"]
        parents = (dependency,) if kind == "parent" else ()
        pool.put("image", name, "1", stage, pool.blob(name, "1", "child", parents), user)
        assert pool.commit(name, "1", stage, user)[0] == expected
        assert pool.r.store.exists(f"{name}:1_v1") == (expected == HTTPStatus.CREATED)
