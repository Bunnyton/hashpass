"""A previously opened course remains usable when its pool goes away."""
import urllib.error
from http import HTTPStatus

import pytest

from hashpass import cli, my_courses
from hashpass.imagestore.store import ImageStore
from hashpass.registry.remote import RemoteRegistry
from hashpass.taskdigest import task_digest


@pytest.fixture
def cached(tmp_path, monkeypatch):
    env = cli.Home(tmp_path)
    url = "https://school.example"
    my_courses.choose(env.root, url, "owner/linux")
    store = ImageStore(env.images)
    layer = tmp_path / "layer"
    layer.mkdir()
    store.save("owner/task", "1_v2", layer, ())
    store.set_alias("owner/task:1", "owner/task:1_v2")
    store.save(*cli.base_ref().split(":"), layer, ())
    task = cli.task_dir("owner/task:1", store)
    task.mkdir()
    (task / "task-meta.json").write_text("{}")
    rows = [{"ref": "owner/task:1", "number": 4, "n": 2, "digest": task_digest(task)}]
    monkeypatch.setattr(RemoteRegistry, "catalog", lambda *_a, **_kw: rows)
    monkeypatch.setattr(RemoteRegistry, "progress", lambda *_a, **_kw: {})
    monkeypatch.setattr(cli, "_require_pool_identity", lambda *_: (url, "kid"))
    monkeypatch.setattr(cli, "_pool_token", lambda *_: "token")
    assert cli.pool_status(env, url, "token", "kid")[0]["number"] == rows[0]["number"]
    return env, url


def disconnected(*_args: object, **_kwargs: object) -> None:
    msg = "network unreachable"
    raise urllib.error.URLError(msg)


@pytest.mark.tier1
def test_disconnected_run_by_number_uses_cached_course_and_exact_local_revision(cached, monkeypatch):
    env, url = cached
    monkeypatch.setattr(RemoteRegistry, "catalog", disconnected)
    monkeypatch.setattr(RemoteRegistry, "pull_many", lambda *_a, **_kw: pytest.fail("network download"))
    runs = []
    monkeypatch.setattr(cli, "cmd_run", lambda _env, ref, _io, **kw: runs.append((ref, kw["pool"])) or 0)
    assert cli.cmd_pool_run(env, "4") == 0
    assert runs == [("owner/task:1_v2", None)]
    assert cli.pool_status(env, url, "token", "kid")[0]["ref"] == "owner/task:1"


@pytest.mark.tier1
def test_cached_course_is_scoped_and_denial_invalidates_it(cached, monkeypatch):
    env, url = cached
    monkeypatch.setattr(RemoteRegistry, "catalog", disconnected)
    with pytest.raises((RuntimeError, urllib.error.URLError)):
        cli.pool_status(env, url, "other-token", "someone-else")
    my_courses.choose(env.root, url, "owner/other")
    with pytest.raises((RuntimeError, urllib.error.URLError)):
        cli.pool_status(env, url, "token", "kid")
    my_courses.choose(env.root, url, "owner/linux")

    def revoked(*_args: object, **_kw: object) -> None:
        raise urllib.error.HTTPError(url, HTTPStatus.FORBIDDEN, "access revoked", {}, None)
    monkeypatch.setattr(RemoteRegistry, "catalog", revoked)
    with pytest.raises(urllib.error.HTTPError):
        cli.pool_status(env, url, "token", "kid")
    monkeypatch.setattr(RemoteRegistry, "catalog", disconnected)
    with pytest.raises((RuntimeError, urllib.error.URLError)):
        cli.pool_status(env, url, "token", "kid")


@pytest.mark.tier1
def test_lost_download_keeps_the_previous_authorized_revision(cached, monkeypatch):
    env, _url = cached
    monkeypatch.setattr(RemoteRegistry, "catalog", lambda *_a, **_kw: [
        {"ref": "owner/task:1", "number": 4, "n": 3, "digest": "new-grader"}])
    monkeypatch.setattr(RemoteRegistry, "pull_many", disconnected)
    runs = []
    monkeypatch.setattr(cli, "cmd_run", lambda _env, ref, _io, **kw: runs.append((ref, kw["pool"])) or 0)
    assert cli.cmd_pool_run(env, "4") == 0
    assert runs == [("owner/task:1_v2", None)]


@pytest.mark.tier1
def test_expired_login_can_open_only_its_previously_cached_course_offline(cached, monkeypatch):
    from hashpass.registry.creds import CredentialCache  # noqa: PLC0415
    from hashpass.registry.token import issue_token  # noqa: PLC0415

    env, url = cached
    cli.save_pool(env, url, "kid")
    token = issue_token(b"test", "kid", now=0, ttl=10)
    CredentialCache(env.creds).save(url, token, 10)
    monkeypatch.setattr(cli, "_pool_token", lambda *_: None)
    assert cli._student_token(env, url) == token  # noqa: SLF001
    my_courses.choose(env.root, url, "owner/unknown")
    assert cli._student_token(env, url) is None  # noqa: SLF001


@pytest.mark.tier1
def test_offline_completion_replays_on_catalog_refresh(cached, monkeypatch):
    env, url = cached
    catalog = RemoteRegistry.catalog
    monkeypatch.setattr(RemoteRegistry, "catalog", disconnected)
    delivered = []

    def post(_client, endpoint, body, *, token) -> dict:
        delivered.append((endpoint, body, token))
        return {"length": len(body.get("entries", [])), "status": "passed"}

    def solve(_env, _ref, _io, *, history, on_complete, **_kw: object) -> int:
        history.append({"command": "pwd", "output": "/home/kid"})
        on_complete(True, history)  # noqa: FBT003
        return 0

    monkeypatch.setattr(RemoteRegistry, "_post_json", post)
    monkeypatch.setattr(cli, "cmd_run", solve)
    assert cli.cmd_pool_run(env, "4") == 0
    assert not delivered
    monkeypatch.setattr(RemoteRegistry, "catalog", catalog)
    cli.pool_status(env, url, "new-token", "kid")
    assert [row[0] for row in delivered] == ["/attempt", "/submit"]
    assert delivered[-1][1]["course"] == "owner/linux"
    assert delivered[-1][1]["digest"] == task_digest(cli.task_dir("owner/task:1_v2", ImageStore(env.images)))
