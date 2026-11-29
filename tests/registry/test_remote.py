"""Tier2: RemoteRegistry client against a localhost server (debi-owned fake layers)."""
import hashlib
import time
import urllib.error
from http import HTTPStatus
from pathlib import Path

import pytest

from hashpass.imagestore.store import ImageStore
from hashpass.registry.creds import CredentialCache
from hashpass.registry.remote import RemoteRegistry


def _seed(store: ImageStore, tmp_path: Path, name: str, parents: tuple[str, ...],
          marker: str) -> str:
    src = tmp_path / ("src-" + name.replace("/", "_"))
    src.mkdir(exist_ok=True)
    (src / "marker.txt").write_text(marker, encoding="utf-8")
    img = store.save(name, "1", src, parents)
    return f"{img.name}:{img.version}"


@pytest.mark.tier2
def test_login_caches_token(registry, tmp_path):
    registry.users.add("alice", "pw-correct", role="author")
    cache = CredentialCache(tmp_path / "creds.json")
    client = RemoteRegistry(registry.base_url, cache=cache)
    token = client.login("alice", "pw-correct")
    assert cache.cached_token(registry.base_url, now=time.time()) == token


@pytest.mark.tier2
def test_login_bad_password_raises_401(registry):
    registry.users.add("alice", "pw-correct", role="author")
    client = RemoteRegistry(registry.base_url)
    with pytest.raises(urllib.error.HTTPError) as exc:
        client.login("alice", "wrong")
    assert exc.value.code == HTTPStatus.UNAUTHORIZED


@pytest.mark.tier2
def test_push_requires_token(registry, tmp_path):
    local = ImageStore(tmp_path / "local")
    _seed(local, tmp_path, "app", (), "APP")
    client = RemoteRegistry(registry.base_url)  # no cache, no login
    with pytest.raises(ValueError, match="requires a token"):
        client.push(local, "app:1")


@pytest.mark.tier2
def test_push_and_pull_closure_via_client(registry, tmp_path):
    registry.users.add("alice", "pw-correct", role="admin")   # pushes un-namespaced refs
    local = ImageStore(tmp_path / "local")
    _seed(local, tmp_path, "base", (), "BASE")
    _seed(local, tmp_path, "app", ("base:1",), "APP")

    cache = CredentialCache(tmp_path / "creds.json")
    pusher = RemoteRegistry(registry.base_url, cache=cache)
    pusher.login("alice", "pw-correct")
    assert pusher.push(local, "app:1") == ["base:1_v1", "app:1_v1"]  # cached token reused
    assert pusher.push(local, "app:1") == []  # idempotent

    dest = ImageStore(tmp_path / "dest")
    anon = RemoteRegistry(registry.base_url)  # anonymous pull
    assert anon.pull("app:1", dest) == ["base:1_v1", "app:1_v1"]
    assert anon.pull("app:1", dest) == []  # idempotent
    assert (dest.get("app:1").layer / "marker.txt").read_text(encoding="utf-8") == "APP"
    assert dest.get("app:1").parents == ("base:1_v1",)              # pinned by the pool


@pytest.mark.tier2
def test_push_pull_namespaced_name(registry, tmp_path):
    # A namespaced ref (`alice/app:1`) survives the multi-segment URL path on push and pull.
    registry.users.add("alice", "pw-correct", role="admin")   # push also carries an un-namespaced parent (base:1)
    local = ImageStore(tmp_path / "local")
    _seed(local, tmp_path, "base", (), "BASE")
    _seed(local, tmp_path, "alice/app", ("base:1",), "APP")

    cache = CredentialCache(tmp_path / "creds.json")
    pusher = RemoteRegistry(registry.base_url, cache=cache)
    pusher.login("alice", "pw-correct")
    assert pusher.push(local, "alice/app:1") == ["base:1_v1", "alice/app:1_v1"]

    dest = ImageStore(tmp_path / "dest")
    assert RemoteRegistry(registry.base_url).pull("alice/app:1", dest) == ["base:1_v1", "alice/app:1_v1"]
    assert dest.list() == ["alice/app:1_v1", "base:1_v1"]
    assert dest.get("alice/app:1").version == "1_v1"                  # the tag aliases the revision


@pytest.mark.tier2
def test_forged_token_rejected_on_push(registry, tmp_path):
    local = ImageStore(tmp_path / "local")
    _seed(local, tmp_path, "fresh", (), "F")
    client = RemoteRegistry(registry.base_url)
    forged = "forged.token.value"
    with pytest.raises(urllib.error.HTTPError) as exc:
        client.push(local, "fresh:1", token=forged)
    assert exc.value.code == HTTPStatus.UNAUTHORIZED


def _push_seeded(registry, tmp_path, name: str, marker: str) -> tuple[RemoteRegistry, str]:
    registry.users.add(f"u-{name}", "pw-correct", role="admin")   # pushes an un-namespaced ref
    local = ImageStore(tmp_path / f"local-{name}-{marker}")
    src = tmp_path / f"src-{name}-{marker}"
    src.mkdir(exist_ok=True)
    (src / "marker.txt").write_text(marker, encoding="utf-8")
    local.save(name, "1", src, ())
    pusher = RemoteRegistry(registry.base_url, cache=CredentialCache(tmp_path / f"creds-{name}-{marker}.json"))
    pusher.login(f"u-{name}", "pw-correct")
    pusher.push(local, f"{name}:1", force=True)
    return pusher, f"{name}:1"


@pytest.mark.tier2
def test_pull_records_pool_digest_and_refresh_repulls_only_when_changed(registry, tmp_path, monkeypatch):
    _pusher, ref = _push_seeded(registry, tmp_path, "app", "v1")
    anon = RemoteRegistry(registry.base_url)
    dest = ImageStore(tmp_path / "dest")
    assert anon.pull_many([ref], dest) == [f"{ref}_v1"]
    d1 = anon.image_digest(ref)
    assert d1 and dest.get(ref).pool_digest == d1
    assert (dest.get(ref).layer / "marker.txt").read_text(encoding="utf-8") == "v1"
    calls: list[str] = []
    original_download = RemoteRegistry.download_image

    def _counting_download(self, ref, dest, **kw) -> str:  # noqa: ANN003
        calls.append(ref)
        return original_download(self, ref, dest, **kw)

    monkeypatch.setattr(RemoteRegistry, "download_image", _counting_download)
    assert anon.pull_many([ref], dest, refresh=True) == []            # same digest -> nothing
    assert calls == []                                                # no GET for an unchanged digest
    monkeypatch.setattr(RemoteRegistry, "download_image", original_download)
    _push_seeded(registry, tmp_path, "app", "v2")                      # author re-pushes :1
    assert anon.pull_many([ref], dest) == [f"{ref}_v2"]               # a new revision: fetched
    assert (dest.get(ref).layer / "marker.txt").read_text(encoding="utf-8") == "v2"
    assert dest.get(ref).pool_digest == anon.image_digest(ref) != d1


@pytest.mark.tier2
def test_download_digest_mismatch_leaves_store_untouched(registry, tmp_path):
    _pusher, ref = _push_seeded(registry, tmp_path, "app", "v1")
    anon = RemoteRegistry(registry.base_url)
    dest = ImageStore(tmp_path / "dest")
    anon.pull_many([ref], dest)
    before = dest.get(ref)
    dest.set_pool_digest(ref, "0" * 64)          # bogus local digest -> refresh legitimately re-fetches
    # Corrupt the served body: make the server's blob file differ from its published digest.
    registry.store.blob_path(f"{ref}_v1").write_bytes(b"garbage")   # the revision the pool serves
    with pytest.raises(ValueError, match="digest mismatch"):
        anon.pull_many([ref], dest, refresh=True)
    after = dest.get(ref)
    assert (after.layer / "marker.txt").read_text(encoding="utf-8") == \
        (before.layer / "marker.txt").read_text(encoding="utf-8") == "v1"
    assert after.parents == before.parents                            # meta/layer untouched
    assert not list((dest.root / ".incoming").glob("*")) if (dest.root / ".incoming").exists() else True


@pytest.mark.tier2
def test_legacy_record_pulls_once_and_never_refreshes(registry, tmp_path):
    src = tmp_path / "src-old"
    src.mkdir()
    (src / "marker.txt").write_text("old", encoding="utf-8")
    registry.store.save("old", "1", src, ())                          # layer/-only, no digest
    anon = RemoteRegistry(registry.base_url)
    dest = ImageStore(tmp_path / "dest")
    assert anon.image_digest("old:1") is None and anon.has_image("old:1")
    assert anon.pull_many(["old:1"], dest, refresh=True) == ["old:1"]
    assert dest.get("old:1").pool_digest is None
    assert anon.pull_many(["old:1"], dest, refresh=True) == []       # no digest -> never stale


@pytest.mark.tier2
def test_push_streams_file_and_server_digest_matches_local_pack(registry, tmp_path):
    pusher, ref = _push_seeded(registry, tmp_path, "app", "v1")
    body = pusher._get_image(ref)                                     # noqa: SLF001
    assert hashlib.sha256(body).hexdigest() == pusher.image_digest(ref)
    assert body[:2] == b"\x1f\x8b"


@pytest.mark.tier2
@pytest.mark.parametrize("via", ["pull", "pull_many"])
def test_pull_refuses_blob_declaring_another_ref(registry, tmp_path, via):
    # The server validates name/version only on PUT; a tampered/hostile pool could serve a blob
    # whose meta declares a different ref -- it must not land in the store under that name.
    from hashpass.registry.blob import pack_image_to_file  # noqa: PLC0415

    _push_seeded(registry, tmp_path, "app", "v1")
    other = ImageStore(tmp_path / "other")
    _seed(other, tmp_path, "other", (), "EVIL")
    blob = pack_image_to_file(other.get("other:1"), tmp_path / "other.tar.gz")
    digest = hashlib.sha256(blob.read_bytes()).hexdigest()
    registry.store.publish_blob("app", "1_v1", blob, parents=(), digest=digest)   # the served revision
    dest = ImageStore(tmp_path / "dest")
    anon = RemoteRegistry(registry.base_url)
    def do_pull() -> list[str]:
        return anon.pull("app:1", dest) if via == "pull" else anon.pull_many(["app:1"], dest)

    with pytest.raises(ValueError, match="pool served other:1 for app:1"):
        do_pull()
    assert not dest.exists("other:1") and not dest.exists("app:1")
    assert not list((dest.root / ".incoming").glob("*"))


@pytest.mark.tier2
def test_push_records_the_pool_digest_locally(registry, tmp_path):
    # After a push the local record knows the pool's digest of what it just uploaded, so a
    # later `push base` can tell "unchanged since my last push" from "rebuilt locally".
    registry.users.add("alice", "pw-correct", role="admin")
    local = ImageStore(tmp_path / "local")
    ref = _seed(local, tmp_path, "img", (), "v1")
    client = RemoteRegistry(registry.base_url)
    token = client.login("alice", "pw-correct")
    assert local.get(ref).pool_digest is None
    client.push(local, ref, token=token)
    assert local.get(ref).pool_digest == client.image_digest(ref)


@pytest.mark.tier2
@pytest.mark.parametrize("via", ["pull", "pull_many"])
def test_pull_unknown_ref_suggests_the_same_name_in_another_namespace(registry, tmp_path, via):
    _seed(registry.store, tmp_path, "bunnyton/debian", (), "b")      # pool holds bunnyton/debian:1
    client = RemoteRegistry(registry.base_url)
    local = ImageStore(tmp_path / "local")
    fetch = (lambda: client.pull("debian:1", local)) if via == "pull" \
        else (lambda: client.pull_many(["debian:1"], local))
    with pytest.raises(RuntimeError, match=r"debian:1.*быть может, вы искали bunnyton/debian:1\?"):
        fetch()


@pytest.mark.tier2
def test_push_skips_only_the_generation_this_pool_already_has(registry, tmp_path):
    # User (2026-10-12): students got cd-abs with the OLD key_here.txt under the NEW Taskfile.
    # `push` skipped the image because the pool «already had cd-abs:1» -- a rebuilt task keeps its
    # version, so the fresh layer never went out. Skip only what this machine itself pushed and
    # has not rebuilt since.
    registry.users.add("alice", "pw-correct", role="admin")
    local = ImageStore(tmp_path / "local")
    client = RemoteRegistry(registry.base_url, cache=CredentialCache(tmp_path / "creds.json"))
    client.login("alice", "pw-correct")
    ref = _seed(local, tmp_path, "task", (), "OLD")
    assert client.push(local, ref) == [f"{ref}_v1"]
    assert client.push(local, ref) == []                      # unchanged -> skipped
    _seed(local, tmp_path, "task", (), "NEW")                 # rebuilt, same version
    assert client.push(local, ref) == [f"{ref}_v2"]           # must go out without --force
    dest = ImageStore(tmp_path / "dest")
    RemoteRegistry(registry.base_url).pull_many([ref], dest)
    assert (dest.get(ref).layer / "marker.txt").read_text(encoding="utf-8") == "NEW"


@pytest.mark.tier2
def test_push_replaces_a_legacy_record_without_a_digest(registry, tmp_path):
    registry.users.add("alice", "pw-correct", role="admin")
    local = ImageStore(tmp_path / "local")
    client = RemoteRegistry(registry.base_url, cache=CredentialCache(tmp_path / "creds.json"))
    client.login("alice", "pw-correct")
    ref = _seed(local, tmp_path, "legacy", (), "OLD")
    client.push(local, ref)
    local.set_pool_digest(ref, "", registry=registry.base_url)   # as if pushed by an old client
    client.image_digest = lambda _r: None                         # the pool lists no digest
    client.push(local, ref)                                       # re-sent; same content
    assert client.last_push == [{"ref": f"{ref}_v1", "n": 1, "unchanged": True}]


@pytest.mark.tier2
def test_push_to_a_pool_without_revisions_uses_the_old_requests(registry, tmp_path, monkeypatch):
    """Prod before its upgrade has no /revisions: a new hashengine must still push there."""
    import urllib.error  # noqa: PLC0415
    registry.users.add("alice", "pw-correct", role="admin")
    local = ImageStore(tmp_path / "local")
    _seed(local, tmp_path, "base", (), "BASE")
    ref = _seed(local, tmp_path, "app", ("base:1",), "APP")
    client = RemoteRegistry(registry.base_url, cache=CredentialCache(tmp_path / "creds.json"))
    client.login("alice", "pw-correct")

    def no_revisions(*_a: object, **_k: object) -> str:
        url = "/revisions"
        raise urllib.error.HTTPError(url, 404, "Not Found", None, None)

    monkeypatch.setattr(RemoteRegistry, "begin", no_revisions)
    assert client.push(local, ref) == ["base:1", "app:1"]      # one PUT per image, as before
    assert RemoteRegistry(registry.base_url).has_image(ref)


@pytest.mark.tier2
def test_a_pulled_revision_runs_on_its_pinned_base(registry, tmp_path):
    """Live check 2026-10-22: `hashengine run` looked for a local base instead of the pinned one."""
    from hashpass import cli  # noqa: PLC0415
    registry.users.add("bunnyton", "pw-correct", role="admin")
    local = ImageStore(tmp_path / "local")
    _seed(local, tmp_path, "bunnyton/debian", (), "BASE")
    local.save("bunnyton/debian", "trixie", tmp_path / "src-bunnyton_debian", ())
    ref = _seed(local, tmp_path, "bunnyton/lab", (), "LAB")
    client = RemoteRegistry(registry.base_url, cache=CredentialCache(tmp_path / "creds.json"))
    client.login("bunnyton", "pw-correct")
    client.push(local, "bunnyton/debian:trixie")
    client.push(local, ref, base="bunnyton/debian:trixie")
    dest = ImageStore(tmp_path / "dest")
    RemoteRegistry(registry.base_url).pull(ref, dest)
    assert dest.get(ref).base == "bunnyton/debian:trixie_v1"
    env = cli.build_env({"HASHPASS_HOME": str(tmp_path / "h")}, default_home=tmp_path)
    layer = cli.ensure_base_image(env, dest, for_ref=ref)          # no rootfs.tar, no build
    assert layer == dest.get("bunnyton/debian:trixie_v1").layer


@pytest.mark.tier2
def test_a_pulled_revision_runs_on_the_newest_base(registry, tmp_path):
    """User 2026-11-05: «ссылаться на latest» -- a task pulled on base v1 runs on v2 once it is out."""
    from hashpass import cli  # noqa: PLC0415
    registry.users.add("bunnyton", "pw-correct", role="admin")
    local = ImageStore(tmp_path / "local")
    _seed(local, tmp_path, "bunnyton/debian", (), "BASE")
    local.save("bunnyton/debian", "trixie", tmp_path / "src-bunnyton_debian", ())
    ref = _seed(local, tmp_path, "bunnyton/lab", (), "LAB")
    client = RemoteRegistry(registry.base_url, cache=CredentialCache(tmp_path / "creds.json"))
    client.login("bunnyton", "pw-correct")
    client.push(local, "bunnyton/debian:trixie")
    client.push(local, ref, base="bunnyton/debian:trixie")
    dest = ImageStore(tmp_path / "dest")
    reader = RemoteRegistry(registry.base_url)
    reader.pull(ref, dest)
    assert dest.get(ref).base == "bunnyton/debian:trixie_v1"
    (tmp_path / "src-bunnyton_debian" / "marker.txt").write_text("BASE2", encoding="utf-8")
    local.save("bunnyton/debian", "trixie", tmp_path / "src-bunnyton_debian", ())
    client.push(local, "bunnyton/debian:trixie", force=True)            # base v2
    env = cli.build_env({"HASHPASS_HOME": str(tmp_path / "h")}, default_home=tmp_path)
    layer = cli.ensure_base_image(env, dest, pool=reader, for_ref=ref)
    assert layer == dest.get("bunnyton/debian:trixie_v2").layer
    assert (layer / "marker.txt").read_text(encoding="utf-8") == "BASE2"


@pytest.mark.tier2
def test_repull_updates_cached_base_without_downloading_a_second_base(registry, tmp_path):
    registry.users.add("bob", "pw-correct", role="admin")
    local = ImageStore(tmp_path / "local")
    special = _seed(local, tmp_path, "bob/base", (), "base1")
    default = _seed(local, tmp_path, "bob/default", (), "fallback")
    app = _seed(local, tmp_path, "bob/lab", (), "task")
    client = RemoteRegistry(registry.base_url, cache=CredentialCache(tmp_path / "creds"))
    client.login("bob", "pw-correct")
    client.push(local, special)
    client.push(local, default)
    client.push(local, app, base=special)
    dest = ImageStore(tmp_path / "dest")
    client.pull(app, dest)
    _seed(local, tmp_path, "bob/base", (), "base2")
    client.push(local, special, force=True)
    fetched = client.pull_many([app], dest, refresh=True, fallback_base=default)
    assert fetched == ["bob/base:1_v2"]
    assert dest.get(app).base == "bob/base:1_v2"
    assert not dest.exists(default)
    dest.prune_revisions([app])
    assert dest.list() == ["bob/base:1_v2", "bob/lab:1_v1"]


@pytest.mark.tier2
def test_failed_grader_keeps_previous_alias_and_retry_reclaims_its_revision(registry, tmp_path):
    client, ref = _push_seeded(registry, tmp_path, "app", "old")
    store = ImageStore(tmp_path / "dest")
    client.pull_many([ref], store)
    _push_seeded(registry, tmp_path, "app", "new")

    def failed(targets) -> None:
        assert targets[ref] == "app:1_v2"
        msg = "grader unavailable"
        raise OSError(msg)

    with pytest.raises(OSError, match="grader unavailable"):
        client.pull_many([ref], store, before_alias=failed)
    assert store.get(ref).version == "1_v1"
    assert store.exists("app:1_v1")
    client.pull_many([ref], store)
    store.prune_revisions([ref])
    assert store.list() == ["app:1_v2"]


@pytest.mark.tier2
def test_requested_revision_survives_newer_tag_download(registry, tmp_path):
    client, ref = _push_seeded(registry, tmp_path, "app", "old")
    store = ImageStore(tmp_path / "dest")
    client.pull_many([ref], store)
    client.pull("app:1_v1", store)
    _push_seeded(registry, tmp_path, "app", "new")
    client.pull_many([ref], store)
    store.prune_revisions([ref])
    assert store.list() == ["app:1_v1", "app:1_v2"]


@pytest.mark.tier2
def test_downloaded_row_replaces_previous_copy_only_with_its_course_grader(registry, tmp_path):
    from hashpass.taskdigest import task_digest  # noqa: PLC0415
    from hashpass.tui import PoolTUI, TaskRow  # noqa: PLC0415
    from tests.registry.test_push_commit import _Pool  # noqa: PLC0415
    from tests.test_tui import _env  # noqa: PLC0415

    pool = _Pool(registry, tmp_path)
    pool.push("bob/lab", "1", image="first", task="grader 1")
    app = PoolTUI(_env(tmp_path), pool.url, "bob", pool.tok["bob"])
    ref = "bob/lab:1"
    row = TaskRow(ref=ref, number=1, block="b", available=True,
                  digest=task_digest(registry.store.get(f"{ref}_v1").layer.parent / "task"))
    app._download_row(row)  # noqa: SLF001
    pool.push("bob/lab", "1", image="second", task="grader 2")
    with pytest.raises(ValueError, match="проверки"):
        app._download_row(row)  # noqa: SLF001  (catalog still names the previous grader)
    assert app.store.alias_of(ref) == f"{ref}_v1"
    row.digest = task_digest(registry.store.get(f"{ref}_v2").layer.parent / "task")
    app._download_row(row)  # noqa: SLF001
    assert row.state == "готово"
    assert app.store.list() == [f"{ref}_v2"]


@pytest.mark.tier2
def test_closure_updates_previous_default_alias_without_pulling_its_tag_twice(registry, tmp_path):
    registry.users.add("bob", "pw-correct", role="admin")
    local = ImageStore(tmp_path / "local")
    base = _seed(local, tmp_path, "bob/base", (), "base1")
    task = _seed(local, tmp_path, "bob/lab", (), "lab")
    client = RemoteRegistry(registry.base_url, cache=CredentialCache(tmp_path / "creds"))
    client.login("bob", "pw-correct")
    client.push(local, base)
    client.push(local, task, base=base)
    dest = ImageStore(tmp_path / "dest")
    client.pull_many([task, base], dest)
    _seed(local, tmp_path, "bob/base", (), "base2")
    client.push(local, base, force=True)
    assert client.pull_many([task], dest, fallback_base=base) == ["bob/base:1_v2"]
    assert dest.alias_of(base) == "bob/base:1_v2"
    dest.prune_revisions([task, base])
    assert dest.list() == ["bob/base:1_v2", "bob/lab:1_v1"]


@pytest.mark.tier2
def test_default_base_connection_failure_keeps_old_task_tag(registry, tmp_path, monkeypatch):
    client, ref = _push_seeded(registry, tmp_path, "app", "old")
    dest = ImageStore(tmp_path / "dest")
    client.pull_many([ref], dest)
    _push_seeded(registry, tmp_path, "app", "new")

    def disconnected(_ref) -> None:
        raise ConnectionError

    monkeypatch.setattr(client, "has_image", disconnected)
    with pytest.raises(ConnectionError):
        client.pull_many([ref], dest, fallback_base="base:1")
    assert dest.get(ref).version == "1_v1"


@pytest.mark.tier2
def test_course_switch_during_download_keeps_installed_alias(registry, tmp_path, monkeypatch):
    from hashpass.tui import PoolTUI, TaskRow  # noqa: PLC0415
    from tests.registry.test_push_commit import _Pool  # noqa: PLC0415
    from tests.test_tui import _env  # noqa: PLC0415

    pool = _Pool(registry, tmp_path)
    pool.push("bob/lab", "1", image="first", task="grader 1")
    app = PoolTUI(_env(tmp_path), pool.url, "bob", pool.tok["bob"])
    row = TaskRow(ref="bob/lab:1", number=1, block="b", available=True, digest="")
    app._download_row(row)  # noqa: SLF001
    pool.push("bob/lab", "1", image="new", task="grader 2")
    app._enqueue(row)  # noqa: SLF001

    def switch_course(_ref, _done, _total) -> None:
        from hashpass import my_courses  # noqa: PLC0415
        my_courses.choose(app.env.root, pool.url, "another/course")

    monkeypatch.setattr(app, "_on_layer", switch_course)
    with pytest.raises(RuntimeError, match="отменена"):
        app._download_row(row)  # noqa: SLF001
    assert app.store.alias_of(row.ref) == "bob/lab:1_v1"
