"""
HTTP client to a pool registry server (stdlib urllib). Anonymous pull; mutations need a token.

Point base_url at your pool (loopback in tests, or the self-hosted pool). It must never be the
legacy server (no 185.x). Tokens are cached locally and reused until they expire.
"""
import contextlib
import dataclasses
import hashlib
import json
import os
import shutil
import ssl
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from time import time
from typing import BinaryIO, override

from hashpass.architecture import SUPPORTED_ARCHES, current_arch
from hashpass.imagestore.store import ImageStore, registry_key
from hashpass.pool import POOL_URL
from hashpass.registry.blob import (
    inspect_image_blob,
    pack_image_to_file,
    pack_task,
    unpack_image_file,
    unpack_task,
)
from hashpass.registry.creds import CredentialCache
from hashpass.registry.refs import closure_refs, normalize_ref, split_ref
from hashpass.registry.revisions import parse_version
from hashpass.registry.token import token_expiry
from hashpass.registry.wiki_store import WikiConflict

_TIMEOUT = 30
_DIGEST_HEADER = "X-Image-Digest"
_COPY_CHUNK = 1 << 20
_PROGRESS_CHUNK = 1 << 16    # finer reads when a download reports progress (smooth bars)

# Download progress: (ref, bytes so far, total bytes or None while unknown).
Progress = Callable[[str, int, int | None], None]
BeforeAlias = Callable[[dict[str, str]], None]

# The pool is reached directly (loopback in tests), so this client must NOT route through an
# ambient HTTP(S)_PROXY -- a sandbox/corp proxy would intercept 127.0.0.1 and answer 500. An empty
# ProxyHandler disables proxying for every request. For an HTTPS pool the certificate is always
# verified (the pool has a real certificate); HASHPASS_TLS_CAFILE pins a specific CA. There is
# no way to switch verification off and no silent fallback.
def _build_opener() -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [urllib.request.ProxyHandler({})]
    cafile = os.environ.get("HASHPASS_TLS_CAFILE")
    if cafile:
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=cafile)))
    return urllib.request.build_opener(*handlers)


class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    @override
    def redirect_request(self, req, fp, code, msg, headers, newurl) -> urllib.request.Request | None:
        target = urllib.parse.urlsplit(newurl)
        if target.scheme != "https" or target.netloc != urllib.parse.urlsplit(req.full_url).netloc:
            raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_PUBLIC = urllib.request.build_opener(urllib.request.ProxyHandler({}), _SameOriginRedirect())
_DIRECT = _build_opener()
_terminal_openers: dict[str, urllib.request.OpenerDirector] = {}


def trust_terminal_listener(url: str, certificate: str) -> None:
    """In a terminal worker, authenticate the local listener using its own leaf certificate."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # The socket address can be loopback while the certificate names a public domain.
    # Trust only the leaf supplied by the launching server, never the system CA set here.
    context.load_verify_locations(cadata=certificate)
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context.check_hostname = False
    _terminal_openers[url] = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _SameOriginRedirect(), urllib.request.HTTPSHandler(context=context))


def _not_found_error(exc: urllib.error.HTTPError, ref: str) -> RuntimeError | None:
    """
    Turn a pool 404 into a readable RuntimeError (with the pool's «быть может, вы искали …?»).

    Any other status yields None: the caller re-raises its HTTPError untouched.
    """
    if exc.code != HTTPStatus.NOT_FOUND:
        return None
    try:
        payload = json.loads(exc.read())
    except (ValueError, UnicodeDecodeError, OSError):
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("error"), str) and payload["error"]:
        return RuntimeError(payload["error"])
    return RuntimeError(f"образ «{ref}» не найден на пуле")


# The course this process works in, per pool (spec 2026-10-21 §9): set by hashpass when the student
# picks a course; every client of that pool then reads tasks and gets credit through it.
_COURSES: dict[str, str] = {}


def use_course(url: str, course: str | None) -> None:
    """Make `course` (`owner/name`) the course every client of the pool at `url` works in."""
    key = registry_key(url)
    if course:
        _COURSES[key] = course
    else:
        _COURSES.pop(key, None)


class PoolUnavailableError(RuntimeError):
    """No transport connected to the configured pool."""


@dataclass
class RemoteRegistry:
    """HTTP pool client: anonymous pull, token-gated push/register/submit. Never point at 185.x."""

    base_url: str
    cache: CredentialCache | None = None
    sudo: bool = False
    # Read images AS this user: the pool gives a task's author/admin its latest push and everyone
    # else the approved version (moderation, 2026-10-14). Falls back to the cached token.
    token: str | None = None
    architecture: str = field(default_factory=current_arch)
    # A saved attempt keeps its original course even if the student switches in the TUI.
    course_override: str | None = None  # empty string explicitly selects the legacy catalog
    _resolved_base: str | None = field(default=None, init=False, repr=False, compare=False)
    # Downloads run in parallel (pull_many); the local unpack+meta write is serialized.
    _unpack_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False,
                                         compare=False)
    # pinned parents of the revisions the last `/closure` named (a pool with revisions)
    _closure_parents: dict[str, tuple[str, ...]] = field(default_factory=dict, init=False,
                                                         repr=False, compare=False)
    _closure_names: dict[str, str] = field(default_factory=dict, init=False, repr=False, compare=False)
    _closure_bases: dict[str, str] = field(default_factory=dict, init=False, repr=False,
                                           compare=False)
    _reused: set[str] = field(default_factory=set, init=False, repr=False, compare=False)
    # what the last `push` did per ref: {"ref": "x:1_v3", "n": 3, "unchanged": bool}
    last_push: list[dict[str, object]] = field(default_factory=list, init=False, repr=False,
                                               compare=False)

    def __post_init__(self) -> None:
        """Allow only architectures with an explicit pool transport."""
        if self.architecture not in SUPPORTED_ARCHES:
            msg = f"unsupported image architecture: {self.architecture}"
            raise ValueError(msg)

    def _check_store(self, store: ImageStore) -> None:
        if store.architecture != self.architecture:
            msg = f"client requests {self.architecture}, store holds {store.architecture}"
            raise ValueError(msg)

    @property
    def course(self) -> str | None:
        """The course this client reads tasks and gets credit through (None: no courses / old pool)."""
        if self.course_override is not None:
            return self.course_override or None
        return _COURSES.get(registry_key(self.base_url))

    def _cq(self, sep: str = "?") -> str:
        """Return the `course=` query for a task read (`sep` = '?' or '&'), '' without a course."""
        return f"{sep}course={urllib.parse.quote(self.course, safe='/')}" if self.course else ""

    def _bases(self) -> list[str]:
        """
        Candidate base URLs to try, best first, so the user need not spell out the scheme.

        A base resolved by a prior successful call is reused. Otherwise: no scheme -> try https
        then http; a bare http:// -> try it, then https:// (an http->https fallback for a
        TLS-only pool); an explicit https:// is used as given (never downgraded to plain http).
        """
        if self._resolved_base:
            return [self._resolved_base]
        raw = self.base_url.rstrip("/")
        if raw.startswith("https://"):
            return [raw]
        if raw.startswith("http://"):
            return [raw, "https://" + raw[len("http://"):]]
        return ["https://" + raw, "http://" + raw]

    def _open_once(self, req: urllib.request.Request, sink: BinaryIO | None = None,
                   on_bytes: Callable[[int, int | None], None] | None = None,
                   ) -> tuple[bytes, dict[str, str]]:
        """
        Open one request; return (body, headers). With `sink`, stream the body there instead.

        `on_bytes(done, total)` is called as a streamed body arrives (total from Content-Length).
        """
        def _drain(resp) -> tuple[bytes, dict[str, str]]:
            headers = dict(resp.headers.items())
            required = req.get_header("X-hashpass-require-architecture")
            if required and resp.headers.get("X-Hashpass-Architecture") != required:
                msg = f"{req.selector}: пул не подтвердил архитектуру arm64"
                raise ValueError(msg)
            if sink is None:
                return resp.read(), headers
            if on_bytes is None:
                shutil.copyfileobj(resp, sink, _COPY_CHUNK)
                return b"", headers
            length = headers.get("Content-Length", "")
            total = int(length) if length.isdigit() else None
            done = 0
            on_bytes(done, total)
            while chunk := resp.read(_PROGRESS_CHUNK):
                sink.write(chunk)
                done += len(chunk)
                on_bytes(done, total)
            return b"", headers
        opener = _terminal_openers.get(self.base_url, _PUBLIC if self.base_url == POOL_URL else _DIRECT)
        with opener.open(req, timeout=_TIMEOUT) as resp:
            return _drain(resp)

    def _request(self, method: str, path: str, *,  # noqa: PLR0913
                 data: bytes | BinaryIO | None = None,
                 headers: dict[str, str] | None = None, sink: BinaryIO | None = None,
                 on_bytes: Callable[[int, int | None], None] | None = None,
                 ) -> tuple[bytes, dict[str, str]]:
        """
        Like the old _send, but also returns response headers and can stream to `sink`.

        Auto-selects http/https; the first scheme that connects is cached for the rest of
        this client's life.
        """
        if self.architecture == "arm64":
            headers = {**(headers or {}), "X-Hashpass-Architecture": "arm64"}
        if self.architecture == "arm64" and path.startswith(("/image/", "/task/", "/closure/")):
            path = "/arch/arm64" + path
            headers["X-Hashpass-Require-Architecture"] = "arm64"
        last: Exception | None = None
        for base in self._bases():
            if hasattr(data, "seek"):
                data.seek(0)                        # a retried upload restarts the file
            req = urllib.request.Request(  # noqa: S310  (scheme is http/https by construction)
                f"{base}{path}", data=data, method=method, headers=dict(headers or {}))
            try:
                out = self._open_once(req, sink, on_bytes)
            except urllib.error.HTTPError:
                self._resolved_base = base          # the server answered -> this scheme is right
                raise
            except (urllib.error.URLError, ssl.SSLError, ConnectionError) as exc:
                last = exc                          # this scheme did not connect -> try the next
                if sink is not None:
                    sink.seek(0)
                    sink.truncate()
                continue
            self._resolved_base = base
            return out
        msg = (f"не удалось подключиться к пулу {self.base_url}: {last}. "
               "Проверьте адрес и что пул запущен.")
        raise PoolUnavailableError(msg) from last

    def _send(self, method: str, path: str, *, data: bytes | None = None,
              headers: dict[str, str] | None = None) -> bytes:
        """Send a request, discarding response headers (thin wrapper over `_request`)."""
        return self._request(method, path, data=data, headers=headers)[0]

    def _cache_token(self, token: str) -> None:
        expiry = token_expiry(token)
        if self.cache is not None and expiry is not None:
            self.cache.save(self.base_url, token, expiry)

    def _auth_token(self, token: str | None) -> str:
        if token is not None:
            return token
        if self.token is not None:
            return self.token
        if self.cache is not None:
            cached = self.cache.cached_token(self.base_url, now=time())
            if cached is not None:
                return cached
        msg = "this action requires a token; call login(...)/register(...) first"
        raise ValueError(msg)

    def _post_json(self, path: str, payload: dict[str, object],
                   *, token: str | None = None) -> dict[str, object]:
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        raw = self._send("POST", path, data=json.dumps(payload).encode("utf-8"), headers=headers)
        return json.loads(raw.decode("utf-8")) if raw else {}

    def _get_json(self, path: str, *, token: str | None = None) -> dict[str, object]:
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        return json.loads(self._send("GET", path, headers=headers).decode("utf-8"))

    def login(self, user: str, password: str) -> str:
        """Authenticate; cache and return a signed token. Server checks the PBKDF2 hash."""
        token = str(self._post_json("/login", {"user": user, "password": password})["token"])
        self._cache_token(token)
        return token

    def register(self, user: str, password: str, group: str, comment: str = "") -> str:
        """Register a new student (group required, comment free-form); cache and return the token."""
        token = str(self._post_json("/register", {
            "user": user, "password": password, "group": group, "comment": comment})["token"])
        self._cache_token(token)
        return token

    def user_exists(self, user: str) -> bool:
        """Return whether a login exists on the pool (public; enumeration is intentional)."""
        try:
            return bool(self._get_json(f"/users/{user}/exists").get("exists"))
        except (urllib.error.HTTPError, urllib.error.URLError, RuntimeError, ValueError):
            return True   # unknown -> assume yes and let the normal login flow proceed

    def me(self, *, token: str | None = None) -> dict[str, object]:
        """Return the authenticated user's profile {user, role, full_name, group, …}."""
        return self._get_json("/me", token=self._auth_token(token))

    def set_registration(self, *, open_: bool, token: str | None = None) -> dict[str, object]:
        """Admin: open or close self-registration on the pool."""
        return self._post_json("/admin/registration", {"open": open_},
                               token=self._auth_token(token))

    def set_role(self, user: str, role: str, *, token: str | None = None) -> dict[str, object]:
        """Admin: set a user's role (student/author/admin)."""
        return self._post_json("/admin/role", {"user": user, "role": role},
                               token=self._auth_token(token))

    def _push_token(self, token: str | None) -> str:
        return self._auth_token(token)

    def closure(self, ref: str) -> list[str]:
        """Return a ref's bottom-up `from` closure from the pool."""
        return self._closure(normalize_ref(ref))

    # --- images -----------------------------------------------------------------

    def _reader_headers(self) -> dict[str, str]:
        """Build Authorization for reading images, if this client knows who it is (else anonymous)."""
        token = self.token
        if token is None and self.cache is not None:
            token = self.cache.cached_token(self.base_url, now=time())
        return {"Authorization": f"Bearer {token}"} if token else {}

    def has_image(self, ref: str) -> bool:
        """Whether the pool holds `ref` (HEAD)."""
        name, version = split_ref(ref)
        try:
            self._request("HEAD", f"/image/{name}/{version}{self._cq()}", headers=self._reader_headers())
        except urllib.error.HTTPError as exc:
            if exc.code == HTTPStatus.NOT_FOUND:
                return False
            raise
        return True

    _has_image = has_image   # backwards-compatible name

    def image_digest(self, ref: str) -> str | None:
        """Return the pool's digest for `ref`; None when absent OR a legacy record without a digest."""
        name, version = split_ref(ref)
        try:
            _body, headers = self._request("HEAD", f"/image/{name}/{version}{self._cq()}",
                                           headers=self._reader_headers())
        except urllib.error.HTTPError as exc:
            if exc.code == HTTPStatus.NOT_FOUND:
                return None
            raise
        return headers.get(_DIGEST_HEADER) or None

    def image_head(self, ref: str) -> tuple[str | None, str | None]:
        """Return (the revision the pool serves for `ref`, its digest); (None, None) when absent."""
        name, version = split_ref(ref)
        try:
            _body, headers = self._request("HEAD", f"/image/{name}/{version}{self._cq()}",
                                           headers=self._reader_headers())
        except urllib.error.HTTPError as exc:
            if exc.code == HTTPStatus.NOT_FOUND:
                return None, None
            raise
        return headers.get("X-Image-Ref") or None, headers.get(_DIGEST_HEADER) or None

    def download_image(self, ref: str, dest: Path, *,
                       on_bytes: Callable[[int, int | None], None] | None = None) -> str:
        """
        Stream `ref`'s blob into `dest`, verifying sha256 against X-Image-Digest when present.

        Returns the digest ("" for a legacy record). On mismatch `dest` is removed and
        ValueError("digest mismatch …") is raised -- a torn download must never be unpacked.
        """
        name, version = split_ref(ref)
        with dest.open("wb") as sink:
            _body, headers = self._request("GET", f"/image/{name}/{version}{self._cq()}", sink=sink,
                                           on_bytes=on_bytes, headers=self._reader_headers())
        expected = headers.get(_DIGEST_HEADER, "")
        if not expected:
            return ""
        h = hashlib.sha256()
        with dest.open("rb") as f:
            for chunk in iter(lambda: f.read(_COPY_CHUNK), b""):
                h.update(chunk)
        if h.hexdigest() != expected:
            dest.unlink(missing_ok=True)
            msg = f"digest mismatch for {ref}: pool says {expected[:12]}…, got {h.hexdigest()[:12]}…"
            raise ValueError(msg)
        return expected

    def _get_image(self, ref: str) -> bytes:              # kept for tests / small images
        name, version = split_ref(ref)
        return self._send("GET", f"/image/{name}/{version}", headers=self._reader_headers())

    def _wants(self, ref: str, store: ImageStore, *, refresh: bool) -> bool:
        """Whether `ref` needs fetching: missing locally, or (`refresh`) present but digest-stale."""
        if not store.exists(ref):
            return True
        if not refresh:
            return False
        remote = self.image_digest(ref)
        return remote is not None and remote != store.get(ref).pool_digest

    def _pull_one(self, item: str, store: ImageStore, *, refresh: bool,
                  progress: Progress | None = None) -> bool:
        """
        Download one ref's blob into `<store>/.incoming/`, check it, unpack it; True if stored.

        The blob must declare exactly the requested ref (the server validates this only on
        PUT; a tampered pool could otherwise plant another name in the store). The temp file
        is removed on every path. Without `refresh`, a ref another worker stored meanwhile is
        skipped.
        """
        incoming = store.root / ".incoming"
        incoming.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=incoming, suffix=".tar.gz", delete=False) as tmp:
            path = Path(tmp.name)
        try:
            on_bytes = (lambda done, total: progress(item, done, total)) if progress else None
            digest = self.download_image(item, path, on_bytes=on_bytes)   # network (parallel)
            info = inspect_image_blob(path)                   # structure only, no extraction
            declared, requested = f"{info.name}:{info.version}", normalize_ref(item)
            req_name, _, req_version = requested.partition(":")
            is_revision = parse_version(req_version)[1] is not None
            # a revision's blob declares its repository and the tag it was pushed as (a `tag` or
            # a fork may name another one); anything else must declare exactly what was asked
            expected_name = self._closure_names.get(requested, req_name)
            if (info.name != expected_name) if is_revision else (declared != requested):
                msg = f"pool served {declared} for {requested}"
                raise ValueError(msg)
            with self._unpack_lock:                           # local unpack, serialized
                if not refresh and store.exists(item):
                    return False
                pinned = store.exists(item) and store.get(item).explicit_pull
                unpack_image_file(path, store, sudo=(True if self.sudo else None),
                                  as_ref=requested if is_revision else None,
                                  parents=self._closure_parents.get(requested))
                if pinned:
                    store.set_meta_field(item, "explicit_pull", value=True)
                if digest:
                    store.set_pool_digest(item, digest, registry=self.base_url)
            return True
        finally:
            path.unlink(missing_ok=True)

    def pull(self, ref: str, store: ImageStore, *, refresh: bool = False) -> list[str]:
        """
        Pull ref + its `from` closure (bottom-up), skipping refs already local (unless stale).

        A pool with revisions serves `x:1` as `x:1_v3`: it is stored under that name, and `x:1`
        becomes a local alias of it (like `docker pull` tags the image it fetched).
        """
        return self.pull_many([ref], store, workers=1, refresh=refresh)

    def _include_default(self, closures: dict[str, list[str]], default: str, store: ImageStore) -> None:
        """Resolve a missing default base, or reuse the live default already in a task's closure."""
        if default in closures:
            return
        bases = {self._closure_bases.get(chain[-1]) for chain in closures.values() if chain}
        if None in bases:
            if self.has_image(default):
                closures[default] = self._closure(normalize_ref(default))
        elif store.alias_of(default):
            # Older clients pulled the default tag with every task. Advance that floating
            # alias only when this closure actually supplies the same base repository and tag.
            for base in bases:
                if base:
                    name, version = split_ref(base)
                    tag, n, _ = parse_version(version)
                    if n is not None and (name, tag) == split_ref(default):
                        closures[default] = [base]
                        break

    def pull_many(self, refs: list[str], store: ImageStore, *, workers: int = 8,  # noqa: PLR0913
                  refresh: bool = False, progress: Progress | None = None,
                  fallback_base: str | None = None, before_alias: BeforeAlias | None = None,
                  pin: bool = True) -> list[str]:
        """
        Pull the effective closures in parallel and publish the requested tags after success.

        A task without a declared base can request the default via `fallback_base`.
        `before_alias` can install graders by exact revision while old tags still work.
        Explicitly requested numbered revisions are kept unless this is an internal pull.
        """
        self._check_store(store)
        with store.pull_lock():
            closures = {ref: self._closure(normalize_ref(ref)) for ref in refs}
            if fallback_base:
                self._include_default(closures, fallback_base, store)

            needed = list(dict.fromkeys(item for closure in closures.values() for item in closure))
            to_fetch = [item for item in needed if self._wants(item, store, refresh=refresh)]
            if progress is not None:
                for item in to_fetch:
                    progress(item, 0, None)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                stored = list(pool.map(
                    lambda item: self._pull_one(item, store, refresh=refresh, progress=progress),
                    to_fetch))

            targets = {ref: c[-1] for ref, c in closures.items() if c}
            if before_alias:
                before_alias({ref: targets[ref] for ref in refs})
            for item in needed:
                base = self._closure_bases.get(item)
                if base and store.get(item).base != base:
                    store.set_meta_field(item, "base", base)
            for ref, target in targets.items():
                asked = normalize_ref(ref)
                if asked != target:
                    store.set_alias(asked, target)
                elif pin and parse_version(split_ref(asked)[1])[1] is not None:
                    store.set_meta_field(asked, "explicit_pull", value=True)
            return [item for item, ok in zip(to_fetch, stored, strict=True) if ok]

    def _already_there(self, store: ImageStore, item: str) -> bool:
        """
        Whether the pool holds exactly the generation of `item` this machine last pushed/pulled.

        Not «the pool has this ref»: a rebuilt task keeps its version (`:1`), and an existence
        probe kept the OLD layer under the NEW Taskfile (cd-abs, 2026-10-12: students got the
        old key_here.txt). A local rebuild wipes the recorded digest, a legacy record has none
        -- both go out; a generation pushed from another machine and not rebuilt here is kept.
        """
        remote = self.image_digest(item)
        if remote is None:
            return False
        local = store.get(item).pool_digests.get(registry_key(self.base_url))
        return bool(local) and local == remote

    def begin(self, name: str, tag: str, *, token: str | None = None, base: str | None = None,  # noqa: PLR0913
              propose: bool = False, paired: bool = False, blobs: dict[str, str] | None = None) -> str:
        """
        Open a staging area for one revision of `name:tag` (built on `base`); return its id.

        `propose`: without the right to publish `name`, the pool opens it in one's fork instead
        (spec 2026-10-23 §3) -- `push_target` then says where the push really goes.
        """
        body: dict[str, object] = {"base": base} if base else {}
        if blobs:
            body["blobs"] = blobs
        if propose:
            body["propose"] = True
        prefix = "/multi" if paired else ""
        answer = self._post_json(f"{prefix}/revisions/{name}/{tag}", body, token=self._auth_token(token))
        if paired and answer.get("architectures") != list(SUPPORTED_ARCHES):
            msg = f"{name}:{tag}: пул не подтвердил поддержку пары amd64 и arm64"
            raise RuntimeError(msg)
        self._reused = set(answer.get("reused", [])) if paired else set()
        self.push_target = str(answer.get("name") or name)
        return str(answer["staging"])

    def commit(self, name: str, tag: str, staging: str, *, token: str | None = None,
               message: str = "") -> dict[str, object]:
        """Commit a staging area (+ what changed): {"ref": "name:tag_vN", "n": N} (+ "unchanged")."""
        body: dict[str, object] = {"staging": staging}
        if message:
            body["message"] = message
        return self._post_json(f"/revisions/{name}/{tag}/commit", body, token=self._auth_token(token))

    def push(self, store: ImageStore, ref: str, *, token: str | None = None,  # noqa: PLR0912, PLR0913, C901
             force: bool = False, task_dir: Path | None = None, publish: bool = False,
             block: str | None = None, extras: Callable[[str], None] | None = None,
             base: str | None = None, message: str = "", origin: str = "",
             variants: dict[str, ImageStore] | None = None) -> list[str]:
        """
        Push ref + its own `from` closure, bottom-up, each as one revision (spec 2026-10-21 §2.3).

        Per own ref: open a staging area, upload the image (unless the pool already holds this
        generation, or `force`), its `task/` (the target: `task_dir`; a parent: its own), and --
        for the target -- `extras(staging)` (Taskfile, README, sources); then commit. Pool
        revisions in the closure (`x:1_v2`, pulled) are not sent: the pool has them. Returns the
        new revisions; `last_push` says what each ref became (`unchanged` when nothing differed).
        `base` names the base image the refs were built on: the pool pins it like a parent.
        A paired push stages each architecture and its grader before the shared commit.
        A pool without revisions accepts only the legacy AMD64 push.
        """
        self._check_store(store)
        clients = self._push_clients(store, variants, ref)
        paired = len(clients) > 1
        auth = self._push_token(token)
        self.last_push = []
        made: list[str] = []
        for item in closure_refs(ref, store):
            name, version = split_ref(item)
            if parse_version(version)[1] is not None:
                continue                                   # a pool revision: already there
            is_target = item == normalize_ref(ref)
            self.push_target = ""
            propose = bool(is_target and origin and origin != name)
            try:                       # a clone of someone's image goes back to it (or a proposal)
                blobs = {source.architecture: source.get(item).pool_digests.get(registry_key(self.base_url), "")
                         for _, source in clients} if paired and not force else None
                sid = self.begin(origin if propose else name, version, token=auth, propose=propose,
                                 base=base if base and normalize_ref(base) != item else None,
                                 paired=paired, blobs=blobs)
                name = self.push_target or name
            except urllib.error.HTTPError as exc:
                if exc.code not in (HTTPStatus.NOT_FOUND, HTTPStatus.METHOD_NOT_ALLOWED):
                    raise
                if paired:
                    msg = f"{item}: пул не поддерживает публикацию пары amd64 и arm64"
                    raise RuntimeError(msg) from exc
                return self._push_legacy(store, ref, auth, force=force, task_dir=task_dir,
                                         publish=publish, block=block, extras=extras)
            uploaded = []
            for client, source in clients:
                if source.architecture not in self._reused:
                    digest = client._upload_image(source, item, name, version, auth, sid, force=force or paired)  # noqa: SLF001
                    if digest:
                        uploaded.append((source, digest))
                tdir = source.get(item).layer.parent / "task"
                if is_target and client is self:
                    tdir = task_dir or (tdir if paired else None)
                if tdir is not None and tdir.is_dir():
                    client.push_task(tdir, name, version, publish=publish and is_target and client is self,
                                     block=block if is_target else None, token=auth, staging=sid)
            if is_target and extras is not None:
                extras(sid)
            result = self.commit(name, version, sid, token=auth, message=message if is_target else "")
            for source, digest in uploaded:
                source.set_pool_digest(item, digest, registry=self.base_url)
            self.last_push.append({"ref": str(result.get("ref", item)), "n": result.get("n"),
                                   "unchanged": bool(result.get("unchanged"))}
                                  | ({"proposal": result["proposal"]} if result.get("proposal") else {}))
            if not result.get("unchanged"):
                made.append(str(result.get("ref", item)))
        return made

    def _push_clients(self, store: ImageStore, variants: dict[str, ImageStore] | None,
                      ref: str) -> list[tuple["RemoteRegistry", ImageStore]]:
        if self.architecture != "amd64" or (variants is not None and set(variants) != {"arm64"}):
            msg = "для публикации ARM64 нужны сборки amd64 и arm64 одной ревизии"
            raise ValueError(msg)
        clients = [(self, store)]
        if variants:
            arm = variants["arm64"]
            try:
                arm_closure = closure_refs(ref, arm)
            except KeyError as exc:
                msg = f"{exc.args[0]}: нет локального варианта arm64 для публикации {ref}"
                raise ValueError(msg) from exc
            if arm.architecture != "arm64" or arm_closure != closure_refs(ref, store):
                msg = f"{ref}: требуются образы arm64 и amd64 с одними родителями"
                raise ValueError(msg)
            clients.append((dataclasses.replace(self, architecture="arm64"), arm))
        return clients

    def _upload_image(self, store: ImageStore, item: str, name: str, version: str,  # noqa: PLR0913, PLR0917
                      auth: str, sid: str, *, force: bool) -> str | None:
        """Send `item`'s image into staging `sid` as `name` (unless the pool has it); its digest."""
        if not (force or name != split_ref(item)[0] or not self._already_there(store, item)):
            return None
        with tempfile.TemporaryDirectory() as td:
            img = store.get(item)
            if img.name != name:                      # going back to the origin under its name
                img = dataclasses.replace(img, name=name)
            blob = pack_image_to_file(img, Path(td) / "image.tar.gz")
            return self._put_image_file(name, version, blob, auth, staging=sid)

    def revisions(self, name: str, *, token: str | None = None) -> dict[str, object]:
        """Return a repository's settings and tags with their revisions (oldest first)."""
        return self._get_json(f"/revisions/{name}", token=self._auth_token(token))

    def repo_settings(self, name: str, *, token: str | None = None, **fields: object) -> dict[str, object]:
        """Change your repository's settings: visibility (public/private), hide_sources."""
        raw = self._send("PUT", f"/revisions/{name}", data=json.dumps(fields).encode("utf-8"),
                         headers={"Authorization": f"Bearer {self._auth_token(token or self.token)}",
                                  "Content-Type": "application/json"})
        return json.loads(raw.decode("utf-8")) if raw else {}

    def tag(self, src: str, to: str, *, token: str | None = None) -> str:
        """Tag your revision `src` (`x:1_v3`, or `x:1` = its newest) as `to`; return the new revision."""
        name, version = split_ref(src)
        return str(self._post_json(f"/revisions/{name}/{version}/tag", {"from": f"{name}:{version}", "to": to},
                                   token=self._auth_token(token))["ref"])

    def remove_revision(self, ref: str, *, token: str | None = None) -> None:
        """Remove one of your revisions (`x:1_v3`) from the pool."""
        name, version = split_ref(ref)
        tag, n, _latest = parse_version(version)
        if n is None:
            msg = f"укажите версию: {name}:{version}_vN (список — hashpass remote)"
            raise ValueError(msg)
        self._send("DELETE", f"/revisions/{name}/{tag}/{n}",
                   headers={"Authorization": f"Bearer {self._auth_token(token)}"})

    def fork(self, src: str, name: str, *, token: str | None = None) -> str:
        """Fork revision `src` into your repository `name` (`you/x`); return its first revision."""
        return str(self._post_json(f"/revisions/{name}/fork", {"from": normalize_ref(src)},
                                   token=self._auth_token(token))["ref"])

    def _push_legacy(self, store: ImageStore, ref: str, auth: str, *, force: bool,  # noqa: PLR0913
                     task_dir: Path | None, publish: bool, block: str | None,
                     extras: Callable[[str], None] | None) -> list[str]:
        """Push to a pool that predates revisions: one PUT per image, then the task and files."""
        copied: list[str] = []
        for item in closure_refs(ref, store):
            if not force and self._already_there(store, item):
                continue
            name, version = split_ref(item)
            with tempfile.TemporaryDirectory() as td:
                blob = pack_image_to_file(store.get(item), Path(td) / "image.tar.gz")
                digest = self._put_image_file(name, version, blob, auth)
            if digest:
                store.set_pool_digest(item, digest, registry=self.base_url)
            copied.append(item)
        if extras is not None:
            extras("")
        if task_dir is not None and task_dir.is_dir() and publish:
            name, version = split_ref(normalize_ref(ref))
            self.push_task(task_dir, name, version, publish=True, block=block, token=auth)
        self.last_push = [{"ref": item, "n": None, "unchanged": False} for item in copied]
        return copied

    def _put_image_file(self, name: str, version: str, blob: Path, token: str, *,
                        staging: str = "") -> str | None:
        """PUT one packed blob; return the digest the pool assigned to it (None on old pools)."""
        query = f"?staging={staging}" if staging else ""
        with blob.open("rb") as f:
            _body, headers = self._request(
                "PUT", f"/image/{name}/{version}{query}", data=f,
                headers={"Authorization": f"Bearer {token}",
                         "Content-Type": "application/octet-stream",
                         "Content-Length": str(blob.stat().st_size)})
        return headers.get(_DIGEST_HEADER) or None

    def _put_image(self, name: str, version: str, blob: bytes, token: str) -> None:   # kept for tests
        self._send("PUT", f"/image/{name}/{version}", data=blob,
                   headers={"Authorization": f"Bearer {token}",
                            "Content-Type": "application/octet-stream"})

    def push_task(self, task_dir: Path, name: str, version: str, *,  # noqa: PLR0913
                  publish: bool = False, block: str | None = None,
                  token: str | None = None, staging: str = "") -> None:
        """
        Push a task's artifacts; with `publish`, also add it to the catalog -- hidden until shown.

        `block` names the catalog block to publish into (created if missing); `staging` puts
        them into an open staging area (committed by `commit`).
        """
        params: dict[str, str] = {}
        if staging:
            params["staging"] = staging
        if publish:
            params["publish"] = "1"
            if block:
                params["block"] = block
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        self._put_task(name, version, query, pack_task(task_dir), self._auth_token(token))

    def push_attachment(self, name: str, version: str, filename: str, blob: bytes, *,  # noqa: PLR0913
                        taskfile: bool = False, token: str | None = None, staging: str = "") -> None:
        """Attach a file (e.g. the Taskfile) to an image's pool card (author-only)."""
        params = {"name": filename}
        if taskfile:
            params["taskfile"] = "1"
        if staging:
            params["staging"] = staging
        query = "?" + urllib.parse.urlencode(params)
        self._send("PUT", f"/attachment/{name}/{version}{query}", data=blob,
                   headers={"Authorization": f"Bearer {self._auth_token(token)}",
                            "Content-Type": "application/octet-stream"})

    def _post_ref(self, path: str, payload: dict[str, object], token: str | None) -> None:
        self._send("POST", path, data=json.dumps(payload).encode("utf-8"),
                   headers={"Authorization": f"Bearer {self._auth_token(token or self.token)}",
                            "Content-Type": "application/json"})

    def approve(self, ref: str, *, digest: str | None = None, token: str | None = None) -> None:
        """Admin: approve a task's current version; with `digest`, only if it is still the one seen."""
        self._post_ref("/catalog/approve", {"ref": normalize_ref(ref), "digest": digest or ""}, token)

    def reject(self, ref: str, reason: str = "", *, token: str | None = None) -> None:
        """Admin: reject a task's current version; the author sees the reason for a week."""
        self._post_ref("/catalog/reject", {"ref": normalize_ref(ref), "reason": reason}, token)

    def delete_task(self, ref: str, *, token: str | None = None) -> None:
        """Remove a task from the pool -- your own (an admin: any)."""
        name, version = split_ref(ref)
        self._send("DELETE", f"/task/{name}/{version}",
                   headers={"Authorization": f"Bearer {self._auth_token(token or self.token)}"})

    def push_source(self, name: str, version: str, blob: bytes, *, token: str | None = None,
                    staging: str = "") -> None:
        """Send a task's sources (tar.gz of its directory); the pool keeps them as files."""
        query = f"?staging={staging}" if staging else ""
        self._send("PUT", f"/source/{name}/{version}{query}", data=blob,
                   headers={"Authorization": f"Bearer {self._auth_token(token)}",
                            "Content-Type": "application/octet-stream"})

    def _source_get(self, ref: str, query: dict[str, str], token: str | None) -> bytes:
        name, _, version = ref.partition(":")
        q = ("?" + urllib.parse.urlencode(query)) if query else ""
        return self._send("GET", f"/source/{name}/{version or 'latest'}{q}",
                          headers={"Authorization": f"Bearer {self._auth_token(token)}"})

    def source_listing(self, ref: str, *, token: str | None = None) -> list[dict[str, object]]:
        """List a task's source files: [{path, size, dir}] (authors/admins)."""
        return list(json.loads(self._source_get(ref, {}, token).decode("utf-8"))["files"])

    def source_file(self, ref: str, path: str, *, token: str | None = None) -> bytes:
        """Fetch one source file of a task (authors/admins)."""
        return self._source_get(ref, {"path": path}, token)

    def source_archive(self, ref: str, *, token: str | None = None) -> bytes:
        """Fetch the task's sources packed as a tar.gz (authors/admins)."""
        return self._source_get(ref, {"archive": "1"}, token)

    def get_attachment(self, name: str, version: str, filename: str, *,
                       token: str | None = None) -> bytes:
        """Download one attachment of a pool card (authors/admins; raises HTTPError 403/404)."""
        query = "?" + urllib.parse.urlencode({"name": filename})
        return self._send("GET", f"/attachment/{name}/{version}{query}",
                          headers={"Authorization": f"Bearer {self._auth_token(token)}"})

    def set_catalog_layout(self, blocks: list[dict[str, object]], *,
                           token: str | None = None) -> dict[str, object]:
        """Set the pool's catalog layout (admin); return {"catalog": numbered rows, "removed": refs}."""
        headers = {"Content-Type": "application/json",
                   "Authorization": f"Bearer {self._auth_token(token)}"}
        raw = self._send("PUT", "/catalog/layout", data=json.dumps({"blocks": blocks}).encode("utf-8"),
                         headers=headers)
        return json.loads(raw.decode("utf-8")) if raw else {"catalog": [], "removed": []}

    def _catalog_edit(self, path: str, payload: dict[str, object], token: str | None) -> dict[str, object]:
        """PUT a catalog edit; a refusal comes back as RuntimeError with the pool's own reason."""
        headers = {"Content-Type": "application/json",
                   "Authorization": f"Bearer {self._auth_token(token)}"}
        try:
            raw = self._send("PUT", path, data=json.dumps(payload).encode("utf-8"), headers=headers)
        except urllib.error.HTTPError as exc:
            reason = ""
            with contextlib.suppress(ValueError, OSError):
                reason = str(json.loads(exc.read() or b"{}").get("error", ""))
            msg = reason or f"пул ответил {exc.code}"
            raise RuntimeError(msg) from exc
        return json.loads(raw.decode("utf-8")) if raw else {}

    def set_task_hidden(self, ref: str, *, hidden: bool, token: str | None = None) -> dict[str, object]:
        """Hide or show one catalog task (an author -- its own; an admin -- any)."""
        return self._catalog_edit("/catalog/hidden", {"ref": ref, "hidden": hidden}, token)

    def set_block_open(self, block_id: str, *, open_: bool, token: str | None = None) -> dict[str, object]:
        """Open or close a catalog block for students (an author or the admin)."""
        return self._catalog_edit("/catalog/block", {"block_id": block_id, "open": open_}, token)

    def move_task(self, ref: str, step: int, *, token: str | None = None) -> bool:
        """Move a catalog task one place up (-1) or down (1), crossing blocks at the edge (admin)."""
        return bool(self._catalog_edit("/catalog/move", {"ref": ref, "step": step}, token).get("moved"))

    def catalog(self, *, token: str | None = None) -> list[dict[str, object]]:
        """Return the ordered task catalog (requires a login token)."""
        result = self._get_json(f"/catalog{self._cq()}", token=self._auth_token(token))
        return list(result.get("catalog", []))

    def pool_images(self, *, token: str | None = None) -> list[dict[str, object]]:
        """List images/tasks stored on the pool: each {ref, kind, number?} (requires a token)."""
        result = self._get_json("/images", token=self._auth_token(token))
        return list(result.get("images", []))

    def submit(self, task_ref: str, digest: str, *, passed: bool,  # noqa: PLR0913
               history: list[dict[str, object]] | None = None,
               authenticity: dict[str, object] | None = None,
               token: str | None = None, session_id: str | None = None,
               free: bool = False) -> dict[str, object]:
        """
        Submit a task result (+ optional command history / anti-bot signal); returns {status,...}.

        `free` -- solved outside any course (`hashpass run <ref>`): the pool keeps it in the
        profile, and a course holding the task shows it «пройдено не в курсе».
        """
        payload: dict[str, object] = {"task_ref": task_ref, "digest": digest, "passed": passed}
        if free:
            payload["free"] = True
        elif self.course:
            payload["course"] = self.course
        if session_id:
            payload["session_id"] = session_id   # the console session this pass closes
        if history is not None:
            payload["history"] = history
        if authenticity is not None:
            payload["authenticity"] = authenticity
        return self._post_json("/submit", payload, token=self._auth_token(token))

    def attempt(self, task_ref: str, session_id: str, seq: int,  # noqa: PLR0913
                entries: list[dict[str, object]], *, final: str | None = None,
                token: str | None = None) -> dict[str, object]:
        """Stream a console session's new commands (+ output) from position `seq`; {length}."""
        payload: dict[str, object] = {"task_ref": task_ref, "session_id": session_id,
                                      "seq": seq, "entries": entries}
        if final:
            payload["final"] = final
        if self.course:
            payload["course"] = self.course
        return self._post_json("/attempt", payload, token=self._auth_token(token))

    # --- courses (spec 2026-10-21 §9) --------------------------------------------

    def courses(self, q: str = "", *, token: str | None = None) -> list[dict[str, object]] | None:
        """Courses the caller may see (None: this pool has no courses -- an old one, or off)."""
        query = f"?q={urllib.parse.quote(q)}" if q else ""
        try:
            return list(self._get_json(f"/courses{query}", token=self._auth_token(token or self.token))["courses"])
        except urllib.error.HTTPError as exc:
            if exc.code == HTTPStatus.NOT_FOUND:
                return None
            raise

    def repos(self, q: str = "", *, token: str | None = None) -> list[dict[str, object]] | None:
        """
        Tasks and images on the pool the caller may see, whose name holds `q` (None: an old pool).

        Each: name, task (bool), about, visibility, updated, tags [{tag, n, ref, task, at}].
        """
        query = f"?q={urllib.parse.quote(q)}" if q else ""
        try:
            return list(self._get_json(f"/repos{query}", token=self._auth_token(token or self.token))["repos"])
        except urllib.error.HTTPError as exc:
            if exc.code == HTTPStatus.NOT_FOUND:
                return None
            raise

    def course_view(self, ref: str, *, token: str | None = None) -> dict[str, object]:
        """One course as the caller sees it (an outsider of a private one: title + `access`)."""
        return self._get_json(f"/courses/{ref}", token=self._auth_token(token or self.token))

    def join(self, ref: str, invite: str = "", *, comment: str | None = None,
             token: str | None = None) -> dict[str, object]:
        """Join a course (public, by invite token, or accepting an invitation); `comment` -- for its team."""
        body: dict[str, str] = {"invite": invite} if invite else {}
        if comment is not None:
            body["comment"] = comment
        return self._post_json(f"/courses/{ref}/join", body, token=self._auth_token(token or self.token))

    def request_access(self, ref: str, comment: str = "", *, token: str | None = None) -> None:
        """Ask the course's staff for access to a private course."""
        self._post_json(f"/courses/{ref}/requests", {"comment": comment}, token=self._auth_token(token or self.token))

    def solutions(self, *, token: str | None = None) -> dict[str, dict[str, object]]:
        """List the caller's solved tasks with a saved solution: {ref: {session_id, at}}."""
        return dict(self._get_json("/solutions", token=self._auth_token(token)).get("solutions", {}))

    def solution(self, ref: str, *, user: str | None = None,
                 token: str | None = None) -> dict[str, object]:
        """One saved solution (a passed session with commands + output); `user` -- staff only."""
        query = f"?user={urllib.parse.quote(user, safe='')}" if user else ""
        return self._get_json(f"/solution/{urllib.parse.quote(ref, safe='/:')}{query}",
                              token=self._auth_token(token))

    def recover(self, proofs: list[dict[str, object]], *, token: str | None = None) -> dict[str, str]:
        """Credit what this device proved (the recovery of 2026-12-21); {ref: status} for every proof."""
        answered = self._post_json("/recover", {"proofs": proofs}, token=self._auth_token(token))
        return {str(ref): str(status) for ref, status in answered.get("recovered", {}).items()}

    def progress(self, *, token: str | None = None) -> dict[str, object]:
        """Return progress: an author sees every student; a student sees only their own."""
        result = self._get_json("/progress", token=self._auth_token(token))
        return dict(result.get("progress", {}))

    # -- the task wiki (spec 2026-11-03): versions of its own, aside from the revisions ----------

    def wiki_get(self, name: str, *, token: str | None = None) -> tuple[int, bytes] | None:
        """Return (version, tar.gz) of `name`'s newest wiki; None when it has none."""
        try:
            body, headers = self._request("GET", f"/wiki/{name}",
                                          headers={"Authorization": f"Bearer {self._auth_token(token or self.token)}"})
        except urllib.error.HTTPError as exc:
            if exc.code == HTTPStatus.NOT_FOUND:
                return None
            raise
        return int(headers.get("X-Wiki-Version") or 0), body

    def wiki_push(self, name: str, base: int, blob: bytes, message: str = "", *,
                  token: str | None = None) -> dict[str, object]:
        """Send the whole local wiki on top of version `base`: {"n", "changed"}; 409 -> WikiConflict."""
        query = urllib.parse.urlencode({"base": base, "message": message})
        try:
            raw = self._send("POST", f"/wiki/{name}?{query}", data=blob,
                             headers={"Authorization": f"Bearer {self._auth_token(token or self.token)}",
                                      "Content-Type": "application/gzip"})
        except urllib.error.HTTPError as exc:
            raise _wiki_error(exc) from exc
        return json.loads(raw.decode("utf-8")) if raw else {}

    def wiki_rebase(self, name: str, base: int, blob: bytes, *, token: str | None = None,
                    keep_mine: bool = False) -> tuple[int, bytes, list[str]]:
        """
        Return (newest version, the newest wiki with the local changes on top, pages both changed).

        Without `keep_mine` a page both sides changed is a 409 -> WikiConflict; with it, the
        local page stays and the page is named in the third item.
        """
        keep = "&keep=mine" if keep_mine else ""
        try:
            body, headers = self._request(
                "POST", f"/wiki/{name}/rebase?base={int(base)}{keep}", data=blob,
                headers={"Authorization": f"Bearer {self._auth_token(token or self.token)}",
                         "Content-Type": "application/gzip"})
        except urllib.error.HTTPError as exc:
            raise _wiki_error(exc) from exc
        clash = [p for p in (headers.get("X-Wiki-Conflict") or "").split(",") if p]
        return int(headers.get("X-Wiki-Version") or 0), body, clash

    def pull_task(self, ref: str, dest_task_dir: Path, *, token: str | None = None,
                  expected_digest: str = "") -> None:
        """Pull a task's artifacts into dest_task_dir (requires a login token)."""
        unpack_task(self._get_task(ref, token=self._auth_token(token)), dest_task_dir, expected_digest=expected_digest)

    def _put_task(self, name: str, version: str, query: str,
                  blob: bytes, token: str) -> None:
        self._send("PUT", f"/task/{name}/{version}{query}", data=blob,
                   headers={"Authorization": f"Bearer {token}",
                            "Content-Type": "application/octet-stream"})

    def _get_task(self, ref: str, *, token: str) -> bytes:
        name, version = split_ref(ref)
        try:
            return self._send("GET", f"/task/{name}/{version}{self._cq()}",
                              headers={"Authorization": f"Bearer {token}"})
        except urllib.error.HTTPError as exc:
            err = _not_found_error(exc, ref)
            if err is None:
                raise
            if self.architecture == "arm64":
                msg = f"{ref} (arm64): {err}"
                raise RuntimeError(msg) from exc
            raise err from exc

    def _closure(self, ref: str) -> list[str]:
        name, version = split_ref(ref)
        try:
            body = self._send("GET", f"/closure/{name}/{version}?revisions=1{self._cq('&')}",
                              headers=self._reader_headers())
        except urllib.error.HTTPError as exc:
            err = _not_found_error(exc, ref)
            if err is None:
                raise
            if self.architecture == "arm64":
                msg = f"{ref} (arm64): {err}"
                raise RuntimeError(msg) from exc
            raise err from exc
        data = json.loads(body.decode("utf-8"))
        for item in data["refs"]:
            self._closure_bases.pop(item, None)
            self._closure_parents.pop(item, None)
            self._closure_names.pop(item, None)
        self._closure_names.update(data.get("blob_names") or {})
        for item, parents in (data.get("parents") or {}).items():
            self._closure_parents[str(item)] = tuple(str(p) for p in parents)
        for item, base in (data.get("bases") or {}).items():
            self._closure_bases[str(item)] = str(base)
        return data["refs"]


def _wiki_error(exc: urllib.error.HTTPError) -> Exception:
    """Turn a wiki API refusal into WikiConflict (409, with pages) or a RuntimeError with the pool's words."""
    try:
        body = json.loads(exc.read() or b"{}")
    except ValueError:
        body = {}
    if exc.code == HTTPStatus.CONFLICT:
        return WikiConflict([str(p) for p in body.get("paths", [])])
    return RuntimeError(str(body.get("error") or exc))

