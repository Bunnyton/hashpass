"""Course completions survive a disconnect, course switches and grader updates."""
import time
import urllib.error

import pytest

from hashpass import cli, my_courses
from hashpass.architecture import target_arch
from hashpass.registry.remote import RemoteRegistry
from hashpass.registry.token import issue_token

pytestmark = pytest.mark.tier1


def test_replay_uses_earned_grader_and_original_identity(tmp_path, monkeypatch):
    env, url, ref = cli.Home(tmp_path / "home"), "http://offline-pool", "staff/task:1"
    course = "staff/z-course"
    grader = tmp_path / "grader"
    grader.mkdir()
    (grader / "check").write_text("first version")
    digest = cli.task_digest(grader)
    # The pool may choose its default course before the student explicitly selects one.
    monkeypatch.setattr(RemoteRegistry, "catalog", lambda client, **_kw: [
        {"ref": ref, "number": 1, "digest": digest, "available": True, "course": client.course or course}])
    monkeypatch.setattr(RemoteRegistry, "progress", lambda *_a, **_kw: {})
    monkeypatch.setattr(cli, "_fetch_pool_task", lambda _client, ref, *_a, **_kw: ref)
    monkeypatch.setattr(cli, "task_dir", lambda *_a: grader)
    delivered = []
    online = False

    def post(client, endpoint, payload, *, token) -> dict:
        if not online:
            msg = "offline"
            raise urllib.error.URLError(msg)
        delivered.append((client.base_url, endpoint, payload.copy(), token, client.architecture))
        return {"length": len(payload["entries"])} if endpoint == "/attempt" else {"status": "passed"}

    def run(_env, _ref, _io, *, on_complete, history, **_kwargs: object) -> int:
        history.append({"command": "pwd", "output": "/home/student"})
        on_complete(True, history)  # noqa: FBT003
        return 0

    monkeypatch.setattr(RemoteRegistry, "_post_json", post)
    monkeypatch.setattr(cli, "cmd_run", run)
    output = []
    io = cli.Io(read=lambda _p: "", write=output.append, clock=lambda: "")
    with target_arch("arm64"):
        assert cli._run_pool_task(env, url, "alice", "old-token", ref, io) == (0, True)  # noqa: SLF001
    (grader / "check").write_text("second version")
    second = "staff/a-course"
    my_courses.choose(env.root, url, second)
    with target_arch("amd64"):
        assert cli._run_pool_task(env, url, "alice", "old-token", ref, io) == (0, True)  # noqa: SLF001
    online = True
    cli._resync(env, url, "bob", "bob-token", io)  # noqa: SLF001
    cli._resync(env, "https://other-pool", "alice", "other-token", io)  # noqa: SLF001
    bob_token = issue_token(b"test-key", "bob", now=time.time())
    cli._resync(env, url, "alice", bob_token, io)  # noqa: SLF001
    assert delivered == []
    cli._resync(env, url, "alice", "new-token", io)  # noqa: SLF001
    assert [row[1] for row in delivered] == ["/attempt", "/submit"] * 2
    # The first accepted solution survives on the pool. Replay in solve order across courses.
    assert [row[2]["course"] for row in delivered] == [course, course, second, second]
    assert [row[4] for row in delivered] == ["arm64", "arm64", "amd64", "amd64"]
    for pool, _, body, token, _ in delivered:
        assert (pool, body["task_ref"], token) == (url, ref, "new-token")
    attempt, submit = [row[2] for row in delivered[:2]]
    assert attempt["entries"] == submit["history"]
    assert submit["session_id"] == attempt["session_id"]
    assert submit["digest"] == digest
    assert submit["passed"] is True
    cli._resync(env, url, "alice", "new-token", io)  # noqa: SLF001
    assert [row[1] for row in delivered] == ["/attempt", "/submit"] * 2
