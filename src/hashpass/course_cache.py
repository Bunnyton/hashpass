"""Last authorized catalog for each pool, account, course and architecture."""
import hashlib
import json
import urllib.error
from dataclasses import dataclass
from functools import cached_property
from http import HTTPStatus
from http.client import IncompleteRead
from pathlib import Path

from hashpass.architecture import SUPPORTED_ARCHES, current_arch
from hashpass.imagestore.store import ImageStore, _write_json_atomic, registry_key
from hashpass.registry.remote import PoolUnavailableError, RemoteRegistry
from hashpass.taskdigest import task_digest


def revision(row: dict) -> str:
    """Concrete course revision, or the tag on a legacy pool."""
    ref = str(row["ref"])
    return f"{ref}_v{row['n']}" if row.get("n") else ref


def _matches(store: ImageStore, ref: str, digest: str) -> bool:
    if not store.exists(ref):
        return False
    task = store.get(ref).layer.parent / "task"
    return (task / "task-meta.json").is_file() and (not digest or task_digest(task) == digest)


def local_revision(store: ImageStore, row: dict) -> str | None:
    """Use only a grader previously served to this account in this course."""
    ref = revision(row)
    if _matches(store, ref, row.get("digest") or ""):
        return ref
    old = row.get("offline_ref")
    return old if old and _matches(store, old, row["offline_digest"]) else None


def unavailable(exc: Exception) -> bool:
    """Identify request failures for which an offline catalog is appropriate."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= HTTPStatus.INTERNAL_SERVER_ERROR
    return isinstance(exc, (PoolUnavailableError, urllib.error.URLError, ConnectionError, TimeoutError, IncompleteRead))


def _catalog_path(root: Path, url: str, user: str, course: str | None, arch: str) -> Path:
    scope = [registry_key(url), user, course]
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    return root / "catalog-cache" / arch / f"{key}.json"


def move_pool(root: Path, previous: str, current: str, user: str, course: str | None) -> None:
    """Copy the last authorized catalog to the new origin when it has no catalog yet."""
    for arch in SUPPORTED_ARCHES:
        source = _catalog_path(root, previous, user, course, arch)
        target = _catalog_path(root, current, user, course, arch)
        if source != target and source.is_file() and not target.exists():
            try:
                snapshot = json.loads(source.read_text(encoding="utf-8"))
                _write_json_atomic(target, snapshot)
            except (OSError, ValueError):
                continue


@dataclass
class CourseCatalog:
    """The catalog last seen by one signed-in student on this machine."""

    root: Path
    url: str
    user: str

    @cached_property
    def path(self) -> Path:
        return _catalog_path(self.root, self.url, self.user, RemoteRegistry(self.url).course, current_arch())

    def cached(self) -> list[dict] | None:
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))["entries"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if isinstance(rows, list) and all(isinstance(r, dict) and "ref" in r and "number" in r for r in rows):
            return rows
        return None

    def fetch(self, client: RemoteRegistry, token: str, store: ImageStore) -> tuple[list[dict], bool]:
        """Only a transport failure or unavailable service may reuse an authorized snapshot."""
        path = self.path
        try:
            rows = client.catalog(token=token)
        except (OSError, PoolUnavailableError, IncompleteRead) as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code in (
                    HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND):
                path.unlink(missing_ok=True)
            cached = self.cached()
            if not unavailable(exc) or cached is None:
                raise
            return cached, False
        self._save(rows, store, path)
        return rows, True

    def _save(self, rows: list[dict], store: ImageStore, path: Path) -> None:
        previous = {r["ref"]: r for r in self.cached() or []}
        for row in rows:
            old = previous.get(row["ref"])
            if old and (old.get("available", True) or old.get("preview")):
                if revision(old) != revision(row) and _matches(store, revision(old), old.get("digest") or ""):
                    row.update(offline_ref=revision(old), offline_digest=old.get("digest") or "")
                elif old.get("offline_ref"):
                    row.update(offline_ref=old["offline_ref"], offline_digest=old["offline_digest"])
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(path, {"entries": rows})


def retained_refs(store: ImageStore) -> set[str]:
    """Keep revisions needed by other cached courses, including a usable copy during updates."""
    refs = set()
    for path in (store.root.parent / "catalog-cache" / store.architecture).glob("*.json"):
        for row in json.loads(path.read_text(encoding="utf-8"))["entries"]:
            refs.add(revision(row))
            if row.get("offline_ref") and not _matches(store, revision(row), row.get("digest") or ""):
                refs.add(row["offline_ref"])
    return refs


def prune_completed(store: ImageStore, refs: list[str]) -> None:
    """Keep cache maintenance best effort if a snapshot was removed or is unreadable."""
    try:
        keep = retained_refs(store)
    except (KeyError, TypeError, ValueError, OSError):
        return
    store.prune_revisions(refs, retained_refs=keep)
