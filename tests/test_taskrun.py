"""Validate taskrun: neutral tries, idle/action helpers (tier1), and live sessions (tier3 e2e)."""
import pytest

from hashpass.handler import HandlerContext
from hashpass.imagestore.store import ImageStore
from hashpass.recipe.model import BlockRule, ExecAction, SayAction, Settings, ShowFileAction
from hashpass.recipe.parse import parse_recipe
from hashpass.render import Renderer
from hashpass.runner.nspawn import RunResult
from hashpass.taskbuild import build_task
from hashpass.taskrun import (
    NARRATION_GUTTER,
    _base_cmds,
    _elapsed,
    _is_neutral,
    _policy_violation,
    _resolve_asset,
    perform_action,
    run_task,
)
from hashpass.taskstore import StageMeta

_DERIVED = """\
image logtask:1
run mkdir -p /var/log/app
run printf 'ERROR one\\nok\\nERROR two\\n' > /var/log/app/a.log

stage

  say "collect ERROR lines"
  solve grep -rh ERROR /var/log/app > /errors.txt
  observe /errors.txt
"""


@pytest.mark.tier3
def test_e2e_derived_stage_accepts_and_rejects(tmp_path, base_tar):
    store = ImageStore(tmp_path / "images")
    build_task(parse_recipe(_DERIVED), store, base_tar=base_tar,
               workdir=tmp_path / "bt", passes=2)
    ts = "2026-08-31T00:00:00"
    session = run_task("logtask:1", store, tmp_path / "run", base_tar=base_tar,
                       student_id="s1", nonce="n1")
    try:
        wrong = session.feed("echo nope > /errors.txt", ts=ts)
        assert wrong.advanced is False
        assert wrong.local_key is None
        right = session.feed("grep -rh ERROR /var/log/app > /errors.txt", ts=ts)
        assert right.advanced is True
        assert right.local_key is not None
    finally:
        session.teardown()


_ACCEPT_CMD = """\
image acmdtask:1
run mkdir -p /var/log/app

stage

  say "run the check yourself"
  accept cmd "grep -r ERROR"
"""


@pytest.mark.tier3
def test_e2e_accept_cmd_stage_passes_on_matching_command(tmp_path, base_tar):
    # A stage accepted purely by `accept cmd`: a matching student command passes it, no FS grading.
    store = ImageStore(tmp_path / "images")
    build_task(parse_recipe(_ACCEPT_CMD), store, base_tar=base_tar, workdir=tmp_path / "bt")
    session = run_task("acmdtask:1", store, tmp_path / "run", base_tar=base_tar,
                       student_id="s1", nonce="n1")
    try:
        assert session.feed("ls /var/log/app", ts="t").advanced is False        # no match
        assert session.feed("sudo grep -r ERROR /var/log", ts="t").advanced is True  # match -> pass
    finally:
        session.teardown()


_OUTPUT = """\
image outtask:1
run mkdir -p /var/log/app
run printf 'ERROR one\\nERROR two\\n' > /var/log/app/a.log

settings
  similarity 60

stage

  say "count the errors"
  solve grep -c ERROR /var/log/app/a.log
  observe output
"""


@pytest.mark.tier3
def test_e2e_observe_output_similarity(tmp_path, base_tar):
    # `observe output`: the stage is graded on the command's stdout vs the reference (fuzzy,
    # `settings similarity`). Reference output is "2"; a wrong count is rejected, the right one passes.
    store = ImageStore(tmp_path / "images")
    build_task(parse_recipe(_OUTPUT), store, base_tar=base_tar, workdir=tmp_path / "bt", passes=2)
    session = run_task("outtask:1", store, tmp_path / "run", base_tar=base_tar,
                       student_id="s1", nonce="n1")
    try:
        assert session.feed("echo 99", ts="t").advanced is False
        assert session.feed("grep -c ERROR /var/log/app/a.log", ts="t").advanced is True
    finally:
        session.teardown()


_VARIANTS = """\
image vartask:1
run mkdir -p /var/log/app
run printf 'ERROR one\\nok\\nERROR two\\n' > /var/log/app/a.log

settings
  similarity 100

stage

  say "count the errors, any way you like"
  solve grep -c ERROR /var/log/app/a.log
  variant grep ERROR /var/log/app/a.log | wc -l
  variant awk '/ERROR/{c++} END{print c}' /var/log/app/a.log
  observe output
"""


@pytest.mark.tier3
def test_e2e_variants_derive_output_common_to_all_solutions(tmp_path, base_tar):
    # Three DIFFERENT solutions all print "2": the reference is the output COMMON to them, so at
    # strict similarity 100 the count passes regardless of the command used; a wrong count fails.
    store = ImageStore(tmp_path / "images")
    build_task(parse_recipe(_VARIANTS), store, base_tar=base_tar, workdir=tmp_path / "bt")
    session = run_task("vartask:1", store, tmp_path / "run", base_tar=base_tar,
                       student_id="s1", nonce="n1")
    try:
        assert session.feed("echo 99", ts="t").advanced is False
        assert session.feed("awk '/ERROR/{c++} END{print c}' /var/log/app/a.log",
                            ts="t").advanced is True
    finally:
        session.teardown()


_ALLOW = """\
image allowtask:1
run mkdir -p /var/log/app
run printf 'ERROR one\\nERROR two\\n' > /var/log/app/a.log

settings
  similarity 100

stage

  say "count the errors -- but actually compute it"
  solve grep -c ERROR /var/log/app/a.log
  observe output
  allow grep awk wc
"""


@pytest.mark.tier3
def test_e2e_allow_policy_blocks_uncomputed_answer(tmp_path, base_tar):
    # `allow grep awk wc`: even the exactly-right output is rejected when hardcoded via `echo`
    # (not a whitelisted command); a real computation with an allowed command passes.
    store = ImageStore(tmp_path / "images")
    build_task(parse_recipe(_ALLOW), store, base_tar=base_tar, workdir=tmp_path / "bt")
    session = run_task("allowtask:1", store, tmp_path / "run", base_tar=base_tar,
                       student_id="s1", nonce="n1")
    try:
        blocked = session.feed("echo 2", ts="t")             # right answer, forbidden command
        assert blocked.advanced is False
        assert blocked.hint is not None                      # policy message surfaced
        assert session.feed("grep -c ERROR /var/log/app/a.log", ts="t").advanced is True
    finally:
        session.teardown()


_CHECK = """\
image verifytask:1
hidden {hidden}

stage

  say "create the flag"
  solve touch /done
  check exec verify.sh
"""


@pytest.mark.tier3
def test_e2e_check_exec_stage(tmp_path, base_tar):
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    v = hidden / "verify.sh"
    v.write_text("#!/bin/sh\n[ -f /done ]\n", encoding="utf-8")
    v.chmod(0o755)
    store = ImageStore(tmp_path / "images")
    build_task(parse_recipe(_CHECK.format(hidden=hidden)), store, base_tar=base_tar,
               workdir=tmp_path / "bt")
    session = run_task("verifytask:1", store, tmp_path / "run", base_tar=base_tar,
                       student_id="s1", nonce="n1")
    try:
        assert session.feed("ls /", ts="t").advanced is False       # /done absent -> verify exit 1
        assert session.feed("touch /done", ts="t").advanced is True  # now verify exit 0
    finally:
        session.teardown()


_SIDE = """\
image sidetask:1
hidden {hidden}

stage

  say "write the marker"
  solve echo done > /marker
  observe /marker
  on enter exec seed.sh
  on pass  exec cheer.sh
"""


@pytest.mark.tier3
def test_e2e_on_enter_and_on_pass_fire(tmp_path, base_tar):
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    for name, body in (("seed.sh", '#!/bin/sh\necho Welcome\necho enter >> "$HP_STATE"\n'),
                       ("cheer.sh", '#!/bin/sh\necho pass >> "$HP_STATE"\n')):
        p = hidden / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)
    store = ImageStore(tmp_path / "images")
    build_task(parse_recipe(_SIDE.format(hidden=hidden)), store, base_tar=base_tar,
               workdir=tmp_path / "bt", passes=2)
    session = run_task("sidetask:1", store, tmp_path / "run", base_tar=base_tar,
                       student_id="s1", nonce="n1")
    try:
        greeting = session.enter()
        assert any("Welcome" in g for g in greeting)                 # on_enter stdout rendered
        state = (session.hp_dir / "state.json").read_text(encoding="utf-8")
        assert "enter" in state                                      # on_enter wrote rw /hp
        res = session.feed("echo done > /marker", ts="t")
        assert res.advanced is True
        state2 = (session.hp_dir / "state.json").read_text(encoding="utf-8")
        assert "pass" in state2                                      # on_pass fired after accept
    finally:
        session.teardown()


@pytest.mark.tier1
def test_is_neutral_and_unparseable_command_counts_as_try():
    assert _is_neutral("ls -la", ("ls", "cd")) is True
    assert _is_neutral("grep x f", ("ls", "cd")) is False
    # unbalanced quote makes shlex raise -> treated as a real try, never crashes feed
    assert _is_neutral('echo "oops', ("ls", "cd")) is False


def _sm(**kw: object) -> StageMeta:
    base = {"message": "", "neutral": (), "check": None, "on_enter": (), "on_pass": (),
            "acceptance": "derived"}
    return StageMeta(**{**base, **kw})


@pytest.mark.tier1
def test_resolve_asset_prefers_hidden_layer_then_system_workdir(tmp_path):
    hp = tmp_path / "hp"
    (hp / "work").mkdir(parents=True)
    (hp / "work" / "clue.md").write_text("hidden", encoding="utf-8")
    rootfs = tmp_path / "root"
    (rootfs / "home/student").mkdir(parents=True)
    (rootfs / "home/student" / "notes.txt").write_text("sys", encoding="utf-8")
    (rootfs / "etc").mkdir()
    (rootfs / "etc" / "hostname").write_text("abs", encoding="utf-8")
    # hidden layer wins
    assert _resolve_asset("clue.md", hp, rootfs, "/home/student") == hp / "work" / "clue.md"
    # relative miss -> system, under workdir
    assert _resolve_asset("notes.txt", hp, rootfs, "/home/student") == rootfs / "home/student/notes.txt"
    # absolute path -> from container root, ignoring workdir
    assert _resolve_asset("/etc/hostname", hp, rootfs, "/home/student") == rootfs / "etc/hostname"
    # genuinely missing -> None
    assert _resolve_asset("nope.txt", hp, rootfs, "/home/student") is None


@pytest.mark.tier1
def test_base_cmds_splits_pipes_sequences_and_strips_sudo():
    assert _base_cmds("sudo grep x f | wc -l && echo hi") == ["grep", "wc", "echo"]
    assert _base_cmds("") == []


@pytest.mark.tier1
def test_policy_violation_deny_blocks_forbidden_command_anywhere():
    sm = _sm(deny=("grep",))
    assert _policy_violation(sm, "grep -c ERROR f") is not None      # forbidden base
    assert _policy_violation(sm, "cat f | grep x") is not None       # forbidden in a pipe
    assert _policy_violation(sm, "awk '/x/' f") is None              # allowed


@pytest.mark.tier1
def test_policy_violation_allow_requires_a_whitelisted_command():
    sm = _sm(allow=("awk", "wc"))
    assert _policy_violation(sm, "echo 3") is not None               # echo not whitelisted
    assert _policy_violation(sm, "grep ERROR f | wc -l") is None     # wc is whitelisted
    assert _policy_violation(sm, "awk '/x/' f") is None
    assert _policy_violation(_sm(), "echo 3") is None                # no policy -> never blocks


@pytest.mark.tier1
def test_quoted_separators_stay_inside_their_command():
    # Live regex task, 2026-11-01: `grep -o '[!?.;]' f` was cut at the quoted `;`, no segment
    # parsed as grep, and the right answer met «Засчитывается только через: grep».
    assert _base_cmds("grep -o '[^a-z][!?.;]' chat.txt") == ["grep"]
    assert _base_cmds('grep -E "a|b" f && wc -l f') == ["grep", "wc"]
    assert _base_cmds(r"grep a\;b f; echo x") == ["grep", "echo"]
    sm = _sm(allow=("grep",))
    assert _policy_violation(sm, "grep -o '[^a-zA-Z]{4}[!?.;]' chat.txt") is None
    rule = BlockRule("grep", "match", r"\|", "один шаблон")
    assert _policy_violation(_sm(blocks=(rule,)), r"grep 'a\|b' f") == "один шаблон"


class _FakeRunner:
    def __init__(self, out: str) -> None:
        self._out = out
        self.calls: list = []
        self.rootfs = "/nonexistent-rootfs"   # asset resolution falls back here (never hit in these tests)

    def run(self, argv: list[str], *, binds: object = None,
            setenv: object = None) -> RunResult:
        self.calls.append((argv, binds, setenv))
        return RunResult(self._out, "", 0)


_CTX = HandlerContext(student_cmd="grep x f", tries=1, last_out="", stage=0)


@pytest.mark.tier1
def test_elapsed_seconds_and_bad_ts():
    assert _elapsed("2026-08-31T00:00:00", "2026-08-31T00:01:30") == 90.0  # noqa: PLR2004
    # mixed tz-aware/naive would raise TypeError on subtraction -> idle stays neutral (0.0)
    assert _elapsed("2026-08-31T00:00:00", "2026-08-31T00:00:30+00:00") == 0.0
    assert _elapsed("not-a-ts", "2026-08-31T00:00:00") == 0.0




@pytest.mark.tier1
def test_perform_say_renders_and_returns(tmp_path):
    chunks: list[str] = []
    r = Renderer(Settings(type_mode="instant"), sink=chunks.append, sleep=lambda _s: None)
    out = perform_action(SayAction("hello there"), _CTX, render=r,
                         runner=_FakeRunner(""), hp_dir=tmp_path)
    # Return value is the RAW text (no trailing newline appended); the render itself
    # always ends with "\n" so consecutive say actions don't visually smash into each other.
    assert out == "hello there"
    assert chunks == [NARRATION_GUTTER + "hello there\n"]   # the system's talk carries its bar


@pytest.mark.tier1
def test_perform_show_file_reads_hp_work(tmp_path):
    work = tmp_path / "work" / "art"
    work.mkdir(parents=True)
    (work / "ok.txt").write_text("nice job", encoding="utf-8")
    chunks: list[str] = []
    r = Renderer(Settings(type_mode="instant"), sink=chunks.append, sleep=lambda _s: None)
    out = perform_action(ShowFileAction("art/ok.txt"), _CTX, render=r,
                         runner=_FakeRunner(""), hp_dir=tmp_path)
    assert out == "nice job"
    assert chunks == ["nice job"]


@pytest.mark.tier1
def test_perform_exec_renders_program_output_instantly(tmp_path):
    # Even under a typed mode, `exec` output (e.g. ASCII art) is emitted WHOLE, not typed slowly.
    chunks: list[str] = []
    r = Renderer(Settings(type_mode="normal"), sink=chunks.append, sleep=lambda _s: None)
    art = "  ___\n |o o|\n  \\_/\n"
    runner = _FakeRunner(art)
    out = perform_action(ExecAction("draw"), _CTX, render=r, runner=runner, hp_dir=tmp_path)
    assert out == art
    assert chunks == [art]                          # one write -> instant, not a token stream
    argv, binds, _ = runner.calls[0]
    assert argv == ["sh", "-c", "draw"]             # command action -> sh -c
    assert binds == [(str(tmp_path), "/hp")]         # /hp bound for the handler run


_HINT_TASK = """\
image hinttask:1
run mkdir -p /var/log/app
run printf 'ERROR one\\nok\\nERROR two\\n' > /var/log/app/a.log

settings
  type-mode normal
  type-speed 2000

stage

  say "collect ERROR lines (case-insensitive)"
  solve grep -rih ERROR /var/log/app > /errors.txt
  observe /errors.txt
  hint cmd grep missing -i say "add -i for case-insensitive 🔎"
  hint tries 2 say "peek in /var/log/app 👀"
"""


@pytest.mark.tier3
def test_e2e_dsl_hint_fires_and_renders(tmp_path, base_tar):
    store = ImageStore(tmp_path / "images")
    build_task(parse_recipe(_HINT_TASK), store, base_tar=base_tar,
               workdir=tmp_path / "bt", passes=2)
    chunks: list[str] = []
    session = run_task("hinttask:1", store, tmp_path / "run", base_tar=base_tar,
                       student_id="s1", nonce="n1",
                       sink=chunks.append, sleep=lambda _s: None)
    try:
        # a case-sensitive grep (missing -i) does not match ERROR/error -> rejected, and the
        # first-match `cmd grep missing -i` hint fires and is rendered through the injected sink.
        res = session.feed("grep -rh error /var/log/app > /errors.txt",
                           ts="2026-08-31T00:00:00")
        assert res.advanced is False
        assert res.hint is not None
        assert "add -i" in res.hint
        # type-mode normal types char-by-char, so the hint spans many sink chunks;
        # the rendered STREAM (joined) carries it.
        assert "add -i" in "".join(chunks)
        # Every hint rule fires ONCE per stage: the same mistake again no longer re-fires the
        # `cmd` rule; instead the ladder escalates to the next unfired rung (`tries 2`).
        again = session.feed("grep -rh error /var/log/app > /errors.txt",
                             ts="2026-08-31T00:00:01")
        assert again.advanced is False
        assert again.hint is not None
        assert "peek" in again.hint
        # ...and once the ladder is exhausted, a third failure is silent (no hint spam).
        third = session.feed("grep -rh error /var/log/app > /errors.txt",
                             ts="2026-08-31T00:00:02")
        assert third.advanced is False
        assert third.hint is None
        # the reference solution (case-insensitive) is accepted
        ok = session.feed("grep -rih ERROR /var/log/app > /errors.txt",
                          ts="2026-08-31T00:00:05")
        assert ok.advanced is True
        assert ok.local_key is not None
    finally:
        session.teardown()


@pytest.mark.tier3
def test_check_current_grades_passively(tmp_path, base_tar):
    # Background grading: check_current advances a stage from the live FS, with no command.
    store = ImageStore(tmp_path / "images")
    build_task(parse_recipe(_DERIVED), store, base_tar=base_tar, workdir=tmp_path / "bt", passes=2)
    ts = "2026-08-31T00:00:00"
    session = run_task("logtask:1", store, tmp_path / "run", base_tar=base_tar,
                       student_id="s1", nonce="n1")
    try:
        assert session.check_current(ts=ts).advanced is False       # artifact absent yet
        session.student.run(["sh", "-c", "grep -rh ERROR /var/log/app > /errors.txt"])
        res = session.check_current(ts=ts)                          # now the live FS satisfies it
        assert res.advanced is True
        assert res.local_key is not None
    finally:
        session.teardown()


@pytest.mark.tier1
def test_policy_violation_block_rule_by_arguments():
    from hashpass.recipe.model import BlockRule  # noqa: PLC0415
    sm = _sm(blocks=(BlockRule("cd", "unless", r"^cd +/home/student/", "абсолютный путь!"),
                     BlockRule("rm", "unless", r"\*", "А где же звёздочка?"),
                     BlockRule("cat", "match", r"^sudo ", "без sudo")))
    assert _policy_violation(sm, "cd dir1/dir2") == "абсолютный путь!"
    assert _policy_violation(sm, "cd /home/student/dir1") is None
    assert _policy_violation(sm, "rm -rf .hidden") == "А где же звёздочка?"
    assert _policy_violation(sm, "rm -rf .*") is None
    assert _policy_violation(sm, "sudo cat rock.txt") == "без sudo"
    assert _policy_violation(sm, "cat rock.txt") is None
    assert _policy_violation(sm, "ls && cd ..") == "абсолютный путь!"   # any segment


@pytest.mark.tier1
def test_apply_runs_the_hidden_script_in_the_live_system_without_hp(tmp_path):
    """`apply <file>`: the script text comes from the hidden layer, runs WITHOUT the /hp bind."""
    from hashpass.recipe.model import ApplyAction  # noqa: PLC0415
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "moved").write_text("#!/bin/sh\necho done > /home/student/x\n",
                                             encoding="utf-8")
    chunks: list[str] = []
    r = Renderer(Settings(type_mode="normal"), sink=chunks.append, sleep=lambda _s: None)
    runner = _FakeRunner("")
    perform_action(ApplyAction("moved"), _CTX, render=r, runner=runner, hp_dir=tmp_path)
    argv, binds, _ = runner.calls[0]
    assert argv == ["sh", "-c", "#!/bin/sh\necho done > /home/student/x\n"]
    assert not binds                                  # live machine: no /hp, nothing leaks


@pytest.mark.tier1
def test_paginate_fills_the_real_screen_and_counts_wrapped_lines():
    """A page is as tall as the terminal (not a fixed 18 lines); a long line takes several rows."""
    from hashpass.taskrun import _paginate  # noqa: PLC0415
    text = "\n".join(f"строка {i}" for i in range(40))
    assert len(_paginate(text, height=50, width=80)) == 1          # 40 short lines fit a 50-row screen
    assert len(_paginate(text, height=24, width=80)) == 2  # noqa: PLR2004
    wide = "\n".join("x" * 200 for _ in range(10))                 # each takes 3 rows at width 80
    assert len(_paginate(wide, height=20, width=80)) == 2  # noqa: PLR2004


@pytest.mark.tier1
@pytest.mark.parametrize(("source", "expected"), [
    ("# One\ntext\n## Two", ["\nOne\ntext\n\nTwo"]),
    ("text\n\n### Two", ["text\n\nTwo"]),
    ("text\n---\n# Two", ["text", "\nTwo"]),
    ("1\n2\n3\n4\n##### Two", ["1\n2\n3\n4", "\nTwo"]),
    ("text\n```sh\n# comment\n```", ["text\n    # comment"]),
])
def test_paged_markdown_leaves_space_before_headings(source, expected):
    from hashpass.markdown import render_markdown  # noqa: PLC0415
    from hashpass.taskrun import _ANSI, _paginate  # noqa: PLC0415

    pages = _paginate(render_markdown(source), height=5, width=62)
    assert [_ANSI.sub("", page) for page in pages] == expected


@pytest.mark.tier1
def test_read_pause_can_skip_the_rest(tmp_path):
    """At a page break the reader may answer «q»: the rest is shown at once, no more pauses."""
    from hashpass.recipe.model import ReadAction  # noqa: PLC0415
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "long.md").write_text("\n---\n".join(f"page {i}" for i in range(4)),
                                                encoding="utf-8")
    chunks: list[str] = []
    r = Renderer(Settings(type_mode="normal"), sink=chunks.append, sleep=lambda _s: None)
    pauses: list[int] = []
    perform_action(ReadAction("long.md"), _CTX, render=r, runner=_FakeRunner(""), hp_dir=tmp_path,
                   pause=lambda: pauses.append(1) or True)      # True = «skip the rest»
    shown = "".join(chunks)
    assert pauses == [1]                                         # asked once, then no more
    assert all(f"page {i}" in shown for i in range(4))           # nothing is lost


@pytest.mark.tier1
def test_system_talk_carries_a_gutter_but_program_output_does_not(tmp_path):
    """Say/read lines get the narration bar; exec output (art, memes) stays untouched."""
    from hashpass.taskrun import NARRATION_GUTTER  # noqa: PLC0415
    chunks: list[str] = []
    r = Renderer(Settings(type_mode="instant"), sink=chunks.append, sleep=lambda _s: None)
    perform_action(SayAction("раз"), _CTX, render=r, runner=_FakeRunner(""), hp_dir=tmp_path)
    assert "".join(chunks) == NARRATION_GUTTER + "раз\n"
    chunks.clear()
    perform_action(ExecAction("draw"), _CTX, render=r, runner=_FakeRunner("ART\n"), hp_dir=tmp_path)
    assert "".join(chunks) == "ART\n"


@pytest.mark.tier1
def test_readme_replays_the_theory_the_student_already_got():
    # User (2026-10-13): «добавь команду readme, чтобы можно было вызвать теорию ещё раз». The
    # brief, the doses of the steps reached so far and the dose a hint already gave -- but not a
    # later step's dose, nor a hint that has not fired.
    from hashpass.recipe.model import HintRule, OutputCond, ReadAction  # noqa: PLC0415
    from hashpass.taskrun import theory_actions  # noqa: PLC0415
    from hashpass.taskstore import StageMeta, TaskMeta  # noqa: PLC0415

    def stage(on_enter: tuple = (), hints: tuple = ()) -> StageMeta:
        return StageMeta(message="", neutral=(), check=None, on_enter=on_enter, on_pass=(),
                         acceptance="command", hints=hints)

    meta = TaskMeta(image_ref="t:1", intro=(SayAction("hi"), ReadAction("brief.md")),
                    stages=(stage(hints=(HintRule(OutputCond("x"), SayAction("no")),
                                         HintRule(OutputCond("y"), ReadAction("dose1.md")))),
                            stage(on_enter=(ReadAction("step2.md"),)),
                            stage(on_enter=(ReadAction("step3.md"),))))
    got = theory_actions(meta, stage=1, fired=[{1}, set(), set()])
    assert got == [ReadAction("brief.md"), ReadAction("dose1.md"), ReadAction("step2.md")]
    assert theory_actions(meta, stage=None, fired=[set(), set(), set()])[-1] == ReadAction("step3.md")


@pytest.mark.tier1
def test_output_checks_compare_files_not_spellings():
    # User (2026-10-13): «нормализация по выводу команды: файловый путь — в абсолютный, для анализа».
    # `observe output` derived `find search` from ~ at build; a student's `find .` from ~/search
    # prints the same files differently -- both sides become absolute before the comparison.
    from hashpass.canon.capture import FileState  # noqa: PLC0415
    from hashpass.taskcode.derive import StageChecks  # noqa: PLC0415
    from hashpass.taskcode.execute import OUTPUT_KEY  # noqa: PLC0415
    from hashpass.taskrun import normalize_output_checks  # noqa: PLC0415
    fs = {"/home/student/search", "/home/student/search/a.txt"}
    checks = StageChecks(canonical={OUTPUT_KEY: FileState("file", "search\nsearch/a.txt\n")})
    got_checks, got_out = normalize_output_checks(checks, ".\n./a.txt\n", cwd="/home/student/search",
                                                  workdir="/home/student", exists=fs.__contains__)
    assert got_out == "/home/student/search\n/home/student/search/a.txt\n"
    assert got_checks.canonical[OUTPUT_KEY].text == got_out
    plain = StageChecks(canonical={"/home/student/f": FileState("file", "x")})
    assert normalize_output_checks(plain, "out", cwd="/", workdir="/", exists=fs.__contains__) == (plain, "out")


@pytest.mark.tier1
def test_the_task_readme_repeats_is_the_steps_goal_else_the_words_before_the_steps():
    """A step without its own text continues the one before; a one-step task's goal is its `say`."""
    from hashpass.taskrun import task_goal  # noqa: PLC0415
    from hashpass.taskstore import StageMeta, TaskMeta  # noqa: PLC0415

    def stage(message: str) -> StageMeta:
        return StageMeta(message=message, neutral=(), check=None, on_enter=(), on_pass=(),
                         acceptance="command", hints=())

    meta = TaskMeta(image_ref="t:1", intro=(SayAction("Спроси у системы, кто ты?"),),
                    stages=(stage(""), stage("Сделай файл"), stage("")))
    assert task_goal(meta, 0) == "Спроси у системы, кто ты?"
    assert task_goal(meta, 1) == "Сделай файл"
    assert task_goal(meta, 2) == "Сделай файл"
    assert task_goal(meta, None) == "Сделай файл"
