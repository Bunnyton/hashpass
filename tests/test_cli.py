import base64
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from hashengine import cli as engine_cli
from hashpass import cli, student_cli
from hashpass.imagestore.store import ImageStore
from hashpass.progress import current_stage, mark_passed_local, new_progress
from hashpass.recipe.model import Recipe
from hashpass.recipe.parse import parse_recipe
from hashpass.taskrun import FeedResult

_FAKE_RUN_EXIT = 7


@pytest.mark.tier1
def test_rebase_paths_resolves_relative_to_taskfile_dir():
    r = parse_recipe("image t:1\ncopy welcome.txt /opt/w\nhidden hp\nreadme README.md\nrun echo hi\n")
    out = cli._rebase_paths(r, Path("/task/dir"))  # noqa: SLF001
    assert [s.src for s in out.steps if hasattr(s, "src")] == ["/task/dir/welcome.txt"]
    assert out.hidden == "/task/dir/hp"
    assert out.readme == "/task/dir/README.md"
    assert cli._rebase_paths(replace(r, hidden="/abs/hp"), Path("/task/dir")).hidden == "/abs/hp"  # noqa: SLF001


@pytest.mark.tier1
def test_strip_terminal_cleans_ansi_and_cr():
    raw = "\x1b[32mERROR\x1b[0m one\r\nok\r\n\x1b[1mtwo\x1b[0m"
    assert cli._strip_terminal(raw) == "ERROR one\nok\ntwo"  # noqa: SLF001


@pytest.mark.tier1
def test_strip_terminal_drops_charset_escapes_and_lone_cr():
    # A REAL fish output fragment: charset-designation `ESC ( B` around colors, and `\r3\r\n`
    # (cursor-return + CRLF). Both used to leak -- `(B` garbage and a spurious leading newline --
    # and broke strict output grading. Cleaned it is exactly "3\n".
    raw = "\x1b[30m\x1b(B\x1b[m\r3\r\n"
    assert cli._strip_terminal(raw) == "3\n"  # noqa: SLF001


@pytest.mark.tier1
def test_extract_output_isolates_stdout_via_osc133():
    # fish wraps a command's output in OSC 133 ;C (output starts) .. ;D (done); extraction returns
    # just that stdout -- prompt + echoed command excluded -- so output grading is strict. This
    # sample mirrors real fish 4.x: `;C;cmdline_url=...`, a title OSC, `\x1b(B`, and `\r3\r\n`.
    d = ("\x1b]133;A;special_key=1\x07\x1b[94m~ \x1b[92m❯ \x1b(B\x1b[mgrep -c ERROR f\r\n"
         "\x1b]133;C;cmdline_url=grep\x07\x1b[?2004l\x1b]0;grep ~\x07"
         "\x1b[30m\x1b(B\x1b[m\r3\r\n\x1b]133;D;0\x07~ ❯ ")
    assert cli._extract_output(d) == "3\n"  # noqa: SLF001
    assert cli._extract_output("plain out\n") == "plain out\n"  # no marks -> cleaned whole  # noqa: SLF001


@pytest.mark.tier1
def test_parse_cmd_request_decodes_command_and_cleans_output():
    cmd = base64.b64encode("grep ERROR log".encode()).decode()
    out = base64.b64encode("\x1b[31mERROR here\x1b[0m\r\n".encode()).decode()
    command, output, typing, _rc = cli._parse_cmd_request(f"cmd {cmd} {out}")  # noqa: SLF001
    assert command == "grep ERROR log"
    assert "ERROR here" in output
    assert "\x1b" not in output                                # ANSI stripped for matching
    assert typing is None
    assert cli._parse_cmd_request(f"cmd {cmd}") == ("grep ERROR log", "", None, None)  # noqa: SLF001
    assert cli._parse_cmd_request(f"cmd {cmd} {out} 0.75")[2] == 0.75  # noqa: SLF001, PLR2004


@pytest.mark.tier1
def test_resolve_root_prefers_env_then_default_home(tmp_path):
    assert cli.resolve_root({"HASHPASS_HOME": "/x/y"},
                            default_home=tmp_path) == __import__("pathlib").Path("/x/y")
    assert cli.resolve_root({}, default_home=tmp_path) == tmp_path / ".hashpass"


@pytest.mark.tier1
def test_home_sub_paths():
    h = cli.Home(Path("/home/u/.hashpass"))
    assert h.images == Path("/home/u/.hashpass/images")
    assert h.base_tar == Path("/home/u/.hashpass/base/rootfs.tar")
    assert h.creds == Path("/home/u/.hashpass/creds.json")
    assert h.work == Path("/home/u/.hashpass/work")


@pytest.mark.tier1
def test_build_env_creates_images_dir(tmp_path):
    env = cli.build_env({"HASHPASS_HOME": str(tmp_path / "home")}, default_home=tmp_path)
    assert env.images.is_dir()


@pytest.mark.tier1
def test_ensure_base_tar_returns_existing(tmp_path):
    dest = tmp_path / "rootfs.tar"
    dest.write_text("x", encoding="utf-8")
    assert cli.ensure_base_tar(dest) == dest       # present -> returned, no build


@pytest.mark.tier1
def test_ensure_base_tar_missing_raises_with_hint(tmp_path):
    dest = tmp_path / "base" / "rootfs.tar"
    with pytest.raises(RuntimeError, match="базовый rootfs не найден"):
        cli.ensure_base_tar(dest)                  # absent -> clear error (hashpass never builds it)


def _seed_image(store: ImageStore, tmp_path, name: str, *, task: bool = False) -> None:
    src = tmp_path / f"src-{name}"
    src.mkdir(exist_ok=True)
    (src / "f").write_text("x", encoding="utf-8")
    store.save(name, "1", src, ())
    if task:
        (store.get(f"{name}:1").layer.parent / "task").mkdir()


@pytest.mark.tier1
def test_format_image_rows_empty_is_header_only():
    assert cli.format_image_rows([]) == "Образ  Тип\n"


@pytest.mark.tier1
def test_format_image_rows_aligns_columns():
    out = cli.format_image_rows([("log-archive:1", "task"), ("base:latest", "image")]).splitlines()
    assert out[0].startswith("Образ")
    assert out[1] == "log-archive:1" + "  " + "задание"   # kind shown in Russian
    assert out[2] == "base:latest".ljust(len("log-archive:1")) + "  " + "образ"
    assert out[1].index("задание") == out[2].index("образ")   # columns aligned


@pytest.mark.tier1
def test_kind_detects_task_vs_image(tmp_path):
    store = ImageStore(tmp_path / "images")
    _seed_image(store, tmp_path, "base")
    _seed_image(store, tmp_path, "lab", task=True)
    assert cli._kind(store, "lab:1") == "task"  # noqa: SLF001
    assert cli._kind(store, "base:1") == "image"  # noqa: SLF001


@pytest.mark.tier1
def test_cmd_images_prints_table(tmp_path, capsys):
    env = cli.build_env({"HASHPASS_HOME": str(tmp_path / "home")}, default_home=tmp_path)
    store = ImageStore(env.images)
    _seed_image(store, tmp_path, "base")
    _seed_image(store, tmp_path, "lab", task=True)
    assert cli.cmd_images(env) == 0
    out = capsys.readouterr().out
    assert out == f"linux/{cli.native_arch()}\n" + cli.format_image_rows([("base:1", "image"), ("lab:1", "task")])


@pytest.mark.tier1
@pytest.mark.parametrize(
    ("text", "expected"),
    [("1", 0), ("3", 2), ("  2 ", 1), ("0", None), ("4", None),
     ("", None), (None, None), ("x", None)],
)
def test_select_index(text, expected):
    assert cli.select_index(text, 3) == expected


class _FakeSession:
    """A container-free stand-in for TaskSession: real progress, scripted outcomes, a sink."""

    def __init__(self, task_id: str, n_stages: int, script: dict, sink) -> None:
        self.task_id = task_id
        self.progress = new_progress(task_id, n_stages)
        self._script = script            # command -> "advance" | ("hint", text)
        self._sink = sink
        self.entered = 0

    def enter(self) -> list:
        self.entered += 1
        self._sink("<hello>\n")
        return []

    def feed(self, command: str, *, ts: str) -> FeedResult:  # noqa: ARG002
        stage = current_stage(self.progress)
        outcome = self._script.get(command)
        if outcome == "advance":
            mark_passed_local(self.progress, stage)
            return FeedResult(advanced=True, stage=stage, local_key=f"key{stage}")
        if isinstance(outcome, tuple):
            self._sink(outcome[1] + "\n")   # the real Renderer types the hint here
            return FeedResult(advanced=False, stage=stage, local_key=None, hint=outcome[1])
        return FeedResult(advanced=False, stage=stage, local_key=None)


@pytest.mark.tier1
def test_interact_solves_with_hint_and_completion():
    writes, sinks, prompts = [], [], []
    session = _FakeSession("demo", 2,
                           {"solve0": "advance", "solve1": "advance", "bad": ("hint", "try grep")},
                           sinks.append)
    lines = iter(["bad", "solve0", "solve1"])
    cli.interact(session, read=lambda p: prompts.append(p) or next(lines),
                 write=writes.append, clock=lambda: "2026-01-01T00:00:00")
    assert session.entered == 1
    assert prompts == ["hashpass:demo [stage 1/2]$ ",
                       "hashpass:demo [stage 1/2]$ ",
                       "hashpass:demo [stage 2/2]$ "]
    assert "<hello>\n" in sinks
    assert "try grep\n" in sinks                       # hint reached the sink, not double-printed
    assert writes == []                                # no forced pass/complete phrase; progress shows in the prompt


@pytest.mark.tier1
@pytest.mark.parametrize("stopper", ["exit", None])
def test_interact_stops_on_stop_word_and_eof(stopper):
    writes = []
    session = _FakeSession("t", 1, {}, lambda _s: None)
    cli.interact(session, read=lambda _p: stopper, write=writes.append, clock=lambda: "t")
    assert session.entered == 1
    assert writes == []


@pytest.mark.tier1
def test_cmd_run_unknown_ref_reports_and_exits_1(tmp_path):
    env = cli.build_env({"HASHPASS_HOME": str(tmp_path / "home")}, default_home=tmp_path)
    out = []
    io = cli.Io(read=lambda _p: None, write=out.append, clock=lambda: "t")
    assert cli.cmd_run(env, "ghost:1", io) == 1
    assert out == ["нет такого образа: ghost:1\n"]


@pytest.mark.tier1
def test_engine_parser_args():
    from hashpass import student_cli  # noqa: PLC0415
    p = student_cli.build_parser()
    assert p.parse_args(["build", "T"]).taskfile == "T"
    assert p.parse_args(["build", "T", "-t", "n:1"]).tag == "n:1"
    assert p.parse_args(["build", "T"]).tag is None
    assert p.parse_args(["images"]).command == "images"
    assert p.parse_args(["login", "http://h"]).registry == "http://h"
    assert p.parse_args(["login"]).registry is None      # registry optional (uses the saved one)
    assert p.parse_args(["remote"]).command == "remote"
    assert p.parse_args(["pull", "x:1"]).ref == "x:1"
    a = p.parse_args(["push", "x:1", "http://h"])
    assert (a.ref, a.registry) == ("x:1", "http://h")
    assert p.parse_args(["push", "x:1"]).registry is None
    serve_port = 9000
    s = p.parse_args(["serve", "--host", "0.0.0.0", "--port", str(serve_port)])  # noqa: S104
    assert (s.host, s.port) == ("0.0.0.0", serve_port)  # noqa: S104
    assert p.parse_args(["serve"]).host is None    # defaults resolved in cmd_serve
    assert p.parse_args(["serve", "--reset-admin"]).reset_admin is True
    assert p.parse_args([]).command is None


@pytest.mark.tier1
def test_student_parser_args():
    p = student_cli.build_parser()
    assert p.parse_args(["run", "3"]).task == "3"
    assert p.parse_args(["run", "lab:1"]).task == "lab:1"
    assert p.parse_args(["register", "--pool", "http://p"]).pool == "http://p"
    assert p.parse_args(["login"]).pool is None
    assert p.parse_args(["pull"]).command == "pull"
    assert p.parse_args([]).command is None


@pytest.mark.tier1
def test_main_images_dispatch(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setenv("HASHPASS_HOME", str(home))
    store = ImageStore(home / "images")
    _seed_image(store, tmp_path, "base")
    _seed_image(store, tmp_path, "lab", task=True)
    assert engine_cli.main(["images"]) == 0
    assert capsys.readouterr().out == f"linux/{cli.native_arch()}\n" + cli.format_image_rows([("base:1", "image"), ("lab:1", "task")])


@pytest.mark.tier1
def test_task_mode_empty_message(tmp_path, capsys):
    env = cli.build_env({"HASHPASS_HOME": str(tmp_path / "home")}, default_home=tmp_path)
    assert cli.task_mode(env) == 0
    assert "заданий пока нет" in capsys.readouterr().out


@pytest.mark.tier1
def test_task_mode_lists_and_dispatches_pick(tmp_path, monkeypatch):
    home = tmp_path / "home"
    store = ImageStore(home / "images")
    _seed_image(store, tmp_path, "alpha", task=True)
    _seed_image(store, tmp_path, "beta", task=True)
    env = cli.build_env({"HASHPASS_HOME": str(home)}, default_home=tmp_path)
    chosen = {}

    def fake_run(_env, ref, _io) -> int:
        chosen["ref"] = ref
        return _FAKE_RUN_EXIT

    monkeypatch.setattr(cli, "cmd_run", fake_run)
    listed = []
    io = cli.Io(read=lambda _p: "2", write=listed.append, clock=lambda: "t")
    assert cli.task_mode(env, io) == _FAKE_RUN_EXIT
    assert chosen["ref"] == "beta:1"                 # #2 of sorted [alpha, beta]
    assert listed == ["1. alpha:1\n", "2. beta:1\n"]


@pytest.mark.tier1
def test_main_reports_user_error_without_traceback(tmp_path, monkeypatch, capsys):
    # a missing/broken Taskfile must exit 1 with a clean message, never a traceback.
    monkeypatch.setenv("HASHPASS_HOME", str(tmp_path / "home"))
    assert engine_cli.main(["build", str(tmp_path / "nope.Taskfile")]) == 1
    assert "hashpass: " in capsys.readouterr().err        # one binary now (spec 2026-10-23 §1)


@pytest.mark.tier1
def test_run_image_ensures_base_image(tmp_path, monkeypatch):
    # `run` must ensure the base IMAGE too (a pull transfers layers, not the base).
    home = tmp_path / "home"
    store = ImageStore(home / "images")
    _seed_image(store, tmp_path, "pulled")
    env = cli.build_env({"HASHPASS_HOME": str(home)}, default_home=tmp_path)
    seen = {}
    monkeypatch.setattr(cli, "ensure_base_image",
                        lambda _e, _s, **_k: seen.setdefault("ensured", True) or tmp_path)
    empty_upper = tmp_path / "empty-upper"
    empty_upper.mkdir()
    monkeypatch.setattr(cli, "run_image",
                        lambda *_a, **_k: SimpleNamespace(rootfs=tmp_path, rootfs_upper=empty_upper,
                                                          teardown=lambda: None))
    monkeypatch.setattr(cli.subprocess, "run", lambda *_a, **_k: None)
    io = cli.Io(read=lambda _p: None, write=lambda _s: None, clock=lambda: "t")
    assert cli._run_image(env, "pulled:1", store, io) == 0  # noqa: SLF001
    assert seen["ensured"]


@pytest.mark.tier1
def test_resolve_ref(tmp_path):
    named = Recipe("foo", "2", (), ())
    unnamed = Recipe("", "latest", (), ())
    tf = tmp_path / "myproj" / "Taskfile"
    tf.parent.mkdir(parents=True)
    tf.write_text("run echo hi\n", encoding="utf-8")
    assert cli.resolve_ref(named, "bar:3", tf) == ("bar", "3")           # -t wins
    assert cli.resolve_ref(named, "bar", tf) == ("bar", "latest")        # -t, default version
    assert cli.resolve_ref(named, None, tf) == ("foo", "2")              # recipe's own image name
    assert cli.resolve_ref(unnamed, None, tf) == ("myproj", "latest")    # else the Taskfile dir


@pytest.mark.tier3
def test_ensure_base_image_stores_stamped_base(tmp_path, base_tar):
    # The single base image is built once from the provided rootfs, stored under its fixed
    # ref (base_ref() == "bunnyton/debian:trixie"; the runtime stamp lives INSIDE the layer), reused.
    home = tmp_path / "home"
    env = cli.build_env({"HASHPASS_HOME": str(home)}, default_home=tmp_path)
    env.base_tar.parent.mkdir(parents=True, exist_ok=True)
    env.base_tar.write_bytes(base_tar.read_bytes())     # rootfs provided out-of-band (no docker)
    store = ImageStore(env.images)
    layer = cli.ensure_base_image(env, store)
    assert cli.base_ref() in store.list()
    assert (layer / "lib/systemd/systemd").exists()
    assert (layer / "usr/bin/fish").exists()
    assert cli.ensure_base_image(env, store) == layer  # second call reuses, no rebuild


@pytest.mark.tier1
def test_antibot_flags_pasted_and_summarizes():
    assert cli._looks_pasted("echo hello world done", 0.05) is True    # noqa: SLF001  (~400 c/s)
    assert cli._looks_pasted("echo hello world done", 5.0) is False    # noqa: SLF001  (~4 c/s)
    assert cli._looks_pasted("ls", 0.001) is False                     # noqa: SLF001  (too short)
    assert cli._looks_pasted("a real command here", None) is False     # noqa: SLF001  (no timing)
    hist = [{"command": "echo hello world done", "typing": 0.05, "pasted": True},
            {"command": "cat /etc/passwd file", "typing": 0.02, "pasted": True},
            {"command": "grep something here now", "typing": 4.0, "pasted": False},
            {"command": "ls", "typing": 0.01, "pasted": False}]        # short -> not judged
    assert cli._authenticity(hist) == {"verdict": "pasted", "typed": 1, "pasted": 2}  # noqa: SLF001


@pytest.mark.tier1
def test_render_observe_records_command_history():
    session = SimpleNamespace(observe=lambda *_a, **_k: FeedResult(advanced=False, stage=0,
                                                                   local_key=""))
    io = cli.Io(read=lambda _p: None, write=lambda _s: None, clock=lambda: "T")
    hist: list[dict] = []
    cli._render_observe(session, "echo hello world done", "out", 0.05, None, io, history=hist)  # noqa: SLF001
    assert hist == [{"command": "echo hello world done", "ts": "T", "typing": 0.05, "pasted": True,
                     "output": "out"}]


@pytest.mark.tier1
def test_render_observe_caps_a_huge_output():
    session = SimpleNamespace(observe=lambda *_a, **_k: FeedResult(advanced=False, stage=0,
                                                                   local_key=""))
    io = cli.Io(read=lambda _p: None, write=lambda _s: None, clock=lambda: "T")
    hist: list[dict] = []
    cli._render_observe(session, "yes | head -c 99999", "y\n" * 50000, 2.0, 0, io, history=hist)  # noqa: SLF001
    assert len(hist[0]["output"]) < 17 * 1024
    assert hist[0]["output"].endswith("…обрезано")


@pytest.mark.tier1
def test_render_observe_no_forced_phrase_completion_fires_outro(monkeypatch):
    # No forced "принято"/"завершено" text: completing fires the author's outro, advancing enters
    # the next stage; the host-side key is NEVER written to the console (nothing to copy/fake).
    def run(stage_left: int | None, key: str) -> str:
        writes: list[str] = []
        io = cli.Io(read=lambda _p: None, write=writes.append, clock=lambda: "t")
        session = SimpleNamespace(
            progress=object(),
            meta=SimpleNamespace(stages=[SimpleNamespace(message=f"goal {i}") for i in range(4)]),
            observe=lambda command, *, ts, output, rc=None, cwd=None: FeedResult(  # noqa: ARG005
                advanced=True, stage=3, local_key=key),
            fire_outro=lambda: writes.append("<outro>"),
            enter=lambda: writes.append("<enter>"),
            enter_stage=lambda: writes.append("<enter>"),
        )
        monkeypatch.setattr(cli, "current_stage", lambda _p: stage_left)
        cli._render_observe(session, "cmd", "out", None, None, io)  # noqa: SLF001
        return "".join(writes)

    done = run(None, "key{secret}")
    assert "принято" not in done and "выполнено" not in done   # no forced phrase
    assert "key{secret}" not in done and "Ключ" not in done    # key stays under the hood
    assert "<outro>" in done and "<enter>" not in done

    mid = run(2, "key{secret}")
    assert "принято" not in mid and "key{secret}" not in mid
    assert "<enter>" in mid and "<outro>" not in mid


@pytest.mark.tier1
def test_completion_prints_a_small_solved_banner_right_after_the_finale(monkeypatch):
    # User (2026-10-04): «высылать решено ascii графикой поменьше внизу сразу после решения».
    writes: list[str] = []
    io = cli.Io(read=lambda _p: None, write=writes.append, clock=lambda: "t")
    session = SimpleNamespace(
        progress=object(), meta=SimpleNamespace(stages=[SimpleNamespace(message="goal")]),
        observe=lambda command, *, ts, output, rc=None, cwd=None: FeedResult(  # noqa: ARG005
            advanced=True, stage=0, local_key=""),
        fire_outro=lambda: writes.append("<outro>"), enter=lambda: writes.append("<enter>"))
    monkeypatch.setattr(cli, "current_stage", lambda _p: None)
    cli._render_observe(session, "cmd", "out", None, None, io)  # noqa: SLF001
    out = "".join(writes)
    assert out.index("<outro>") < out.index("РЕШЕНО")            # below the meme
    banner = out[out.index("<outro>") + len("<outro>"):]
    assert "█" not in banner and len(banner.strip().splitlines()) <= 3   # noqa: PLR2004 -- small, not the 5-row font
    assert "32m" in banner                                          # green


@pytest.mark.tier1
def test_mid_task_pass_prints_no_solved_banner(monkeypatch):
    writes: list[str] = []
    io = cli.Io(read=lambda _p: None, write=writes.append, clock=lambda: "t")
    session = SimpleNamespace(
        progress=object(), meta=SimpleNamespace(stages=[SimpleNamespace(message=f"g{i}") for i in range(2)]),
        observe=lambda command, *, ts, output, rc=None, cwd=None: FeedResult(  # noqa: ARG005
            advanced=True, stage=0, local_key=""),
        fire_outro=lambda: writes.append("<outro>"), enter=lambda: writes.append("<enter>"),
        enter_stage=lambda: writes.append("<enter>"))
    monkeypatch.setattr(cli, "current_stage", lambda _p: 1)
    cli._render_observe(session, "cmd", "out", None, None, io)  # noqa: SLF001
    assert "РЕШЕНО" not in "".join(writes)


@pytest.mark.tier1
def test_state_reply_says_solved_once_every_stage_passed(monkeypatch):
    # The console prompt asks `state` to show «[Решено]» after the task is done.
    session = SimpleNamespace(progress=object(), meta=SimpleNamespace(stages=[object()]))
    monkeypatch.setattr(cli, "current_stage", lambda _p: 0)
    assert cli._state_reply(session) == "\n"                       # noqa: SLF001
    monkeypatch.setattr(cli, "current_stage", lambda _p: None)
    assert cli._state_reply(session) == "solved\n"                 # noqa: SLF001


@pytest.mark.tier1
def test_policy_reply_serializes_current_stage_policy(monkeypatch):
    session = SimpleNamespace(progress=object(), meta=SimpleNamespace(stages=[
        SimpleNamespace(allow=("grep", "awk", "wc"), deny=(), neutral=("ls", "cat")),
        SimpleNamespace(allow=(), deny=("rm",), neutral=()),
    ]))
    monkeypatch.setattr(cli, "current_stage", lambda _p: 0)
    assert cli._policy_reply(session) == "grep,awk,wc;;ls,cat\n"  # noqa: SLF001
    monkeypatch.setattr(cli, "current_stage", lambda _p: 1)
    assert cli._policy_reply(session) == ";rm;\n"                 # noqa: SLF001
    monkeypatch.setattr(cli, "current_stage", lambda _p: None)
    assert cli._policy_reply(session) == ""                       # noqa: SLF001


@pytest.mark.tier1
def test_cmd_run_unknown_ref_hints_the_same_name_in_another_namespace(tmp_path):
    env = cli.build_env({"HASHPASS_HOME": str(tmp_path / "home")}, default_home=tmp_path)
    store = ImageStore(env.images)
    src = tmp_path / "src"
    src.mkdir()
    (src / "f.txt").write_text("x", encoding="utf-8")
    store.save("bunnyton/debian", "trixie", src, ())
    out = []
    io = cli.Io(read=lambda _p: None, write=out.append, clock=lambda: "t")
    assert cli.cmd_run(env, "debian:trixie", io) == 1
    assert out == ["нет такого образа: debian:trixie — быть может, вы искали bunnyton/debian:trixie?\n"]


@pytest.mark.tier1
def test_parse_cmd_request_reads_the_exit_status_token():
    cmd = base64.b64encode(b"cmatrix").decode()
    out = base64.b64encode(b"").decode()
    assert cli._parse_cmd_request(f"cmd {cmd} {out} 1.5 rc=127")[3] == 127        # noqa: SLF001, PLR2004
    assert cli._parse_cmd_request(f"cmd {cmd} {out}  rc=0")[3] == 0               # noqa: SLF001
    assert cli._parse_cmd_request(f"cmd {cmd} {out} 1.5")[3] is None              # noqa: SLF001
    assert cli._parse_cmd_request(f"cmd {cmd} {out} 1.5 rc=0")[2] == 1.5          # noqa: SLF001, PLR2004


@pytest.mark.tier1
def test_policy_reply_carries_block_rules_base64(monkeypatch):
    import base64  # noqa: PLC0415

    from hashpass.recipe.model import BlockRule  # noqa: PLC0415
    rule = BlockRule("cd", "unless", "^cd +/home/student/", "no no no, mister fish!")
    session = SimpleNamespace(progress=object(), meta=SimpleNamespace(stages=[
        SimpleNamespace(allow=(), deny=(), neutral=("ls",), blocks=(rule,))]))
    monkeypatch.setattr(cli, "current_stage", lambda _p: 0)
    allow, deny, neutral, blocks = cli._policy_reply(session).rstrip("\n").split(";")  # noqa: SLF001
    assert (allow, deny, neutral) == ("", "", "ls")
    assert base64.b64decode(blocks).decode().split("\x1f") == [
        "cd", "unless", "^cd +/home/student/", "no no no, mister fish!"]


@pytest.mark.tier1
def test_a_solved_task_keeps_its_task_wide_block_rules(monkeypatch):
    """After the last step a service still may not take the console: shared rules stay (2026-10-27)."""
    import base64  # noqa: PLC0415

    from hashpass.recipe.model import BlockRule  # noqa: PLC0415
    detach = BlockRule("docker", "match", "^docker +run +wiki$", "Запусти его в фоне")
    own = BlockRule("vim", "match", "prices", "Без ручной правки")
    session = SimpleNamespace(progress=object(), meta=SimpleNamespace(stages=[
        SimpleNamespace(allow=("ls",), deny=(), neutral=(), blocks=(detach,)),
        SimpleNamespace(allow=(), deny=("cat",), neutral=(), blocks=(own, detach))]))
    monkeypatch.setattr(cli, "current_stage", lambda _p: None)
    allow, deny, neutral, blocks = cli._policy_reply(session).rstrip("\n").split(";")  # noqa: SLF001
    assert (allow, deny, neutral) == ("", "", "")
    assert [base64.b64decode(b).decode().split("\x1f")[0] for b in blocks.split(",")] == ["docker"]
    bare = SimpleNamespace(progress=object(), meta=SimpleNamespace(stages=[
        SimpleNamespace(allow=(), deny=(), neutral=(), blocks=(own,)),
        SimpleNamespace(allow=(), deny=(), neutral=(), blocks=())]))
    assert cli._policy_reply(bare) == ""  # noqa: SLF001


@pytest.mark.tier1
def test_render_observe_gives_the_theory_before_the_next_goal(monkeypatch):
    """User: «сначала должна быть теория и только потом название» -- on_enter, then the goal."""
    writes: list[str] = []
    io = cli.Io(read=lambda _p: None, write=writes.append, clock=lambda: "t")
    session = SimpleNamespace(
        progress=object(),
        meta=SimpleNamespace(stages=[SimpleNamespace(message=f"goal {i}") for i in range(3)]),
        observe=lambda command, *, ts, output, rc=None, cwd=None: FeedResult(  # noqa: ARG005
            advanced=True, stage=1, local_key=""),
        enter=lambda: writes.append("<enter>"),
        enter_stage=lambda: writes.append("<enter>"),
    )
    monkeypatch.setattr(cli, "current_stage", lambda _p: 1)
    monkeypatch.setattr(cli, "_announce_stage", lambda _s, _io: writes.append("<announce>"))
    cli._render_observe(session, "cmd", "out", None, None, io)  # noqa: SLF001
    assert writes.index("<enter>") < writes.index("<announce>")


@pytest.mark.tier1
def test_intro_gives_the_first_steps_theory_before_its_goal(monkeypatch):
    writes: list[str] = []
    io = cli.Io(read=lambda _p: None, write=writes.append, clock=lambda: "t")
    session = SimpleNamespace(
        progress=object(), meta=SimpleNamespace(stages=[SimpleNamespace(message="goal 0")]),
        greet_once=lambda: None, fire_intro=lambda: writes.append("<intro>"),
        read_text=lambda _t: writes.append("<readme>"), enter_stage=lambda: writes.append("<enter>"))
    monkeypatch.setattr(cli, "current_stage", lambda _p: 0)
    monkeypatch.setattr(cli, "_announce_stage", lambda _s, _io: writes.append("<announce>"))
    cli._render_intro(session, "brief", io)  # noqa: SLF001
    assert writes == ["<intro>", "<readme>", "<enter>", "<announce>"]


@pytest.mark.tier1
def test_the_goal_is_a_block_of_its_own(monkeypatch):
    """The task stands apart from talk and from the student's input: a labelled, bold block."""
    writes: list[str] = []
    io = cli.Io(read=lambda _p: None, write=writes.append, clock=lambda: "t")
    session = SimpleNamespace(progress=object(),
                              meta=SimpleNamespace(stages=[SimpleNamespace(message="Найди ключ!")]))
    monkeypatch.setattr(cli, "current_stage", lambda _p: 0)
    cli._announce_stage(session, io)  # noqa: SLF001
    text = "".join(writes)
    assert "ЗАДАНИЕ" in text and "Найди ключ!" in text
    assert text.startswith("\n") and text.endswith("\n\n")      # air around the block


@pytest.mark.tier1
def test_the_hosts_reply_to_a_command_is_set_off_by_a_blank_line():
    """User: «после результата команды нужен отступ перед выводом» -- one blank line, once."""
    out: list[str] = []
    w = cli._gap_before_first(out.append)  # noqa: SLF001
    for chunk in ("\x1b[36m", "│", " ", "hi\n"):
        w(chunk)
    assert "".join(out) == "\n\x1b[36m│ hi\n"
    out.clear()
    w = cli._gap_before_first(out.append)  # noqa: SLF001
    w("\n┃ ЗАДАНИЕ\n")                                  # already starts with air: no double gap
    assert "".join(out) == "\n┃ ЗАДАНИЕ\n"


@pytest.mark.tier1
def test_console_ctrl_c_skips_typing_and_every_later_pause():
    # The console sends «q» when the reader presses Ctrl+C while the host is still typing: from
    # then on the reply is not typed and no page break waits (no 0x01 is even sent).
    import socket  # noqa: PLC0415
    host, console = socket.socketpair()
    with host, console:
        skipping, pause = cli._console_controls(host)  # noqa: SLF001
        assert skipping() is False
        console.sendall(b"q")
        assert skipping() is True
        assert skipping() is True                     # stays skipped
        assert pause() is True
        console.setblocking(False)  # noqa: FBT003
        with pytest.raises(BlockingIOError):
            console.recv(16)                          # no page-break byte went out


@pytest.mark.tier1
def test_console_pause_still_asks_when_not_skipped():
    import socket  # noqa: PLC0415
    host, console = socket.socketpair()
    with host, console:
        skipping, pause = cli._console_controls(host)  # noqa: SLF001
        console.sendall(b"x")                         # Enter at the page break
        assert pause() is False
        assert console.recv(16) == b"\x01"
        assert skipping() is False


@pytest.mark.tier1
def test_parse_cmd_request_reads_the_working_directory():
    cmd = base64.b64encode(b"find .").decode()
    cwd = base64.b64encode(b"/home/student/search").decode()
    assert cli._parse_cmd_cwd(f"cmd {cmd} x 1.5 rc=0 cwd={cwd}") == "/home/student/search"  # noqa: SLF001
    assert cli._parse_cmd_cwd(f"cmd {cmd} x 1.5 rc=0") is None                              # noqa: SLF001


@pytest.mark.tier1
def test_a_broken_base_is_downloaded_again(tmp_path):
    # «Exec format error» on boot also comes from a base whose systemd is empty or cut short (a full
    # disk during unpack): the digest still matches, so nothing re-pulled it. Now it is checked.
    store = ImageStore(tmp_path / "store")
    src = tmp_path / "src" / "usr" / "lib" / "systemd"
    src.mkdir(parents=True)
    (src / "systemd").write_bytes(b"")                     # broken: not an ELF
    store.save("bunnyton/debian", "trixie", tmp_path / "src", ())
    store.set_pool_digest("bunnyton/debian:trixie", "d1", registry="http://pool")
    pulls: list[list[str]] = []

    class _Pool:
        base_url = "http://pool"

        def image_digest(self, _ref: str) -> str:
            return "d1"

        def pull_many(self, refs: list[str], st: ImageStore, **_k: object) -> None:
            pulls.append(refs)
            fixed = tmp_path / "fixed" / "usr" / "lib" / "systemd"
            fixed.mkdir(parents=True, exist_ok=True)
            (fixed / "systemd").write_bytes(b"\x7fELF....")
            st.save("bunnyton/debian", "trixie", tmp_path / "fixed", ())
            st.set_pool_digest("bunnyton/debian:trixie", "d1", registry="http://pool")

    io = SimpleNamespace(write=lambda _s: None)
    layer = cli._base_from_pool(store, _Pool(), "bunnyton/debian:trixie", io)  # noqa: SLF001
    assert pulls == [["bunnyton/debian:trixie"]]
    assert (layer / "usr/lib/systemd/systemd").read_bytes().startswith(b"\x7fELF")
    assert cli._base_intact(layer) is True  # noqa: SLF001


@pytest.mark.tier1
@pytest.mark.parametrize(("dose", "expected"), [(True, ["<announce>"]), (False, [])])
def test_the_goal_comes_back_after_a_theory_dose(monkeypatch, dose, expected):
    """User, 2026-10-14 (links): after «Ссылка побилась» the screen ended without the task."""
    writes: list[str] = []
    io = cli.Io(read=lambda _p: None, write=writes.append, clock=lambda: "t")
    session = SimpleNamespace(
        progress=object(),
        meta=SimpleNamespace(stages=[SimpleNamespace(message="goal")]),
        observe=lambda command, *, ts, output, rc=None, cwd=None: FeedResult(  # noqa: ARG005
            advanced=False, stage=0, local_key=None, hint="доза", dose=dose),
    )
    monkeypatch.setattr(cli, "current_stage", lambda _p: 0)
    monkeypatch.setattr(cli, "_announce_stage", lambda _s, _io: writes.append("<announce>"))
    cli._render_observe(session, "cat x", "", None, None, io)  # noqa: SLF001
    assert writes == expected


@pytest.mark.tier1
def test_readme_shows_the_theory_then_the_last_word_then_the_task(monkeypatch):
    """User 2026-10-23: readme -- not only the theory but the last insert about the task and the task."""
    writes: list[str] = []
    io = cli.Io(read=lambda _p: None, write=writes.append, clock=lambda: "t")
    session = SimpleNamespace(
        progress=object(), meta=SimpleNamespace(stages=[SimpleNamespace(message="goal 0")], intro=()),
        replay_theory=lambda: writes.append("<theory>"), replay_said=lambda: writes.append("<said>"))
    monkeypatch.setattr(cli, "current_stage", lambda _p: 0)
    cli._render_readme(session, io)  # noqa: SLF001
    assert writes[:2] == ["<theory>", "<said>"]
    assert "ЗАДАНИЕ" in writes[2] and "goal 0" in writes[2]


@pytest.mark.tier1
def test_a_task_with_a_local_copy_is_not_updated_without_a_yes(tmp_path):
    """User 2026-10-22 (TODO): new versions of course tasks download only after «скачать?» -- yes."""
    calls: list[str] = []

    class Pool:
        def pull_many(self, _refs: list, _store: object, **_kw: object) -> None:
            calls.append("image")

        def pull_task(self, _ref: str, _tdir: object, **_kw: object) -> None:
            assert _ref == "a/b:1_v2"
            calls.append("task")

    (tmp_path / "task").mkdir()
    store = SimpleNamespace(exists=lambda _r: True, alias_of=lambda _r: "a/b:1_v2",
                            get=lambda _r: SimpleNamespace(layer=tmp_path / "layer"))
    cli._fetch_pool_task(Pool(), Pool(), "", "a/b:1", store, "sha256:new", update=False)  # noqa: SLF001
    assert calls == []                                       # the copy here runs as it is
    cli._fetch_pool_task(Pool(), Pool(), "", "a/b:1", store, "sha256:new", update=True)  # noqa: SLF001
    assert calls == ["image", "task"]
