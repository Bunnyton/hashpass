"""hashpass CLI: a Docker-style command-line front end over build/run/registry."""
import argparse
import base64
import contextlib
import fcntl
import getpass
import hashlib
import io as _bytes_io
import json
import os
import platform
import re
import secrets
import select
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import termios
import threading
import time
import urllib.error
import urllib.parse
import uuid

try:
    import readline
except ImportError:                       # pragma: no cover - readline is optional
    readline = None
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from http import HTTPStatus
from http.client import IncompleteRead
from pathlib import Path

from hashpass import apparmor, course_cache, machines, recovery
from hashpass.account import current as account_current
from hashpass.architecture import SUPPORTED_ARCHES, current_arch, native_arch, target_arch
from hashpass.attempts import (
    AttemptUploader,
    load_solution,
    save_solution,
    send_pending,
    solution_text,
)
from hashpass.build import build, run_image
from hashpass.emulation import (
    emulated,
    emulator_description,
    failed_units,
    nspawn_emulation_args,
)
from hashpass.image.base import _base_version_current, build_base, runtime_stamp
from hashpass.image.debian import prepare_debian_tar
from hashpass.imagestore.store import ImageStore, did_you_mean, registry_key
from hashpass.lab.build import stage_nodes
from hashpass.lab.parse import labfile_of, load_labfile
from hashpass.pool import LEGACY_POOL_HOSTS, POOL_URL
from hashpass.progress import current_stage
from hashpass.recipe.model import (
    Action,
    CopyStep,
    ReadAction,
    Recipe,
    ShowFileAction,
    image_ref,
    is_task,
)
from hashpass.recipe.parse import load_recipe
from hashpass.registry.attempt_store import cap_output
from hashpass.registry.config import load_config
from hashpass.registry.creds import CredentialCache
from hashpass.registry.passwords import (
    BadLoginError,
    UserStore,
    WeakPasswordError,
    validate_login,
    validate_password,
)
from hashpass.registry.refs import closure_refs, normalize_ref, split_ref
from hashpass.registry.remote import PoolUnavailableError, RemoteRegistry
from hashpass.registry.revisions import check_tag, human_ref, parse_version
from hashpass.registry.server import PoolServer, make_server
from hashpass.registry.sources import MAX_SOURCE_ARCHIVE
from hashpass.registry.token import token_user
from hashpass.registry.wiki_store import WikiConflict
from hashpass.registry.wiki_store import pack as wiki_pack
from hashpass.registry.wiki_store import unpack as wiki_unpack
from hashpass.taskbuild import build_task
from hashpass.taskdigest import task_digest
from hashpass.taskrun import run_task, task_goal
from hashpass.taskstore import task_dir
from hashpass.version import check_and_update, student_session_update, watch_for_updates

_ENV_HOME = "HASHPASS_HOME"
_HOME_DIRNAME = ".hashpass"
_IMAGES_DIRNAME = "images"
_BASE_DIRNAME = "base"
_BASE_TARNAME = "rootfs.tar"
_CREDS_NAME = "creds.json"
_WORK_DIRNAME = "work"
_REGISTRY_DIRNAME = "registry"     # local registry service data: store/, users.json, secret
_ENV_REGISTRY = "HASHPASS_REGISTRY"
_POOL_NAME = "pool.json"             # student: saved {url, user}
# The local registry service. LOCALHOST ONLY -- images are pushed here, never to a real remote
# (no 185.x). A fixed URL keeps the login token cache stable across invocations.
_DEFAULT_REGISTRY = "http://127.0.0.1:8080"
_REGISTRY_START_TRIES = 50   # poll the auto-started service ~5s (50 x 0.1s) before giving up
_LOCAL_POOL_START_TRIES = 300   # an offline install's pool: up to ~30 s on a slow disk
_BASE_IMAGE = "debian:trixie-slim"  # slim boots + runs machinectl-shell commands reliably;
# full debian:trixie breaks command execution in the booted machine (and adds no ps/systemd).
_BASE_OWNER = "bunnyton"   # the base image lives in its author's namespace, like any image
_BASE_NAME = "debian"
_BASE_VERSION = "trixie"
_DEFAULT_STUDENT = "local"
_STOP_WORDS = frozenset({"exit", "quit"})
_COL_GAP = "  "
_HEADER = ("Образ", "Тип")
_KIND_RU = {"task": "задание", "image": "образ"}   # display labels; the stored kind stays task/image


@dataclass(frozen=True)
class Home:
    """Resolved hashpass home root plus its images/base/creds/work sub-paths."""

    root: Path

    @property
    def images(self) -> Path:
        return self.root / (_IMAGES_DIRNAME if current_arch() == "amd64" else "images-arm64")

    @property
    def base_tar(self) -> Path:
        return self.root / _BASE_DIRNAME / (_BASE_TARNAME if current_arch() == "amd64" else "rootfs-arm64.tar")

    @property
    def creds(self) -> Path:
        return self.root / _CREDS_NAME

    @property
    def work(self) -> Path:
        return self.root / (_WORK_DIRNAME if current_arch() == "amd64" else "work-arm64")

    @property
    def registry(self) -> Path:
        return self.root / _REGISTRY_DIRNAME


@dataclass(frozen=True)
class Io:
    """Injected console I/O for the interactive loop (defaults wired to stdin/stdout/clock)."""

    read: Callable[[str], str | None]
    write: Callable[[str], object]
    clock: Callable[[], str]


def resolve_root(environ: Mapping[str, str], *, default_home: Path) -> Path:
    """Resolve the hashpass home root: $HASHPASS_HOME if set, else <default_home>/.hashpass."""
    override = environ.get(_ENV_HOME)
    return Path(override) if override else default_home / _HOME_DIRNAME


def build_env(environ: Mapping[str, str] | None = None, *, default_home: Path | None = None) -> Home:
    """Resolve the home from the environment and ensure its images/ dir exists."""
    environ = os.environ if environ is None else environ
    default_home = Path.home() if default_home is None else default_home
    home = Home(resolve_root(environ, default_home=default_home))
    home.images.mkdir(parents=True, exist_ok=True)
    return home


def _now_iso() -> str:
    """Return the current local time as an ISO-8601 string (the session timestamp source)."""
    return datetime.now().isoformat()


def _safe_input(prompt: str) -> str | None:
    """Read one line; EOF (Ctrl-D / closed stdin) becomes None so the loop stops cleanly."""
    try:
        return input(prompt)
    except EOFError:
        return None


def _default_io() -> Io:
    """Return the production console wiring: input, stdout, and the local clock."""
    return Io(read=_safe_input, write=sys.stdout.write, clock=_now_iso)


def ensure_base_tar(dest: Path) -> Path:
    """Require a local Debian rootfs for a client without a usable base in its pool."""
    if dest.exists():
        return dest
    msg = (f"базовый rootfs не найден: {dest} (linux/{current_arch()})\n"
           f"создайте контейнер: docker create --platform linux/{current_arch()} {_BASE_IMAGE}\n"
           f"экспортируйте по выданному ID: docker export -o {dest} ID")
    raise RuntimeError(msg)


def base_ref() -> str:
    """
    Return the base image ref: `bunnyton/debian:trixie` -- one image, one fixed tag.

    Docker-like: an updated base (new runtime stamp inside it) is re-pushed under the SAME
    tag; students pick it up by the pool digest, never by a new ref.
    """
    return f"{_BASE_OWNER}/{_BASE_NAME}:{_BASE_VERSION}"


def _legacy_base_ref() -> str:
    """Return the pre-2026-09-27 stamped, un-namespaced base ref (`debian:trixie-<stamp>`)."""
    return f"{_BASE_NAME}:{_BASE_VERSION}-{runtime_stamp()}"


def _local_base_layer(store: ImageStore) -> Path | None:
    """Return a usable local base layer: the tagged base, else a legacy stamped one that is current."""
    if store.exists(base_ref()):
        return store.get(base_ref()).layer
    legacy = _legacy_base_ref()
    if store.exists(legacy) and _base_layer_current(store.get(legacy).layer):
        return store.get(legacy).layer
    return None


def _legacy_base_from_pool(store: ImageStore, pool: RemoteRegistry) -> Path | None:
    """
    Cutover fallback: while a pool still holds only the old `debian:trixie-<stamp>`, use that.

    A client updated before the pool was re-deployed would otherwise "build locally" -- and
    students have no rootfs tarball. A current local copy of the legacy base wins; else it is
    pulled from the pool; None when the pool has neither name.
    """
    legacy = _legacy_base_ref()
    if store.exists(legacy) and _base_layer_current(store.get(legacy).layer):
        return store.get(legacy).layer
    if pool.has_image(legacy):
        pool.pull_many([legacy], store)
        return store.get(legacy).layer
    return None


def ensure_base_image(env: Home, store: ImageStore, *, pool: RemoteRegistry | None = None,  # noqa: PLR0913
                      io: Io | None = None, for_ref: str | None = None, author: bool = False) -> Path:
    """
    Ensure the base image exists locally; return its layer directory.

    With a `pool`, the base is an ordinary pool image under `base_ref()`: it is pulled when
    missing, re-pulled when the pool's digest changed, and never rebuilt here (see
    `_base_from_pool`). Without a pool (author machines, tests) -- or when the pool has no
    base at all -- it is built once from the out-of-band rootfs tarball, exactly as before.
    """
    pinned = _pinned_base(store, for_ref)
    if pinned is not None:                 # a pool revision: on its base's newest revision
        newest = _newest_base(store, pool, for_ref, io or _default_io()) if pool is not None else None
        return newest or pinned
    ref = base_ref()
    if pool is not None:
        layer = _base_from_pool(store, pool, ref, io or _default_io())
        if layer is not None:
            return layer
    if store.exists(ref):
        layer = store.get(ref).layer
        if _base_layer_current(layer):
            return layer
        # else: a STALE stored base (e.g. built before the runtime filled /etc/hosts) -- rebuild it.
    if author and not env.base_tar.exists():
        prepare_debian_tar(env.base_tar, current_arch())
    else:
        ensure_base_tar(env.base_tar)
    built = build_base(env.work / "base-build", from_tar=env.base_tar, arch=current_arch())
    name, version = ref.split(":", 1)
    store.save(name, version, built, (), sudo=True)     # root-owned rootfs -> sudo rsync
    return store.get(ref).layer


def _offline_base(env: Home, store: ImageStore, ref: str) -> Path | None:
    """Return the installed base only when the complete task closure is on disk."""
    if not has_local_closure(env, ref):
        return None
    base = store.get(ref).base
    if base and not has_local_closure(env, base):
        return None
    layer = _pinned_base(store, ref) if base else _local_base_layer(store)
    return layer if layer is not None and layer.is_dir() and _base_intact(layer) else None


def _pinned_base(store: ImageStore, ref: str | None) -> Path | None:
    """Return the layer of the base revision `ref` was pinned to on the pool, if stored here."""
    if not ref or not store.exists(ref):
        return None
    base = store.get(ref).base
    if not base or not store.exists(base):
        return None
    return store.get(base).layer


def _newest_base(store: ImageStore, pool: RemoteRegistry, ref: str, io: Io) -> Path | None:
    """
    Return the layer of the newest revision of the base `ref` was pulled on; None -- keep that one.

    User 2026-11-05: «ссылаться на latest» -- a task pulled on `trixie_v6` runs on `trixie_v7`
    once it is out, without re-pulling the task. Pulled under its revision name, so the next
    task pulled on it shares the download. A pool error keeps the recorded base.
    """
    base = store.get(ref).base or ""
    name, _, version = base.rpartition(":")
    tag, n, _latest = parse_version(version)
    if n is None:
        return None
    try:
        served, digest = pool.image_head(f"{name}:{tag}")
        if not served or served == base:
            return None
        if not store.exists(served) or (digest and store.get(served).pool_digest != digest):
            io.write(f"\x1b[2mобновляю базу: {base} → {served}\x1b[0m\n")
            pool.pull_many([served], store, refresh=True, pin=False)
        store.set_meta_field(ref, "base", served)
        course_cache.prune_completed(store, [ref])
        return store.get(served).layer
    except (RuntimeError, ValueError, OSError, KeyError, urllib.error.URLError):
        return None


def _base_intact(layer: Path) -> bool:
    """
    Tell whether the base's init is a real program.

    An empty or cut-short `systemd` boots with «execv(/usr/lib/systemd/systemd…) failed: Exec
    format error», like a wrong architecture. Only a definite break counts: no systemd directory
    at all (not a systemd base) or a file the user may not read is taken as fine.
    """
    init_dir = layer / "usr" / "lib" / "systemd"
    if not init_dir.is_dir():
        return True
    try:
        with (init_dir / "systemd").open("rb") as f:
            return f.read(4) == b"\x7fELF"
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _base_from_pool(store: ImageStore, pool: RemoteRegistry, ref: str, io: Io) -> Path | None:
    """
    Return the base layer via the pool; None means "fall back to a local build".

    Pull when missing, re-pull when the pool digest differs, take the legacy stamped ref while
    the pool is not yet re-deployed; on a pool error degrade to any good local base rather than
    crash the student's run.
    """
    try:
        remote = pool.image_digest(ref)
        if remote is not None:
            if store.exists(ref) and not _base_intact(store.get(ref).layer):
                # The digest still matches, but the files are broken (a full disk during unpack):
                # forget the digest so the refresh downloads the base again.
                io.write("\x1b[33mбаза повреждена — скачиваю заново\x1b[0m\n")
                store.set_pool_digest(ref, "", registry=getattr(pool, "base_url", None))
            if not store.exists(ref) or store.get(ref).pool_digest != remote:
                pool.pull_many([ref], store, refresh=True)
            return store.get(ref).layer
        if store.exists(ref):
            return store.get(ref).layer
        if pool.has_image(ref):                       # legacy record without a digest
            pool.pull_many([ref], store)
            return store.get(ref).layer
        fallback = _legacy_base_from_pool(store, pool)
        if fallback is not None:
            return fallback
        io.write(f"\x1b[2mбаза {ref} на пуле не найдена — собираю локально\x1b[0m\n")
    except (RuntimeError, ValueError, OSError, urllib.error.URLError):
        # Pool unreachable, or a torn download (digest mismatch) -- degrade rather than
        # crash the student's run: reuse a good local base if there is one, else fall
        # through to the local-build tail (same as "pool has no such base" above).
        local = _local_base_layer(store)
        if local is not None:
            return local
        io.write("\x1b[2mпул недоступен — собираю базу локально\x1b[0m\n")
    return None


def _base_layer_current(layer: Path) -> bool:
    """
    Whether a stored base layer was built by the CURRENT runtime (matching version stamp).

    The runtime tree bakes an `/etc/hp-base-version` stamp; when the runtime changes (new base
    fixes, e.g. the /dev/ptmx fix) the stamp is bumped, so a stored base with an older/missing
    stamp is stale and rebuilt once on the next build/run.
    """
    return _base_version_current(layer)


def _kind(store: ImageStore, ref: str) -> str:
    """Classify a stored ref as a task (has a task/ artifacts dir) or a bare image."""
    return "task" if (store.get(ref).layer.parent / "task").exists() else "image"


def format_image_rows(rows: list[tuple[str, str]]) -> str:
    """Format (ref, kind) rows as a Docker-like two-column table (header always emitted)."""
    width = max((len(ref) for ref, _ in rows), default=0)
    width = max(width, len(_HEADER[0]))
    lines = [f"{_HEADER[0]:<{width}}{_COL_GAP}{_HEADER[1]}"]
    lines += [f"{ref:<{width}}{_COL_GAP}{_KIND_RU.get(kind, kind)}" for ref, kind in rows]
    return "\n".join(lines) + "\n"


def cmd_images(env: Home) -> int:
    """List built images and tasks (name:version + kind)."""
    for arch in SUPPORTED_ARCHES:
        with target_arch(arch):
            store = ImageStore(env.images)
            rows = [(ref, _kind(store, ref)) for ref in store.list()]
            if rows or arch == native_arch():
                sys.stdout.write(f"linux/{arch}\n{format_image_rows(rows)}")
    return 0


def select_index(text: str | None, count: int) -> int | None:
    """Parse a 1-based menu choice to a 0-based index; blank/EOF/non-digit/out-of-range -> None."""
    if text is None:
        return None
    stripped = text.strip()
    if not stripped.isdigit():
        return None
    idx = int(stripped) - 1
    return idx if 0 <= idx < count else None


def _stage_prompt(session: object) -> str:
    """Return the shell-like prompt for the current stage (`hashpass:<task> [stage N/M]$ `)."""
    stage = current_stage(session.progress)
    total = len(session.progress.statuses)
    if stage is None:
        return f"hashpass:{session.task_id} [done]$ "
    return f"hashpass:{session.task_id} [stage {stage + 1}/{total}]$ "


def interact(session: object, *, read: Callable[[str], str | None],
             write: Callable[[str], object], clock: Callable[[], str]) -> None:  # noqa: ARG001
    """
    Drive one interactive task session: prompt, feed, advance.

    `read(prompt)` returns the next student line (None/EOF or a stop word ends the loop); each
    line is fed with a `clock()` timestamp. There are NO forced pass/complete phrases -- progress
    shows in the prompt (`[stage N/M]`) and all narrative (say/show/voice/hint/on_pass) comes from
    the session's own Renderer sink. `write` is kept for interface symmetry with the CLI wiring.
    """
    session.enter()
    while current_stage(session.progress) is not None:
        line = read(_stage_prompt(session))
        if line is None or line.strip() in _STOP_WORDS:
            break
        session.feed(line, ts=clock())   # advancement shows as the next stage prompt; no forced phrase


def _progress(msg: str) -> None:
    """Print a live build-progress line (flushed so it shows as the build runs)."""
    sys.stdout.write("\x1b[2m  \u2502\x1b[0m " + msg.strip() + "\n")
    sys.stdout.flush()


def resolve_ref(recipe: Recipe, tag: str | None, taskfile: Path) -> tuple[str, str]:
    """Resolve name:version: `-t` wins, else the recipe's `image` name, else the Taskfile's dir."""
    if tag:
        name, sep, version = tag.partition(":")
        return name, (version if sep else "latest")
    if recipe.name:
        return recipe.name, recipe.version
    return taskfile.resolve().parent.name, "latest"


def _rebase_paths(recipe: Recipe, base: Path) -> Recipe:
    """Resolve a recipe's host paths (copy sources, hidden, readme) relative to the Taskfile's dir."""
    def rel(p: str | None) -> str | None:
        return str(base / p) if p and not Path(p).is_absolute() else p
    steps = tuple(replace(s, src=rel(s.src)) if isinstance(s, CopyStep) else s
                  for s in recipe.steps)
    return replace(recipe, steps=steps, hidden=rel(recipe.hidden), readme=rel(recipe.readme))


def _build_ref(env: Home, taskfile: str, tag: str | None) -> str:
    if taskfile == "base":
        return base_ref()
    path = Path(taskfile)
    lab = labfile_of(path)
    if lab:
        path = lab
        recipe = load_labfile(lab)[1]
    else:
        path = path / "Taskfile" if path.is_dir() else path
        recipe = load_recipe(path)
    name, version = resolve_ref(recipe, tag, path)
    return f"{_namespace_name(name, _author_identity(env, _default_io()))}:{version}"


def _pair_path(env: Home, ref: str) -> Path:
    key = hashlib.sha256(normalize_ref(ref).encode()).hexdigest()
    return env.root / "build-pairs" / key


@contextlib.contextmanager
def _pair_lock(env: Home, ref: str) -> Iterator[Path]:
    path = _pair_path(env, ref)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield path


def build_targets(env: Home, taskfile: str, tag: str | None, architecture: str | None) -> int:
    """Commit a publishable local pair only after both builds succeed."""
    ref = _build_ref(env, taskfile, tag)
    with _pair_lock(env, ref) as pending:
        pending.touch()
        targets = (architecture,) if architecture else tuple(sorted(SUPPORTED_ARCHES, key=lambda a: a != native_arch()))
        errors = []
        for arch in targets:
            with target_arch(arch):
                sys.stdout.write(f"▸ linux/{arch}\n")
                try:
                    if taskfile == "base":
                        ensure_base_image(env, ImageStore(env.images), author=True)
                    elif cmd_build(env, taskfile, tag, auto_push=False):
                        errors.append(arch)
                except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
                    if architecture:
                        raise
                    sys.stderr.write(f"linux/{arch}: {exc}\n")
                    errors.append(arch)
        if errors:
            sys.stderr.write("Сборка не удалась: " + ", ".join(errors) + "\n")
            return 1
        if architecture is None:
            pending.unlink()
    if architecture is None and taskfile != "base" and _uses_local_service(env):
        with target_arch("amd64"):
            store = ImageStore(env.images)
            if not task_dir(ref, store).exists():
                _push_image(env, store, ref, _default_io())
    return 0


def cmd_build(env: Home, taskfile: str, tag: str | None = None, io: Io | None = None, *,
              auto_push: bool = True) -> int:
    """Build an image or a task from a Taskfile, under the owner's namespace (login required)."""
    io = io or _default_io()
    taskfile_path = Path(taskfile)
    if (labfile := labfile_of(taskfile_path)) is not None:   # a lab: several machines (spec 2026-11-02)
        return _build_lab(env, labfile, tag, io)
    if taskfile_path.is_dir():                           # `hashpass build .` -- the folder's Taskfile
        taskfile_path /= "Taskfile"
    recipe = load_recipe(taskfile_path)
    recipe = _rebase_paths(recipe, taskfile_path.resolve().parent)   # paths relative to the Taskfile
    name, version = resolve_ref(recipe, tag, taskfile_path)
    check_tag(version)                                   # `_vN` / `_latest` name pool revisions
    user = _author_identity(env, io)                     # images are namespaced by their owner
    # A bare `from apt-update:1` means the owner's own build of that task (a course chains its
    # tasks); an explicit `alice/lib:2` is left alone.
    parents = tuple(p if "/" in p else _namespace_name(p, user) for p in recipe.parents)
    recipe = replace(recipe, name=_namespace_name(name, user), version=version, parents=parents)
    store = ImageStore(env.images)
    base = ensure_base_image(env, store, author=True)
    ref = image_ref(recipe)
    task = is_task(recipe)
    sys.stdout.write(f"\x1b[1m▸ Собираю {ref}\x1b[0m\n")
    # Unique per-invocation scratch dir. A shared `env.work / "build"` accumulated derive-N
    # upperdirs across runs (deploy.sh builds 28 tasks in a row): a root-owned `me.txt` left
    # by task N's solve would deny the next task's student-user solve with EPERM, so the
    # reference silently derived from an unwritten file. Fresh dir + best-effort cleanup.
    build_work = env.work / "build" / f"run-{uuid.uuid4().hex[:8]}"
    build_work.mkdir(parents=True, exist_ok=True)
    try:
        if task:
            build_task(recipe, store, base=base, workdir=build_work, progress=_progress)
            _stage_read_assets(recipe, store, ref, taskfile_path.resolve().parent)
            kind = "задание"
        else:
            build(recipe, store, base=base, workdir=build_work, progress=_progress)
            kind = "образ"
    finally:
        _reset_workdir(build_work)                     # sudo rsync --delete: it may hold root-owned files
    sys.stdout.write(f"\x1b[32m✓ собрано\x1b[0m: {ref} ({kind})\n")
    store.set_taskfile_path(ref, str(taskfile_path.resolve()))   # push attaches it to the card later
    origin = _origin_of(taskfile_path.resolve().parent)
    if origin and origin != split_ref(ref)[0]:             # a clone: push goes back to it
        store.set_meta_field(ref, "origin", origin)
    if not auto_push or not _uses_local_service(env):
        # A pool is configured: publishing is an explicit `hashpass push` (never automatic).
        io.write(f"\x1b[2m  сохранено на этой машине — запустить: hashpass run {ref}"
                 f" · на пул: hashpass push {ref}\x1b[0m\n")
    elif task:
        # The registry blob carries an image's layer, not a task's hidden grader -- keep tasks local.
        io.write("\x1b[2m  задание сохранено локально (на сервис отправляются образы)\x1b[0m\n")
    else:
        _push_image(env, store, ref, io)
    return 0


def _build_machine(store: ImageStore, base: Path, lab_name: str, lab_version: str,  # noqa: PLR0913, PLR0917
                   source: str, machine: str, user: str, work: Path) -> str:
    """Build one lab machine from its Taskfile (`build <dir>`); return its image ref."""
    path = Path(source)
    if path.is_dir():
        path /= "Taskfile"
    if not path.is_file():
        msg = f"машина {machine}: нет файла {path}"
        raise ValueError(msg)
    recipe = _rebase_paths(load_recipe(path), path.resolve().parent)
    if is_task(recipe):
        msg = f"машина {machine}: в её Taskfile есть stage — задание описывается в Labfile"
        raise ValueError(msg)
    name, version = (recipe.name, recipe.version) if recipe.name else (f"{lab_name}.{machine}", lab_version)
    parents = tuple(p if "/" in p else _namespace_name(p, user) for p in recipe.parents)
    recipe = replace(recipe, name=_namespace_name(name, user), version=version, parents=parents)
    sys.stdout.write(f"\x1b[1m▸ машина {machine}: {image_ref(recipe)}\x1b[0m\n")
    built = build(recipe, store, base=base, workdir=work / f"machine-{machine}", progress=_progress)
    return f"{built.name}:{built.version}"


def _build_lab(env: Home, labfile: Path, tag: str | None, io: Io) -> int:
    """Build a Labfile: every machine's image, then the lab task over the console's image."""
    lab, recipe = load_labfile(labfile)
    here = labfile.resolve().parent
    recipe = _rebase_paths(recipe, here)
    name, version = resolve_ref(recipe, tag, labfile)
    check_tag(version)
    user = _author_identity(env, io)
    store = ImageStore(env.images)
    base = ensure_base_image(env, store, author=True)
    work = env.work / "build" / f"run-{uuid.uuid4().hex[:8]}"
    work.mkdir(parents=True, exist_ok=True)
    short = name.rsplit("/", 1)[-1]
    try:
        refs: dict[str, str] = {}
        for m in lab.machines:
            if m.build is not None:
                refs[m.name] = _build_machine(store, base, short, version, str(here / m.build),
                                              m.name, user, work)
            else:
                ref = m.image if "/" in (m.image or "") else _namespace_name(m.image or "", user)
                if not store.exists(ref):
                    msg = f"машина {m.name}: нет образа {ref} на этой машине — сначала hashpass pull {ref}"
                    raise ValueError(msg)
                refs[m.name] = ref
        recipe = replace(recipe, name=_namespace_name(name, user), version=version,
                         parents=(refs[lab.console.name],))
        ref = image_ref(recipe)
        sys.stdout.write(f"\x1b[1m▸ Собираю стенд {ref}: {', '.join(m.name for m in lab.machines)}\x1b[0m\n")
        extra = stage_nodes(lab, refs, store, work, hosts=recipe.settings.hosts)
        build_task(recipe, store, base=base, workdir=work / "task", progress=_progress, extra=extra)
        _stage_read_assets(recipe, store, ref, here)
    finally:
        _reset_workdir(work)
    sys.stdout.write(f"\x1b[32m✓ собрано\x1b[0m: {ref} (стенд, машин: {len(lab.machines)})\n")
    store.set_taskfile_path(ref, str(labfile.resolve()))
    if not _uses_local_service(env):
        io.write(f"\x1b[2m  сохранено на этой машине — запустить: hashpass run {ref}"
                 f" · на пул: hashpass push {ref}\x1b[0m\n")
    return 0


def _read_asset_paths(recipe: Recipe) -> list[str]:
    """Every relative path a `read`/`show file` action refers to, in source order (dedup)."""
    def walk_actions(actions: tuple[Action, ...]) -> list[str]:
        return [a.path for a in actions
                if isinstance(a, (ReadAction, ShowFileAction))
                and not Path(a.path).is_absolute()]
    seen: set[str] = set()
    ordered: list[str] = []
    buckets: list[tuple[Action, ...]] = [recipe.intro, recipe.outro, recipe.react]
    for stage in recipe.stages:
        buckets.extend([stage.on_enter, stage.on_pass])
    for bucket in buckets:
        for p in walk_actions(bucket):
            if p not in seen:
                seen.add(p)
                ordered.append(p)
    return ordered


def _stage_read_assets(recipe: Recipe, store: ImageStore, ref: str, taskfile_dir: Path) -> None:
    """
    Copy every `read <file>` referenced next to the Taskfile into the task's `hp/work/`.

    A `read brief.md` in the recipe expects to find its file at runtime under `/hp/work/brief.md`.
    Authors keep their briefings next to the Taskfile, not inside `hidden/`, so unless we stage
    them, the runtime resolver falls back to the system FS -- misses -- and the student sees
    `(read: файл не найден: brief.md)` instead of the briefing.  Absolute paths are left alone.
    """
    tdir = store.get(ref).layer.parent / "task"
    work = tdir / "hp" / "work"
    for rel in _read_asset_paths(recipe):
        src = (taskfile_dir / rel).resolve()
        if not src.is_file():
            continue                              # missing files stay visible via the runtime warning
        dst = work / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())


def _reset_workdir(path: Path) -> None:
    # Handles both build workdirs (root's derive artefacts) and run workdirs (~1 GB per booted
    # session — overlay upper + lower stacks); best-effort, never raises.
    """Remove a scratch dir, sudo-rsync-style so root-owned overlay files don't leak."""
    if not path.exists():
        return
    empty = path.parent / f".empty-{path.name}"
    empty.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(subprocess.SubprocessError, OSError):
        subprocess.run(["sudo", "rsync", "-a", "--delete", str(empty) + "/", str(path) + "/"],
                       check=False, capture_output=True)
    with contextlib.suppress(OSError):
        path.rmdir()
    with contextlib.suppress(OSError):
        empty.rmdir()


_GOAL_STYLE = "\x1b[1;33m"
_GOAL_BAR = f"{_GOAL_STYLE}┃\x1b[0m "


def _gap_before_first(sink: Callable[[str], None]) -> Callable[[str], None]:
    """
    Wrap `sink` so the first non-empty write is preceded by a blank line (unless it has one).

    The host's reply to a command (hint, on pass, theory, goal) then never sticks to the
    command's own output.
    """
    pending = [True]

    def write(text: str) -> None:
        if pending[0] and text:
            pending[0] = False
            if not text.startswith("\n"):
                sink("\n")
        sink(text)
    return write


def _announce_stage(session: object, io: Io) -> None:
    """
    Print the current stage's text (no number: the student does not know the count).

    A stage without text prints nothing: it continues the goal already on screen (e.g. a stage that
    only tracks the path -- `chmod` by letters, opened in vim -- before the result stage).
    """
    stage = current_stage(session.progress)
    if stage is None:
        return
    message = session.meta.stages[stage].message
    if message:
        io.write(_goal_block(message))


def _goal_block(message: str) -> str:
    """
    Return the task as a block of its own.

    It stands apart from the system's talk (thin cyan bar) and from the student's own input (the
    plain prompt): a bold yellow bar, a label, air around it.
    """
    body = "\n".join(f"{_GOAL_BAR}\x1b[1m{line}\x1b[0m" for line in message.splitlines() or [""])
    return f"\n{_GOAL_BAR}{_GOAL_STYLE}ЗАДАНИЕ\x1b[0m\n{body}\n\n"


def _render_readme(session: object, io: Io) -> None:
    """
    `readme` in the console: the theory given so far, the last word about the task, the task.

    User 2026-10-23: «не только теорию, но и последнюю вставку про задание и само задание» --
    all of it whole: Ctrl+C there only skips the typing and the page pauses.
    """
    session.replay_theory()
    session.replay_said()
    goal = task_goal(session.meta, current_stage(session.progress))
    if goal:
        io.write(_goal_block(goal))


_SOLVED_BANNER = ("\n\x1b[1;32m╭────────────╮\n"
                  "│   РЕШЕНО   │\n"
                  "╰────────────╯\x1b[0m\n")


def _finish(session: object, io: Io) -> None:
    """Last stage passed: the author's outro (finale meme), then a small «РЕШЕНО» right under it."""
    session.fire_outro()
    io.write(_SOLVED_BANNER)


def _state_reply(session: object) -> str:
    """`solved` once every stage passed (the prompt then shows «[Решено]»), else an empty line."""
    return "solved\n" if current_stage(session.progress) is None else "\n"


def _advance_and_announce(session: object, io: Io) -> bool:
    """
    Grade the current stage against the live FS once; announce a pass + next goal.

    Returns whether a stage advanced (so callers can drain multiple completed stages).
    """
    try:
        res = session.check_current(ts=io.clock())
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError):
        return False
    if not res.advanced:
        return False
    if current_stage(session.progress) is None:
        _finish(session, io)   # the author's outro (voice bye / finale), then «РЕШЕНО»
    else:
        # the next step's theory (on_enter) first, then its goal -- as in the intro flow.
        session.enter_stage()
        _announce_stage(session, io)
    return True


_DEFAULT_TERM = "xterm-256color"
_GRADE_HOST = "127.0.0.1"  # per-command grade server binds loopback (shared with the container)
_ACCEPT_POLL = 0.3         # accept() timeout so the grade thread can notice `stop`
_LAB_PORT_BASE = 61000     # a lab's relay port in each machine's netns: above Linux's ephemeral range
_LAB_PORT_SPAN = 4000      # (32768-60999), where a lab's own services hardly ever listen
_GRADER_JOIN = 3.0         # seconds to let the grade thread finish after the console closes
_MAX_REQ = 1 << 20         # cap a console request (hello / cmd <base64>) at 1 MiB


def _sink_noop(_text: str) -> None:
    """Swallow output -- a no-op sink used while nothing should reach the terminal."""


def _no_pause() -> None:
    """Pager pause used off a console request: do nothing."""


class _Router:
    """A write sink whose destination can be swapped -- host stdout, or a per-command buffer."""

    def __init__(self, target: Callable[[str], object]) -> None:
        self._target = target

    def write(self, text: str) -> object:
        return self._target(text)

    def to(self, target: Callable[[str], object]) -> None:
        self._target = target


def _recv_request(conn: socket.socket) -> str:
    """Read one newline-terminated console request line (`hello` or `cmd <base64>`)."""
    buf = b""
    while b"\n" not in buf and len(buf) < _MAX_REQ:
        chunk = conn.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf.split(b"\n", 1)[0].decode("utf-8", "replace")


def _render_intro(session: object, readme: str | None, io: Io) -> None:
    """Open the session INSIDE the console: voice hello, the top-level intro, readme, first goal."""
    # ORDER MATTERS: voice.hello → top-level intro → readme → stage's on_enter → announce.
    # User (2026-10-12): «сначала должна быть теория и только потом название» -- the step's dose
    # of theory comes first, the goal closes it, right before the prompt.
    # The stage-1 on_enter was previously fired at the very start (via `session.enter()`) which
    # smashed its text in front of the intro that motivates it — students saw "ls /home/student/room"
    # before the "Первая команда — самая простая" say.  Split it out so on_enter closes the intro
    # like a targeted hint right before the prompt.
    session.greet_once()                     # voice hello (once)
    session.fire_intro()                     # top-level `say`/`read`/`exec` before the stages
    if readme:
        session.read_text(readme)            # markdown, paged (Enter), even reveal
    session.enter_stage()                    # stage-1 on_enter (its dose of theory)
    _announce_stage(session, io)             # ...then the goal, right before the prompt


# Escape sequences + stray control bytes, for cleaning a recorded terminal (script(1)) delta.
# OSC first (fish's semantic-prompt / title sequences, ESC ] ... BEL|ST) so the whole run goes,
# not just its ESC prefix; then CSI; then other 2-char escapes; then stray controls (keep \n \t).
_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"      # OSC ... BEL or ST
    r"|\x1b\[[0-9;?]*[ -/]*[@-~]"             # CSI
    r"|\x1b[ -/]+[0-~]"                        # nF escapes incl. charset designation (ESC ( B) -- fish emits these
    r"|\x1b[@-Z\\-_]"                          # other 2-char escapes
    r"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]",     # stray control bytes
)


def _strip_terminal(text: str) -> str:
    """Reduce a recorded-terminal (script(1)) delta to plain text."""
    # CRLF -> LF, then DROP a lone CR (cursor-return, not a newline): fish prints output as
    # `\r3\r\n`, and turning the leading CR into a newline left "\n3\n" -- a spurious blank line
    # that broke strict output grading. Dropping it yields the clean "3\n".
    text = text.replace("\r\n", "\n").replace("\r", "")
    return _ANSI_RE.sub("", text)


# fish marks command output with OSC 133 semantic prompts: ;C = output starts, ;D = output done.
_OSC133_C = re.compile(r"\x1b\]133;C[^\x07\x1b]*(?:\x07|\x1b\\)")
_OSC133_D = re.compile(r"\x1b\]133;D")


def _extract_output(delta: str) -> str:
    """
    Isolate a command's clean stdout from a recorded-terminal delta.

    fish emits OSC 133 semantic marks around each command's output (;C when it starts running,
    ;D when it finishes); the text between the LAST ;C and the next ;D is exactly that command's
    output, with the prompt + echoed command line excluded. That makes output grading STRICT (the
    student's actual output, not the surrounding console noise). If the marks are absent (older
    shell), fall back to the whole cleaned delta.
    """
    starts = list(_OSC133_C.finditer(delta))
    if not starts:
        return _strip_terminal(delta)
    begin = starts[-1].end()
    end = _OSC133_D.search(delta, begin)
    return _strip_terminal(delta[begin:end.start()] if end else delta[begin:])


_CMD_FIELDS = 3   # cmd <command-b64> <output-b64> <typing-seconds> [rc=<status>]


def _parse_cmd_request(req: str) -> tuple[str, str, float | None, int | None]:
    """Decode a `cmd <command-b64> [<output-b64>] [<typing-seconds>] [rc=<status>]` request."""
    parts = req[4:].split(" ")
    command = base64.b64decode(parts[0]).decode("utf-8", "replace")
    output = ""
    if len(parts) > 1 and parts[1]:
        output = _extract_output(base64.b64decode(parts[1]).decode("utf-8", "replace"))
    typing: float | None = None
    if len(parts) >= _CMD_FIELDS and parts[2]:   # guest-measured prompt->submit seconds (new runtime)
        with contextlib.suppress(ValueError):
            typing = float(parts[2])
    rc: int | None = None                        # the command's exit status (runtime >= 20)
    for tok in parts[3:]:
        if tok.startswith("rc="):
            with contextlib.suppress(ValueError):
                rc = int(tok[3:])
    return command, output, typing, rc


def _parse_cmd_cwd(req: str) -> str | None:
    """Read the `cwd=<b64>` token of a `cmd` request: where the command ran (runtime >= 43), or None."""
    for tok in req.split(" ")[4:]:
        if tok.startswith("cwd="):
            with contextlib.suppress(ValueError):
                return base64.b64decode(tok[4:]).decode("utf-8", "replace") or None
    return None


_PASTE_MIN_LEN = 12     # short commands are too noisy to judge as typed vs pasted
_PASTE_MAX_CPS = 20.0   # >20 chars/sec of sustained typing is (almost) certainly a paste
_HISTORY_CAP = 500      # keep a session's command history bounded


def _looks_pasted(command: str, typing: float | None) -> bool:
    """Heuristic: a long command entered implausibly fast (chars/sec) was likely pasted."""
    if typing is None or typing <= 0 or len(command) < _PASTE_MIN_LEN:
        return False
    return len(command) / typing > _PASTE_MAX_CPS


def _authenticity(history: list[dict[str, object]]) -> dict[str, object]:
    """Summarize a session's typed-vs-pasted signal (only substantial, timed commands count)."""
    judged = [h for h in history
              if h.get("typing") is not None and len(str(h.get("command", ""))) >= _PASTE_MIN_LEN]
    pasted = sum(1 for h in judged if h.get("pasted"))
    typed = len(judged) - pasted
    verdict = "unknown" if not judged else ("pasted" if pasted > typed else "typed")
    return {"verdict": verdict, "typed": typed, "pasted": pasted}


def _policy_reply(session: object) -> str:
    """
    Return the current stage's command policy as `<allow>;<deny>;<neutral>[;<blocks>]`.

    Lists are comma-joined; each `block` rule travels as base64 of `base␟mode␟pattern␟message`
    (free text never collides with the `;`/`,` separators).
    """
    stage = current_stage(session.progress)
    if stage is None:
        # Solved: a step's own restrictions are over, but the rules every step shares -- a
        # task-wide `block`, like a service started without -d -- still guard the console.
        stages = session.meta.stages
        blocks = tuple(b for b in (getattr(stages[0], "blocks", ()) if stages else ())
                       if all(b in getattr(s, "blocks", ()) for s in stages))
        line = ";;"
    else:
        sm = session.meta.stages[stage]
        line = f"{','.join(sm.allow)};{','.join(sm.deny)};{','.join(sm.neutral)}"
        blocks = getattr(sm, "blocks", ())
    if not blocks and stage is None:
        return ""
    if blocks:
        line += ";" + ",".join(
            base64.b64encode(f"{b.base}\x1f{b.mode}\x1f{b.pattern}\x1f{b.message}".encode()).decode()
            for b in blocks)
    return line + "\n"


def _render_observe(session: object, command: str, output: str,  # noqa: PLR0913, PLR0917
                    typing: float | None, rc: int | None, io: Io,
                    *, history: list[dict[str, object]] | None = None,
                    cwd: str | None = None, node: str | None = None) -> None:
    """React/grade/hint on one console command (+ its captured output), then announce a pass."""
    ts = io.clock()
    if history is not None and len(history) < _HISTORY_CAP:
        history.append({"command": command[:1000], "ts": ts, "typing": typing,
                        "pasted": _looks_pasted(command, typing),
                        "output": cap_output(output)}   # the teacher sees it (spec 2026-10-16)
                       | ({"machine": node} if node else {}))
    observe = {"node": node} if node else {}                 # a lab machine's command (ssh session)
    res = session.observe(command, ts=ts, output=output, rc=rc, cwd=cwd, **observe)
    if not res.advanced:
        if getattr(res, "dose", False):
            # A theory dose fills the screen: the student needs the goal again under it (user,
            # 2026-10-14: after «Ссылка побилась» the screen ended without the task).
            _announce_stage(session, io)
        return
    if current_stage(session.progress) is None:
        # The author's `on pass` / outro (finale meme), then the engine's small «РЕШЕНО».
        # Keys stay host-side (`res.local_key`), compared under the hood -- nothing on-screen.
        _finish(session, io)
        return
    # the step's theory (on_enter) FIRST, then its goal -- the same order as the intro and as a
    # pass found by the background FS check.
    session.enter_stage()
    _announce_stage(session, io)
    nxt = current_stage(session.progress)
    if nxt is not None and not session.meta.stages[nxt].message:
        # A stage without text continues the goal on screen, and the command that passed the
        # previous stage usually reached it too: grade it now, not on the next command.
        _advance_and_announce(session, io)


def _grade_listeners(sockets: dict[Path, str | None] | None) -> tuple[int, list[tuple[socket.socket, str | None]]]:
    """Open the grade server's sockets: loopback TCP (a plain task) or one unix socket per lab machine."""
    if sockets is None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((_GRADE_HOST, 0))
        return srv.getsockname()[1], [(srv, None)]
    listeners: list[tuple[socket.socket, str | None]] = []
    try:
        for path, node in sockets.items():
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listeners.append((srv, node))
            path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            srv.bind(str(path))
    except OSError:
        for srv, _ in listeners:
            srv.close()
        raise
    return _LAB_PORT_BASE + secrets.randbelow(_LAB_PORT_SPAN), listeners


def _note_command(request: str) -> None:
    """Tell the port preview a command ran: a container with a published port is started by one."""
    if request.startswith("cmd "):
        from hashpass.runner.podman_network import command_ran  # noqa: PLC0415

        command_ran()


def _grade_server(session: object, router: _Router, clock: Callable[[], str],  # noqa: PLR0913, PLR0917
                  stop: threading.Event, readme: str | None,
                  history: list[dict[str, object]] | None = None,
                  sockets: dict[Path, str | None] | None = None) -> tuple[int, threading.Thread]:
    """
    Start a loopback grade server; return its port and (unstarted) thread.

    The console (over the container's shared loopback, via bash's /dev/tcp -- no mount, nothing
    visible) connects at startup (`hello`) and after every command (`cmd <base64>`). The whole
    interaction runs HOST-side -- greet, react, grade the filesystem, fire hints and on_pass --
    and only the TEXT to print is sent back, so answers/graders never enter the container. It all
    renders live IN the console. The thread runs while the foreground boot blocks the main thread.

    A lab (spec 2026-11-02) passes `sockets`: unix socket path -> the machine whose relay connects
    there (None = the console). Its machines live in their own network namespaces, where each
    holder relays `127.0.0.1:<port>` to its socket; the returned port is the one to relay.
    """
    port, listeners = _grade_listeners(sockets)
    sel = selectors.DefaultSelector()
    for srv, node in listeners:
        srv.listen(8)
        srv.setblocking(False)  # noqa: FBT003
        sel.register(srv, selectors.EVENT_READ, node)

    def serve(conn: socket.socket, node: str | None) -> None:
        with conn, contextlib.suppress(OSError):
            conn.setblocking(True)  # noqa: FBT003
            if conn.family == socket.AF_INET:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # per-char, no Nagle
            request = _recv_request(conn)
            _note_command(request)
            _handle_request(conn, request, session=session, router=router,
                            readme=readme, clock=clock, history=history, node=node)

    def loop() -> None:
        try:
            while not stop.is_set():
                for key, _ in sel.select(timeout=_ACCEPT_POLL):
                    try:
                        conn, _ = key.fileobj.accept()
                    except (BlockingIOError, InterruptedError):
                        continue
                    serve(conn, key.data)
        except OSError:
            pass
        finally:
            sel.close()
            for srv, _ in listeners:
                srv.close()

    thread = threading.Thread(target=loop, daemon=True)
    # a session that fails before the thread starts (a lab that did not come up) closes them here
    thread.close_listeners = lambda: [srv.close() for srv, _ in listeners]
    return port, thread


def _console_controls(conn: socket.socket) -> tuple[Callable[[], bool], Callable[[], bool]]:
    """
    Give the reader's controls over one reply: `skipping()` and the page-break `pause()`.

    Ctrl+C in the console sends «q» at any moment: from then on nothing is typed and no page
    break waits (`skipping()` peeks for it without blocking). At a page break the host sends the
    0x01 byte and waits for Enter (go on) or «q» (the rest at once); a dropped console is «q».
    """
    skipped = [False]

    def skipping() -> bool:
        if not skipped[0]:
            with contextlib.suppress(OSError):
                ready, _, _ = select.select([conn], [], [], 0)
                if ready and conn.recv(1, socket.MSG_PEEK) in (b"q", b""):
                    conn.recv(1)
                    skipped[0] = True
        return skipped[0]

    def pause() -> bool:
        if skipping():
            return True
        try:
            conn.sendall(b"\x01")
            skipped[0] = conn.recv(16).strip() in (b"q", b"")
        except OSError:
            skipped[0] = True
        return skipped[0]

    return skipping, pause


def _handle_request(conn: socket.socket, req: str, *, session: object,  # noqa: PLR0913
                    router: _Router, readme: str | None, clock: Callable[[], str],
                    history: list[dict[str, object]] | None = None,
                    node: str | None = None) -> None:
    """
    Serve one console request: `policy` (raw reply), else `hello`/`cmd` rendered to the socket.

    `node`: the lab machine the request came from (its shell in an ssh session), None = the console.
    A machine gets no command policy (it is the console's) and never renders the intro.
    """
    if req.startswith("state"):
        # The prompt asks after each command whether the task is done, to show «[Решено]».
        with contextlib.suppress(OSError):
            conn.sendall(_state_reply(session).encode())
        return
    if req.startswith("policy") and node is not None:
        with contextlib.suppress(OSError):
            conn.sendall(b";;")
        return
    if req.startswith("hello") and node is not None:
        return
    if req.startswith("policy"):
        # The console PULLS the current stage's command policy before running each command, so it
        # can block a disallowed command locally (see runtime config.fish). Raw reply, no render.
        with contextlib.suppress(OSError):
            conn.sendall(_policy_reply(session).encode())
        return

    # Stream rendered output STRAIGHT to the socket so the typewriter's pacing types out live;
    # buffering here and sending at once would lose the effect.
    def sink(text: str) -> None:
        with contextlib.suppress(OSError):
            conn.sendall(text.encode())

    if req.startswith("cmd "):
        sink = _gap_before_first(sink)   # the reply to a command stands off its output

    skipping, pause = _console_controls(conn)
    io = Io(read=lambda _p: None, write=router.write, clock=clock)
    router.to(sink)
    session.pause = pause
    session.render.skip = skipping
    try:
        if req.startswith("hello"):
            _render_intro(session, readme, io)
        elif req.startswith("readme"):
            _render_readme(session, io)
        elif req.startswith("cmd "):
            with contextlib.suppress(Exception):
                _render_observe(session, *_parse_cmd_request(req), io, history=history,
                                cwd=_parse_cmd_cwd(req), node=node)
    finally:
        router.to(_sink_noop)
        session.pause = _no_pause
        session.render.skip = lambda: False


_TERMINFO_DIRS = ("etc/terminfo", "lib/terminfo", "usr/share/terminfo")


def _container_term(rootfs: Path, term: str) -> str:
    """
    Return `term` if the image has its terminfo, else xterm-256color.

    The host's TERM goes into the console; one the image cannot describe (kitty's xterm-kitty)
    breaks every curses program there -- cmatrix: «Error opening terminal: xterm-kitty».
    """
    known = term and "/" not in term and not term.startswith(".") and any(
        (rootfs / base / term[0] / term).exists() for base in _TERMINFO_DIRS)
    return term if known else _DEFAULT_TERM


def _host_terminfo(term: str, environ: Mapping[str, str]) -> Path | None:
    """Find the host's compiled entry for `term` ($TERMINFO, ~/.terminfo, $TERMINFO_DIRS, system)."""
    dirs = [environ.get("TERMINFO", ""), str(Path(environ.get("HOME", "~")).expanduser() / ".terminfo"),
            *environ.get("TERMINFO_DIRS", "").split(":"),
            "/etc/terminfo", "/lib/terminfo", "/usr/share/terminfo", "/usr/lib/terminfo"]
    for base in filter(None, dirs):
        for sub in (term[0], f"{ord(term[0]):x}"):              # Linux: x/…, macOS: 78/…
            entry = Path(base) / sub / term
            if entry.is_file():
                return entry
    return None


def _console_term(rootfs: Path, environ: Mapping[str, str]) -> tuple[str, list[str]]:
    """
    Return the console's TERM and the nspawn arguments that make the image know it.

    The image's own entry wins; else the host's entry is bound in read-only (kitty, alacritty,
    foot: keys then mean exactly what the terminal sends -- mc's plain arrows were dead while
    shift-arrows worked); else xterm-256color.
    """
    term = environ.get("TERM", "")
    if _container_term(rootfs, term) == term:
        return term, []
    safe = term and "/" not in term and not term.startswith(".")
    host = _host_terminfo(term, environ) if safe else None
    if host is None:
        return _DEFAULT_TERM, []
    return term, [f"--bind-ro={host}:/etc/terminfo/{term[0]}/{term}"]


_SOUND_IN = "/run/hp-sound"            # the base's /etc/pulse/client.conf.d/hashpass.conf looks here


def _sound_args(environ: Mapping[str, str]) -> list[str]:
    """
    Return the nspawn arguments that let the console play sound through the host's PulseAudio.

    The host's socket ($PULSE_SERVER `unix:` path, else $XDG_RUNTIME_DIR/pulse/native --
    PipeWire serves it too) and its cookie go in under /run/hp-sound; nothing when there is no
    socket. Moria's finale plays music in carbonyl (user 2026-11-01).
    """
    server = environ.get("PULSE_SERVER", "")
    if server:
        path = Path(server.removeprefix("unix:")) if server.startswith(("unix:", "/")) else None
    else:
        runtime = environ.get("XDG_RUNTIME_DIR", "")
        path = Path(runtime) / "pulse" / "native" if runtime else None
    try:
        if path is None or not stat.S_ISSOCK(path.stat().st_mode):
            return []
    except OSError:
        return []
    args = [f"--bind={path}:{_SOUND_IN}/native"]
    home = environ.get("HOME", "")
    cookie = Path(home) / ".config" / "pulse" / "cookie" if home else None
    if cookie is not None and cookie.is_file():
        args.append(f"--bind-ro={cookie}:{_SOUND_IN}/cookie")
    return args


def _interactive_console(runner: object, *, user: str | None = None, sudo: bool = True,  # noqa: PLR0913
                         grade_port: int | None = None, extra_args: list[str] | None = None,
                         network_base: Path | None = None) -> None:
    """
    Boot the student's machine in the FOREGROUND, on the real terminal; return once it powers off.

    This is the documented way to get full, lossless console access to an nspawn container
    (systemd-nspawn(1): "to interactively start a container with full access to the container's
    console, invoke systemd-nspawn directly"). The terminal becomes the container's own console
    -- no `machinectl shell` dbus relay, which dropped fast keystrokes. The base image logs the
    console in (as HP_USER) to fish; typing `exit` powers the container off, so this returns and
    grading proceeds. `user` is the console login user (a task's `settings user`, default
    student); `grade_port` is the host loopback port the per-command grade hook connects to.
    A lab console adds `extra_args` (its network namespace, hostname).
    """
    machine = machines.machine_name()
    term, term_args = _console_term(Path(runner.rootfs), os.environ)
    argv = [*apparmor.nspawn_cmd(), "-b", "-q", "-M", machine, f"--setenv=TERM={term}", *term_args,
            *_sound_args(os.environ)]
    if (Path(runner.rootfs) / "etc/systemd/system/hp-docker-host.service").is_file():
        # Isolate the student's inotify quota and include the course's subordinate IDs.
        argv += ["--private-users=0:165536", "--private-users-ownership=off"]
    if user:
        argv.append(f"--setenv=HP_USER={user}")
    argv.append(f"--setenv=HP_SUDO={'on' if sudo else 'off'}")
    if grade_port is not None:
        argv.append(f"--setenv=HP_PORT={grade_port}")
    argv += nspawn_emulation_args(rootfs=Path(runner.rootfs))   # x86_64 images on ARM: no seccomp
    argv += [*(extra_args or []), "-D", str(runner.rootfs)]
    machines.reap_orphans()            # ptys of interrupted runs; live consoles of other runs stay
    if (full := machines.no_room()) is not None:   # the kernel would kill its systemd cryptically
        raise RuntimeError(full)
    if hasattr(runner, "live_machine"):
        runner.live_machine = machine  # `apply` actions now run inside this console's machine
    try:
        saved_tty = termios.tcgetattr(sys.stdin.fileno())
    except (termios.error, ValueError, OSError):
        saved_tty = None
    try:
        from hashpass.runner.podman_network import launch_console  # noqa: PLC0415

        launch_console(argv, machine, network_base, grade_port)
    finally:
        # SAFETY: nspawn leaves the terminal in raw mode and an interrupted/failed boot would
        # otherwise leave the shell "hung"; always restore it. And terminate the machine -- a
        # clean poweroff already removed it (no-op), but an interrupted boot would leak its ptys.
        with contextlib.suppress(Exception):
            subprocess.run(["sudo", "machinectl", "terminate", machine],
                           check=False, capture_output=True)
        if hasattr(runner, "live_machine"):
            runner.live_machine = None
        if saved_tty is not None:
            with contextlib.suppress(termios.error, ValueError, OSError):
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, saved_tty)
        if emulated():
            _say_failed_under_emulation(Path(runner.rootfs))


_ARM_REPORT = Path.home() / "hashpass-arm-report.txt"
_SMALL_PAGE = 4096


def _say_failed_under_emulation(rootfs: Path, *, keep: Path = _ARM_REPORT,
                                page_size: int | None = None) -> None:
    """
    On ARM (qemu): keep the console's report on the host and name what did not start.

    The rootfs goes away with the console, so the report is copied to `keep` (+ the host's
    page size: qemu-user on 16K pages -- Linux on Apple Silicon -- is known to crash programs).
    """
    try:
        report = (Path(rootfs) / "var/log/hp-emulated-report.txt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    pages = page_size or os.sysconf("SC_PAGE_SIZE")
    with contextlib.suppress(OSError):
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_text(f"{report.rstrip()}\n## host\n{platform.platform()}\npage size: {pages}\n"
                        f"x86: {emulator_description()}\n", encoding="utf-8")
    failed = failed_units(rootfs)
    if failed:
        sys.stderr.write(f"\x1b[33m⚠ под эмуляцией x86 не запустились службы: {', '.join(failed)}\x1b[0m\n")
    if pages > _SMALL_PAGE:
        sys.stderr.write(f"\x1b[33m⚠ страницы памяти здесь по {pages // 1024} КБ: эмулятор x86 на таких "
                         "работает ненадёжно (программы могут падать)\x1b[0m\n")
    sys.stderr.write(f"\x1b[2m  отчёт эмуляции: {keep} — пришлите его автору hashpass\x1b[0m\n")


def _task_console_network(session: object, store: ImageStore, ref: str, base: Path,
                          cleanup: contextlib.ExitStack) -> tuple[list[str], dict[Path, str | None] | None, Path | None, Path | None]:
    """Choose the console's namespace, grading sockets and trusted helper base."""
    from hashpass.lab.runtime import grade_dir  # noqa: PLC0415

    lab = getattr(session, "lab", None)
    if lab is not None:
        return [], lab.sockets, None, None
    if not (session.student.rootfs / "etc/systemd/system/hp-grade.service").is_file():
        return [], None, None, None

    # A task may pin its own guest base. Only HashPass's Debian base may run the
    # network helper on the host network.
    pinned = store.get(ref).base
    if pinned:
        name, _, version = pinned.rpartition(":")
        if f"{name}:{parse_version(version)[0]}" != base_ref():
            base = _local_base_layer(store)
            if base is None:
                msg = f"Для сети Podman требуется установленный образ {base_ref()}"
                raise RuntimeError(msg)
    directory = grade_dir()
    cleanup.callback(shutil.rmtree, directory)
    relay = directory / "console.sock"
    return ["--private-network", f"--bind-ro={relay}:/run/hp-grade.sock"], {relay: None}, base, relay


def _run_task(env: Home, ref: str, store: ImageStore, io: Io, *,  # noqa: PLR0913
              student_id: str = _DEFAULT_STUDENT,
              on_complete: Callable[[bool, list[dict[str, object]]], None] | None = None,
              pool: RemoteRegistry | None = None,
              history: list[dict[str, object]] | None = None, offline: bool = False) -> int:
    """Boot the task console; grade live, then report pass + command history via on_complete."""
    # Unique workdir per run: a fresh overlay each session (no stale files -> no false
    # auto-pass) and no clash with a machine leaked by a previous run on a reused path.
    workdir = env.work / "run" / uuid.uuid4().hex
    router = _Router(io.write)                         # narrative + announces start on host stdout
    task_io = Io(read=io.read, write=router.write, clock=io.clock)
    base = _offline_base(env, store, ref) if offline else ensure_base_image(env, store, pool=pool, io=io, for_ref=ref)
    if base is None:
        msg = f"{ref}: база недоступна офлайн"
        raise RuntimeError(msg)
    session = run_task(ref, store, workdir, base=base,
                       student_id=student_id, nonce=uuid.uuid4().hex,
                       sink=router.write, sleep=time.sleep)
    stop = threading.Event()
    # every command the student runs, in order; a caller's list is streamed to the pool live
    history = history if history is not None else []
    lab = getattr(session, "lab", None)
    cleanup = contextlib.ExitStack()
    completed = False
    grader: threading.Thread | None = None
    try:
        extra, sockets, network_base, relay = _task_console_network(session, store, ref, base, cleanup)
        port, grader = _grade_server(session, router, io.clock, stop, session.meta.readme, history,
                                     sockets=sockets)
        if relay is not None:
            # Only this socket is mounted into the guest. The host directory is private (0700).
            relay.chmod(0o666)
        if lab is not None:            # a lab: its other machines come up first (spec 2026-11-02)
            machines.reap_orphans()
            if (full := machines.no_room(extra=len(lab.nodes))) is not None:
                raise RuntimeError(full)
            io.write(f"\x1b[2m▸ поднимаю стенд: {', '.join(m.name for m in lab.lab.machines)}…\x1b[0m\n")
            lab.start(port)
            for name, url in lab.view_urls().items():     # `view` (spec 2026-11-05 §6)
                io.write(f"\x1b[1m▸ просмотр {name}: {url}\x1b[0m — открой в браузере\n")
            extra = lab.console_args()
        # The whole interaction (greeting, per-command react/grade/hints/on_pass) runs live IN
        # the console over the grade socket -- so nothing is printed before the boot, where the
        # container's own boot output would scroll it away.
        router.to(_sink_noop)
        grader.start()
        _interactive_console(session.student, user=session.meta.settings.user,
                             sudo=session.meta.settings.sudo, grade_port=port, extra_args=extra,
                             network_base=network_base)
        stop.set()
        grader.join(timeout=_GRADER_JOIN)
        router.to(io.write)                # final sweep on host stdout (any stage / voice bye at exit)
        while _advance_and_announce(session, task_io):
            pass
        completed = current_stage(session.progress) is None   # every stage passed
    finally:
        stop.set()
        if grader is not None and not grader.is_alive() and hasattr(grader, "close_listeners"):
            grader.close_listeners()       # never started (a lab did not come up): its sockets
        cleanup.close()
        session.teardown()
        # Overlay upper + lower stacks left on disk are ~1 GB per boot and mostly root-owned;
        # without this every `hashpass run` leaks that much into `env.work/run/` and fills /home
        # after a handful of tasks.
        _reset_workdir(workdir)
    if on_complete is not None:
        on_complete(completed, history)
    return 0


def _prompt_save_as(default: str) -> str | None:
    """
    Ask where to save the edited image, with `default` (the current ref) pre-filled + editable.

    Returns the chosen ref, or None to NOT save (an empty answer, EOF, or no terminal to ask on).
    """
    try:
        is_tty = sys.stdin.isatty()
    except (OSError, ValueError):
        is_tty = False
    if not is_tty:
        return None
    if readline is not None:
        readline.set_startup_hook(lambda: readline.insert_text(default))
    try:
        answer = input("\nСохранить образ как (пусто — не сохранять): ").strip()
    except EOFError:
        answer = ""
    finally:
        if readline is not None:
            readline.set_startup_hook()
    return answer or None


def _commit_image_edits(env: Home, runner: object, store: ImageStore, ref: str, io: Io) -> None:
    """
    Save the console's edits back into an image (its layer + overlay upper) under the owner's namespace.

    Offline (no pool) the result is auto-pushed to the local service; with a pool configured
    publishing stays an explicit `hashpass push`, and the hint says so.
    """
    upper = runner.rootfs_upper
    try:
        changed = any(upper.iterdir())
    except OSError:
        changed = False
    if not changed:
        io.write("Изменений нет.\n")
        return
    user = _author_identity(env, io)   # the owner's namespace (asked once, then cached)
    rname, _, rversion = ref.partition(":")
    default = f"{_namespace_name(rname, user)}:{rversion or 'latest'}"
    target = _prompt_save_as(default)
    if not target:
        io.write("Изменения не сохранены.\n")
        return
    name, _, version = target.partition(":")
    version = version or "latest"
    stored = store.get(ref)
    tmp = runner.rootfs.parent / "commit"
    tmp.mkdir(parents=True, exist_ok=True)
    # new layer = the image's current delta with the edited overlay upper applied on top
    # (rsync preserves overlay whiteouts, so deletions carry over too).
    subprocess.run(["sudo", "rsync", "-a", "--delete", str(stored.layer) + "/", str(tmp) + "/"], check=True)
    subprocess.run(["sudo", "rsync", "-a", str(upper) + "/", str(tmp) + "/"], check=True)
    store.save(name, version, tmp, stored.parents, sudo=True)
    io.write(f"\x1b[32m✓ сохранено\x1b[0m: {name}:{version}\n")
    if _uses_local_service(env):
        _push_image(env, store, f"{name}:{version}", io)
    else:
        io.write(f"\x1b[2m  сохранено локально — на пул: hashpass push {name}:{version}\x1b[0m\n")


def _run_image(env: Home, ref: str, store: ImageStore, io: Io) -> int:
    """Edit a bare image live: open a root console, then commit any changes back to the image."""
    workdir = env.work / "run" / uuid.uuid4().hex     # unique per run
    runner = run_image(ref, store, workdir, base=ensure_base_image(env, store, for_ref=ref))
    try:
        _interactive_console(runner, user="root")   # a raw root console -- edit the image freely
        _commit_image_edits(env, runner, store, ref, io)
    finally:
        runner.teardown()
        # Same leak as _run_task -- overlay upper/lower stacks left in workdir/ are heavy and
        # partly root-owned; sudo-rsync clean rather than let /home fill up over sessions.
        _reset_workdir(workdir)
    return 0


def cmd_run(env: Home, ref: str, io: Io | None = None, *,  # noqa: PLR0913
            student_id: str = _DEFAULT_STUDENT,
            on_complete: Callable[[bool, list[dict[str, object]]], None] | None = None,
            pool: RemoteRegistry | None = None,
            history: list[dict[str, object]] | None = None, offline: bool = False) -> int:
    """Run a task (interactive student session) or a bare image (interactive shell)."""
    io = io or _default_io()
    store = ImageStore(env.images)
    with store.running():
        try:
            stored = store.get(ref)
        except KeyError:
            io.write(f"{_no_such_image(store, ref)}\n")
            return 1
        if (stored.layer.parent / "task").exists():
            return _run_task(env, ref, store, io, student_id=student_id, on_complete=on_complete,
                             pool=pool, history=history, **({"offline": True} if offline else {}))
        return _run_image(env, ref, store, io)


def _no_such_image(store: ImageStore, ref: str) -> str:
    """«нет такого образа: X», plus «— быть может, вы искали ns/X?» when a namespaced twin exists."""
    hint = did_you_mean(store.similar(ref))
    return f"нет такого образа: {ref}" + (f" — {hint}" if hint else "")


def _local_registry_url() -> str:
    """Return the local registry service URL (localhost only; overridable via HASHPASS_REGISTRY)."""
    return os.environ.get(_ENV_REGISTRY, _DEFAULT_REGISTRY)


def _registry_host_port(url: str) -> tuple[str, int]:
    """Split a registry URL into (host, port), defaulting the port to 80."""
    parsed = urllib.parse.urlsplit(url)
    return parsed.hostname or "127.0.0.1", parsed.port or 80


def _registry_reachable(url: str) -> bool:
    """Return whether the local registry service is accepting connections."""
    host, port = _registry_host_port(url)
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _registry_secret(env: Home) -> bytes:
    """Load (or create once) the persistent HMAC secret for the local registry service."""
    path = env.registry / "secret"
    if path.exists():
        return path.read_bytes()
    env.registry.mkdir(parents=True, exist_ok=True)
    secret = secrets.token_bytes(32)
    path.write_bytes(secret)
    path.chmod(0o600)
    return secret


def _ensure_registry(env: Home, io: Io) -> str:
    """Return the local registry URL, auto-starting the service in the background if it is down."""
    url = _local_registry_url()
    if _registry_reachable(url):
        return url
    env.registry.mkdir(parents=True, exist_ok=True)
    with (env.registry / "serve.log").open("ab") as log:
        subprocess.Popen(  # detached: outlives this CLI process and keeps serving
            [sys.executable, "-m", "hashpass", "serve"],
            stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True, env={**os.environ, _ENV_HOME: str(env.root)},
        )
    for _ in range(_REGISTRY_START_TRIES):
        if _registry_reachable(url):
            io.write(f"\x1b[2m  запущен локальный реестр: {url}\x1b[0m\n")
            return url
        time.sleep(0.1)
    msg = f"не удалось запустить локальный реестр ({url}); см. {env.registry / 'serve.log'}"
    raise RuntimeError(msg)


def ensure_local_pool(env: Home) -> None:
    """
    Start the pool of an offline install when it is not running (pool.json `"local": true`).

    The offline bundle (scripts/offline) puts a copy of the pool into this home and points
    pool.json at it on 127.0.0.1; the student never starts a server by hand.
    """
    pool = load_pool(env)
    url = str(pool.get("url") or "")
    if not pool.get("local") or not url or _registry_reachable(url):
        return
    host, port = _registry_host_port(url)
    env.registry.mkdir(parents=True, exist_ok=True)
    with (env.registry / "serve.log").open("ab") as log:
        subprocess.Popen(  # detached: outlives this launch and keeps serving
            [sys.executable, "-m", "hashpass", "--no-update", "serve", "--host", host, "--port", str(port)],
            stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True, env={**os.environ, _ENV_HOME: str(env.root)},
        )
    for _ in range(_LOCAL_POOL_START_TRIES):
        if _registry_reachable(url):
            return
        time.sleep(0.1)


def _uses_local_service(env: Home) -> bool:
    """Whether authoring is offline (no pool configured) -- only then the local registry service is used."""
    return _pool_url(env) is None


def _author_identity(env: Home, io: Io) -> str:
    """
    Return the login whose namespace owns the images built here.

    With a pool configured (`hashpass login`) it is the POOL login, and the
    local registry service is never started, logged into or pushed to. Only the NAME is needed
    to build (the password matters at push), so no network is touched when possible: a live
    cached token names the user; else the login pool.json remembers from the last successful
    `hashpass login` is used (offline-safe); only with neither is the pool login asked for --
    an EXISTING login, never a registration. Without a pool (offline authoring, tests) the
    local service login is used as before.
    """
    url = _pool_url(env)
    if url is None:
        return _require_login(env, io)
    token = _pool_token(env, url)
    user = token_user(token) if token else ""
    if user:
        return user
    remembered = str(load_pool(env).get("user", "")).strip()
    if remembered:
        io.write(f"\x1b[2mвладелец: {remembered} (сохранённый логин пула; вход понадобится при push)"
                 "\x1b[0m\n")
        return remembered
    url = _ensure_registry_login(env, url, io, register=False)
    token = _pool_token(env, url)
    user = token_user(token) if token else ""
    if not user:
        msg = "не удалось определить логин на пуле — выполните hashpass login"
        raise RuntimeError(msg)
    return user


def _require_login(env: Home, io: Io) -> str:
    """
    Ensure a logged-in user for image creation and return the login (asked once, then cached).

    A valid cached token -> its user, no prompt. Otherwise the service is started if needed, the
    user is asked for a login + password (registered locally on first use), authenticated, and the
    token is cached until it expires.
    """
    url = _local_registry_url()
    cache = CredentialCache(env.creds)
    token = cache.cached_token(url, now=time.time())
    if token is not None and (user := token_user(token)):
        return user
    _ensure_registry(env, io)
    user = (io.read("логин: ") or "").strip()
    if not user:
        msg = "логин обязателен для создания образа"
        raise RuntimeError(msg)
    password = getpass.getpass("пароль: ")
    users = UserStore(env.registry / "users.json")
    if not users.has(user):
        # first use of this login here -> register it locally as the machine owner (admin)
        users.add(user, password, role="admin")
    RemoteRegistry(url, cache=cache).login(user, password)
    io.write(f"\x1b[32m✓ вход выполнен\x1b[0m: {user}\n")
    return user


def _namespace_name(name: str, user: str) -> str:
    """Prefix a name with the owner's login (idempotent: a leading owner segment is replaced)."""
    return f"{user}/{name.rsplit('/', 1)[-1]}"


def _push_image(env: Home, store: ImageStore, ref: str, io: Io) -> None:
    """Push a saved image (and its `from` closure) to the local registry service; warn on failure."""
    url = _ensure_registry(env, io)
    cache = CredentialCache(env.creds)
    try:
        with target_arch("arm64"):
            arm = ImageStore(env.images).builds_only()
        options = {"variants": {"arm64": arm}} if arm.exists(ref) else {}
        copied = RemoteRegistry(url, cache=cache).push(store, ref, **options)
    except (urllib.error.URLError, ValueError, OSError) as exc:
        io.write(f"\x1b[33m⚠ не удалось отправить на сервис: {exc}\x1b[0m\n")
        return
    io.write(f"\x1b[36m↑ отправлено на сервис\x1b[0m: {ref} ({len(copied)} слой(ёв))\n")


def _seed_admin(users: UserStore, io: Io, *, reset: bool = False) -> None:
    """
    Ensure a pool admin: create one on an empty pool (or regenerate on `reset`); print once.

    Password comes from $HASHPASS_ADMIN_PASSWORD, else a freshly generated one that is printed
    a single time. `reset=True` (serve --reset-admin) regenerates it even on a non-empty pool —
    the operator's recovery when the admin password was lost.
    """
    admin_user = os.environ.get("HASHPASS_ADMIN", "admin")
    if users.all_users() and not reset:
        return
    admin_pw = os.environ.get("HASHPASS_ADMIN_PASSWORD")
    generated = admin_pw is None
    if generated:
        admin_pw = secrets.token_urlsafe(12)
    if users.has(admin_user):
        users.set_password(admin_user, admin_pw)
        io.write(f"\x1b[36m✓ пароль администратора перегенерирован: {admin_user}\x1b[0m\n")
    else:
        users.add(admin_user, admin_pw, role="admin", comment="pool administrator")
        io.write(f"\x1b[36m✓ создан администратор пула: {admin_user}\x1b[0m\n")
    if generated:
        io.write(f"\x1b[33m  пароль (сохраните — покажется один раз): {admin_pw}\x1b[0m\n")


def _local_ips() -> list[str]:
    """Best-effort non-loopback IPv4 addresses of this host (for the 0.0.0.0 entry hint)."""
    ips: set[str] = set()
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    with contextlib.suppress(OSError):
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("8.8.8.8", 80))   # sends nothing; just picks the outbound interface
            ips.add(probe.getsockname()[0])
        finally:
            probe.close()
    return sorted(ip for ip in ips if not ip.startswith("127."))


def _resolve_tls(env: Home, certfile: str | None, keyfile: str | None,
                 *, self_signed: bool) -> tuple[Path | None, Path | None]:
    """Return (cert, key) for HTTPS: explicit pair, else a self-signed one (openssl), else (None, None)."""
    if certfile and keyfile:
        return Path(certfile), Path(keyfile)
    if not self_signed:
        return None, None
    tls_dir = env.registry / "tls"
    cert, key = tls_dir / "cert.pem", tls_dir / "key.pem"
    if not (cert.exists() and key.exists()):
        tls_dir.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.run(   # fixed args; one-time self-signed cert
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
                 "-out", str(cert), "-days", "3650", "-subj", "/CN=hashpass"],
                check=True, capture_output=True)
        except FileNotFoundError as exc:
            msg = "для --tls-self-signed нужен openssl (или задайте --tls-cert/--tls-key)"
            raise RuntimeError(msg) from exc
    return cert, key


def cmd_migrate_courses(env: Home, owner: str = "bunnyton", io: Io | None = None) -> int:
    """
    Move this pool (its data under the hashpass home) to revisions + a default course (spec §13).

    Run on the pool machine, with the pool stopped or idle; done once (a second run reports so).
    The old state is backed up first.
    """
    from hashpass.registry.migrate import migrate_to_courses  # noqa: PLC0415  (rare, heavy)
    io = io or _default_io()
    store = ImageStore(env.registry / "store", architecture="amd64")
    users = UserStore(env.registry / "users.json")
    if users.role(owner) != "admin":
        msg = f"владелец курса по умолчанию должен быть администратором пула: {owner}"
        raise RuntimeError(msg)
    config_path = env.registry / "config.json"
    server = PoolServer(store=store, users=users, secret=_registry_secret(env),
                        config=load_config(config_path), config_path=config_path,
                        catalog_path=env.registry / "catalog.json",
                        progress_path=env.registry / "progress")
    report = migrate_to_courses(server, owner=owner, base_ref=base_ref())
    if not report:
        io.write("пул уже переведён на курсы — делать нечего\n")
        return 0
    io.write(f"готово: образов {report['images']}, заданий в курсе {report['tasks']}, "
             f"предложений {report['proposals']}; курс по умолчанию {server.config.default_course}\n"
             "резервная копия — в .backup-courses-* рядом с хранилищем\n")
    return 0


def _running_module() -> str:
    """
    Return the module this process was started as, for the self-update to restart the same way.

    Prod runs `python3 -m hashpass serve` (the old name, now an alias of hashpass): restarting
    it as `-m hashengine` keeps whatever supervises it happy; a new pool runs `hashpass serve`.
    """
    started = Path(sys.argv[0])
    return "hashengine" if "hashengine" in (started.name, started.parent.name) else "hashpass"


def cmd_run_any(env: Home, arg: str, registry: str | None = None, io: Io | None = None) -> int:
    """
    Run `hashpass run <arg>`: a course task with credit, anything else without.

    A number or a task of the current course -- the course run, with credit; anything else (a
    local build, another image) -- the author's run, without credit, and it says so.
    """
    io = io or _default_io()
    if arg.isdigit() or (registry is None and _in_current_course(env, arg)):
        return cmd_pool_run(env, arg, io)
    io.write(f"\x1b[2m{arg} не из текущего курса — без зачёта в курс; решённое с пула запишется в профиль\x1b[0m\n")
    return cmd_engine_run(env, arg, registry, io)


def _in_current_course(env: Home, ref: str) -> bool:
    """Whether `ref` is a task of the current course (no prompt: an unknown pool/login -> False)."""
    url = _pool_url(env)
    token = _student_token(env, url) if url else None
    if not url or not token:
        return False
    try:
        rows, _online = course_cache.CourseCatalog(env.root, url, token_user(token) or "").fetch(
            RemoteRegistry(url), token, ImageStore(env.images))
    except (urllib.error.URLError, RuntimeError, ValueError, OSError):
        return False
    wanted = normalize_ref(ref) if ":" in ref else ref
    return any(str(r.get("ref")) in (ref, wanted) for r in rows)


def cmd_serve(env: Home, host: str | None = None, port: int | None = None, *,  # noqa: PLR0913
              certfile: str | None = None, keyfile: str | None = None,
              self_signed: bool = False, reset_admin: bool = False, web_terminal: bool = False) -> int:
    """
    Run the pool (registry + web); bind the port before seeding an admin.

    A busy port then fails cleanly without leaving a spurious admin. Host/port come from the args,
    else $HASHPASS_REGISTRY, else 127.0.0.1:8080 (use --host 0.0.0.0 to expose the pool). With
    --tls-cert/--tls-key or --tls-self-signed the pool speaks HTTPS.
    """
    default_host, default_port = _registry_host_port(_local_registry_url())
    bind_host = host if host is not None else default_host
    bind_port = port if port is not None else default_port
    cert, key = _resolve_tls(env, certfile, keyfile, self_signed=self_signed)
    store = ImageStore(env.registry / "store", architecture="amd64")
    users = UserStore(env.registry / "users.json")
    config_path = env.registry / "config.json"
    server = make_server(store, users, _registry_secret(env), host=bind_host, port=bind_port,
                         config=load_config(config_path), config_path=config_path,
                         catalog_path=env.registry / "catalog.json",
                         progress_path=env.registry / "progress",
                         certfile=cert, keyfile=key, web_terminal=web_terminal)   # binds now; a busy port raises here
    _seed_admin(users, _default_io(), reset=reset_admin)   # only after the port bound successfully
    # A pool runs for weeks: follow `main` while running, not only at launch (same args, never
    # --reset-admin; restarts only when no download is in flight).
    threading.Thread(target=watch_for_updates, args=(_running_module(), sys.argv[1:]),
                     kwargs={"idle": server.idle}, daemon=True).start()

    def _stop(*_a: object) -> None:
        raise KeyboardInterrupt   # SIGTERM -> clean shutdown, same path as Ctrl-C

    with contextlib.suppress(ValueError):   # signals are only settable in the main thread
        signal.signal(signal.SIGTERM, _stop)
    scheme = "https" if cert is not None else "http"
    bound_host, bound_port = server.server_address
    if bound_host in ("0.0.0.0", "::"):   # noqa: S104  (operator explicitly exposed the pool)
        sys.stdout.write(f"пул слушает все интерфейсы ({scheme}, порт {bound_port}). Входы:\n")
        sys.stdout.write(f"  {scheme}://127.0.0.1:{bound_port}   (локально)\n")
        for ip in _local_ips():
            sys.stdout.write(f"  {scheme}://{ip}:{bound_port}\n")
        sys.stdout.write("Ctrl-C — остановить\n")
    else:
        sys.stdout.write(f"пул на {scheme}://{bound_host}:{bound_port} (Ctrl-C — остановить)\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.stdout.write("\nостановлен\n")
    finally:
        server.server_close()   # release the listening socket promptly on exit
    return 0


def _looks_like_registry_url(url: str) -> bool:
    """
    Check that the string could plausibly be a registry URL (has a scheme, colon or dot).

    Catches argparse arg-slurp bugs like `push ref --task 1` where a stray `1` becomes `registry`
    and would otherwise trigger a phantom password prompt against an unreachable "1".
    """
    stripped = url.strip()
    return "://" in stripped or ":" in stripped or "." in stripped


def _prompt_registry(env: Home, registry: str | None, _io: Io) -> str:
    """Resolve the registry URL and validate internal overrides."""
    url = _pool_url(env, registry)
    if not _looks_like_registry_url(url):
        msg = (f"адрес реестра «{url}» не похож на URL "
               "(ожидается host:port, http(s)://host или host.domain)")
        raise RuntimeError(msg)
    return url


def _login_or_register(env: Home, url: str, user: str, io: Io, *, register: bool = True) -> None:
    """
    Check whether the login exists on the pool; if not, offer registration outright.

    Existing account -> prompt for the password, log in, treat 401 as "неверный пароль"
    (no register-loop -- the user is real, they typoed the password).  Missing account ->
    jump straight into `_register_interactive` so we don't burn the student's time
    asking for a password we already know won't be accepted -- unless `register=False`
    (author-side `build`): a typo must never create a student account on the pool.
    """
    client = RemoteRegistry(url, cache=CredentialCache(env.creds))
    if not client.user_exists(user):
        if not register:
            msg = (f"на пуле {url} нет логина «{user}» — сначала hashpass login "
                   "(аккаунт автора заводит администратор пула)")
            raise RuntimeError(msg)
        _register_interactive(client, user, io)
    else:
        try:
            client.login(user, getpass.getpass("пароль: "))
        except urllib.error.HTTPError as exc:
            if exc.code == HTTPStatus.UNAUTHORIZED:
                msg = "неверный пароль"
                raise RuntimeError(msg) from exc
            raise
    save_pool(env, url, user)
    io.write(f"\x1b[32m✓ вход выполнен\x1b[0m: {user}\n")


def _cache_hit_or_forget(env: Home, url: str, io: Io) -> str | None:
    """
    Return the user of a live cached token, or None if the caller must prompt anew.

    Alive cache -> return the user AND re-sync pool.json to the URL under which the
    token is cached, so a later `hashpass push` (which reads pool.json.url as its
    default registry) hits the SAME cache key and doesn't re-prompt.  This bug was
    the reason deploy.sh kept asking for a pool password even after login had
    printed "уже вошли": login used the URL from deploy.sh's $POOL_URL, but push
    read pool.json.url (possibly stored earlier without a scheme) -> different
    cache key -> cache miss.
    Cache exists but /me says 401 -> the account was deleted; drop the token +
    login hint and return None.  Offline / other errors -> treat cache as valid
    so a bad network doesn't lock people out.  No cache at all -> return None.
    """
    token = _pool_token(env, url)
    if token is None:
        return None
    if _pool_account_alive(url, token) is False:
        io.write("\x1b[33m⚠ Аккаунт на пуле не найден — регистрируем заново.\x1b[0m\n")
        CredentialCache(env.creds).forget_variants(_url_variants(url))
        save_pool(env, url, "")
        return None
    user = token_user(token)
    if user:
        save_pool(env, url, user)                              # keep pool.json in sync
    return user


_RELOGIN_YES = ("y", "Y", "д", "Д")


def _ask_relogin(env: Home, url: str, io: Io, cached_user: str) -> str | None:
    """
    Ask whether to re-login when a live token exists.

    Returns the login to use next (empty answer keeps `cached_user`) after forgetting the
    cached token, or None if the caller declined -- the caller should then just report that
    it's keeping the session and return 0.
    """
    answer = (io.read(f"уже вошли как {cached_user} — перезайти под другим логином? "
                      "[y/N] ") or "").strip()
    if answer not in _RELOGIN_YES:
        return None
    # `url` may not be the exact spelling the token is cached under (scheme / trailing slash --
    # see `_url_variants`); forget every equivalent spelling so the old session is really gone.
    CredentialCache(env.creds).forget_variants(_url_variants(url))
    return (io.read(f"логин [{cached_user}]: ") or "").strip() or cached_user


def _ensure_registry_login(env: Home, registry: str | None, io: Io, *, register: bool = True) -> str:
    """Resolve the registry and ensure a live cached token; prompt only when actually needed."""
    url = _prompt_registry(env, registry, io)
    if _cache_hit_or_forget(env, url, io) is not None:
        return url                                                # silent fast path
    remembered = str(load_pool(env).get("user", "")).strip()
    user = remembered or (io.read("логин: ") or "").strip()
    if not user:
        msg = "логин обязателен"
        raise RuntimeError(msg)
    _login_or_register(env, url, user, io, register=register)
    return url


def cmd_login(env: Home, registry: str | None = None, io: Io | None = None, *,
             if_needed: bool = False) -> int:
    """
    Log in to a registry/pool.

    A live cached token asks whether to re-login under a different login (declining keeps the
    session silently); `if_needed=True` (deploy.sh's `--if-needed`, run on EVERY loop) skips the
    question outright and just confirms the cached session, so scripted runs never block on input.
    """
    io = io or _default_io()
    url = _prompt_registry(env, registry, io)
    cached_user = _cache_hit_or_forget(env, url, io)
    if cached_user is not None:
        if if_needed:
            recover_login_grades(env, url, cached_user, _pool_token(env, url) or "")
            _say_restored(io, restore_progress(env, url, cached_user, _pool_token(env, url) or ""))
            io.write(f"\x1b[2m✓ уже вошли: {cached_user} (токен в кэше)\x1b[0m\n")
            return 0
        user = _ask_relogin(env, url, io, cached_user)
        if user is None:
            recover_login_grades(env, url, cached_user, _pool_token(env, url) or "")
            _say_restored(io, restore_progress(env, url, cached_user, _pool_token(env, url) or ""))
            io.write(f"\x1b[2m✓ остаёмся: {cached_user}\x1b[0m\n")
            return 0
    else:
        remembered = str(load_pool(env).get("user", "")).strip()
        user = remembered or (io.read("логин: ") or "").strip()
    if not user:
        msg = "логин обязателен"
        raise RuntimeError(msg)
    try:
        _login_or_register(env, url, user, io)
    except urllib.error.URLError as exc:
        io.write(f"вход не выполнен: {exc}\n")
        return 1
    except RuntimeError as exc:
        io.write(f"{exc}\n")
        return 1
    recover_login_grades(env, url, user, _pool_token(env, url) or "")
    _say_restored(io, restore_progress(env, url, user, _pool_token(env, url) or ""))
    return 0


def cmd_logout(env: Home, registry: str | None = None, io: Io | None = None) -> int:
    """
    Forget the cached pool token; keep the saved pool URL, but clear the remembered login.

    Use the same registry as login.
    """
    io = io or _default_io()
    url = _pool_url(env, registry)
    if not url:
        io.write("пул не задан — выходить не из чего\n")
        return 0
    # `url` may not be the exact spelling the token is cached under (scheme / trailing slash --
    # see `_url_variants`); look up and forget across every equivalent spelling, not just this one.
    token = _pool_token(env, url)
    user = token_user(token) if token else None
    CredentialCache(env.creds).forget_variants(_url_variants(url))
    save_pool(env, url, "")
    if user:
        io.write(f"\x1b[32m✓ вышли\x1b[0m: {user} ({url})\n")
    else:
        io.write(f"токена для {url} не было\n")
    return 0


def _pool_forbidden_message(exc: urllib.error.HTTPError) -> str:
    """Turn the pool's 403 body into its Russian `error` message, or a generic fallback."""
    try:
        payload = json.loads(exc.read())
    except (ValueError, UnicodeDecodeError):
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("error"), str) and payload["error"]:
        return payload["error"]
    return "пул отклонил push (403): войдите под владельцем образа — hashpass login"


def _push_call(fn: Callable[..., object], *args: object, **kwargs: object) -> object:
    """Call a pool write (push/push_task); a refusal becomes a RuntimeError with the pool's reason."""
    try:
        return fn(*args, **kwargs)
    except urllib.error.HTTPError as exc:
        if exc.code == HTTPStatus.FORBIDDEN:
            raise RuntimeError(_pool_forbidden_message(exc)) from exc
        try:                                          # any other refusal that says why (409, 500 …)
            reason = json.loads(exc.read()).get("error")
        except (ValueError, UnicodeDecodeError, AttributeError):
            reason = None
        if isinstance(reason, str) and reason:
            raise RuntimeError(reason) from exc
        raise


_SOURCE_NAME = "source.tar.gz"          # the whole task dir, attached on push (authors/admins read it)
_WIKI_ASIDE = ".hashpass-wiki-pool"     # the pool's copy of pages both sides changed (clone)
_NOT_SOURCES = ("wiki.md", "wiki", ".hashpass.json", _WIKI_ASIDE)   # wiki aside; local markers stay home


def pack_task_source(task_dir: Path) -> bytes:
    """Pack a task directory as it is (Taskfile, briefs, data/, hp/) into a tar.gz, paths relative."""
    buf = _bytes_io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path in sorted(task_dir.rglob("*")):
            rel = path.relative_to(task_dir)
            if "__pycache__" in path.parts or rel.parts[0] in _NOT_SOURCES:
                continue      # the wiki has a home of its own on the pool (spec 2026-11-03)
            tar.add(path, arcname=rel.as_posix(), recursive=False)
    return buf.getvalue()


def unpack_task_source(blob: bytes, dest: Path) -> None:
    """Unpack a `pack_task_source` archive into `dest`; a member escaping it raises TarError."""
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=_bytes_io.BytesIO(blob), mode="r:gz") as tar:
        tar.extractall(dest, filter="data")


def _pushed_as(client: RemoteRegistry, ref: str) -> tuple[str, str]:
    """`name, tag` the running push really writes to (the origin or one's fork), else the ref's."""
    name, version = split_ref(ref)
    return getattr(client, "push_target", "") or name, version


def _attach_about(client: RemoteRegistry, ref: str, task_dir: Path, io: Io, staging: str = "") -> None:
    """On push, attach the task's README.md (old name: about.md): the pool shows it as the description."""
    about = next((p for p in (task_dir / "README.md", task_dir / "about.md") if p.is_file()), None)
    if about is None:
        io.write("\x1b[2mREADME.md нет — у задания на пуле не будет описания\x1b[0m\n")
        return
    name, version = _pushed_as(client, ref)
    try:
        client.push_attachment(name, version, about.name, about.read_bytes(), staging=staging)
    except (urllib.error.URLError, OSError, RuntimeError, ValueError) as exc:
        io.write(f"\x1b[33m⚠ не удалось приложить {about.name}: {exc}\x1b[0m\n")
        return
    io.write(f"\x1b[36m↑ описание\x1b[0m: {about.name}\n")


def _attach_source(client: RemoteRegistry, ref: str, task_dir: Path, io: Io, staging: str = "") -> None:
    """On push, upload the whole task dir so authors/admins can read the task as it was written."""
    name, version = _pushed_as(client, ref)
    try:
        blob = pack_task_source(task_dir)
        if len(blob) > MAX_SOURCE_ARCHIVE:
            io.write(f"\x1b[33m⚠ исходники задания не приложены: архив {len(blob) // 1024} КиБ "
                     f"больше {MAX_SOURCE_ARCHIVE // 1024 // 1024} МиБ\x1b[0m\n")
            return
        try:
            client.push_source(name, version, blob, staging=staging)   # kept as files on the pool
        except urllib.error.HTTPError as exc:
            if exc.code not in (HTTPStatus.NOT_FOUND, HTTPStatus.METHOD_NOT_ALLOWED):
                raise
            client.push_attachment(name, version, _SOURCE_NAME, blob, staging=staging)   # a pool before /source
    except (urllib.error.URLError, OSError, RuntimeError, ValueError, tarfile.TarError) as exc:
        io.write(f"\x1b[33m⚠ не удалось приложить исходники задания: {exc}\x1b[0m\n")
        return
    io.write(f"\x1b[36m↑ приложены исходники задания\x1b[0m: {_SOURCE_NAME} "
             f"(скачать: hashpass clone {ref})\n")


def _attach_taskfile(client: RemoteRegistry, store: ImageStore, ref: str, io: Io,
                     staging: str = "") -> None:
    """On push, upload the Taskfile the image remembers (so its solutions/interactivity are on the pool)."""
    if ref == base_ref():
        return   # the base has no Taskfile -- stay silent instead of "Taskfile не найден"
    try:
        taskfile = store.get(ref).taskfile_path
    except KeyError:
        return
    path = Path(taskfile) if taskfile else None
    if path is None or not path.is_file():
        io.write("\x1b[2mTaskfile не найден — исходники на пул не приложены\x1b[0m\n")
        return
    name, version = _pushed_as(client, ref)
    try:
        client.push_attachment(name, version, path.name, path.read_bytes(), taskfile=True,
                               staging=staging)
    except (urllib.error.URLError, OSError, RuntimeError, ValueError) as exc:
        io.write(f"\x1b[33m⚠ не удалось прикрепить Taskfile: {exc}\x1b[0m\n")
        return
    io.write(f"\x1b[36m↑ прикреплён Taskfile\x1b[0m: {path.name}\n")
    _attach_about(client, ref, path.parent, io, staging)
    _attach_source(client, ref, path.parent, io, staging)


def _push_origin(store: ImageStore, ref: str) -> str:
    """Return the pool image a cloned build goes back to ('' -- its own name)."""
    try:
        return store.get(ref).origin or ""
    except KeyError:
        return ""


def _built_on_base(store: ImageStore, ref: str) -> str | None:
    """
    Return the base image `ref` was built on (an implicit FROM the pool pins).

    None for the base itself or for an image not built from a Taskfile.
    """
    if normalize_ref(ref) == base_ref() or store.get(ref).build_key is None:
        return None
    return base_ref()


_VISIBILITY_WORDS = {"public": "публичный", "private": "приватный"}


def _ask_visibility(env: Home, client: RemoteRegistry, url: str, name: str, io: Io) -> str | None:
    """
    Ask who sees one's own repository on the pool; None -- keep it (Enter, EOF, someone else's).

    User 2026-10-25: «при пуше пускай спрашивает — приватный или публичный образ».
    """
    token = _pool_token(env, url)
    if not token or token_user(token) != name.partition("/")[0]:
        return None                                   # someone else's image: a proposal, the owner decides
    try:
        now = str(client.revisions(name).get("visibility") or "public")
    except (urllib.error.HTTPError, urllib.error.URLError, RuntimeError, ValueError):
        now = "public"                                # a new repository is public
    answer = (io.read(f"Кто увидит {name} на пуле? 1 — публичный (все), 2 — приватный (только ты "
                      f"и админы); Enter — оставить ({'сейчас: ' + _VISIBILITY_WORDS.get(now, now)}): ")
              or "").strip().casefold()
    if answer.startswith(("1", "пуб", "pub", "откр")):
        return "public"
    if answer.startswith(("2", "пр", "pri", "закр")):
        return "private"
    return None


def cmd_push(env: Home, ref: str, registry: str | None = None, *,  # noqa: PLR0913
             force: bool = False, io: Io | None = None, message: str = "",
             visibility: str | None = None) -> int:
    """
    Push one's own build of a ref (+ its `from` closure) as a new version.

    A Taskfile makes it a task (its `task/` goes along); where it sits in a course is set in
    the web (user 2026-10-23: the client keeps only build and push). A copy `run`/`pull` laid
    over the tag is not sent -- the pool already has it.

    Resolves the registry (explicit → saved) and logs in inline if there is no cached token.
    `force=True` re-uploads even layers the server already holds (needed to overwrite a
    contaminated server-side blob that HEAD would otherwise dedup-skip). `visibility` --
    "public" / "private"; None asks before the upload (a terminal or an injected `io`).
    """
    if current_arch() != "amd64":
        with target_arch("amd64"):
            return cmd_push(env, ref, registry, force=force, io=io, message=message, visibility=visibility)
    with _pair_lock(env, ref):
        return _push_build(env, ref, registry, force=force, io=io, message=message, visibility=visibility)


def _push_build(env: Home, ref: str, registry: str | None, *, force: bool, io: Io | None,  # noqa: C901, PLR0913
                message: str, visibility: str | None) -> int:
    asking = visibility is None and (io is not None or sys.stdin.isatty())
    io = io or _default_io()
    pulled = ImageStore(env.images)
    if not pulled.exists(ref):                # before any login prompt: nothing to push
        raise RuntimeError(_no_such_image(pulled, ref))
    check_tag(split_ref(ref)[1])
    store = pulled.builds_only()              # one's own build, not a copy `run`/`pull` laid over it
    if not store.exists(ref):
        msg = (f"{ref} здесь — только скачанная с пула версия ({human_ref(pulled.alias_of(ref) or ref)}); "
               f"отправить можно свою сборку: hashpass build <Taskfile>")
        raise RuntimeError(msg)
    for item in closure_refs(ref, store):
        if _pair_path(env, item).exists():
            msg = f"{item}: сборка для обеих архитектур ещё не завершена. Повторите hashpass build без --arch"
            raise RuntimeError(msg)
    tdir = task_dir(ref, store)
    url = _ensure_registry_login(env, registry, io)
    client = RemoteRegistry(url, cache=CredentialCache(env.creds))
    name = split_ref(ref)[0]
    if asking:
        visibility = _ask_visibility(env, client, url, name, io)
    with target_arch("arm64"):
        arm_store = ImageStore(env.images).builds_only()
    variants = {"variants": {"arm64": arm_store}} if arm_store.exists(ref) else {}
    _push_call(client.push, store, ref, force=force, task_dir=tdir if tdir.exists() else None,
               extras=lambda staging: _attach_taskfile(client, store, ref, io, staging),
               base=_built_on_base(store, ref), message=message, origin=_push_origin(store, ref), **variants)
    for done in client.last_push:
        if done.get("proposal"):
            to = done["proposal"]["to"]
            sys.stdout.write(f"\x1b[36m↗ отправлено предложением в {to}\x1b[0m — решит владелец "
                             f"({human_ref(done['ref'])}); посмотреть: {url.rstrip('/')}/web/image/{to}:"
                             f"{split_ref(done['ref'])[1].rpartition('_v')[0]}#changes-tab\n")
        elif done["unchanged"]:
            sys.stdout.write(f"без изменений: {human_ref(done['ref'])} уже на пуле\n")
        else:
            sys.stdout.write(f"отправлено {human_ref(done['ref'])}\n")
    if visibility is not None and not any(d.get("proposal") for d in client.last_push):
        _set_visibility(client, name, visibility)
    folder = _task_folder(store, ref)
    if folder is not None:
        _push_wiki(client, getattr(client, "push_target", "") or name, folder, io, message,
                   proposal=any(d.get("proposal") for d in client.last_push))
    return 0


def _task_folder(store: ImageStore, ref: str) -> Path | None:
    """Return the folder of the Taskfile `ref` was built from (None: an image, or it is gone)."""
    try:
        taskfile = store.get(ref).taskfile_path
    except KeyError:
        return None
    path = Path(taskfile) if taskfile else None
    return path.parent if path is not None and path.is_file() else None


def _local_wiki(folder: Path) -> dict[str, bytes]:
    """Read a task folder's wiki: wiki.md and every file under wiki/ (path -> bytes)."""
    files: dict[str, bytes] = {}
    if (folder / "wiki.md").is_file():
        files["wiki.md"] = (folder / "wiki.md").read_bytes()
    root = folder / "wiki"
    for path in sorted(root.rglob("*")) if root.is_dir() else []:
        rel = path.relative_to(folder)
        if path.is_file() and not any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
            files[rel.as_posix()] = path.read_bytes()
    return files


def _write_wiki(folder: Path, files: dict[str, bytes]) -> None:
    """Make the folder's wiki exactly `files` (pages gone on the pool go here too)."""
    for path in _local_wiki(folder):
        if path not in files:
            (folder / path).unlink()
    for path, data in files.items():
        target = folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _marker(folder: Path) -> dict[str, object]:
    try:
        data = json.loads((folder / _ORIGIN_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _wiki_base(folder: Path, pool: str) -> int:
    """
    Return the wiki version this folder started from on `pool` (0: never cloned or pushed there).

    Kept per pool: a folder pushed to an author's local pool and to the real one has two
    histories, and the version one gave says nothing about the other.
    """
    bases = _marker(folder).get("wiki")
    try:
        return int(bases.get(registry_key(pool)) or 0) if isinstance(bases, dict) else 0
    except (TypeError, ValueError):
        return 0


def _set_wiki_base(folder: Path, pool: str, n: int) -> None:
    marker = _marker(folder)
    bases = marker.get("wiki") if isinstance(marker.get("wiki"), dict) else {}
    marker["wiki"] = {**bases, registry_key(pool): n}
    (folder / _ORIGIN_FILE).write_text(json.dumps(marker, ensure_ascii=False) + "\n", encoding="utf-8")


def _push_wiki(client: RemoteRegistry, name: str, folder: Path, io: Io, message: str = "", *,  # noqa: PLR0913
               proposal: bool = False) -> None:
    """
    Send the folder's wiki as a version of its own, on top of the version it started from.

    Spec 2026-11-03: a wiki edited on the pool since then is never overwritten -- the push says
    which pages and how to get them (`hashpass clone`); the task itself is already sent.
    """
    files = _local_wiki(folder)
    if not files:
        return
    if proposal:
        io.write("\x1b[33m⚠ wiki не отправлена: её правят владелец и соавторы задания\x1b[0m\n")
        return
    base = _wiki_base(folder, client.base_url)
    try:
        done = client.wiki_push(name, base, wiki_pack(files), message)
    except WikiConflict as exc:
        io.write(f"\x1b[33m⚠ wiki на пуле правили после твоей версии (страницы: {', '.join(exc.paths)}) — "
                 f"скачай изменения: hashpass clone {name} {folder} — и отправь снова\x1b[0m\n")
        return
    except (urllib.error.URLError, OSError, RuntimeError, ValueError) as exc:
        io.write(f"\x1b[33m⚠ wiki не отправлена: {exc}\x1b[0m\n")
        return
    n = int(done.get("n") or 0)
    if n > base:
        _set_wiki_base(folder, client.base_url, n)
        io.write(f"\x1b[36m↑ wiki: версия {n}\x1b[0m ({', '.join(map(str, done.get('changed', [])))})\n")
    else:
        io.write("\x1b[2mwiki без изменений\x1b[0m\n")


def _pull_wiki(client: RemoteRegistry, name: str, folder: Path, io: Io) -> None:
    """Bring the pool's newest wiki into a working folder, keeping its own unsent pages."""
    base, local = _wiki_base(folder, client.base_url), _local_wiki(folder)
    if not local and not base:
        got = client.wiki_get(name)
        if got is None:
            return
        head, blob = got
        merged = wiki_unpack(blob)
        clash: list[str] = []
    else:
        head, blob, clash = client.wiki_rebase(name, base, wiki_pack(local), keep_mine=True)
        merged = wiki_unpack(blob)
    if not head:
        io.write(f"\x1b[2mу {name} на пуле wiki пока нет\x1b[0m\n")
        return
    _write_wiki(folder, merged)
    _set_wiki_base(folder, client.base_url, head)
    io.write(f"\x1b[32m✓ wiki обновлена до версии {head}\x1b[0m\n")
    if clash:                         # mine stay; the pool's lie aside for the author to reconcile
        got = client.wiki_get(name)
        theirs = wiki_unpack(got[1]) if got else {}
        aside = folder / _WIKI_ASIDE
        shutil.rmtree(aside, ignore_errors=True)
        for path in clash:
            if path in theirs:
                (aside / path).parent.mkdir(parents=True, exist_ok=True)
                (aside / path).write_bytes(theirs[path])
        io.write(f"\x1b[33m⚠ страницы {', '.join(clash)} поменяли и на пуле, и здесь: твои — на месте, "
                 f"версии с пула — в {aside}/. Сверь, перенеси нужное и снова hashpass push\x1b[0m\n")


def _set_visibility(client: RemoteRegistry, name: str, visibility: str) -> None:
    """Apply the answer; a refusal (a public course uses it) is said, the push still stands."""
    try:
        client.repo_settings(name, visibility=visibility)
    except urllib.error.HTTPError as exc:
        why = exc.read().decode("utf-8", "replace")
        with contextlib.suppress(ValueError, AttributeError):
            why = json.loads(why).get("error", why)
        sys.stdout.write(f"\x1b[33mвидимость не изменена: {why}\x1b[0m\n")
        return
    sys.stdout.write(f"видимость {name}: {_VISIBILITY_WORDS[visibility]}\n")


def cmd_push_base(env: Home, registry: str | None = None, *, force: bool = False,
                  io: Io | None = None) -> int:
    """
    Build (if needed) and push the base image under its fixed tag (`bunnyton/debian:trixie`).

    The tag never changes, so "the pool already has it" says nothing: the base is re-uploaded
    when the LOCAL copy changed since this machine last pushed or pulled it (a rebuild for a
    new runtime wipes the recorded pool digest), skipped while it matches the pool, and left
    alone when the pool holds a generation pushed from elsewhere -- unless `force`.
    """
    io = io or _default_io()
    if current_arch() != "amd64":
        with target_arch("amd64"):
            return cmd_push_base(env, registry, force=force, io=io)
    store = ImageStore(env.images)
    ensure_base_image(env, store, author=True)        # local build path (author machine)
    ref = base_ref()
    url = _ensure_registry_login(env, registry, io)
    with target_arch("arm64"):
        arm_present = ImageStore(env.images).builds_only().exists(ref)
    if arm_present:
        return cmd_push(env, ref, url, force=force, io=io)
    if not force:
        remote = RemoteRegistry(url, cache=CredentialCache(env.creds)).image_digest(ref)
        local = store.get(ref).pool_digests.get(registry_key(url))   # what THIS pool got from us
        if remote is not None and local == remote:
            io.write(f"\x1b[2mбаза {ref} на пуле актуальна — не отправляю\x1b[0m\n")
            return 0
        if remote is not None and local is not None:
            io.write(f"\x1b[33mна пуле база {ref}, загруженная с другой машины — оставляю; "
                     f"перезаписать: hashpass push base --force\x1b[0m\n")
            return 0
    return cmd_push(env, ref, url, force=True, io=io)


def parse_layout_specs(specs: list[str], owner: str) -> list[dict[str, object]]:
    """
    Turn `"Название: ref ref …"` strings into catalog blocks (bare refs get `owner/`).

    Each spec is one block in catalog order; its refs are the block's tasks in order, spelled
    as published (`name:version`); only a missing namespace is filled in, exactly like
    `hashpass build` does for the image name.
    """
    blocks: list[dict[str, object]] = []
    for spec in specs:
        name, sep, rest = spec.partition(":")
        if not sep or not name.strip():
            msg = f"блок задаётся как «Название: ref ref …», получено: {spec!r}"
            raise ValueError(msg)
        refs = [r if "/" in r else f"{owner}/{r}" for r in rest.split()]
        # no "open": an existing block keeps the teacher's open/closed state, a new one opens
        blocks.append({"name": name.strip(), "tasks": refs})
    return blocks


def cmd_catalog_layout(env: Home, specs: list[str], registry: str | None = None,
                       io: Io | None = None) -> int:
    """Set the pool catalog's blocks and order from `"Название: ref …"` specs; print the numbering."""
    io = io or _default_io()
    url = _ensure_registry_login(env, registry, io)
    token = _pool_token(env, url) or ""
    owner = token_user(token) or ""
    blocks = parse_layout_specs(specs, owner)
    client = RemoteRegistry(url, cache=CredentialCache(env.creds))
    try:
        result = _push_call(client.set_catalog_layout, blocks, token=token)
    except urllib.error.HTTPError as exc:
        if exc.code != HTTPStatus.NOT_FOUND:
            raise
        msg = ("пул не знает раскладки каталога (PUT /catalog/layout) — обновите hashpass на "
               "сервере из main и перезапустите пул, затем повторите deploy.sh")
        raise RuntimeError(msg) from exc
    rows = list(result.get("catalog", []))
    wanted = {r for b in blocks for r in b["tasks"]}
    listed = {str(r.get("ref")) for r in rows}
    for row in rows:
        hid = "  \x1b[2m(скрыто)\x1b[0m" if row.get("hidden") or not row.get("available", True) else ""
        io.write(f"{row.get('ref')}   [{row.get('block_name', '')}]{hid}\n")
    for ref in sorted(wanted - listed):
        io.write(f"\x1b[33m⚠ не на пуле, пропущен: {ref}\x1b[0m\n")
    for ref in result.get("removed", []):
        io.write(f"\x1b[33m⚠ снято с публикации (нет в раскладке): {ref}\x1b[0m\n")
    return 0


def has_local_closure(env: Home, ref: str) -> bool:
    """Check that every layer of a build dependency exists locally."""
    store = ImageStore(env.images)
    try:
        return all(store.get(item).layer.is_dir() for item in closure_refs(ref, store))
    except (KeyError, ValueError):
        return False


def cmd_pull(env: Home, ref: str, registry: str | None = None, io: Io | None = None) -> int:
    """Pull a ref and its `from` closure from a registry (anonymous); registry saved/optional."""
    io = io or _default_io()
    url = _prompt_registry(env, registry, io)
    store = ImageStore(env.images)
    # with the cached token: an author pulls own latest push, not the approved copy (review 2026-10-14)
    client = RemoteRegistry(url, token=_pool_token(env, url))
    entry = None
    if client.course and client.token:
        catalog = course_cache.CourseCatalog(env.root, url, token_user(client.token) or "")
        rows, online = catalog.fetch(client, client.token, store)
        entry = next((row for row in rows if row["ref"] == normalize_ref(ref) and runnable(row)), None)
        if not online:
            msg = "Для загрузки образа нужна связь с пулом"
            raise RuntimeError(msg)
    if entry:
        layers, _tasks = _pull_course_entries(client, store, [entry], workers=4)
    else:
        layers = len(client.pull(ref, store))
        course_cache.prune_completed(store, [ref])
    sys.stdout.write(f"подтянуто {ref} (слоёв: {layers})\n")
    return 0


def cmd_engine_run(env: Home, ref: str, registry: str | None = None, io: Io | None = None) -> int:
    """
    Run an image or task as the author sees it -- no credit (spec 2026-10-21 §8).

    A local build or pulled revision runs as is; otherwise it is pulled first (a tag -> its
    newest revision, which the author/admin gets) together with its task/.
    """
    io = io or _default_io()
    store = ImageStore(env.images)
    if not store.exists(ref):
        url = _prompt_registry(env, registry, io)
        client = RemoteRegistry(url, token=_pool_token(env, url))
        client.pull(ref, store)
        tdir = store.get(ref).layer.parent / "task"
        if client.token and not tdir.exists():
            with contextlib.suppress(urllib.error.HTTPError, RuntimeError):   # a plain image
                client.pull_task(store.alias_of(ref) or ref, tdir)
    url = _pool_url(env)
    user = load_pool(env).get("user") if url else None
    return cmd_run(env, ref, io, student_id=str(user or _DEFAULT_STUDENT),
                   on_complete=_free_credit(env, ref, store, io))


def _free_credit(env: Home, ref: str, store: ImageStore, io: Io) -> Callable[[bool, list[dict[str, object]]], None] | None:
    """
    Return what reports a pass outside a course to the pool (user 2026-10-23), or None offline.

    The pool keeps it in the profile and a course holding the task shows it «пройдено не в
    курсе». Only a version the pool has counts (its digest); a local build is not reported.
    """
    url = _pool_url(env)
    token = _pool_token(env, url) if url else None
    if not url or not token:
        return None
    name, _, version = ref.partition(":")
    tag_ref = f"{name}:{parse_version(version)[0]}"

    def report(completed: bool, history: list[dict[str, object]]) -> None:  # noqa: FBT001
        if not completed:
            return
        try:
            result = RemoteRegistry(url).submit(tag_ref, task_digest(task_dir(ref, store)), passed=True,
                                                token=token, history=history, free=True)
        except (urllib.error.URLError, RuntimeError, ValueError, OSError):
            return                                   # offline / an old pool: the run itself is done
        if result.get("status") == "passed":
            io.write("\x1b[2mзаписано в профиль на пуле\x1b[0m\n")
    return report


def cmd_tag(env: Home, src: str, to: str, registry: str | None = None, io: Io | None = None) -> int:
    """Tag one of your revisions on the pool (`hashpass tag x:1_v3 stable`)."""
    io = io or _default_io()
    check_tag(to)
    url = _ensure_registry_login(env, registry, io)
    made = _push_call(RemoteRegistry(url, cache=CredentialCache(env.creds)).tag, src, to)
    sys.stdout.write(f"тег навешен: {made}\n")
    return 0


def cmd_rm(env: Home, ref: str, registry: str | None = None, *, local: bool = False,
           io: Io | None = None) -> int:
    """Remove a revision from the pool (`x:1_v3`), or with `local` the local copy of a ref."""
    io = io or _default_io()
    if local:
        store = ImageStore(env.images)
        if not store.exists(ref):
            raise RuntimeError(_no_such_image(store, ref))
        store.remove(ref)
        sys.stdout.write(f"удалено локально: {ref}\n")
        return 0
    url = _ensure_registry_login(env, registry, io)
    _push_call(RemoteRegistry(url, cache=CredentialCache(env.creds)).remove_revision, ref)
    sys.stdout.write(f"удалено с пула: {ref}\n")
    return 0


def cmd_fork(env: Home, src: str, name: str | None = None, registry: str | None = None,
             io: Io | None = None) -> int:
    """Fork a revision into your namespace (`hashpass fork alice/lab:1 [lab2]`)."""
    io = io or _default_io()
    url = _ensure_registry_login(env, registry, io)
    user = _author_identity(env, io)
    short = name or split_ref(src)[0].rpartition("/")[2]
    made = _push_call(RemoteRegistry(url, cache=CredentialCache(env.creds)).fork, src, f"{user}/{short}")
    sys.stdout.write(f"форк создан: {made} (исходники: hashpass clone {made})\n")
    return 0


_ORIGIN_FILE = ".hashpass.json"      # a clone remembers where it came from (spec 2026-10-23 §3)


def _remember_origin(folder: Path, name: str) -> None:
    (folder / _ORIGIN_FILE).write_text(json.dumps({"origin": name}, ensure_ascii=False) + "\n", encoding="utf-8")


def _origin_of(folder: Path) -> str:
    """Return the pool image a cloned folder came from ('' if it was not cloned)."""
    try:
        return str(json.loads((folder / _ORIGIN_FILE).read_text(encoding="utf-8")).get("origin") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def cmd_source(env: Home, ref: str, dest: str | None = None, registry: str | None = None,
               io: Io | None = None) -> int:
    """
    Download a pool task's sources as its author wrote them (authors/admins only).

    `source.tar.gz` unpacks into `dest` (default: ./<task name>); a task pushed before sources
    were attached has only its Taskfile, which is saved there instead.
    """
    io = io or _default_io()
    url = _ensure_registry_login(env, registry, io)
    client = RemoteRegistry(url, cache=CredentialCache(env.creds))
    name, version = split_ref(ref)
    out = Path(dest) if dest else Path.cwd() / name.rsplit("/", 1)[-1]
    if (out / "Taskfile").is_file():           # a working folder: bring only the wiki's changes
        _pull_wiki(client, name, out, io)
        return 0
    if out.exists() and any(out.iterdir()):
        msg = f"{out} уже существует и не пуст — укажите другой каталог: hashpass clone {ref} <каталог>"
        raise RuntimeError(msg)
    for filename in ("", _SOURCE_NAME, "Taskfile"):   # "" = the tree the pool keeps as files
        try:
            blob = (client.source_archive(f"{name}:{version}") if not filename
                    else client.get_attachment(name, version, filename))
        except urllib.error.HTTPError as exc:
            if exc.code == HTTPStatus.NOT_FOUND:
                continue
            if exc.code == HTTPStatus.FORBIDDEN:
                msg = "исходники заданий видят только авторы и администраторы пула"
                raise RuntimeError(msg) from exc
            raise
        if filename in ("", _SOURCE_NAME):
            unpack_task_source(blob, out)
            _remember_origin(out, name)
            _pull_wiki(client, name, out, io)
            io.write(f"\x1b[32m✓ исходники {ref}\x1b[0m → {out}\n"
                     f"\x1b[2m  поправьте, соберите (hashpass build) и отправьте (hashpass push -m «что "
                     f"поменялось») — версия уйдёт в {name}: сразу или предложением владельцу\x1b[0m\n")
        else:
            out.mkdir(parents=True, exist_ok=True)
            (out / "Taskfile").write_bytes(blob)
            _remember_origin(out, name)
            io.write(f"\x1b[32m✓ {ref}\x1b[0m → {out / 'Taskfile'}\n"
                     "\x1b[2m  задание выложено до того, как пул стал хранить исходники целиком: "
                     "здесь только Taskfile (остальное — после следующего push автора)\x1b[0m\n")
        return 0
    msg = f"к {ref} на пуле не приложены исходники (нет ни source.tar.gz, ни Taskfile)"
    raise RuntimeError(msg)


def cmd_remote_images(env: Home, registry: str | None = None, io: Io | None = None) -> int:
    """List the images/tasks the pool holds (ref, kind, catalog number); registry saved/optional."""
    io = io or _default_io()
    url = _ensure_registry_login(env, registry, io)
    rows = RemoteRegistry(url, cache=CredentialCache(env.creds)).pool_images()
    lines = [f"{'Образ':<30}{_COL_GAP}{'Тип':<8}{_COL_GAP}Блок"]
    lines += [f"{r['ref']!s:<30}{_COL_GAP}{_KIND_RU.get(str(r['kind']), str(r['kind'])):<8}{_COL_GAP}"
              f"{r.get('block_name') or ''}" for r in rows]
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


# --- student pool client: identity, parallel pull, catalog listing --------------------

def _pool_path(env: Home) -> Path:
    return env.root / _POOL_NAME


def load_pool(env: Home) -> dict[str, str]:
    """Read the saved pool config ({url, user}); {} if absent or unreadable."""
    path = _pool_path(env)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_pool(env: Home, url: str, user: str) -> None:
    """Persist the pool URL + login so later runs need no re-typing (a local pool stays local)."""
    env.root.mkdir(parents=True, exist_ok=True)
    data: dict[str, object] = {"url": url, "user": user}
    old = load_pool(env)
    if old.get("local") and old.get("url") == url:
        data["local"] = True
    _pool_path(env).write_text(json.dumps(data, indent=2), encoding="utf-8")


def _pool_url(_env: Home, explicit: str | None = None) -> str:
    """Use the public pool unless an internal caller supplies a registry."""
    return explicit or POOL_URL


def migrate_pool(env: Home) -> None:
    """Move state from the former public pool address on the first upgraded launch."""
    from hashpass import my_courses  # noqa: PLC0415

    pool = load_pool(env)
    previous = pool.get("url")
    if previous == POOL_URL and not pool.get("local"):
        return
    if not pool:
        return
    if isinstance(previous, str) and registry_key(previous) in (
        *LEGACY_POOL_HOSTS, registry_key(POOL_URL),
    ):
        cache = CredentialCache(env.creds)
        old_keys = [previous, *_url_variants(previous)]
        cache.move(old_keys, POOL_URL, now=time.time())
        if user := pool.get("user"):
            course_cache.move_pool(env.root, previous, POOL_URL, user,
                                   my_courses.current(env.root, previous))
        my_courses.move_pool(env.root, previous, POOL_URL)
    save_pool(env, POOL_URL, str(pool.get("user") or "") if not pool.get("local") else "")


def _url_variants(url: str) -> list[str]:
    """
    Equivalent forms of the same pool URL, tried when looking up a cached token.

    The cache key is whatever string was passed to `RemoteRegistry(...)` at login time --
    but `hashpass login "$POOL_URL"` and `hashpass push` can spell the same address slightly
    differently ("https://IP:8080", "IP:8080", trailing slash).  Try all reasonable
    forms so a scheme/slash mismatch doesn't lose the token.
    """
    stripped = url.rstrip("/")
    out: list[str] = [stripped, stripped + "/"]
    if stripped.startswith("https://"):
        bare = stripped[len("https://"):]
        out += [bare, "http://" + bare]
    elif stripped.startswith("http://"):
        bare = stripped[len("http://"):]
        out += [bare, "https://" + bare]
    else:
        out += ["https://" + stripped, "http://" + stripped]
    return out


def _pool_token(env: Home, url: str) -> str | None:
    cache = CredentialCache(env.creds)
    now = time.time()
    for key in _url_variants(url):
        token = cache.cached_token(key, now=now)
        if token is not None:
            return token
    return None


def _student_token(env: Home, url: str) -> str | None:
    """Return a live token or the last login for a course cached on this machine."""
    if token := _pool_token(env, url):
        return token
    saved = load_pool(env)
    user = saved.get("user")
    if not user or registry_key(saved.get("url", "")) != registry_key(url):
        return None
    if not course_cache.CourseCatalog(env.root, url, user).path.is_file():
        return None
    cache = CredentialCache(env.creds)
    return next((t for k in _url_variants(url) if (t := cache.last_token(k)) and token_user(t) == user), None)


def cmd_config_pool(_env: Home, io: Io | None = None) -> int:
    """Print the fixed public pool address."""
    io = io or _default_io()
    io.write(f"текущий пул: {POOL_URL}\n")
    return 0


def _prompt_new_password(io: Io) -> str:
    """Prompt for a new password twice, enforcing the policy, until the two entries match."""
    io.write("пароль: не короче 8 символов, минимум одна буква, одна цифра и один спецсимвол\n")
    while True:
        pw = getpass.getpass("пароль: ")
        try:
            validate_password(pw)
        except WeakPasswordError as exc:
            io.write(f"{exc}\n")
            continue
        if getpass.getpass("повторите пароль: ") == pw:
            return pw
        io.write("пароли не совпадают, попробуйте снова\n")


def cmd_register(env: Home, pool_url: str | None = None, io: Io | None = None) -> int:
    """Register on the pool (only login+password required; a comment -- name, group -- optional)."""
    io = io or _default_io()
    url = _pool_url(env, pool_url)
    user = _read_login(io)
    comment = ""          # asked per course on joining now (2026-11-04)
    password = _prompt_new_password(io)
    RemoteRegistry(url, cache=CredentialCache(env.creds)).register(user, password, "", comment)
    save_pool(env, url, user)
    io.write(f"\x1b[32m✓ регистрация выполнена\x1b[0m: {user}\n")
    return 0


def cmd_pool_login(env: Home, pool_url: str | None = None, io: Io | None = None) -> int:
    """
    Log in to the pool; cache the token and save the pool config.

    A live cached token asks whether to re-login under a different login (declining keeps the
    session silently); with no cached token it prompts for login + password directly, as before.
    """
    io = io or _default_io()
    url = _pool_url(env, pool_url)
    cached_user = _cache_hit_or_forget(env, url, io)
    if cached_user is not None:
        user = _ask_relogin(env, url, io, cached_user)
        if user is None:
            recover_login_grades(env, url, cached_user, _pool_token(env, url) or "")
            _say_restored(io, restore_progress(env, url, cached_user, _pool_token(env, url) or ""))
            io.write(f"\x1b[2m✓ остаёмся: {cached_user}\x1b[0m\n")
            return 0
    else:
        user = (io.read("логин: ") or "").strip()
    password = getpass.getpass("пароль: ")
    try:
        token = RemoteRegistry(url, cache=CredentialCache(env.creds)).login(user, password)
    except urllib.error.URLError as exc:
        io.write(f"вход не выполнен: {exc}\n")
        return 1
    save_pool(env, url, user)
    recover_login_grades(env, url, user, token)
    io.write(f"\x1b[32m✓ вход выполнен\x1b[0m: {user}\n")
    _say_restored(io, restore_progress(env, url, user, _pool_token(env, url) or ""))
    return 0


def _http_error_reason(exc: urllib.error.HTTPError) -> str:
    """Return the pool's `{"error": …}` text from an HTTP error body ('' when there is none)."""
    try:
        return str(json.loads(exc.read() or b"{}").get("error", ""))
    except (ValueError, OSError, AttributeError):
        return ""


def _read_login(io: Io) -> str:
    """Ask for a login until it is one the pool can store (checked here, before any password)."""
    while True:
        user = (io.read("логин: ") or "").strip()
        if not user:
            msg = "логин обязателен"
            raise RuntimeError(msg)
        try:
            validate_login(user)
        except BadLoginError as exc:
            io.write(f"\x1b[33m{exc}\x1b[0m\n")
            continue
        return user


def _register_interactive(client: RemoteRegistry, user: str, io: Io,
                          *, password: str | None = None) -> None:
    """
    Register the given login: an optional comment (name, group) + password.

    No Y/N confirm -- if we got here, the caller already knows the account doesn't
    exist and wants it created.  `password` (if given, e.g. the one just typed at
    the login prompt) is tried first; if the server rejects it as too weak, we
    fall back to the full `_prompt_new_password` dialog.
    """
    io.write(f"\x1b[36mРегистрирую нового пользователя «{user}» на пуле.\x1b[0m\n")
    comment = ""          # asked per course on joining now (2026-11-04)
    while True:
        # Reuse the caller-supplied password on the first attempt (typed at login);
        # if the server refuses it as weak, ask through the strict double-entry prompt.
        pw = password if password is not None else _prompt_new_password(io)
        try:
            client.register(user, pw, "", comment)
        except urllib.error.HTTPError as exc:
            if exc.code == HTTPStatus.BAD_REQUEST:
                reason = _http_error_reason(exc)
                # Only a PASSWORD complaint is worth another password prompt. Any other 400
                # (a login the pool cannot store) used to be read as «слабый пароль» and
                # looped forever, however good the password.
                if "пароль" not in reason:
                    raise RuntimeError(reason or "пул отклонил регистрацию") from exc
                io.write(f"\x1b[33m{reason} — выберите другой пароль.\x1b[0m\n")
                password = None                                       # discard reused one, prompt fresh
                continue
            if exc.code == HTTPStatus.CONFLICT:
                msg = f"логин «{user}» уже занят — вход не удался из-за неверного пароля"
                raise RuntimeError(msg) from exc
            if exc.code == HTTPStatus.FORBIDDEN:
                msg = "регистрация на пуле закрыта — обратитесь к преподавателю"
                raise RuntimeError(msg) from exc
            raise
        break
    io.write(f"\x1b[32m✓ регистрация выполнена\x1b[0m: {user}\n")


def _pool_account_alive(url: str, token: str) -> bool | None:
    """
    Check whether the token's account still exists on the pool.

    Returns True if it does, False if the pool rejected the token (account gone), None
    if we can't tell (offline / network error -- the caller should proceed on cache).
    """
    try:
        RemoteRegistry(url).me(token=token)
    except urllib.error.HTTPError as exc:
        if exc.code == HTTPStatus.UNAUTHORIZED:
            return False                      # token valid to us, rejected by server -> user gone
        return None                            # some other HTTP error -- don't nuke the token
    except (urllib.error.URLError, RuntimeError, ValueError, OSError):
        return None                            # offline / unreachable
    return True


def _require_pool_identity(env: Home, io: Io) -> tuple[str, str]:
    """
    Return (url, user) for the pool.

    With a valid cached token, returns it silently. Otherwise asks for a login + password directly;
    if that login fails, offers registration in place (optional comment, password confirmed).
    """
    url = _pool_url(env)
    if url and (token := _student_token(env, url)) and (user := token_user(token)):
        # Token signs OK locally -- but if we're online, confirm the account still exists
        # on the pool.  An admin may have deleted the student; keeping the old token would
        # let them stare at an empty catalog and never realise why.
        alive = _pool_account_alive(url, token)
        if alive is False:
            io.write(f"\x1b[33m⚠ Аккаунт «{user}» больше не существует на пуле.\x1b[0m\n"
                     "\x1b[2m  Требуется повторный вход или регистрация — сейчас предложу.\x1b[0m\n")
            CredentialCache(env.creds).forget_variants(_url_variants(url))  # stop reusing a ghost token
            save_pool(env, url, "")                     # keep the URL, drop the login hint
        else:
            return url, user
    user = _read_login(io)
    client = RemoteRegistry(url, cache=CredentialCache(env.creds))
    try:
        client.login(user, getpass.getpass("пароль: "))
    except urllib.error.HTTPError as exc:
        if exc.code != HTTPStatus.UNAUTHORIZED:
            raise
        _register_interactive(client, user, io)   # unknown login / bad password -> offer sign-up
    else:
        io.write(f"\x1b[32m✓ вход выполнен\x1b[0m: {user}\n")
    save_pool(env, url, user)
    return url, user


def runnable(entry: dict[str, object]) -> bool:
    """Whether this viewer may run a catalog task: open to students, or a staff `preview`."""
    return bool(entry.get("available", True) or entry.get("preview", False))


def pull_new(env: Home, url: str, token: str, *, workers: int = 8) -> tuple[int, int]:
    """Pull catalog images (parallel) + changed task bundles; return (layers, tasks) fetched."""
    store = ImageStore(env.images)
    client = RemoteRegistry(url, token=token)   # an author reads own latest push, others approved
    catalog = course_cache.CourseCatalog(env.root, url, token_user(token) or "")
    rows, online = catalog.fetch(client, token, store)
    if not online:
        msg = "Пул недоступен. Загруженные задания можно открыть командой hashpass run."
        raise RuntimeError(msg)
    replay_pending(env, url, token_user(token) or "", token)
    restore_progress(env, url, token_user(token) or "", token)
    return _pull_course_entries(client, store, [e for e in rows if runnable(e)], workers=workers)


def _pull_course_entries(client: RemoteRegistry, store: ImageStore, entries: list[dict], *, workers: int) -> tuple[int, int]:
    refs = [str(e["ref"]) for e in entries]
    changed = 0

    def install_graders(targets: dict[str, str]) -> None:
        def install(entry: dict) -> bool:
            return _pull_grader(client, targets[entry["ref"]], store, entry)
        nonlocal changed
        with ThreadPoolExecutor(max_workers=workers) as pool:
            changed = sum(pool.map(install, entries))

    layers = client.pull_many(refs, store, workers=workers, refresh=True, fallback_base=base_ref(),
                              before_alias=install_graders)
    if any(not store.get(ref).base for ref in refs):
        refs.append(base_ref())
    course_cache.prune_completed(store, refs)
    return len(layers), changed


def _resolve_pool_ref(client: RemoteRegistry, token: str, arg: str) -> str:
    """Resolve a catalog number to its ref; pass a non-numeric arg through unchanged."""
    return _numbered_ref(client.catalog(token=token), arg) if arg.isdigit() else arg


def _numbered_ref(rows: list[dict], arg: str) -> str:
    entry = next((e for e in rows if e["number"] == int(arg)), None)
    if entry is None:
        msg = f"нет задания №{arg} в пуле"
        raise RuntimeError(msg)
    return str(entry["ref"])


NO_SOLUTION = "Решение не сохранено (зачтено до появления этой функции)"


def find_solution(env: Home, url: str, token: str, ref: str) -> dict[str, object] | None:
    """Return the solution of `ref`: kept here, else fetched from the pool (and kept)."""
    local = load_solution(env.root, ref)
    if local is not None or not (url and token):
        return local
    try:
        remote = RemoteRegistry(url).solution(ref, token=token)
    except (urllib.error.URLError, RuntimeError, ValueError, OSError):
        return None                                  # 404 (none on the pool) is an HTTPError too
    save_solution(env.root, ref, remote)
    return remote


def cmd_solution(env: Home, arg: str, io: Io | None = None) -> int:
    """Print a solved task's solution: every command and its output."""
    io = io or _default_io()
    url, _user, token = account_current(env, cached_course=True)
    ref = arg
    if arg.isdigit() and token:
        rows, _online = course_cache.CourseCatalog(env.root, url, _user).fetch(RemoteRegistry(url), token, ImageStore(env.images))
        ref = _numbered_ref(rows, arg)
    record = find_solution(env, url, token, ref)
    if record is None:
        io.write(f"{NO_SOLUTION}: {ref}\n")
        return 1
    io.write(solution_text(record))
    return 0


def cmd_course_search(env: Home, query: str = "", io: Io | None = None) -> int:
    """
    `hashpass search [запрос]`: courses, tasks and images -- on the pool and on this machine.

    Each with how to take it: a course -- in hashpass (key c), a task or an image -- `hashpass run` (TODO 2026-10-23: «искать по образам всем … и их выполнять»).
    """
    from hashpass.library import collect  # noqa: PLC0415
    io = io or _default_io()
    url = _pool_url(env)
    token = _pool_token(env, url) or ""
    client = RemoteRegistry(url, cache=CredentialCache(env.creds))
    try:
        courses = client.courses(query, token=token) or []
    except (OSError, PoolUnavailableError, IncompleteRead) as exc:
        if not course_cache.unavailable(exc):
            raise
        courses = []
    try:
        repos = client.repos("", token=token or None)
    except (urllib.error.URLError, RuntimeError, ValueError, OSError):
        repos = None
    store = ImageStore(env.images)
    found = collect([(ref, _kind(store, ref)) for ref in store.list()], repos, query)
    if not courses and not found:
        io.write(f"по запросу «{query}» ничего нет\n" if query else "пока пусто\n")
        return 0
    if courses:
        io.write("\x1b[1;36mКурсы\x1b[0m\n")
    for r in courses:
        lock = "  \x1b[33m(приватный — по заявке или приглашению)\x1b[0m" if r.get("visibility") == "private" else ""
        role = f"  \x1b[36m[{r['role']}]\x1b[0m" if r.get("role") else ""
        io.write(f"  \x1b[1m{r.get('title') or r['ref']}\x1b[0m  \x1b[2m{r['ref']}\x1b[0m{lock}{role}\n"
                 f"     в hashpass: клавиша c — «Курсы и поиск»\n")
    section = ""
    for e in found:
        if e.section != section:
            section = e.section
            io.write(f"\x1b[1;36m{section}\x1b[0m\n")
        ver = f"  \x1b[2mверсия {e.n}\x1b[0m" if e.n else ""
        about = f"  \x1b[2m— {e.about[:60]}\x1b[0m" if e.about else ""
        io.write(f"  \x1b[1m{e.ref}\x1b[0m{ver}{about}\n     hashpass run {e.ref}\n")
    return 0


def cmd_courses(env: Home, ref: str | None = None, io: Io | None = None) -> int:
    """`hashpass courses [owner/name]`: list the courses added here, or switch to one."""
    from hashpass import my_courses  # noqa: PLC0415
    io = io or _default_io()
    url = _pool_url(env) or ""
    if ref:
        my_courses.choose(env.root, url, ref)
        io.write(f"текущий курс: {ref}\n")
        return 0
    with contextlib.suppress(urllib.error.URLError, RuntimeError, ValueError, OSError):   # offline: as saved
        client = RemoteRegistry(url, cache=CredentialCache(env.creds))
        my_courses.follow(env.root, url, client.courses(token=_pool_token(env, url) or "") or [])
    now = my_courses.current(env.root, url)
    rows = my_courses.mine(env.root, url)
    if not rows:
        io.write("курсов пока нет — выберите в hashpass: клавиша c — «Курсы и поиск»\n")
    for r in rows:
        io.write(f"{'▸' if r == now else ' '} {r}\n")
    return 0


def cmd_pool_pull(env: Home, io: Io | None = None) -> int:
    """Refresh: ensure pool identity, then pull new/updated tasks in parallel."""
    io = io or _default_io()
    url, _user = _require_pool_identity(env, io)
    layers, tasks = pull_new(env, url, _pool_token(env, url) or "")
    io.write(f"подтянуто: слоёв {layers}, заданий {tasks}\n")
    return 0


def _outbox_dir(env: Home, url: str, user: str) -> Path:
    """Partition offline submissions by authenticated account and pool."""
    scope = json.dumps([registry_key(url), user]).encode()
    return env.root / "outbox" / hashlib.sha256(scope).hexdigest()


def pending_attempts(env: Home, url: str, user: str) -> Iterator[Path]:
    """Include queues saved before the production pool moved from its IP to its domain."""
    yield from _outbox_dir(env, url, user).glob("*/course-*/*.json")
    if registry_key(url) in ("hashpass.pro", "hashpass.pro:443"):
        yield from _outbox_dir(env, "135.106.177.228:8080", user).glob("*/course-*/*.json")


def replay_pending(env: Home, url: str, user: str, token: str) -> int:
    """Deliver this account's queued sessions to the courses and architectures they came from."""
    if not (url and user and token) or token_user(token) not in (None, user):
        return 0
    return _replay_files(url, token, pending_attempts(env, url, user))


def _recent_solved_refs(env: Home) -> set[str]:
    """Read the incident's candidate list without changing local marks or their timestamps."""
    # mark_solved writes UTC timestamps; 21 November in Moscow begins at 21:00 UTC.
    cutoff = datetime.fromisoformat("2026-11-20T21:00:00+00:00")
    solved = json.loads(_solved_path(env).read_text(encoding="utf-8"))
    if not isinstance(solved, dict):
        msg = "invalid solved.json"
        raise TypeError(msg)
    refs = set()
    for ref, record in solved.items():
        if isinstance(record, dict) and isinstance(at := record.get("at"), str):
            with contextlib.suppress(ValueError):
                when = datetime.fromisoformat(at)
                if when.tzinfo is not None and when >= cutoff:
                    refs.add(ref)
    return refs


def _recovery_files(env: Home, user: str, missing: set[str]) -> tuple[set[Path], bool]:
    """Find original submissions for the missing refs, under this account's known pool addresses."""
    paths = set()
    complete = True
    for origin in (POOL_URL, *LEGACY_POOL_HOSTS):
        for path in _outbox_dir(env, origin, user).glob("*/course-*/*.json"):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue  # another session delivered it
            except (OSError, ValueError):
                complete = False
                continue
            if (isinstance(item, dict) and isinstance(ref := item.get("ref"), str)
                    and ref in missing and isinstance(item.get("result"), dict)):
                paths.add(path)
    return paths, complete


def recover_login_grades(env: Home, url: str, user: str, token: str, *, include_pending: bool = False) -> int:
    """Reconcile solved.json with this account's confirmed grades once on this device."""
    public = url.lower().rstrip("/") in (POOL_URL, f"{POOL_URL}:443")
    marker = _outbox_dir(env, POOL_URL, user) / "recovered-from-2026-11-21"
    if not public or not user or not token or token_user(token) != user or marker.is_file():
        return replay_pending(env, url, user, token) if include_pending else 0
    try:
        missing = _recent_solved_refs(env)
        if missing:
            progress = RemoteRegistry(url).progress(token=token).get(user, {})
            missing.difference_update(ref for ref, grade in progress.items() if grade.get("status") == "passed")
    except (OSError, ValueError, TypeError, RuntimeError, IncompleteRead):
        # A missing/unreadable file or unavailable pool must not finish the recovery.
        return replay_pending(env, url, user, token) if include_pending else 0

    recent, complete = _recovery_files(env, user, missing) if missing else (set(), True)
    paths = recent.union(pending_attempts(env, url, user)) if include_pending else recent
    sent = _replay_files(url, token, paths)
    if complete and not any(path.exists() for path in recent):
        with contextlib.suppress(OSError):   # read-only home: login still works
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
    return sent


def _replay_files(url: str, token: str, paths: Iterable[Path]) -> int:
    """Keep send order across the original courses and architectures."""
    sent = 0
    for path in sorted(paths, key=lambda p: p.name):
        arch = path.parent.parent.name
        if arch not in SUPPORTED_ARCHES:
            continue
        course = urllib.parse.unquote(path.parent.name.removeprefix("course-"))
        client = RemoteRegistry(url, architecture=arch, course_override=course)
        verdict = send_pending(client, path, token)
        sent += bool(verdict and verdict.get("status") == "passed")
    return sent


def _public_pool(url: str) -> bool:
    """Whether `url` is the public pool under any of its addresses -- where the pool's gap happened."""
    return registry_key(url) in (registry_key(POOL_URL), *LEGACY_POOL_HOSTS)


def restore_progress(env: Home, url: str, user: str, token: str) -> int:
    """
    One-time (design 2026-12-21): credit `user` with what this device proved since 2026-11-21.

    The pool credited almost nothing of what was solved then; `recovery` finds the marks, the
    saved solutions and the old flat outbox, and sends them until the pool has answered. The
    marks name no account: only a token that provably is `user`'s may carry them to the pool.
    It runs after `recover_login_grades` (the queued submissions) and for the public pool only:
    a local pool keeps its own record and has no `/recover`.
    """
    if not (url and user and token) or token_user(token) != user or not _public_pool(url):
        return 0
    try:
        return recovery.recover(env.root, RemoteRegistry(url), url, user, token)[0]
    except (urllib.error.HTTPError, urllib.error.URLError, RuntimeError, OSError, ValueError):
        return 0                    # a one-time pass never keeps the student from their tasks


def _say_restored(io: Io | None, restored: int) -> None:
    if restored and io is not None:
        io.write(f"\x1b[32mвосстановлено зачётов: {restored}\x1b[0m\n")


def _solved_path(env: Home) -> Path:
    return env.root / "solved.json"


def load_solved(env: Home) -> dict[str, dict[str, object]]:
    """Read the local record of tasks solved on this machine ({ref: {...}}); {} if none."""
    path = _solved_path(env)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def mark_solved(env: Home, ref: str) -> None:
    """Record locally that `ref` was solved here (the console graded every stage passed)."""
    data = load_solved(env)
    data[ref] = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    env.root.mkdir(parents=True, exist_ok=True)
    _solved_path(env).write_text(json.dumps(data, indent=2), encoding="utf-8")


def pool_status(env: Home, url: str, token: str, user: str, io: Io | None = None) -> list[dict[str, object]]:
    """
    Per available task: {number, title, ref, local, server}.

    `local` = solved on this machine (self-check); `server` = the pool's verdict ('passed'/'failed'/None).
    """
    client = RemoteRegistry(url)
    entries, online = course_cache.CourseCatalog(env.root, url, user).fetch(client, token, ImageStore(env.images))
    if online:
        replay_pending(env, url, user, token)
        _say_restored(io, restore_progress(env, url, user, token))
    try:
        mine = client.progress(token=token).get(user, {}) if online else {}
    except (urllib.error.URLError, RuntimeError):
        mine = {}   # offline: still show what was solved locally
    solved = load_solved(env)
    rows: list[dict[str, object]] = []
    for entry in entries:
        ref = str(entry["ref"])
        server = mine.get(ref, {}).get("status") if isinstance(mine.get(ref), dict) else None
        rows.append({"number": entry["number"], "title": ref,   # a task's name is its image ref
                     "ref": ref, "local": ref in solved, "server": server,
                     "available": runnable(entry),
                     "preview": bool(entry.get("preview", False)),
                     "block": str(entry.get("block_name", "")),
                     "n": int(entry.get("n") or 0), "solved_n": int(entry.get("solved_n") or 0),
                     "outside": bool(entry.get("outside"))})
    return rows


def _status_badge(row: dict[str, object]) -> str:
    if not row.get("available", True):
        return "\x1b[2mнедоступно\x1b[0m"          # visible, but locked right now
    if row.get("preview"):
        return "\x1b[33mскрыто от проходящих курс\x1b[0m"  # author/admin: locked for students, runnable here
    if row.get("server") == "passed":
        if row.get("outside"):
            return "\x1b[32mзачтено\x1b[0m \x1b[2m(пройдено не в курсе)\x1b[0m"
        older = row.get("solved_n") and row.get("n") and row["solved_n"] != row["n"]
        return "\x1b[32mзачтено\x1b[0m" + (f" \x1b[2m(решалась версия {row['solved_n']})\x1b[0m" if older else "")
    if row.get("local"):
        return "\x1b[33mрешено\x1b[0m"
    return "\x1b[2mне начато\x1b[0m"


def _render_pool_menu(rows: list[dict[str, object]], user: str) -> str:
    lines = [f"\x1b[1mВаши задания\x1b[0m ({user}):", ""]
    block = object()   # sentinel so the first block header always prints
    for pos, r in enumerate(rows, 1):     # a menu position to type, not a task number
        if r.get("block") != block:
            block = r.get("block")
            lock = "" if r.get("available", True) else "  \x1b[2m(закрыт)\x1b[0m"
            lines.append(f"\x1b[1m{block or 'Задания'}\x1b[0m{lock}" if block or lock else "Задания")
        lines.append(f"  {pos:>2}. [{_status_badge(r)}] {r['title']}")
    lines.append("")
    return "\n".join(lines)


def _resync(env: Home, url: str, user: str, token: str, io: Io) -> None:
    """Retry the original grades and sessions still awaiting acknowledgement."""
    sent = replay_pending(env, url, user, token) + restore_progress(env, url, user, token)
    io.write(f"\x1b[36mсамопроверка: зачтено {sent}\x1b[0m\n")


def _load_tui(io: Io) -> Callable[..., int] | None:
    """
    Return the TUI's entry point, or None after saying why the text menu opens instead.

    A broken install fails with more than ImportError: Ubuntu 24.04's typing_extensions 4.10,
    seen by python3.13 from /usr/lib/python3/dist-packages, raised AttributeError inside textual.
    """
    try:
        from hashpass.tui import run_tui  # noqa: PLC0415  (optional dep)
    except ImportError:
        io.write("\x1b[33m⚠ textual не установлен — открываю текстовое меню.\x1b[0m\n"
                 "\x1b[2m  Полноэкранный интерфейс включится после установки:\n"
                 "  pip install --user --break-system-packages textual\x1b[0m\n")
        return None
    except Exception as exc:  # noqa: BLE001  (any breakage of a third-party import)
        io.write(f"\x1b[33m⚠ textual сломан ({type(exc).__name__}: {exc}) — открываю текстовое меню.\x1b[0m\n"
                 "\x1b[2m  Почините так (или повторите команду установки с сайта пула):\n"
                 f"  {sys.executable} -m pip install --user --break-system-packages --upgrade "
                 "--ignore-installed textual flask\x1b[0m\n")
        return None
    return run_tui


def cmd_pool_home(env: Home, io: Io | None = None) -> int:  # noqa: C901  (TTY branch + text menu)
    """Student no-arg: full-screen Textual TUI on a TTY, else the plain-text menu below."""
    # Interactive = launched from the shell (no explicit io from tests / other callers).
    # Test the io argument itself; `io is _default_io()` would always be False since
    # `_default_io()` returns a fresh Io on every call.
    interactive = io is None
    io = io or _default_io()
    if interactive:
        tty = sys.stdout.isatty() and sys.stdin.isatty()
        run_tui = _load_tui(io)
        if run_tui is not None:
            if tty:
                # Signed out (or the account is gone) -> the TUI's own login form, not a prompt
                # here (spec 2026-10-16).
                url, user, token = account_current(env, cached_course=True)
                return run_tui(env, url, user, token)
            io.write("\x1b[33m⚠ stdin/stdout не терминал — TUI требует TTY. "
                     "Текстовое меню ниже.\x1b[0m\n")
    url, user = _require_pool_identity(env, io)
    token = _student_token(env, url) or ""
    recover_login_grades(env, url, user, token)
    # No blocking pull at startup — a task's image is fetched on demand by cmd_pool_run.
    while True:
        rows = pool_status(env, url, token, user, io)
        if not rows:
            io.write("в пуле пока нет доступных заданий\n")
            return 0
        io.write(_render_pool_menu(rows, user) + "\n")
        choice = (io.read("Номер задания (Enter — обновить, s — самопроверка, q — выход): ")
                  or "").strip().lower()
        if choice in ("q", "quit", "exit", "выход"):
            return 0
        if choice == "":
            continue   # refresh the status view; downloads are per-task on demand
        if choice == "s":
            _resync(env, url, user, token, io)
            continue
        row = rows[int(choice) - 1] if choice.isdigit() and 0 < int(choice) <= len(rows) else None
        if row is None:
            io.write("нет такого номера\n")
            continue
        if not row.get("available", True):
            io.write("\x1b[33mзадание сейчас недоступно\x1b[0m\n")
            continue
        _run_from_menu(env, str(row["ref"]), io)


def _run_from_menu(env: Home, ref: str, io: Io) -> None:
    """Run a task from the text menu; `cmd_pool_run` itself shows the verdict and chains onward."""
    cmd_pool_run(env, ref, io)


def cmd_pool_run(env: Home, arg: str, io: Io | None = None, *, update: bool = True) -> int:
    """
    Student run: resolve a number/ref, run it, submit on completion -- then back to the menu.

    «РЕШЕНО» is shown INSIDE the console, under the finale (and as «[Решено]» in the prompt), so
    after exit there is no verdict screen and no «next task?» question (user, 2026-10-12: «после
    exit пускай выходит сразу в меню») -- the caller's menu is the next screen.
    """
    io = io or _default_io()
    url, user = _require_pool_identity(env, io)
    token = _student_token(env, url) or ""
    rc, _solved = _run_pool_task(env, url, user, token, arg, io, update=update)
    return rc


def _credited_on_pool(client: RemoteRegistry, token: str, user: str, ref: str) -> bool:
    """Whether the pool has credited `ref` to `user` (offline -> False: send as usual)."""
    try:
        rec = client.progress(token=token).get(user, {}).get(ref)
    except (urllib.error.URLError, RuntimeError, ValueError, OSError):
        return False
    return isinstance(rec, dict) and rec.get("status") == "passed"


def _pull_grader(client: RemoteRegistry, ref: str, store: ImageStore, entry: dict) -> bool:
    """Install the grader matching the catalog before switching the local tag."""
    if entry.get("n") and ref != course_cache.revision(entry):
        msg = f"{ref}: версия задания на пуле изменилась, обновите каталог"
        raise ValueError(msg)
    digest = entry.get("digest") or ""
    dest = task_dir(ref, store)
    if dest.is_dir() and (not digest or task_digest(dest) == digest):
        return False
    client.pull_task(ref, dest, expected_digest=digest)
    return True


def _fetch_pool_task(client: RemoteRegistry, ref: str, store: ImageStore, entry: dict) -> str:
    """Return the exact revision installed by this pull, even if another client moves the tag."""
    installed = ref

    def install(targets: dict[str, str]) -> None:
        nonlocal installed
        installed = targets[ref]
        _pull_grader(client, installed, store, entry)

    client.pull_many([ref], store, workers=4, refresh=True, before_alias=install)
    return installed


def _report_submission(io: Io, result: dict | None, *, preview: bool) -> None:
    """Report a deferred or rejected submission; the console already announced the pass."""
    if result is None:
        io.write("\x1b[33mрезультат сохранён (нет связи с пулом); "
                 "отправится при подключении\x1b[0m\n")
        return
    if result.get("status") == "unavailable" and preview:
        io.write("\x1b[2mзадание скрыто от проходящих курс — прогон автора не засчитывается\x1b[0m\n")
        return
    if result.get("status") != "passed":             # success is silent: «РЕШЕНО» was shown
        io.write(f"\x1b[33mне зачтено: {result.get('reason', result.get('status'))}"
                 "\x1b[0m\n")


def _prepare_course_run(env: Home, client: RemoteRegistry, store: ImageStore, entry: dict, io: Io, *,  # noqa: PLR0913
                        online: bool, update: bool) -> tuple[str | None, bool]:
    ref = entry["ref"]
    if online:
        if not update and (local := course_cache.local_revision(store, entry)):
            return local, True
        try:
            installed = _fetch_pool_task(client, ref, store, entry)
        except (OSError, PoolUnavailableError, IncompleteRead) as exc:
            if not course_cache.unavailable(exc):
                raise
        else:
            return installed, True
    local = course_cache.local_revision(store, entry)
    if not local or not _offline_base(env, store, local):
        io.write(f"{ref}: для запуска офлайн сначала загрузите задание и его слои с пула.\n")
        return None, False
    io.write(f"Пул недоступен. Запускаю {local} офлайн.\n")
    return local, False


def _run_pool_task(env: Home, url: str, user: str, token: str, ref: str,  # noqa: PLR0913, PLR0917
                   io: Io, *, update: bool = True, cached_only: bool = False) -> tuple[int, bool | None]:
    """Run ONE pool task; return (exit code, solved) -- None when nothing was graded (locked/failed)."""
    client0 = RemoteRegistry(url)
    store = ImageStore(env.images)
    catalog = course_cache.CourseCatalog(env.root, url, user)
    rows, online = (catalog.cached() or [], False) if cached_only else catalog.fetch(client0, token, store)
    entry = next((e for e in rows if str(e["ref"]) == ref or
                  (ref.isdigit() and e["number"] == int(ref))), None)
    if entry is None and (ref.isdigit() or not online):
        msg = f"нет задания {ref} в каталоге курса"
        raise RuntimeError(msg)
    if entry:
        ref = str(entry["ref"])
    if entry is not None and not runnable(entry):
        io.write("\x1b[33mзадание сейчас недоступно\x1b[0m\n")   # visible in the list, but locked
        return 0, None
    client = RemoteRegistry(url, token=token)
    if online:
        replay_pending(env, url, user, token)
        restore_progress(env, url, user, token)
    entry = entry or {"ref": ref}
    with store.running():
        run_ref, online = _prepare_course_run(env, client, store, entry, io, online=online, update=update)
        if run_ref is None:
            return 1, None
        result = _play_course_task(env, client, user, token, run_ref, entry, io, online=online)
    if online:
        course_cache.prune_completed(store, [run_ref])
    return result


def _play_course_task(env: Home, client: RemoteRegistry, user: str, token: str, run_ref: str, entry: dict,  # noqa: PLR0913, PLR0917
                      io: Io, *, online: bool) -> tuple[int, bool | None]:
    store = ImageStore(env.images)
    outcome: dict[str, bool | None] = {"solved": None}
    ref = entry["ref"]
    # The session goes to the pool while it runs: the teacher sees the attempts (spec 2026-10-16).
    # A task the pool has already credited is practice: nothing is sent, the first solution stays
    # (user, 2026-10-16: «зачтенные даже не отправляй и не получай, не обрабатывай»).
    credited = bool(entry and entry.get("solved_n")) or (online and _credited_on_pool(client, token, user, ref))
    live: list[dict[str, object]] = []
    course = str(entry.get("course") or getattr(client, "course", None) or "")
    arch = store.architecture
    url = client.base_url
    sender = RemoteRegistry(url, architecture=arch, course_override=course)
    folder = _outbox_dir(env, url, user) / arch / ("course-" + urllib.parse.quote(course, safe=""))
    uploader = AttemptUploader(sender, ref, live, token=token, outbox=folder)
    uploader.disabled = credited   # practice sessions never enter the outbox
    if online and not credited:
        uploader.start()
    digest = task_digest(task_dir(run_ref, store)) if not credited else ""

    def _submit(completed: bool, history: list[dict[str, object]]) -> None:  # noqa: FBT001
        outcome["solved"] = completed
        if not completed:
            return  # the finally block closes abandoned sessions
        mark_solved(env, ref)
        if credited:
            return
        save_solution(env.root, ref, uploader.record("passed"))
        result = uploader.close("passed", online=online, result={
            "digest": digest, "history": history, "authenticity": _authenticity(history)})
        _report_submission(io, result, preview=bool(entry and entry.get("preview")))

    try:
        rc = cmd_run(env, run_ref, io, student_id=user, on_complete=_submit, pool=client if online else None,
                     history=live, **({} if online else {"offline": True}))
    finally:
        uploader.close("abandoned", online=online)   # no-op after a passed or practice session
    return rc, outcome["solved"]


def task_mode(env: Home, io: Io | None = None) -> int:
    """No-arg mode: list the built tasks, let the user pick one by number, and run it."""
    io = io or _default_io()
    store = ImageStore(env.images)
    tasks = [ref for ref in store.list() if _kind(store, ref) == "task"]
    if not tasks:
        io.write("заданий пока нет — автор сначала делает `hashpass build <Taskfile>`\n")
        return 0
    for i, ref in enumerate(tasks, 1):
        io.write(f"{i}. {ref}\n")
    idx = select_index(io.read("выберите № задания (пусто — выход): "), len(tasks))
    if idx is None:
        return 0
    return cmd_run(env, tasks[idx], io)


_EXIT_ABORTED = 130  # conventional shell exit code for Ctrl-C / EOF


def run_main(parser: argparse.ArgumentParser,
             dispatch: Callable[[Home, argparse.Namespace], int],
             argv: Sequence[str] | None) -> int:
    """
    Parse argv, build the env, and route via `dispatch` under a common error boundary.

    Never dumps a traceback on an ordinary user error. Shared by the `hashpass` (student)
    and `hashpass` (author) front ends; each supplies its own parser and dispatch,
    including how a missing sub-command is handled.
    """
    real_argv = list(argv) if argv is not None else sys.argv[1:]
    args = parser.parse_args(argv)
    student_session = parser.prog == "hashpass" and args.command in (None, "run")
    try:
        if args.command == "serve" and args.web_terminal and os.geteuid() != 0:
            # Authenticate on the operator's terminal before binding any browser endpoint.
            # sudo uses root's home and executable search path; keep the selected pool separately.
            pool_root = resolve_root(os.environ, default_home=Path.home()).resolve()
            settings = [f"HASHPASS_HOME={pool_root}", "PYTHONSAFEPATH=1"]
            keep = ("HASHPASS_REGISTRY", "HASHPASS_TLS_CAFILE", "HASHPASS_NO_UPDATE")
            settings.extend(f"{key}={os.environ[key]}" for key in keep if key in os.environ)
            sys.stderr.write("Запуск веб-терминалов от root. sudo при необходимости запросит пароль здесь.\n")
            argv_root = ["sudo", "-H", *settings, "--", sys.executable, "-m", _running_module(), *real_argv]
            os.execvp("sudo", argv_root)  # noqa: S606 — sudo authenticates on the local operator terminal
        if not student_session and args.command != "uninstall":
            with contextlib.suppress(Exception):   # self-update is best-effort; never block the CLI
                check_and_update(parser.prog, real_argv)
        env = build_env()
        if student_session:
            with student_session_update(parser.prog, real_argv):
                return dispatch(env, args)
        return dispatch(env, args)
    except (KeyboardInterrupt, EOFError):
        sys.stderr.write(f"\n{parser.prog}: прервано\n")
        return _EXIT_ABORTED
    except (OSError, ValueError, RuntimeError, KeyError,
            urllib.error.URLError, subprocess.CalledProcessError) as exc:
        # bad Taskfile, missing base rootfs, push-before-login, unknown ref, bad URL, failed step.
        sys.stderr.write(f"{parser.prog}: {exc}\n")
        return 1
