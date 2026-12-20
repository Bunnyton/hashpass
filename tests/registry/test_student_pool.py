"""Student TUI menu + self-check: local-solved vs server-credited status, and push auto-attach."""
import json
import urllib.error
from http.client import IncompleteRead
from pathlib import Path

import pytest

from hashpass import cli
from hashpass.imagestore.store import ImageStore
from hashpass.registry.catalog import Catalog
from hashpass.registry.creds import CredentialCache
from hashpass.registry.remote import RemoteRegistry


def _env(tmp_path) -> cli.Home:
    return cli.build_env({"HASHPASS_HOME": str(tmp_path / "h")}, default_home=tmp_path)


@pytest.mark.tier1
def test_solved_store_roundtrip(tmp_path):
    env = _env(tmp_path)
    assert cli.load_solved(env) == {}
    cli.mark_solved(env, "lab:1")
    assert "lab:1" in cli.load_solved(env)
    assert "lab:1" in cli.load_solved(env)   # persisted across reads


@pytest.mark.tier1
def test_status_badge_and_menu_render():
    assert "зачтено" in cli._status_badge({"server": "passed"})            # noqa: SLF001
    assert "решено" in cli._status_badge({"server": None, "local": True})  # noqa: SLF001
    assert "не начато" in cli._status_badge({"server": None, "local": False})  # noqa: SLF001
    assert "недоступно" in cli._status_badge({"available": False, "server": "passed"})  # noqa: SLF001
    rows = [{"number": 1, "title": "Первое", "local": True, "server": None},
            {"number": 2, "title": "Второе", "local": False, "server": "passed"}]
    menu = cli._render_pool_menu(rows, "stud")   # noqa: SLF001
    assert "Первое" in menu
    assert "Второе" in menu
    assert "stud" in menu


@pytest.mark.tier1
def test_set_taskfile_path_roundtrip(tmp_path):
    store = ImageStore(tmp_path / "img")
    src = tmp_path / "src"
    src.mkdir()
    (src / "f").write_text("x", encoding="utf-8")
    store.save("u/lab", "1", src, ())
    assert store.get("u/lab:1").taskfile_path is None
    store.set_taskfile_path("u/lab:1", "/home/a/Taskfile")
    assert store.get("u/lab:1").taskfile_path == "/home/a/Taskfile"


class _FakeClient:
    def __init__(self) -> None:
        self.calls: list = []

    def push_attachment(self, name, version, filename, blob, *, taskfile=False, token=None, staging="") -> None:  # noqa: PLR0913, ARG002
        self.calls.append((name, version, filename, blob, taskfile))

    def push_source(self, name, version, blob, *, token=None, staging="") -> None:  # noqa: ARG002
        self.calls.append((name, version, "<source>", blob, False))


class _OldPoolClient(_FakeClient):
    """A pool without `/source` (before 2026-10-14): sources fall back to an attachment."""

    def push_source(self, name, version, blob, *, token=None, staging="") -> None:  # noqa: ARG002
        url = "/source"
        raise urllib.error.HTTPError(url, 404, "Not Found", None, None)


@pytest.mark.tier1
def test_attach_taskfile_uploads_when_present(tmp_path):
    env = _env(tmp_path)
    store = ImageStore(env.images)
    src = tmp_path / "src"
    src.mkdir()
    (src / "f").write_text("x", encoding="utf-8")
    store.save("u/lab", "1", src, ())
    tdir = tmp_path / "lab"
    (tdir / "hp").mkdir(parents=True)
    tf = tdir / "Taskfile"
    tf.write_text("stage one\n", encoding="utf-8")
    (tdir / "hp" / "check").write_text("#!/bin/sh\n", encoding="utf-8")
    (tdir / "about.md").write_text("Лабораторная: права.\n", encoding="utf-8")
    store.set_taskfile_path("u/lab:1", str(tf))
    client = _FakeClient()
    out: list[str] = []
    io = cli.Io(read=lambda _p: None, write=out.append, clock=lambda: "")
    cli._attach_taskfile(client, store, "u/lab:1", io)   # noqa: SLF001
    assert client.calls[0] == ("u/lab", "1", "Taskfile", b"stage one\n", True)
    name, version, _kind, blob, taskfile = next(c for c in client.calls if c[2] == "<source>")
    assert (name, version, taskfile) == ("u/lab", "1", False)   # the pool keeps them as files
    dest = tmp_path / "out"
    cli.unpack_task_source(blob, dest)
    assert (dest / "Taskfile").read_text(encoding="utf-8") == "stage one\n"
    assert (dest / "hp" / "check").exists()
    assert "прикреплён Taskfile" in "".join(out)
    assert "исходники задания" in "".join(out)
    assert ("u/lab", "1", "about.md", "Лабораторная: права.\n".encode(), False) in client.calls
    assert "описание" in "".join(out)


@pytest.mark.tier1
def test_unpack_task_source_refuses_paths_outside_dest(tmp_path):
    import io as _io  # noqa: PLC0415
    import tarfile  # noqa: PLC0415
    buf = _io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"evil"
        info = tarfile.TarInfo("../escape.txt")
        info.size = len(data)
        tar.addfile(info, _io.BytesIO(data))
    with pytest.raises(tarfile.TarError):
        cli.unpack_task_source(buf.getvalue(), tmp_path / "out")
    assert not (tmp_path / "escape.txt").exists()


@pytest.mark.tier2
def test_source_downloads_the_whole_task_or_falls_back_to_taskfile(registry, tmp_path):
    from hashpass.imagestore.store import ImageStore as _Store  # noqa: PLC0415
    src = tmp_path / "seed"
    src.mkdir()
    (src / "f").write_text("x", encoding="utf-8")
    _Store(registry.store.root).save("bob/lab", "1", src, ())
    _Store(registry.store.root).save("bob/old", "1", src, ())
    registry.users.add("bob", "pw-correct", role="author")
    registry.users.add("alice", "pw-correct", role="author")
    env = _env(tmp_path)
    bob = RemoteRegistry(registry.base_url, cache=CredentialCache(tmp_path / "bob-creds.json"))
    bob.login("bob", "pw-correct")
    tdir = tmp_path / "lab"
    tdir.mkdir()
    (tdir / "Taskfile").write_text("stage one\n", encoding="utf-8")
    bob.push_attachment("bob/lab", "1", "source.tar.gz", cli.pack_task_source(tdir))
    bob.push_attachment("bob/old", "1", "Taskfile", b"stage old\n", taskfile=True)
    RemoteRegistry(registry.base_url, cache=CredentialCache(env.creds)).login("alice", "pw-correct")
    out: list[str] = []
    io = cli.Io(read=lambda _p: None, write=out.append, clock=lambda: "")
    assert cli.cmd_source(env, "bob/lab:1", str(tmp_path / "got"), registry.base_url, io=io) == 0
    assert (tmp_path / "got" / "Taskfile").read_text(encoding="utf-8") == "stage one\n"
    assert cli.cmd_source(env, "bob/old:1", str(tmp_path / "old"), registry.base_url, io=io) == 0
    assert (tmp_path / "old" / "Taskfile").read_text(encoding="utf-8") == "stage old\n"
    assert "только Taskfile" in "".join(out)


@pytest.mark.tier1
def test_attach_taskfile_reports_absence(tmp_path):
    env = _env(tmp_path)
    store = ImageStore(env.images)
    src = tmp_path / "src"
    src.mkdir()
    (src / "f").write_text("x", encoding="utf-8")
    store.save("u/lab", "1", src, ())
    store.set_taskfile_path("u/lab:1", str(tmp_path / "gone" / "Taskfile"))
    client = _FakeClient()
    out: list[str] = []
    io = cli.Io(read=lambda _p: None, write=out.append, clock=lambda: "")
    cli._attach_taskfile(client, store, "u/lab:1", io)   # noqa: SLF001
    assert client.calls == []
    assert "исходники на пул не приложены" in "".join(out)


@pytest.mark.tier2
def test_pool_status_local_vs_server(registry, tmp_path):
    env = _env(tmp_path)
    c = RemoteRegistry(registry.base_url, cache=CredentialCache(env.creds))
    tok = c.register("stud", "pass123!", group="G")
    Catalog(registry.catalog_path).add_task("lab:1", "d1", hidden=False, auto=True)
    Catalog(registry.catalog_path).add_task("lab2:1", "d2", hidden=False, auto=True)
    cli.mark_solved(env, "lab:1")                          # solved locally only
    c.submit("lab2:1", "d2", passed=True, token=tok)       # credited on the server only
    rows = {r["number"]: r for r in cli.pool_status(env, registry.base_url, tok, "stud")}
    assert rows[1]["local"] is True and rows[1]["server"] is None
    assert rows[2]["local"] is False and rows[2]["server"] == "passed"


@pytest.mark.tier1
def test_run_from_menu_delegates_to_pool_run_which_chains_itself(tmp_path, monkeypatch):
    # The verdict + «следующее задание / в меню» prompt live in cmd_pool_run now; the text
    # menu must not add a second prompt loop of its own.
    env = _env(tmp_path)
    ran: list[str] = []
    monkeypatch.setattr(cli, "cmd_pool_run", lambda _env, arg, _io=None: ran.append(arg) or 0)
    io = cli.Io(read=lambda _p: pytest.fail("the menu must not prompt"), write=lambda _s: None,
                clock=lambda: "")
    cli._run_from_menu(env, "lab:1", io)   # noqa: SLF001  (the menu runs by ref)
    assert ran == ["lab:1"]


@pytest.mark.tier1
def test_menu_loop_rejects_bad_number_then_quits(tmp_path, monkeypatch):
    env = _env(tmp_path)
    monkeypatch.setattr(cli, "_require_pool_identity", lambda _e, _io: ("http://p", "stud"))
    monkeypatch.setattr(cli, "_pool_token", lambda _e, _u: "tok")
    monkeypatch.setattr(cli, "pull_new", lambda *_a, **_k: (0, 0))
    monkeypatch.setattr(cli, "pool_status",
                        lambda *_a, **_k: [{"number": 1, "title": "T", "local": False, "server": None}])
    ran: list[str] = []
    monkeypatch.setattr(cli, "cmd_pool_run", lambda *_a, **_k: ran.append("x") or 0)
    out: list[str] = []
    answers = iter(["7", "q"])   # 7 is not a listed number -> rejected, then quit
    io = cli.Io(read=lambda _p: next(answers), write=out.append, clock=lambda: "")
    assert cli.cmd_pool_home(env, io) == 0
    assert ran == []
    assert "нет такого номера" in "".join(out)


@pytest.mark.tier1
def test_attach_source_falls_back_to_an_attachment_on_an_old_pool(tmp_path):
    tdir = tmp_path / "lab"
    tdir.mkdir()
    (tdir / "Taskfile").write_text("stage one\n", encoding="utf-8")
    client = _OldPoolClient()
    out: list[str] = []
    cli._attach_source(client, "u/lab:1", tdir, cli.Io(read=lambda _p: None, write=out.append,   # noqa: SLF001
                                                         clock=lambda: ""))
    assert [c[2] for c in client.calls] == ["source.tar.gz"]


@pytest.mark.tier2
def test_lost_grade_acknowledgement_replays_one_solution(registry, tmp_path, monkeypatch):
    from hashpass.attempts import AttemptUploader, flush_outbox  # noqa: PLC0415

    client = RemoteRegistry(registry.base_url)
    token = client.register("stud", "pass123!", group="G")
    ref, digest = "lab:1", "earned"
    Catalog(registry.catalog_path).add_task(ref, digest, hidden=False, auto=True)
    outbox = tmp_path / "outbox"
    history = [{"command": "pwd", "output": "/home/stud"}]
    uploader = AttemptUploader(client, ref, history, token=token, outbox=outbox)
    post = client._post_json  # noqa: SLF001

    def lose_submit_reply(endpoint, payload, **kwargs: object) -> dict:
        answer = post(endpoint, payload, **kwargs)
        if endpoint == "/submit":
            msg = "connection dropped after the server accepted the grade"
            raise urllib.error.URLError(msg)
        return answer

    with monkeypatch.context() as scoped:
        scoped.setattr(client, "_post_json", lose_submit_reply)
        assert uploader.close("passed", result={"digest": digest, "history": history}) is None
    accepted = client.progress(token=token)["stud"][ref]
    assert accepted["status"] == "passed"
    assert flush_outbox(client, outbox, token) == 1
    assert flush_outbox(client, outbox, token) == 0
    assert client.progress(token=token)["stud"][ref] == accepted
    solution = client.solution(ref, token=token)
    assert solution["session_id"] == uploader.session_id
    assert [item["command"] for item in solution["entries"]] == ["pwd"]


@pytest.mark.tier2
def test_domain_change_replays_original_offline_grade(registry, tmp_path, monkeypatch):
    env = _env(tmp_path)
    client = RemoteRegistry(registry.base_url)
    token = client.register("stud", "pass123!", group="G")
    ref, digest = "lab:1", "earned"
    Catalog(registry.catalog_path).add_task(ref, digest, hidden=False, auto=True)
    old, new = "https://135.106.177.228:8080", "https://hashpass.pro"
    history = [{"command": "pwd", "output": "/home/stud"}]
    untouched = []
    for pool, user in ((old, "stud"), (old, "other"), ("other.example", "stud")):
        folder = cli._outbox_dir(env, pool, user) / "amd64" / "course-"  # noqa: SLF001
        attempt = cli.AttemptUploader(client, ref, history, token=token, outbox=folder)
        attempt.close("passed", result={"digest": digest, "history": history}, online=False)
        if pool == old and user == "stud":
            original_session = attempt.session_id
        else:
            untouched.append(next(folder.glob("*.json")))

    def loopback(url: str, **kwargs: str) -> RemoteRegistry:
        assert url == new
        return RemoteRegistry(registry.base_url, **kwargs)

    monkeypatch.setattr(cli, "RemoteRegistry", loopback)
    assert cli.replay_pending(env, "https://another.example", "stud", token) == 0
    assert cli.replay_pending(env, new, "stud", token) == 1
    assert client.progress(token=token)["stud"][ref]["status"] == "passed"
    assert client.solution(ref, token=token)["session_id"] == original_session
    assert cli.replay_pending(env, new, "stud", token) == 0
    assert set((env.root / "outbox").rglob("*.json")) == set(untouched)


@pytest.mark.tier2
@pytest.mark.parametrize("previous_scan", [False, True])
@pytest.mark.parametrize("disconnect", [urllib.error.URLError("disconnected"), IncompleteRead(b"")])
def test_login_recovers_only_original_recent_grades_and_retries(
        registry, tmp_path, monkeypatch, disconnect, previous_scan):
    monkeypatch.setattr(cli, "POOL_URL", registry.base_url)
    env = _env(tmp_path)
    pool = RemoteRegistry(registry.base_url)
    token = pool.register("stud", "pass123!", group="G")
    cutoff_ns = 1795208400000000000  # 21 November, midnight in Moscow
    catalog = Catalog(registry.catalog_path)

    def queue(user: str, ref: str, timestamp: int) -> Path:
        catalog.add_task(ref, "earned", hidden=False, auto=True)
        folder = cli._outbox_dir(env, "hashpass.pro:8080", user) / "amd64" / "course-"  # noqa: SLF001
        uploader = cli.AttemptUploader(pool, ref, [], token=token, outbox=folder)
        uploader.close("passed", result={"digest": "earned", "history": []}, online=False)
        path, = folder.glob(f"*-{uploader.session_id}.json")
        return path.rename(folder / f"{timestamp}-{uploader.session_id}.json")

    old = queue("stud", "older:1", cutoff_ns - 1)
    recent = queue("stud", "recent:1", cutoff_ns)
    other = queue("peer", "other:1", cutoff_ns)
    unlisted = queue("stud", "unlisted:1", cutoff_ns)
    accepted = queue("stud", "confirmed:1", cutoff_ns)
    assert cli.send_pending(pool, accepted, token)["status"] == "passed"
    saved_grade = pool.progress(token=token)["stud"]["confirmed:1"]
    duplicate = queue("stud", "confirmed:1", cutoff_ns)
    original = {
        "older:1": {"at": "2026-11-20T20:59:59Z"},
        "recent:1": {"at": "2026-11-20T21:00:00Z"},
        "confirmed:1": {"at": "2026-11-21T00:00:01+03:00"},
        "local-only:1": {"at": "2026-11-28T15:00:00Z"},
        "added-after-scan:1": {"at": "2026-11-28T15:00:00Z"},
    }
    (env.root / "solved.json").write_text(json.dumps(original))
    cli.save_solution(env.root, "local-only:1", {"ref": "local-only:1", "final": "passed"})
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: "pass123!")
    io = cli.Io(read=lambda prompt: "n" if "перезайти" in prompt else "stud",
                write=lambda _s: None, clock=lambda: "")
    if previous_scan:
        marker = cli._outbox_dir(env, registry.base_url, "stud") / "recovered-2026-11-21"  # noqa: SLF001
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    with monkeypatch.context() as offline:
        interrupted = []

        def disconnected(_self, ref: str, **_kwargs: object) -> None:
            interrupted.append(ref)
            raise disconnect
        offline.setattr(RemoteRegistry, "submit", disconnected)
        assert cli.cmd_pool_login(env, io=io) == 0
        assert interrupted == ["recent:1"]
        assert recent.exists()
    assert cli.cmd_pool_login(env, io=io) == 0
    assert not recent.exists()
    assert old.exists() and other.exists() and unlisted.exists()
    assert cli.load_solved(env) == original
    assert duplicate.exists()
    assert pool.progress(token=token)["stud"]["confirmed:1"] == saved_grade
    assert set(pool.progress(token=token)["stud"]) == {"recent:1", "confirmed:1"}
    assert pool.progress(token=token)["stud"]["recent:1"]["status"] == "passed"
    late = queue("stud", "added-after-scan:1", cutoff_ns + 1)
    assert cli.cmd_pool_login(env, io=io) == 0
    assert late.exists()
