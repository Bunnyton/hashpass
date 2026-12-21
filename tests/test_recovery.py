"""Tier1: the client's one-time pass over what the device proved (design 2026-12-21)."""
# ruff: noqa: ANN202, ANN003, ARG002, EM101, PLR0913
import io
import json
import urllib.error

import pytest

from hashpass import recovery
from hashpass.attempts import save_solution

SINCE = recovery.RECOVER_SINCE          # 2026-11-21 00:00 Moscow = 2026-11-20T21:00:00Z
URL, USER, TOKEN = "https://pool.example", "stud", "tok"
NEW = SINCE + 3600                      # an hour into the pool's gap
OLD = SINCE - 3600                      # the day before it: the pool's own record is complete
NOV23, NOV23_ISO = 1795420522, "2026-11-23T07:55:22Z"


def _http(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(b"{}"))


def _cmd(n: int = 0) -> dict:
    return {"command": f"c{n}", "output": f"o{n}\n", "ts": "t", "typing": 1.0, "pasted": False}


def _session(ref: str, sid: str = "a" * 32, *, updated: float = NEW, final: str = "passed") -> dict:
    return {"ref": ref, "session_id": sid, "started": updated - 60, "updated": updated, "final": final,
            "truncated": False, "entries": [_cmd(0), _cmd(1)]}


def _mark(root, **marks: str) -> None:
    """Add `ref -> <ISO date>` to solved.json, as `mark_solved` writes it."""
    path = root / "solved.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    path.write_text(json.dumps(data | {ref: {"at": at} for ref, at in marks.items()}), encoding="utf-8")


class _Pool:
    """Answers like the pool: credits what it knows, once; can be offline or too old for /recover."""

    def __init__(self, known: tuple[str, ...] = ("ns/a:1", "ns/b:1")) -> None:
        self.known, self.credited, self.asked, self.sent = set(known), set(), [], []
        self.offline = self.old = False

    def recover(self, proofs: list[dict], *, token: str) -> dict[str, str]:
        if self.old:
            raise _http(404)
        if self.offline:
            raise urllib.error.URLError("down")
        self.asked.append(proofs)
        out: dict[str, str] = {}
        for proof in proofs:
            ref = proof["ref"]
            if ref not in self.known:
                out[ref] = "unknown"
            elif ref in self.credited:
                out[ref] = "passed"
            else:
                self.credited.add(ref)
                out[ref] = "restored"
        return out

    def attempt(self, ref, sid, seq, entries, *, final=None, token):
        if self.offline:
            raise urllib.error.URLError("down")
        return {"length": seq + len(entries)}

    def submit(self, ref, digest, *, passed, token, **_kw):
        # The course moved on since: the saved digest fits no revision any more.
        self.sent.append(ref)
        return {"status": "failed", "reason": "digest-mismatch"}


@pytest.mark.tier1
def test_cutoff_is_midnight_in_moscow_on_the_21st():
    assert SINCE == 1795208400               # noqa: PLR2004  (2026-11-20T21:00:00Z)


@pytest.mark.tier1
def test_proofs_join_marks_and_sessions_since_the_cutoff(tmp_path):
    _mark(tmp_path, **{"ns/old:1": "2026-11-05T21:07:28Z", "ns/a:1": NOV23_ISO, "ns/broken": "yesterday"})
    save_solution(tmp_path, "ns/a:1", _session("ns/a:1"))
    save_solution(tmp_path, "ns/b:1", _session("ns/b:1"))                    # a pass that outlived its mark
    save_solution(tmp_path, "ns/c:1", _session("ns/c:1", final="abandoned"))  # no pass, no proof
    save_solution(tmp_path, "ns/d:1", _session("ns/d:1", updated=OLD))        # solved before the gap
    proofs = recovery.local_proofs(tmp_path)
    assert set(proofs) == {"ns/a:1", "ns/b:1"}
    assert proofs["ns/a:1"]["at"] == NOV23 and proofs["ns/a:1"]["session"]["ref"] == "ns/a:1"
    assert proofs["ns/b:1"] == {"ref": "ns/b:1", "at": NEW, "session": _session("ns/b:1")}


@pytest.mark.tier1
def test_a_mark_before_the_cutoff_stays_out_even_with_a_later_session(tmp_path):
    """Pulled solutions get a fresh mark (`sync_solutions`): a task solved before the gap is not ours to restore."""
    _mark(tmp_path, **{"ns/a:1": "2026-11-05T21:07:28Z"})
    save_solution(tmp_path, "ns/a:1", _session("ns/a:1", updated=OLD))
    assert recovery.local_proofs(tmp_path) == {}


@pytest.mark.tier1
def test_recover_credits_the_pool_and_marks_the_account_once(tmp_path):
    _mark(tmp_path, **{"ns/a:1": NOV23_ISO, "ns/b:1": NOV23_ISO, "ns/gone:1": NOV23_ISO})
    save_solution(tmp_path, "ns/a:1", _session("ns/a:1"))
    pool = _Pool()
    assert recovery.recover(tmp_path, pool, URL, USER, TOKEN) == (2, True)
    assert pool.credited == {"ns/a:1", "ns/b:1"} and pool.sent == []
    assert [p["ref"] for p in pool.asked[0]] == ["ns/a:1", "ns/b:1", "ns/gone:1"]
    assert not recovery.pending(tmp_path, URL, USER)
    assert recovery.recover(tmp_path, pool, URL, USER, TOKEN) == (0, True)
    assert len(pool.asked) == 1                           # the scan never runs again for this account
    marks = json.loads((tmp_path / "recovered.json").read_text(encoding="utf-8"))
    assert (marks["pool.example/stud"]["restored"], marks["pool.example/stud"]["since"]) == (
        2, "2026-11-20T21:00:00Z")


@pytest.mark.tier1
def test_recover_waits_while_the_pool_cannot_answer(tmp_path):
    _mark(tmp_path, **{"ns/a:1": NOV23_ISO})
    pool = _Pool()
    pool.offline = True
    assert recovery.recover(tmp_path, pool, URL, USER, TOKEN) == (0, False)
    pool.offline, pool.old = False, True                 # the client updated before the pool did
    assert recovery.recover(tmp_path, pool, URL, USER, TOKEN) == (0, False)
    assert not (tmp_path / "recovered.json").exists() and recovery.pending(tmp_path, URL, USER)
    pool.old = False
    assert recovery.recover(tmp_path, pool, URL, USER, TOKEN) == (1, True)


def _flat_outbox(tmp_path) -> list[str]:
    """Three flat outbox records: one passed in the gap, one from before it, one abandoned."""
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    item = {"ref": "ns/a:1", "seq": 0, "entries": [_cmd(0)], "final": "passed",
            "result": {"digest": "d", "history": [], "authenticity": {"verdict": "typed", "typed": 1, "pasted": 0}}}
    names = []
    for sid, at, changes in (("b" * 32, NEW, {}), ("e" * 32, OLD, {}), ("f" * 32, NEW, {"final": "abandoned", "result": None})):
        name = f"{int(at * 1e9)}-{sid}.json"
        (outbox / name).write_text(json.dumps(item | {"session_id": sid} | changes), encoding="utf-8")
        names.append(name)
    return names


@pytest.mark.tier1
def test_recover_replays_the_flat_outbox_then_sends_the_proofs(tmp_path):
    _passed, before, abandoned = _flat_outbox(tmp_path)
    _mark(tmp_path, **{"ns/a:1": NOV23_ISO})
    pool = _Pool(known=("ns/a:1",))
    assert recovery.recover(tmp_path, pool, URL, USER, TOKEN) == (1, True)
    assert pool.sent == ["ns/a:1"]                       # replayed first; the pool answered «failed» …
    assert pool.credited == {"ns/a:1"}                   # … so the proof credits it after all
    assert sorted(p.name for p in (tmp_path / "outbox").glob("*.json")) == sorted([before, abandoned])


@pytest.mark.tier1
def test_an_undelivered_outbox_record_keeps_the_recovery_open(tmp_path):
    _flat_outbox(tmp_path)
    pool = _Pool(known=("ns/a:1",))
    pool.offline = True
    assert recovery.recover(tmp_path, pool, URL, USER, TOKEN) == (0, False)
    assert recovery.pending(tmp_path, URL, USER)
    assert len(list((tmp_path / "outbox").glob("*.json"))) == 3   # noqa: PLR2004

@pytest.mark.tier1
def test_each_account_on_the_device_is_served_once(tmp_path):
    _mark(tmp_path, **{"ns/a:1": NOV23_ISO})
    pool = _Pool()
    assert recovery.recover(tmp_path, pool, URL, USER, TOKEN) == (1, True)
    assert recovery.pending(tmp_path, URL, "other")
    assert recovery.recover(tmp_path, pool, URL, "other", TOKEN) == (0, True)   # its own round; the pool had the credit
    assert pool.asked[1][0]["ref"] == "ns/a:1"
    assert not recovery.pending(tmp_path, URL, "other")
    assert recovery.pending(tmp_path, "https://another-pool", USER)


@pytest.mark.tier1
def test_a_device_with_nothing_to_restore_is_done_at_once(tmp_path):
    pool = _Pool()
    assert recovery.recover(tmp_path, pool, URL, USER, TOKEN) == (0, True)
    assert pool.asked == [] and not recovery.pending(tmp_path, URL, USER)


@pytest.mark.tier1
def test_large_sessions_are_sent_in_separate_requests(tmp_path):
    big = _cmd(0) | {"output": "o" * 400_000}
    for i, name in enumerate("abcd"):
        save_solution(tmp_path, f"ns/{name}:1", _session(f"ns/{name}:1", sid=f"{i:032x}") | {"entries": [big]})
    pool = _Pool(known=tuple(f"ns/{name}:1" for name in "abcd"))
    assert recovery.recover(tmp_path, pool, URL, USER, TOKEN) == (4, True)
    assert [len(batch) for batch in pool.asked] == [2, 2]   # ~400 KB of output each: two per request


@pytest.mark.tier1
def test_an_unreadable_marker_counts_as_not_done(tmp_path):
    (tmp_path / "recovered.json").write_text("{not json", encoding="utf-8")
    assert recovery.pending(tmp_path, URL, USER)           # the pass runs again; the pool makes it idempotent
