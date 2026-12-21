"""Tier2: POST /recover and the client's one-time pass, on a live pool (design 2026-12-21)."""
import asyncio
import json
import re
import urllib.error
from http import HTTPStatus
from pathlib import Path

import pytest

from hashpass import cli
from hashpass.attempts import save_solution
from hashpass.registry.course_api import Enrollments
from hashpass.registry.remote import RemoteRegistry
from hashpass.tui import PoolTUI
from tests.registry.test_course_api import _course, _Courses
from tests.registry.test_course_api import pool as pool  # noqa: PLC0414  (fixture)
from tests.registry.test_submit import _publish
from tests.registry.test_tui_auth import _wait

SINCE = 1795208400            # 2026-11-21 00:00 Moscow
AT = SINCE + 3600             # an hour into the pool's gap
NOV23, NOV23_ISO = 1795420522, "2026-11-23T07:55:22Z"
SID = "c" * 32


def _e(cmd: str, out: str) -> dict:
    return {"command": cmd, "output": out, "ts": "t", "typing": 2.0, "pasted": False}


def _session(ref: str = "lab:1", sid: str = SID) -> dict:
    """Return a solution as the client keeps it under `solutions/`."""
    return {"ref": ref, "session_id": sid, "started": AT + 0.5, "updated": AT + 90, "final": "passed",
            "truncated": False, "entries": [_e("lss", "lss: not found\n"), _e("ls", "a b\n")]}


def _student(registry) -> RemoteRegistry:
    """Return a signed-in student's client (`sc.token` is their token)."""
    return RemoteRegistry(registry.base_url, token=RemoteRegistry(registry.base_url).register("stud", "pass123!", group="G"))


def _device(tmp_path: Path, marks: dict[str, str], sessions: dict[str, dict] | None = None) -> cli.Home:
    """Return a student's `~/.hashpass`: solved.json marks and saved solutions."""
    env = cli.Home(tmp_path / "home")
    env.root.mkdir(parents=True)
    (env.root / "solved.json").write_text(json.dumps({ref: {"at": at} for ref, at in marks.items()}), encoding="utf-8")
    for ref, session in (sessions or {}).items():
        save_solution(env.root, ref, session)
    return env


@pytest.fixture
def public_pool(registry, monkeypatch):
    """Both one-time passes belong to the public pool: let the test registry stand in for it."""
    monkeypatch.setattr(cli, "POOL_URL", registry.base_url)
    return registry


# -- the pool -----------------------------------------------------------------------------

@pytest.mark.tier2
def test_recover_credits_a_bare_mark_with_its_original_date(registry, tmp_path):
    _publish(registry, tmp_path)
    sc = _student(registry)
    assert sc.recover([{"ref": "lab:1", "at": AT}], token=sc.token) == {"lab:1": "restored"}
    rec = sc.progress(token=sc.token)["stud"]["lab:1"]
    assert (rec["status"], rec["ts"], rec["digest"]) == ("passed", "2026-11-20T22:00:00Z", "")
    assert str(rec["global_key"]).startswith("gkey{")
    assert rec["outside"] is True and rec["recovered"].endswith("Z")   # outside every course; stamped
    assert sc.solutions(token=sc.token) == {}                          # no session came with the mark
    # credited once: a second proof changes nothing
    assert sc.recover([{"ref": "lab:1", "at": AT}], token=sc.token) == {"lab:1": "passed"}
    assert sc.progress(token=sc.token)["stud"]["lab:1"] == rec


@pytest.mark.tier2
def test_recover_keeps_the_session_as_the_solution(registry, tmp_path):
    _publish(registry, tmp_path)
    sc = _student(registry)
    session = _session()
    proof = {"ref": "lab:1", "at": session["updated"], "session_id": SID, "session": session}
    assert sc.recover([proof], token=sc.token) == {"lab:1": "restored"}
    assert sc.solutions(token=sc.token) == {"lab:1": {"session_id": SID, "at": AT + 90}}
    sol = sc.solution("lab:1", token=sc.token)
    assert (sol["final"], sol["started"]) == ("passed", AT + 0.5)
    assert [(e["command"], e["output"]) for e in sol["entries"]] == [("lss", "lss: not found\n"), ("ls", "a b\n")]
    assert [h["command"] for h in sc.progress(token=sc.token)["stud"]["lab:1"]["history"]] == ["lss", "ls"]
    # the first solution stays: a later session of the same task is not kept over it
    later = _session(sid="d" * 32) | {"entries": [_e("echo other", "")]}
    assert sc.recover([proof | {"session": later}], token=sc.token) == {"lab:1": "passed"}
    assert sc.solution("lab:1", token=sc.token)["session_id"] == SID


@pytest.mark.tier2
def test_recover_skips_old_unknown_and_malformed_proofs(registry, tmp_path):
    _publish(registry, tmp_path)
    sc = _student(registry)
    tok = sc.token
    assert sc.recover([{"ref": "lab:1", "at": SINCE - 1}], token=tok) == {"lab:1": "old"}
    assert sc.recover([{"ref": "nope:1", "at": AT}], token=tok) == {"nope:1": "unknown"}
    assert sc.recover([{"ref": "lab:1", "at": "soon"}], token=tok) == {"lab:1": "bad"}
    assert sc.recover([{"at": AT}, "x"], token=tok) == {"": "bad"}
    assert sc.progress(token=tok)["stud"] == {}


@pytest.mark.tier2
def test_recover_needs_a_login(registry, tmp_path):
    _publish(registry, tmp_path)
    sc = RemoteRegistry(registry.base_url)
    with pytest.raises(urllib.error.HTTPError) as err:
        sc.recover([{"ref": "lab:1", "at": AT}], token="")
    assert err.value.code == HTTPStatus.UNAUTHORIZED


@pytest.mark.tier2
def test_recover_replaces_a_failed_verdict(registry, tmp_path):
    _publish(registry, tmp_path)
    sc = _student(registry)
    assert sc.submit("lab:1", "not-the-digest", passed=True, token=sc.token)["status"] == "failed"
    assert sc.recover([{"ref": "lab:1", "at": AT}], token=sc.token) == {"lab:1": "restored"}
    assert sc.progress(token=sc.token)["stud"]["lab:1"]["status"] == "passed"


@pytest.mark.tier2
def test_a_session_of_another_task_or_with_a_bad_id_is_not_kept(registry, tmp_path):
    _publish(registry, tmp_path)
    sc = _student(registry)
    tok = sc.token
    assert sc.recover([{"ref": "lab:1", "at": AT, "session": _session(ref="lab:9")}], token=tok) == {"lab:1": "restored"}
    assert sc.recover([{"ref": "lab:1", "at": AT, "session": _session(sid="../x")}], token=tok) == {"lab:1": "passed"}
    assert sc.solutions(token=tok) == {}           # credited all the same; nothing false is kept


@pytest.mark.tier2
def test_recover_records_the_course_the_student_works_in(pool: _Courses):
    path = _course(pool)                           # bob/linux, public: kid may play it
    block = pool.call("POST", f"{path}/blocks", "bob", {"name": "Git"})[1]["id"]
    pool.call("POST", f"{path}/tasks", "bob", {"repo": "bob/git-init", "tag": "1", "block_id": block})
    pool.call("POST", "/courses", "bob", {"name": "second"})
    pool.call("POST", "/courses/bob/second/tasks", "bob", {"repo": "bob/git-init", "tag": "1"})
    pool.call("POST", "/courses/bob/second/join", "kid", {})
    tok = pool.tok["kid"]
    assert RemoteRegistry(pool.url, token=tok).recover([{"ref": "bob/git-init:1", "at": AT}], token=tok) == {
        "bob/git-init:1": "restored"}
    rec = RemoteRegistry(pool.url, token=tok).progress(token=tok)["kid"]["bob/git-init:1"]
    assert (rec["status"], rec["course"]) == ("passed", "bob/second")   # the course kid is in, not the first one
    assert "outside" not in rec and "n" not in rec                      # the solved version is unknown
    enrolled = Enrollments(Path(pool.r.store.root) / ".enrollments").of("kid")
    assert set(enrolled) == {pool.call("GET", "/courses/bob/second", "bob")[1]["id"]}   # enrolled, as a submit does


# -- the client ----------------------------------------------------------------------------

@pytest.mark.tier2
@pytest.mark.usefixtures("public_pool")
def test_client_restores_what_the_device_proved(registry, tmp_path):
    _publish(registry, tmp_path)
    sc = _student(registry)
    env = _device(tmp_path, {"lab:1": NOV23_ISO, "ns/gone:1": NOV23_ISO, "ns/old:1": "2026-11-05T21:07:28Z"},
                  {"lab:1": _session()})
    assert cli.restore_progress(env, registry.base_url, "stud", sc.token) == 1
    mine = sc.progress(token=sc.token)["stud"]
    assert (mine["lab:1"]["status"], mine["lab:1"]["ts"]) == ("passed", NOV23_ISO)   # solved on the 23rd, as the device says
    assert set(sc.solutions(token=sc.token)) == {"lab:1"}
    assert "ns/gone:1" not in mine and "ns/old:1" not in mine
    assert cli.restore_progress(env, registry.base_url, "stud", sc.token) == 0        # once per account on the device


@pytest.mark.tier2
@pytest.mark.usefixtures("public_pool")
def test_restore_runs_only_for_the_tokens_own_account(registry, tmp_path):
    _publish(registry, tmp_path)
    sc = _student(registry)
    env = _device(tmp_path, {"lab:1": NOV23_ISO})
    assert cli.restore_progress(env, registry.base_url, "someone-else", sc.token) == 0
    assert sc.progress(token=sc.token)["stud"] == {}
    assert not (env.root / "recovered.json").exists()


@pytest.mark.tier2
def test_the_pass_belongs_to_the_public_pool_only(registry, tmp_path):
    """A local pool keeps a record of its own: nothing is asked of it, and no mark is left behind."""
    _publish(registry, tmp_path)
    sc = _student(registry)
    env = _device(tmp_path, {"lab:1": NOV23_ISO})
    assert cli.restore_progress(env, registry.base_url, "stud", sc.token) == 0
    assert sc.progress(token=sc.token)["stud"] == {}
    assert not (env.root / "recovered.json").exists()


@pytest.mark.tier2
@pytest.mark.usefixtures("public_pool")
def test_text_menu_reports_the_restored_credits(registry, tmp_path):
    _publish(registry, tmp_path)
    sc = _student(registry)
    env = _device(tmp_path, {"lab:1": NOV23_ISO})
    out: list[str] = []
    io = cli.Io(read=lambda _p: "", write=out.append, clock=lambda: "")
    rows = cli.pool_status(env, registry.base_url, sc.token, "stud", io)
    assert "восстановлено зачётов: 1" in "".join(out)
    assert next(r for r in rows if r["ref"] == "lab:1")["server"] == "passed"


@pytest.mark.tier2
@pytest.mark.parametrize("login", [cli.cmd_pool_login, cli.cmd_login])   # `hashpass login` and the engine's
@pytest.mark.usefixtures("public_pool")
def test_login_command_restores_right_after_signing_in(registry, tmp_path, monkeypatch, login):
    _publish(registry, tmp_path)
    user = login.__name__
    registry.users.add(user, "pass123!", role="student")
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: "pass123!")
    env = _device(tmp_path / user, {"lab:1": NOV23_ISO})
    out: list[str] = []
    io = cli.Io(read=lambda _p: user, write=out.append, clock=lambda: "")
    assert login(env, registry.base_url, io) == 0
    said = re.sub(r"\x1b\[[0-9;]*m", "", "".join(out))       # the colors off: words only
    assert f"✓ вход выполнен: {user}" in said and "восстановлено зачётов: 1" in said
    tok = cli._pool_token(env, registry.base_url)  # noqa: SLF001
    assert RemoteRegistry(registry.base_url, token=tok).progress(token=tok)[user]["lab:1"]["status"] == "passed"


@pytest.mark.tier2
@pytest.mark.usefixtures("public_pool")
def test_tui_restores_at_sign_in_and_says_how_many(registry, tmp_path):
    _publish(registry, tmp_path)
    sc = _student(registry)
    env = _device(tmp_path, {"lab:1": NOV23_ISO})
    marked = env.root / "recovered.json"

    async def drive() -> None:
        app = PoolTUI(env, registry.base_url, "stud", sc.token)
        async with app.run_test(size=(100, 40)) as pilot:
            await _wait(pilot, marked.is_file)
            await _wait(pilot, lambda: any("Восстановлено зачётов: 1" in n.message for n in app._notifications))  # noqa: SLF001
            assert sc.progress(token=sc.token)["stud"]["lab:1"]["status"] == "passed"
            await _wait(pilot, lambda: any(row.ref == "lab:1" and row.server == "passed" for row in app.rows))
    asyncio.run(drive())
