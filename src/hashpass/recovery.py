"""
One-time restore of the credits a device proved but the pool never got (design 2026-12-21).

The pool credited almost nothing of what was solved between 2026-11-21 and 2026-12-19. The proof
stayed on the students' devices: `solved.json` (the mark), `solutions/` (the passed session) and
the outbox as it was before 2026-11-29 (one folder, no account in the path). At the first session
of an account on a device, `recover` sends what the pool lacks; once the pool has answered for
every proof, the account is written to `recovered.json` and the scan never runs for it again.
"""
from __future__ import annotations

import json
import urllib.error
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING

from hashpass.attempts import send_pending
from hashpass.imagestore.store import _write_json_atomic, registry_key

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

RECOVER_SINCE = datetime(2026, 11, 21, tzinfo=timezone(timedelta(hours=3))).timestamp()   # 00:00 in Moscow
_MARK = "recovered.json"
_BATCH_BYTES = 1_000_000        # session text per request: a few hundred KB of output at most
_UNANSWERED = (urllib.error.URLError, RuntimeError, OSError, ValueError)   # offline, or a pool without /recover


def _read(path: Path) -> object:
    """Parse a JSON file, or None when it is missing, torn or corrupt."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _epoch(value: object) -> float | None:
    """Return the moment a record names: `solved.json` keeps `at` as `2026-11-23T07:55:22Z` (UTC)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except (TypeError, ValueError):
        return None


def _iso(sec: float) -> str:
    return datetime.fromtimestamp(sec, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_proofs(root: Path, *, since: float = RECOVER_SINCE) -> dict[str, dict[str, object]]:
    """
    Return what this device proved solved at or after `since`: {ref: {ref, at, session?}}.

    A mark in `solved.json` is a proof by itself; a saved passed session under `solutions/` is one
    too, and joins the mark of the same task (the later of the two moments counts). Neither knows
    the account it belonged to: the one signing in here gets it (user, 2026-12-21).
    """
    proofs: dict[str, dict[str, object]] = {}
    marks = _read(root / "solved.json")
    for ref, mark in (marks.items() if isinstance(marks, dict) else []):
        at = _epoch(mark.get("at") if isinstance(mark, dict) else None)
        if at is not None and at >= since:
            proofs[str(ref)] = {"ref": str(ref), "at": at}
    for path in sorted((root / "solutions").glob("*.json")):
        rec = _read(path)
        if not isinstance(rec, dict) or rec.get("final") != "passed":
            continue
        at, ref = _epoch(rec.get("updated")), str(rec.get("ref") or "")
        if not ref or at is None or at < since:
            continue
        proof = proofs.setdefault(ref, {"ref": ref, "at": at})
        proof["at"] = max(proof["at"], at)
        proof["session"] = rec
    return proofs


def _queued_before_accounts(root: Path, *, since: float) -> list[Path]:
    """
    Return the passed submissions from `since` on in the outbox as it was before 2026-11-29.

    One folder then, no account in the path (`outbox/<ns>-<sid>.json`); readable records only.
    """
    queued = []
    for path in sorted((root / "outbox").glob("*.json")):
        item = _read(path)
        if not isinstance(item, dict) or item.get("final") != "passed" or not isinstance(item.get("result"), dict):
            continue
        stamp = path.name.partition("-")[0]
        at = _epoch(int(stamp) / 1e9) if stamp.isdigit() else None
        if at is None:
            try:
                at = path.stat().st_mtime
            except OSError:
                continue
        if at >= since:
            queued.append(path)
    return queued


def _marks(root: Path) -> dict[str, dict[str, object]]:
    """Return the accounts whose recovery the pool answered: {pool/user: {at, restored, since}}."""
    data = _read(root / _MARK)
    return data if isinstance(data, dict) else {}


def _scope(url: str, user: str) -> str:
    return f"{registry_key(url)}/{user}"


def pending(root: Path, url: str, user: str) -> bool:
    """Whether `user`'s recovery on this device still owes the pool a round."""
    return _scope(url, user) not in _marks(root)


def _batches(proofs: list[dict[str, object]], limit: int = _BATCH_BYTES) -> Iterator[list[dict[str, object]]]:
    """Group the proofs so that one request carries about `limit` bytes of session text."""
    batch: list[dict[str, object]] = []
    size = 0
    for proof in proofs:
        bulk = len(json.dumps(proof.get("session") or {}, ensure_ascii=False))
        if batch and size + bulk > limit:
            yield batch
            batch, size = [], 0
        batch.append(proof)
        size += bulk
    if batch:
        yield batch


def recover(root: Path, client, url: str, user: str, token: str) -> tuple[int, bool]:
    """
    Credit `user` with what this device proved since 2026-11-21; (credits the pool lacked, finished).

    Not finished -- offline, or a pool without `/recover` (the client updated first) -- leaves no
    mark, so the next session tries again. A repeated round is harmless: what the pool already
    credited stays as it is. The marks, the saved sessions and the old flat outbox carry no
    account: the one signing in on this device gets them (user, 2026-12-21).
    """
    scope = _scope(url, user)
    if scope in _marks(root):
        return 0, True
    restored, settled = 0, True
    for path in _queued_before_accounts(root, since=RECOVER_SINCE):
        verdict = send_pending(client, path, token)
        if verdict is None and path.exists():
            settled = False                     # not delivered: offline, or another process is sending it
        else:
            restored += bool(verdict and verdict.get("status") == "passed")
    proofs = list(local_proofs(root).values())
    try:
        for batch in _batches(proofs):
            answered = client.recover(batch, token=token)
            restored += sum(status == "restored" for status in answered.values())
    except _UNANSWERED:
        settled = False
    if settled:
        root.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(root / _MARK, _marks(root) | {
            scope: {"at": _iso(datetime.now().timestamp()), "restored": restored, "since": _iso(RECOVER_SINCE)}})
    return restored, settled
