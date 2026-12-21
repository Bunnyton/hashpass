"""Validate rich StageMeta/TaskMeta JSON round-trip (actions, hints, voice, settings, react)."""
import json

import pytest

from hashpass.recipe.model import (
    CmdCond,
    ExecAction,
    HintRule,
    IdleCond,
    OutputCond,
    PublishedPort,
    SayAction,
    Settings,
    ShowFileAction,
    TriesCond,
    Voice,
)
from hashpass.taskstore import (
    StageMeta,
    TaskMeta,
    load_meta,
    meta_from_dict,
    meta_to_dict,
    save_meta,
)


def _meta() -> TaskMeta:
    return TaskMeta(
        image_ref="log-archive:1",
        stages=(
            StageMeta(
                message="collect", neutral=("ls", "cd"), check=None,
                on_enter=(ExecAction("seed.sh"),),
                on_pass=(SayAction("first!"), ShowFileAction("art/ok.txt")),
                acceptance="derived",
                hints=(
                    HintRule(TriesCond(5), SayAction("look", dramatic=True)),
                    HintRule(CmdCond("grep", ("-r",), ("-i",)), ExecAction("h.sh")),
                    HintRule(IdleCond(90.0), ExecAction("idle.sh")),
                    HintRule(OutputCond("ERROR"), ShowFileAction("art/hit.txt")),
                ),
            ),
            StageMeta(message="verify", neutral=(), check="verify.sh",
                      on_enter=(), on_pass=(), acceptance="handler"),
            StageMeta(message="run it", neutral=(), check=None, on_enter=(), on_pass=(),
                      acceptance="command", accept_cmds=("grep -r ERROR", "rg ERROR")),
            StageMeta(message="show output", neutral=(), check=None, on_enter=(), on_pass=(),
                      acceptance="derived", match_output=True),
        ),
        readme="readme.txt",
        voice=Voice(hello=(SayAction("yo"), ExecAction("greet.sh")), bye=(SayAction("gg"),)),
        settings=Settings(type_mode="dramatic", type_speed=60, pager=True, similarity=80),
        react=(ExecAction("watch.sh"),),
        ports=(PublishedPort(host=3000, guest=3000), PublishedPort(host=1053, guest=53, proto="udp")),
    )


@pytest.mark.tier1
def test_meta_dict_round_trip():
    meta = _meta()
    assert meta_from_dict(meta_to_dict(meta)) == meta


@pytest.mark.tier1
def test_meta_json_string_round_trip():
    meta = _meta()
    assert meta_from_dict(json.loads(json.dumps(meta_to_dict(meta)))) == meta


@pytest.mark.tier1
def test_backcompat_missing_new_keys_default():
    m = meta_from_dict({"image_ref": "x:1", "stages": []})
    assert m.readme is None
    assert m.voice == Voice()
    assert m.settings == Settings()
    assert m.react == ()
    assert m.ports == ()


@pytest.mark.tier1
def test_stage_meta_accept_ok_round_trips(tmp_path):
    meta = TaskMeta(image_ref="t:1", stages=(
        StageMeta(message="run it", neutral=(), check=None, on_enter=(), on_pass=(),
                  acceptance="command", accept_cmds=("cmatrix",), accept_ok=True),))
    save_meta(meta, tmp_path / "task-meta.json")
    assert load_meta(tmp_path / "task-meta.json").stages[0].accept_ok is True
    plain = TaskMeta(image_ref="t:1", stages=(
        StageMeta(message="run it", neutral=(), check=None, on_enter=(), on_pass=(),
                  acceptance="command", accept_cmds=("sl",)),))
    save_meta(plain, tmp_path / "plain.json")
    assert load_meta(tmp_path / "plain.json").stages[0].accept_ok is False


@pytest.mark.tier1
def test_stage_meta_block_rules_round_trip(tmp_path):
    from hashpass.recipe.model import BlockRule  # noqa: PLC0415
    rule = BlockRule("rm", "unless", r"\*", "А где же звёздочка?")
    meta = TaskMeta(image_ref="t:1", stages=(
        StageMeta(message="", neutral=(), check=None, on_enter=(), on_pass=(),
                  acceptance="handler", blocks=(rule,)),))
    save_meta(meta, tmp_path / "m.json")
    assert load_meta(tmp_path / "m.json").stages[0].blocks == (rule,)
