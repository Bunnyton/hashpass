import pytest

from hashpass.recipe.model import (
    ApplyAction,
    CmdCond,
    CopyStep,
    ExecAction,
    IdleCond,
    OutputCond,
    PublishedPort,
    ReadAction,
    Recipe,
    RunStep,
    SayAction,
    Settings,
    ShowFileAction,
    StageSpec,
    TriesCond,
    Voice,
    image_ref,
)
from hashpass.recipe.parse import load_recipe, parse_recipe

_EXPECTED_TWO_STAGES = 2
_RECIPE = """\
# a phase-1 image recipe

image log-archive:1
from  base, coreutils-lab:1
copy  assets/ /home/student/
run   mkdir -p /var/log/app
run   touch /var/log/app/app.log
"""


@pytest.mark.tier1
def test_parse_full_recipe():
    recipe = parse_recipe(_RECIPE)
    assert recipe == Recipe(
        name="log-archive",
        version="1",
        parents=("base", "coreutils-lab:1"),
        steps=(
            CopyStep("assets/", "/home/student/"),
            RunStep("mkdir -p /var/log/app"),
            RunStep("touch /var/log/app/app.log"),
        ),
    )
    assert image_ref(recipe) == "log-archive:1"


@pytest.mark.tier1
def test_run_before_copy_keeps_source_order():
    recipe = parse_recipe("image t:1\nrun mkdir -p /opt/app\ncopy f /opt/app/\n")
    assert recipe.steps == (RunStep("mkdir -p /opt/app"), CopyStep("f", "/opt/app/"))


@pytest.mark.tier1
def test_missing_image_is_optional():
    # `image` is optional now: an unnamed recipe parses with name "" (named at build time).
    r = parse_recipe("run echo hi\n")
    assert r.name == ""
    assert r.steps == (RunStep("echo hi"),)


@pytest.mark.tier1
def test_unknown_directive_raises():
    with pytest.raises(ValueError, match="unknown directive"):
        parse_recipe("image t:1\nfrobnicate stuff\n")


@pytest.mark.tier1
def test_load_recipe_from_disk(tmp_path):
    path = tmp_path / "Imagefile"
    path.write_text("image solo:2\n", encoding="utf-8")
    recipe = load_recipe(path)
    assert recipe.name == "solo"
    assert recipe.version == "2"
    assert recipe.parents == ()


_TASK = """\
image  log-archive:1
from   base, coreutils-lab
readme readme.txt
copy   assets/ /home/student/
run    mkdir -p /var/log/app
hidden grade/

stage

  say "Collect ERROR lines into errors.txt"
  solve   grep -rh ERROR /var/log/app > errors.txt
  observe errors.txt
  exclude .cache *.log
  neutral ls cd cat pwd
  on enter exec seed.sh
  on pass  exec cheer.sh
  check    exec verify.sh
"""


@pytest.mark.tier1
def test_parse_task_recipe_full_stage():
    r = parse_recipe(_TASK)
    assert r.name == "log-archive"
    assert r.parents == ("base", "coreutils-lab")
    assert r.readme == "readme.txt"
    assert r.hidden == "grade/"
    assert r.steps == (CopyStep("assets/", "/home/student/"), RunStep("mkdir -p /var/log/app"))
    assert len(r.stages) == 1
    s = r.stages[0]
    assert s == StageSpec(
        message="Collect ERROR lines into errors.txt",
        solve=("grep -rh ERROR /var/log/app > errors.txt",),
        observe=("errors.txt",),
        exclude=(".cache", "*.log"),
        neutral=("ls", "cd", "cat", "pwd"),
        check=ExecAction("verify.sh"),
        on_enter=(ExecAction("seed.sh"),),
        on_pass=(ExecAction("cheer.sh"),),
    )


@pytest.mark.tier1
def test_parse_solve_block_and_multiple_stages():
    text = (
        "image pipe:1\n\n"
        'stage\n  say "one"\n'
        "  solve:\n"
        "    sort f > s\n"
        "    uniq s > u\n"
        "  observe u\n"
        "  on pass exec a.sh\n"
        "  on pass exec b.sh\n\n"
        'stage\n  say "two"\n'
        "  solve wc -l < u > n\n"
        "  observe n\n"
    )
    r = parse_recipe(text)
    assert len(r.stages) == _EXPECTED_TWO_STAGES
    assert r.stages[0].solve == ("sort f > s", "uniq s > u")
    assert r.stages[0].on_pass == (ExecAction("a.sh"), ExecAction("b.sh"))
    assert r.stages[1].solve == ("wc -l < u > n",)


@pytest.mark.tier1
def test_plain_image_recipe_has_no_stages():
    r = parse_recipe("image solo:2\nrun echo hi\n")
    assert r.stages == ()
    assert r.hidden is None


@pytest.mark.tier1
@pytest.mark.parametrize(
    ("text", "match"),
    [
        ('image t:1\nstage\n  say "x"\n  observe f\n', "no 'solve'"),
        ('image t:1\nstage\n  say "x"\n  solve echo hi\n  check verify.sh\n', "expected an 'exec"),
        ("image t:1\n  solve echo hi\n", "unexpected indentation"),
        ('image t:1\nstage\n  say "x"\n  solve:\n  observe f\n', "empty 'solve:' block"),
        ('image t:1\nstage\n  say "x"\n  solve: echo hi\n    echo bye\n', "no inline content"),
        ('image t:1\nstage\n  say "x"\n  solve: echo hi\n', "no inline content"),
        ('image t:1\nstage\n  say "x"\n  solve echo hi\n  on exit exec x.sh\n', "unknown stage event"),
        ("image t:1\nhidden a/\nhidden b/\n", "duplicate 'hidden'"),
        ("image t:1\nreadme a.txt\nreadme b.txt\n", "duplicate 'readme'"),
        ('image t:1\nstage\n  say "x"\n  solve echo hi\n  check exec a.sh\n  check exec b.sh\n', "duplicate 'check'"),
        ("image t:1\nhidden a/ b/\n", "single <src>"),
        ("image t:1\nreadme a b\n", "single <file>"),
    ],
)
def test_task_parse_errors(text, match):
    with pytest.raises(ValueError, match=match):
        parse_recipe(text)


@pytest.mark.tier1
def test_settings_similarity_parsed_and_bounded():
    custom, default = 80, 90
    assert parse_recipe("image t:1\nsettings\n  similarity 80\n").settings.similarity == custom
    assert parse_recipe("image t:1\n").settings.similarity == default
    with pytest.raises(ValueError, match="similarity must be a percent"):
        parse_recipe("image t:1\nsettings\n  similarity 150\n")


@pytest.mark.tier1
def test_accept_cmd_parsed_and_accepts_without_solve():
    r = parse_recipe('image t:1\nstage\n  say "x"\n  accept cmd "grep -r ERROR"\n  accept cmd "rg ERROR"\n')
    assert r.stages[0].accept_cmds == ("grep -r ERROR", "rg ERROR")
    assert r.stages[0].solve == ()          # an accept-cmd-only stage needs no `solve`
    with pytest.raises(ValueError, match="one quoted command start"):
        parse_recipe('image t:1\nstage\n  say "x"\n  accept cmd grep bare\n')


@pytest.mark.tier1
def test_observe_output_sets_match_flag():
    r = parse_recipe('image t:1\nstage\n  say "x"\n  solve echo hi\n  observe output\n')
    assert r.stages[0].match_output is True
    assert r.stages[0].observe == ()             # `output` is not an FS path
    mixed = parse_recipe('image t:1\nstage\n  say "x"\n  solve echo hi\n  observe /f output\n')
    assert mixed.stages[0].match_output is True
    assert mixed.stages[0].observe == ("/f",)


@pytest.mark.tier1
def test_solve_block_still_parses_after_inline_guard():
    r = parse_recipe('image t:1\nstage\n  say "x"\n  solve:\n    echo one\n    echo two\n  observe o\n')
    assert r.stages[0].solve == ("echo one", "echo two")


@pytest.mark.tier1
def test_variants_inline_and_block_parse_as_alternative_solutions():
    text = ('image t:1\nstage\n  say "x"\n'
            '  solve grep -c ERROR /f\n'
            '  variant grep ERROR /f | wc -l\n'
            '  variant:\n'
            "    awk '/ERROR/{c++} END{print c}' /f\n"
            '  observe output\n')
    s = parse_recipe(text).stages[0]
    assert s.solve == ("grep -c ERROR /f",)
    assert s.variants == (("grep ERROR /f | wc -l",), ("awk '/ERROR/{c++} END{print c}' /f",))


@pytest.mark.tier1
def test_variant_without_observe_is_rejected():
    with pytest.raises(ValueError, match="no 'observe' to derive"):
        parse_recipe('image t:1\nstage\n  say "x"\n  solve echo hi\n  variant echo hi\n')


@pytest.mark.tier1
def test_deny_and_allow_command_policy_parse():
    d = parse_recipe('image t:1\nstage\n  say "x"\n  solve echo hi\n  observe output\n  deny grep rg\n')
    assert d.stages[0].deny == ("grep", "rg")
    a = parse_recipe('image t:1\nstage\n  say "x"\n  solve echo hi\n  observe output\n  allow awk wc\n')
    assert a.stages[0].allow == ("awk", "wc")
    with pytest.raises(ValueError, match="both 'deny' and 'allow'"):
        parse_recipe('image t:1\nstage\n  say "x"\n  solve echo hi\n  observe output\n'
                     '  deny grep\n  allow awk\n')


@pytest.mark.tier1
def test_hint_conditions_and_actions():
    text = (
        'image t:1\nstage\n  say "x"\n  solve echo hi\n'
        '  hint tries 5 say "look in /var/log 👀"\n'
        '  hint cmd grep missing -i say "add -i"\n'
        "  hint idle 90 exec idle.sh\n"
        '  hint output "ERROR" show file art/hit.txt\n'
    )
    hints = parse_recipe(text).stages[0].hints
    assert hints[0].condition == TriesCond(5)
    assert hints[0].action == SayAction("look in /var/log 👀")
    assert hints[1].condition == CmdCond("grep", (), ("-i",))
    assert hints[1].action == SayAction("add -i")
    assert hints[2].condition == IdleCond(90.0)
    assert hints[2].action == ExecAction("idle.sh")
    assert hints[3].condition == OutputCond("ERROR")
    assert hints[3].action == ShowFileAction("art/hit.txt")


@pytest.mark.tier1
def test_cmd_condition_has_and_missing():
    text = ('image t:1\nstage\n  say "x"\n  solve echo hi\n'
            "  hint cmd grep has -r missing -i exec f.sh\n")
    cond = parse_recipe(text).stages[0].hints[0].condition
    assert cond == CmdCond("grep", ("-r",), ("-i",))


@pytest.mark.tier1
def test_cmd_condition_takes_read_and_apply_actions():
    text = ('image t:1\nstage\n  say "x"\n  solve echo hi\n'
            "  hint cmd kill read undead.md\n"
            "  hint cmd pkill has zombie apply fix.sh\n")
    hints = parse_recipe(text).stages[0].hints
    assert hints[0].condition == CmdCond("kill", (), ())
    assert hints[0].action == ReadAction("undead.md")
    assert hints[1].condition == CmdCond("pkill", ("zombie",), ())
    assert hints[1].action == ApplyAction("fix.sh")


@pytest.mark.tier1
def test_on_enter_pass_say_show_and_dramatic():
    text = (
        'image t:1\nstage\n  say "x"\n  solve echo hi\n'
        "  on enter exec seed.sh\n"
        '  on pass say "first!"\n'
        '  on pass say dramatic "the end."\n'
        "  on pass show file art/ok.txt\n"
    )
    s = parse_recipe(text).stages[0]
    assert s.on_enter == (ExecAction("seed.sh"),)
    assert s.on_pass == (SayAction("first!"), SayAction("the end.", dramatic=True),
                         ShowFileAction("art/ok.txt"))


@pytest.mark.tier1
def test_voice_settings_react_top_level():
    text = (
        "image t:1\n"
        "settings\n"
        "  type-mode dramatic\n"
        "  type-speed 60\n"
        "  pager on\n"
        "voice\n"
        '  hello say "yo"\n'
        "  hello exec greet.sh\n"
        '  bye say "gg"\n'
        "react on command exec watch.sh\n"
        'stage\n  say "x"\n  solve echo hi\n'
    )
    r = parse_recipe(text)
    assert r.settings == Settings(type_mode="dramatic", type_speed=60, pager=True)
    assert r.voice == Voice(hello=(SayAction("yo"), ExecAction("greet.sh")), bye=(SayAction("gg"),))
    assert r.react == (ExecAction("watch.sh"),)


@pytest.mark.tier1
def test_backcompat_pure_image_unchanged():
    r = parse_recipe("image solo:2\nrun echo hi\n")
    assert r == Recipe("solo", "2", (), (r.steps[0],))
    assert r.voice == Voice()
    assert r.settings == Settings()
    assert r.react == ()


@pytest.mark.tier1
def test_backcompat_flipped_reserved_cases_now_parse():
    # was: parse_recipe("image t:1\nvoice\n") raised "phase 3"
    r = parse_recipe('image t:1\nvoice\n  hello say "hi"\n')
    assert r.voice.hello == (SayAction("hi"),)
    # was: 'hint tries 3 say hi' raised "phase 3"
    r1 = parse_recipe('image t:1\nstage\n  say "x"\n  solve echo hi\n  hint tries 3 say "hi"\n')
    assert r1.stages[0].hints[0].condition == TriesCond(3)
    # was: 'on pass say "yo"' raised "phase 3"
    r2 = parse_recipe('image t:1\nstage\n  say "x"\n  solve echo hi\n  on pass say "yo"\n')
    assert r2.stages[0].on_pass == (SayAction("yo"),)


@pytest.mark.tier1
@pytest.mark.parametrize(
    ("text", "match"),
    [
        ('image t:1\nstage\n  say "x"\n  solve echo hi\n  hint bogus 3 say "hi"\n', "unknown hint condition"),
        ('image t:1\nstage\n  say "x"\n  solve echo hi\n  hint tries 3\n', "requires an action"),
        ('image t:1\nstage\n  say "x"\n  solve echo hi\n  hint tries x say "h"\n', "needs an integer"),
        ('image t:1\nstage\n  say "x"\n  solve echo hi\n  hint output "ERR\n', "unterminated"),
        ('image t:1\nstage\n  say "x"\n  solve echo hi\n  check say "no"\n', "requires an 'exec"),
        ('image t:1\nstage\n  say "x"\n  solve echo hi\n  on pass show art.txt\n', "show file"),
        ("image t:1\nsettings\n  type-mode turbo\n", "type-mode must be"),
        ("image t:1\nsettings\n  pager on\nsettings\n  pager off\n", "duplicate 'settings'"),
        ('image t:1\nvoice\n  yo say "hi"\n', "unknown voice directive"),
        ("image t:1\nreact do exec f.sh\n", "react must be"),
        ('image t:1\nstage\n  say "x"\n  solve echo hi\n  say "loose"\n', "one `say`"),
    ],
)
def test_parse_errors(text, match):
    with pytest.raises(ValueError, match=match):
        parse_recipe(text)


@pytest.mark.tier1
def test_observe_bool_parses_into_existence_paths():
    r = parse_recipe('image t:1\nstage\n  say "x"\n  solve touch /f\n  observe bool /usr/games/sl /var/run\n')
    s = r.stages[0]
    assert s.observe_bool == ("/usr/games/sl", "/var/run")
    assert s.observe == () and s.match_output is False


@pytest.mark.tier1
def test_accept_cmd_ok_requires_a_successful_exit():
    # `accept cmd "…" ok`: the command must also exit 0 -- a run of cmatrix that dies on a
    # missing library is not «запустил cmatrix».
    r = parse_recipe('image t:1\nstage\n  say "x"\n  accept cmd "cmatrix" ok\n  accept cmd "sl"\n')
    assert r.stages[0].accept_cmds == ("cmatrix", "sl")
    assert r.stages[0].accept_ok is True
    plain = parse_recipe('image t:1\nstage\n  say "x"\n  accept cmd "cmatrix"\n')
    assert plain.stages[0].accept_ok is False
    with pytest.raises(ValueError, match="accept cmd"):
        parse_recipe('image t:1\nstage\n  say "x"\n  accept cmd "cmatrix" nope\n')


@pytest.mark.tier1
def test_block_rule_parse():
    """`block <cmd> match|unless "<ERE>" say "<msg>"` -- refuse a command by its arguments."""
    r = parse_recipe('image t:1\nstage\n  say "x"\n  solve cd /home/student/a\n  observe output\n'
                     '  block cd unless "^cd +/home/student/" say "no no no, mister fish!"\n'
                     '  block cat match "^sudo " say "Сначала без sudo"\n')
    b = r.stages[0].blocks
    assert [(x.base, x.mode, x.pattern, x.message) for x in b] == [
        ("cd", "unless", "^cd +/home/student/", "no no no, mister fish!"),
        ("cat", "match", "^sudo ", "Сначала без sudo")]
    with pytest.raises(ValueError, match="block"):
        parse_recipe('image t:1\nstage\n  say "x"\n  solve true\n  observe output\n'
                     '  block cd sometimes "x" say "y"\n')


@pytest.mark.tier1
def test_top_level_block_rule_guards_every_stage():
    """A `block` before the stages holds in every stage, after the stage's own rules (2026-10-27)."""
    r = parse_recipe('image t:1\n'
                     'block docker match "^docker +run +wiki$" say "Запусти его в фоне"\n'
                     'say "x"\n'
                     'stage\n  solve true\n  observe output\n'
                     '  block cd match "^cd" say "Без cd"\n'
                     'stage\n  solve true\n  observe output\n')
    first, second = (s.blocks for s in r.stages)
    assert [(b.base, b.message) for b in first] == [("cd", "Без cd"), ("docker", "Запусти его в фоне")]
    assert [(b.base, b.pattern) for b in second] == [("docker", "^docker +run +wiki$")]
    with pytest.raises(ValueError, match="block"):
        parse_recipe('image t:1\nblock docker sometimes "x" say "y"\nsay "x"\nstage\n  solve true\n  observe output\n')


@pytest.mark.tier1
def test_apply_action_parse_and_meta_round_trip():
    from hashpass.recipe.model import ApplyAction  # noqa: PLC0415
    from hashpass.taskstore import _action_from_dict, _action_to_dict  # noqa: PLC0415
    r = parse_recipe('image t:1\nstage\n  say "x"\n  solve true\n  observe output\n'
                     '  on enter apply rehide\n')
    assert r.stages[0].on_enter == (ApplyAction("rehide"),)
    assert _action_from_dict(_action_to_dict(ApplyAction("rehide"))) == ApplyAction("rehide")


@pytest.mark.tier1
def test_check_live_parses_a_shell_command_for_the_live_machine():
    """`check live <cmd>`: the command runs in the student's LIVE machine (containers, services)."""
    r = parse_recipe('image t:1\nstage\n  say "x"\n  solve docker run -d web\n'
                     '  check live docker ps --format "{{.Image}}" | grep -qx web\n')
    st = r.stages[0]
    assert st.check is None
    assert st.check_live == 'docker ps --format "{{.Image}}" | grep -qx web'


@pytest.mark.tier1
@pytest.mark.parametrize("text", [
    'image t:1\nstage\n  say "x"\n  solve true\n  check live true\n  check exec a.sh\n',
    'image t:1\nstage\n  say "x"\n  solve true\n  check exec a.sh\n  check live true\n',
    'image t:1\nstage\n  say "x"\n  solve true\n  check live\n',
])
def test_check_live_rejects_duplicates_and_empty(text):
    with pytest.raises(ValueError, match="check"):
        parse_recipe(text)


@pytest.mark.tier1
def test_user_directive_sets_owner_of_following_copies():
    # `user student` (как USER в Dockerfile): следующие copy кладут файлы от его имени;
    # до неё — от root. На run не влияет.
    recipe = parse_recipe("image t:1\ncopy a /opt/a\nuser student\ncopy b /home/student/b\n"
                          "run chown x y\nuser root\ncopy c /etc/c\n")
    assert recipe.steps == (
        CopyStep("a", "/opt/a"),
        CopyStep("b", "/home/student/b", owner="student"),
        RunStep("chown x y"),
        CopyStep("c", "/etc/c"),
    )


@pytest.mark.tier1
def test_user_directive_needs_one_name():
    with pytest.raises(ValueError, match="user"):
        parse_recipe("image t:1\nuser\n")


@pytest.mark.tier1
def test_an_output_hint_spells_a_line_break_as_backslash_n():
    text = ('image t:1\nstage\n  say "x"\n  solve echo hi\n'
            '  hint output "\\n1b2c3\\n" say "piece"\n'
            '  hint output "a\\\\b" say "slash"\n')
    hints = parse_recipe(text).stages[0].hints
    assert hints[0].condition == OutputCond("\n1b2c3\n")
    assert hints[1].condition == OutputCond("a\\b")        # \\ stays one backslash


@pytest.mark.tier1
def test_ports_declare_what_the_machine_shows_the_computer():
    # 2026-12-21: «просто в Taskfile добавь директиву проброса портов … как в docker». A declared
    # port of the machine is opened on the student's computer (127.0.0.1) for the whole console:
    # under the same number, as `host:guest` under another one (the only way for the machine's
    # port below 1024), `/udp` for UDP.
    text = ('image t:1\nports 3000 1053:53/udp 8080:80\n'
            'stage\n  say "x"\n  solve echo hi\n'
            'ports 3000, 5432\n')                 # lines add up; a repeat is not a second port
    r = parse_recipe(text)
    assert r.ports == (PublishedPort(host=3000, guest=3000), PublishedPort(host=1053, guest=53, proto="udp"),
                       PublishedPort(host=8080, guest=80), PublishedPort(host=5432, guest=5432))


@pytest.mark.tier1
@pytest.mark.parametrize(("line", "complaint"), [
    ("ports", "ports wants"),
    ("ports abc", "ports wants"),
    ("ports 0", "1-65535"),
    ("ports 70000", "1-65535"),
    ("ports 3000/sctp", "ports wants"),
    ("ports 80", "1024"),            # lower ports need root on the student's computer
    ("ports 80:8080", "1024"),
    ("ports 3000 3000:80", "twice"),  # one port of the computer cannot serve two of the machine
])
def test_a_bad_ports_line_is_refused(line, complaint):
    with pytest.raises(ValueError, match=complaint):
        parse_recipe(f'image t:1\n{line}\nstage\n  say "x"\n  solve echo hi\n')
