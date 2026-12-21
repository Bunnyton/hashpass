"""Tier1: AttemptStore -- one file per console session, seq-gated appends, caps, rotation."""
# ruff: noqa: PLR2004, PT011
import pytest

from hashpass.registry.attempt_store import (
    AttemptStore,
    SeqMismatch,
    is_live,
    sanitize_entries,
)

SID = "a" * 32


def _e(cmd: str, out: str = "") -> dict:
    return {"command": cmd, "output": out, "ts": "t", "typing": 1.0, "pasted": False}


@pytest.mark.tier1
def test_append_in_order_and_seq_mismatch(tmp_path):
    st = AttemptStore(tmp_path)
    assert st.append("u", "ns/x:1", SID, 0, [_e("ls", "a\n"), _e("pwd", "/\n")], now=10) == 2
    with pytest.raises(SeqMismatch) as err:
        st.append("u", "ns/x:1", SID, 0, [_e("ls")], now=11)
    assert err.value.have == 2
    assert st.append("u", "ns/x:1", SID, 2, [_e("id")], now=12) == 3
    (rec,) = st.sessions("u", "ns/x:1")
    assert [e["command"] for e in rec["entries"]] == ["ls", "pwd", "id"]
    assert rec["entries"][0]["output"] == "a\n"
    assert rec["ref"] == "ns/x:1"
    assert rec["started"] == 10
    assert rec["updated"] == 12


@pytest.mark.tier1
def test_output_capped_and_session_truncated(tmp_path):
    big = "x" * (20 * 1024)
    (entry,) = sanitize_entries([_e("cat big", big)])
    assert len(entry["output"]) < 17 * 1024
    assert entry["output"].endswith("…обрезано")
    st = AttemptStore(tmp_path)
    seq = 0
    for _ in range(40):                      # 40 x 16 KiB > 512 KiB
        seq = st.append("u", "r:1", SID, seq, [_e("cat big", big)], now=1)
    (rec,) = st.sessions("u", "r:1")
    assert rec["truncated"] is True
    assert sum(len(e["output"]) for e in rec["entries"]) <= 512 * 1024


@pytest.mark.tier1
def test_rotation_keeps_ten_and_the_solution(tmp_path):
    st = AttemptStore(tmp_path)
    st.append("u", "r:1", "f" * 32, 0, [_e("good")], now=0)
    st.finish("u", "r:1", "f" * 32, "passed", now=0)
    for i in range(11):
        st.append("u", "r:1", f"{i:032x}", 0, [_e(f"try{i}")], now=i + 1)
    sessions = st.sessions("u", "r:1")
    assert len([s for s in sessions if s["final"] != "passed"]) == 10
    assert "0" * 32 not in {s["session_id"] for s in sessions}   # oldest attempt dropped
    assert st.solution("u", "r:1")["session_id"] == "f" * 32


@pytest.mark.tier1
def test_solutions_summary_and_live(tmp_path):
    st = AttemptStore(tmp_path)
    st.append("u", "r:1", SID, 0, [_e("ls")], now=100)
    assert is_live(st.sessions("u", "r:1")[0], now=150)
    assert not is_live(st.sessions("u", "r:1")[0], now=161)
    st.finish("u", "r:1", SID, "passed", now=120)
    assert st.solutions("u") == {"r:1": {"session_id": SID, "at": 120}}
    assert st.summary("u", now=130)["r:1"] == {"sessions": 1, "passed": True, "live": False}
    st.delete_user("u")
    assert st.sessions("u", "r:1") == []


@pytest.mark.tier1
def test_bad_session_id_rejected(tmp_path):
    with pytest.raises(ValueError):
        AttemptStore(tmp_path).append("u", "r:1", "../etc", 0, [_e("ls")])


@pytest.mark.tier1
def test_old_attempts_of_a_passed_task_expire_the_solution_stays(tmp_path):
    day = 24 * 3600
    st = AttemptStore(tmp_path)
    st.append("u", "done:1", "1" * 32, 0, [_e("try")], now=0)                 # old attempt
    st.append("u", "done:1", "2" * 32, 0, [_e("win")], now=1)
    st.finish("u", "done:1", "2" * 32, "passed", now=1)
    st.append("u", "done:1", "3" * 32, 0, [_e("recent")], now=59 * day)    # not old yet
    st.append("u", "open:1", "4" * 32, 0, [_e("stuck")], now=0)            # task not passed
    st.summary("u", now=61 * day)
    assert {s["session_id"] for s in st.sessions("u", "done:1")} == {"2" * 32, "3" * 32}
    assert [s["session_id"] for s in st.sessions("u", "open:1")] == ["4" * 32]


@pytest.mark.tier1
def test_restore_keeps_a_device_session_once_under_the_same_caps(tmp_path):
    """The recovery of 2026-12-21: a passed session the student's device saved becomes the solution."""
    st = AttemptStore(tmp_path)
    big = "x" * (16 * 1024)
    rec = {"ref": "r:1", "session_id": SID, "started": 100.0, "updated": 190.0, "final": "passed",
           "entries": [_e(f"cmd{i}", big) for i in range(40)]}       # 40 x 16 KiB > 512 KiB
    assert st.restore("u", "r:1", rec, now=5000) is True
    sol = st.solution("u", "r:1")
    assert (sol["started"], sol["updated"], sol["final"], sol["truncated"]) == (100.0, 190.0, "passed", True)
    assert 0 < len(sol["entries"]) < 40 and sum(len(e["output"]) for e in sol["entries"]) <= 512 * 1024
    assert st.solutions("u") == {"r:1": {"session_id": SID, "at": 190.0}}
    assert st.restore("u", "r:1", rec | {"session_id": "d" * 32}) is False    # the first solution stays
    assert st.solution("u", "r:1")["session_id"] == SID
    assert st.restore("u", "r:2", rec | {"session_id": "../x"}) is False      # a bad id is refused
    assert st.restore("u", "r:2", rec | {"session_id": "d" * 32, "started": None, "updated": "soon"}, now=5000) is True
    assert (st.solution("u", "r:2")["started"], st.solution("u", "r:2")["updated"]) == (5000, 5000)   # no moments of its own
