"""
Full-screen Textual TUI for the student pool client (the `hashpass` menu).

Left: a `Tree` of blocks -> tasks -- arrows navigate, Enter on a leaf runs it,
Enter on a block collapses/expands it (native Tree behaviour, nothing to relearn).
Right: a splash card on empty selection, a rich task-detail card on a highlighted
task. Statuses are words (решено / зачтено / не начато / грузится). Hidden tasks
are not sent to students at all; an author/admin (`preview` from the pool) sees
the ref with a «скрыто» badge and can run it. No task numbers: order only. Bindings honour both English AND Russian keyboard layouts, so
q/й, r/к, s/ы all work regardless of the OS layout.

If the runtime `textual` package isn't installed, `cli.cmd_pool_home` falls back
to the plain text menu; `run_tui` never raises for that path -- the ImportError
happens on this module's own import, before any function is called.
"""
from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import threading
import time
import urllib.error
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from typing import TYPE_CHECKING

from rich.markup import escape
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Footer, Input, Label, Static, Tree

from hashpass import account, course_cache, my_courses
from hashpass.attempts import sync_solutions
from hashpass.auth_screens import LoginScreen
from hashpass.course_cli import JOIN_COMMENT_QUESTION, origin_said
from hashpass.course_screen import LINK_PREFIX, AskScreen, CoursePicker
from hashpass.imagestore.store import ImageStore, registry_key
from hashpass.pool import LEGACY_POOL_HOSTS, POOL_URL
from hashpass.registry.remote import PoolUnavailableError, RemoteRegistry
from hashpass.taskdigest import task_digest
from hashpass.treekeys import VIM_BINDINGS, vim_walk
from hashpass.viewer import SolutionViewer, SourceViewer, listing_or_taskfile

if TYPE_CHECKING:
    from hashpass.cli import Home

_DOWN_WORKERS = 4            # layers of ONE task downloaded in parallel (tasks go one by one)
_TICK = 0.2                  # seconds between repaints of a running download (only when dirty)
_BAR = 24                    # width of a layer's progress bar in the downloads panel
_TASK_LAYER = "задание (проверка)"   # pseudo-layer: the task bundle pulled after the images
_PROPOSALS = "proposals"     # the pool's block of the viewer's proposals not in the course yet


def _mb(n: int) -> str:
    return f"{n / (1 << 20):.1f}"


def _bar(frac: float, width: int = _BAR) -> str:
    full = max(0, min(width, round(frac * width)))
    return "█" * full + "░" * (width - full)


@dataclass
class LayerBar:
    """One layer in the downloads panel, like a `docker pull` line."""

    ref: str
    done: int = 0
    total: int | None = None
    state: str = "ждёт"             # ждёт / качается / готово / ошибка

    def line(self, width: int) -> str:
        """Rich-markup line: name, bar, percent and megabytes (or a word while not streaming)."""
        name = escape(self.ref.ljust(width))
        if self.state == "готово":
            return f"  {name}  [green]{_bar(1.0)}  готово[/]"
        if self.state == "ошибка":
            return f"  {name}  [red]ошибка[/]"
        if self.state == "ждёт" or not self.total:
            got = f"  {_mb(self.done)} МБ" if self.done else ""
            return f"  {name}  [dim]{_bar(0.0)}  {self.state}{got}[/]"
        frac = self.done / self.total
        return (f"  {name}  [cyan]{_bar(frac)}[/] {frac * 100:3.0f}%  "
                f"{_mb(self.done)}/{_mb(self.total)} МБ")

def _read_line(prompt: str) -> str | None:
    """Read one line from the suspended terminal (the after-task choice); None at EOF."""
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):     # Ctrl-C here means «в меню», not «kill the TUI»
        return None


@dataclass
class QueuedDownload:
    """Identity and fixed pool client captured when a catalog row enters the queue."""

    client: RemoteRegistry = field(repr=False)
    scope: tuple[str, str, str, str] = field(repr=False)  # pool, user, token, course
    cancelled: bool = False


@dataclass
class TaskRow:
    """One live row in the TUI (server-supplied + local download + credit state)."""

    ref: str
    number: int
    block: str
    available: bool
    digest: str
    server: str | None = None       # "passed" / "failed" / None (pool verdict)
    local: bool = False             # solved on this machine (offline mark)
    state: str = "ожидает"          # local download: ожидает / в очереди / грузится / готово / ошибка
    progress: float = 0.0           # 0..1 while грузится (all layers together)
    hidden: bool = False            # locked to the student: block closed OR per-task hidden
    preview: bool = False           # locked for students, but this viewer (author/admin) may run it
    task_hidden: bool = False       # the task's own «скрыто» flag (staff toggle it with h)
    error: str = ""                 # why the last download failed (shown next to «ошибка загрузки»)
    block_id: str = ""
    block_open: bool = True         # the block is open to students (staff toggle it with o)
    moderation: str = "approved"    # pending / approved / rejected (the pool's moderation)
    pending_update: bool = False    # approved earlier; a newer push waits for approval
    reason: str = ""                # why it was rejected
    expires_at: float | None = None  # when a rejected task is deleted (unix)
    owner: str = ""                 # the author (ref namespace)
    n: int = 0                      # the course's version of the task (0: a pool without versions)
    solved_n: int = 0               # the version the credit was earned in (an older one still counts)
    outside: bool = False           # earned outside this course (`hashpass run`, another course)
    mine: bool = False              # sent by this viewer: its task in the course or its proposal
    waiting_for: tuple[str, ...] = ()   # the task opens once these blocks/tasks are solved (2026-11-01, -05)
    block_waiting_for: tuple[str, ...] = ()   # what its block (the header) still waits for
    download: QueuedDownload | None = field(default=None, repr=False, compare=False)

    def locked_word(self) -> str:
        """«откроется, когда решите: «Git», «Regex»» for a block still waiting, else ""."""
        return "откроется, когда решите: " + ", ".join(f"«{b}»" for b in self.waiting_for) if self.waiting_for else ""

    def credit_word(self) -> str:
        """`зачтено` / `не зачтено`, and which version was solved when the course has moved on."""
        if self.server != "passed":
            return "не зачтено"
        if self.outside:
            return "зачтено (пройдено не в курсе)"
        if self.solved_n and self.n and self.solved_n != self.n:
            return f"зачтено (решалась версия {self.solved_n})"
        return "зачтено"

    def moderation_badge(self) -> str:
        """Moderation state for the staff: на проверке / обновление на проверке / отклонено …."""
        if self.moderation == "rejected":
            why = f": {escape(self.reason)}" if self.reason else ""
            days = ""
            if self.expires_at is not None:
                left = max(0, -(-int(self.expires_at - time.time()) // 86400))   # ceil, in days
                days = f" · удалится через {left} дн."
            return f"   [red]· отклонено{why}{days}[/]"
        if self.pending_update:
            return "   [yellow]· обновление на проверке[/]"
        if self.moderation == "pending":
            return "   [yellow]· на проверке[/]"
        return ""

    def status_label(self) -> str:
        """One-line status without Rich markup (used by tests / plain-text callers)."""
        if self.hidden:
            return "закрыто"
        parts = []
        parts.append("решено" if self.local else "не решено")
        parts.append(self.credit_word())
        return " · ".join([*parts, self.download_word()])

    def download_word(self) -> str:
        """Plain download status: загружено / не загружено / в очереди / грузится N% / ошибка."""
        if self.state == "готово":
            return "загружено"
        if self.state == "грузится":
            return f"грузится {self.progress * 100:.0f}%"
        if self.state == "ошибка":
            return "ошибка загрузки"
        if self.state == "обновление":
            return f"есть версия {self.n} — скачать?" if self.n else "есть новая версия — скачать?"
        return "в очереди" if self.state == "в очереди" else "не загружено"

    def tree_label(self) -> str:
        """
        Two badges -- `решено` (local, this machine) and `зачтено` (server credited).

        The user pointed out these are distinct states: a task can be solved locally
        (marked in `solved.json`) but still not credited on the pool (network fail,
        digest mismatch, teacher-side digest bump), and, less often, the pool can
        show `зачтено` without a local mark (done on another machine). Show both.
        """
        if self.hidden:
            return "[dim]закрыто[/]"
        local_dot = "[green]●[/] решено" if self.local else "[dim]○ не решено[/]"
        server_dot = f"[green]●[/] {self.credit_word()}" if self.server == "passed" else "[dim]○ не зачтено[/]"
        if self.state == "готово":
            down = "[green]●[/] загружено"
        elif self.state == "грузится":
            down = f"[cyan]{_bar(self.progress, 10)} {self.progress * 100:3.0f}%[/]"
        elif self.state == "в очереди":
            down = "[cyan]◌ в очереди[/]"
        elif self.state == "ошибка":
            why = f" — {escape(self.error)}" if self.error else ""
            down = f"[red]✗ ошибка загрузки{why}[/]"
        else:
            down = "[dim]○ не загружено[/]"
        tail = f"   {local_dot}   {server_dot}   {down}"
        badge = self.moderation_badge()
        if self.preview and not badge and self.block_id != _PROPOSALS:
            tail += "   [yellow]· скрыто[/]"
        if self.mine:
            tail += "   [cyan]· ваше[/]" + ("" if badge or self.block_id == _PROPOSALS else " [dim](в курсе)[/]")
        version = f" [dim]· версия {self.n}[/]" if self.n else ""
        return f"{self.ref}{version}{tail}{badge}"


def updates_to_ask(rows: list[TaskRow], *, asked: set[tuple[str, str]]) -> list[TaskRow]:
    """Rows whose newer version is not downloaded and not asked about yet."""
    return [r for r in rows if r.state == "обновление" and not r.hidden and (r.ref, r.digest) not in asked]


class ReasonScreen(ModalScreen[str | None]):
    """Ask the admin why a task is rejected (Enter -- with or without a reason, Esc -- cancel)."""

    BINDINGS = [Binding("escape", "cancel", "Отмена")]   # noqa: RUF012

    def __init__(self, ref: str) -> None:
        """Remember which task is being rejected."""
        super().__init__()
        self.ref = ref

    def compose(self) -> ComposeResult:
        """Build a label and one input line."""
        with Vertical(id="dialog"):
            yield Label(f"Отклонить [b]{escape(self.ref)}[/]? Причина (необязательно), Enter — отклонить:")
            yield Input(placeholder="что поправить", id="reason")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter: reject with what was typed."""
        self.dismiss(event.value.strip())

    def action_cancel(self) -> None:
        """Esc: do not reject."""
        self.dismiss(None)


class ConfirmScreen(ModalScreen[bool]):
    """A yes/no question (y/д -- yes; n/н/Esc -- no)."""

    BINDINGS = [   # noqa: RUF012
        Binding("y,Y,д,Д,н,Н", "answer(True)", "Да"),
        Binding("n,N,т,Т,escape", "answer(False)", "Нет"),
    ]

    def __init__(self, question: str) -> None:
        """Remember the question."""
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        """Build the question and the keys."""
        with Vertical(id="dialog"):
            yield Label(self.question)
            yield Label("[b]y[/] — да, [b]n[/] — нет")

    def action_answer(self, yes: bool) -> None:  # noqa: FBT001
        """Close with the answer."""
        self.dismiss(yes)


class PoolTUI(App):
    """Full-screen blocks/tasks tree + a rich detail card + one-Enter run."""

    CSS = """
    Screen { background: $surface; }
    ReasonScreen, ConfirmScreen, AskScreen { align: center middle; }
    #dialog { width: 80; height: auto; padding: 1 2; border: thick $accent; background: $panel; }
    Tree { padding: 1 2; background: $surface; }
    Tree > .tree--cursor { background: $accent 40%; color: $text; }
    Tree > .tree--highlight-line { background: $accent 20%; }
    #origin { height: 1; padding: 0 2; color: $text-muted; display: none; }
    #downloads { height: auto; max-height: 14; padding: 0 2; border-top: solid $accent;
                 display: none; }
    """

    # Textual binds against the character, not the physical key -- a Russian layout
    # would map Q/R/S to й/к/ы. Bind both plus uppercase; Enter needs no localisation.
    BINDINGS = [   # noqa: RUF012  (Textual expects a plain class-level list)
        Binding("q,Q,й,Й", "quit", "Выход"),
        # user 2026-11-09: «кнопка курсы отсутствует» -- 6th in the footer, it fell off an 80-column
        # terminal; the courses come first after quit
        Binding("c,C,с,С", "courses", "Курсы и поиск"),     # a pool with courses (spec 2026-10-21 §9)
        Binding("r,R,к,К", "refresh", "Обновить"),
        Binding("s,S,ы,Ы", "resync", "Самопроверка"),
        # spec 2026-10-16: the own solution (commands + output), another account -- right after
        # the common keys: the staff keys below overflow the footer (user: «В футере нет»)
        Binding("p,P,з,З", "solution", "Решение"),
        Binding("L,Д", "relogin", "Сменить аккаунт"),
        # user 2026-10-23: search every task and image -- here and on the pool -- and run any
        Binding("slash,f,F,а,А", "library", "Все задания и образы"),
        # Catalog editing for staff (shown only to them, see check_action): the same rights as
        # the web catalog -- an author hides/shows its own tasks, the admin also moves them.
        Binding("x,X,ч,Ч", "toggle_hidden", "Скрыть/показать"),
        Binding("o,O,щ,Щ", "toggle_block", "Открыть/закрыть блок"),
        # priority: the Tree would take Shift+arrows as plain cursor moves otherwise
        # not in the footer: priority keys go first there and pushed p/L off its edge
        Binding("shift+up", "move(-1)", "Выше", priority=True, show=False),
        Binding("shift+down", "move(1)", "Ниже", priority=True, show=False),
        Binding("K,Л", "move(-1)", "Выше", show=False),
        Binding("J,О", "move(1)", "Ниже", show=False),
        # vim keys (user, 2026-10-15: «клавиш как в vim hjkl как минимум»): j/k -- down/up,
        # h -- to the block / fold it, l -- unfold / into it / run the task, g/G -- top/bottom.
        *VIM_BINDINGS,
        # Moderation (spec 2026-10-14): the admin approves / rejects, an author deletes own tasks.
        Binding("a,A,ф,Ф", "approve", "Одобрить"),
        Binding("n,N,т,Т", "reject", "Отклонить"),
        Binding("delete", "delete_task", "Удалить"),
        Binding("z,Z,я,Я", "toggle_rejected", "Отклонённые"),
        Binding("v,V,м,М", "view", "Исходники"),
    ]

    def __init__(self, env: Home, url: str, user: str, token: str) -> None:
        """Wire creds + env; the rows list stays empty until on_mount reloads."""
        super().__init__()
        self.env = env
        self.url = url
        self.user = user
        self.token = token
        self.client = RemoteRegistry(url, token=token)
        self.store = ImageStore(env.images)
        self.rows: list[TaskRow] = []
        self._load_error: str | None = None    # why the catalog could not be fetched
        self._online = False
        self._checking = False
        self._sync_worker: threading.Thread | None = None
        self._sync_token = ""
        self._rows_lock = threading.Lock()
        # Background downloads, `docker pull` style: tasks queue up and go ONE BY ONE; the
        # layers of the current task download in parallel, each with its own bar. The worker
        # thread only mutates this state and sets `_dirty`; a timer repaints from the UI thread.
        self._pending: list[TaskRow] = []            # download order; Enter moves a row first
        self._wake = threading.Condition(threading.Lock())
        self._stopping = False
        self._paused = False                         # a task console is open: queued pulls wait
        self._autoload = True                        # start downloading everything on launch
        self._asked: set[tuple[str, str]] = set()     # new versions already asked about (ref, digest)
        self._picking = False                         # the course picker is open
        self._jobs: dict[str, TaskRow] = {}          # queued or downloading, by ref
        self._active: TaskRow | None = None
        self._layers: dict[str, LayerBar] = {}
        self._dl_lock = threading.Lock()
        self._dirty = False
        self._notes: list[str] = []                  # toasts from the worker, shown by the timer
        self._leaf_nodes: dict[str, object] = {}          # ref -> its Tree leaf (relabelled in place)
        self.role = "student"                        # from the pool's /me on mount
        self.perms: frozenset[str] | None = None     # the pool admin's boxes; None -- an old pool
        self._show_rejected = True                   # «Отклонённые» shown (z toggles, remembered)
        self.courses_mode = False                    # the pool has courses: tasks come through one

    # -- lifecycle --------------------------------------------------------

    def compose(self) -> ComposeResult:
        """
        Just the Tree (full screen) + Footer with the key legend.

        There is no separate detail pane: everything the student needs -- number,
        ref, credit status, download state -- lives in each row's own label. That
        removes the previous "left says зачтено, right says не начато" desync
        window (the right pane wasn't repainted after a reload) and, per the
        user, "уберём рассинхронизацию".
        """
        yield Static("", id="origin")              # a mirror's / a fork's parent (spec 2026-10-31 §4)
        tree: Tree[TaskRow | str] = Tree("Каталог", id="tasks")
        tree.show_root = False
        tree.guide_depth = 3
        yield tree
        yield Static("", id="downloads")
        yield Footer()

    # -- theme (Ctrl+P → Theme) is remembered across launches ---------------

    def _theme_file(self):  # noqa: ANN202
        return self.env.root / "tui.json"

    def _prefs(self) -> dict:
        with contextlib.suppress(OSError, ValueError, TypeError):
            data = json.loads(self._theme_file().read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        return {}

    def _save_prefs(self, **changes: object) -> None:
        """Remember UI choices (theme, show_rejected) across launches in tui.json."""
        with contextlib.suppress(OSError):
            self._theme_file().parent.mkdir(parents=True, exist_ok=True)
            self._theme_file().write_text(json.dumps({**self._prefs(), **changes}), encoding="utf-8")

    def _load_theme(self) -> None:
        name = self._prefs().get("theme")
        if name in self.available_themes:
            self.theme = name
        self._show_rejected = bool(self._prefs().get("show_rejected", True))

    def watch_theme(self, theme: str) -> None:
        """Remember the theme the user picked (user, 2026-10-13: «сохрани выбор темы»)."""
        if not getattr(self, "_theme_loaded", False):
            return                                       # the startup default is not a choice
        self._save_prefs(theme=theme)

    def on_mount(self) -> None:
        """Sign in first when there is no live token; then load the catalog and welcome."""
        self._load_theme()
        self._theme_loaded = True
        threading.Thread(target=self._download_worker, daemon=True).start()
        self.set_interval(_TICK, self._tick)
        self.set_interval(30, self._retry_offline)
        if not self.token:
            self._ask_login()
            return
        self._start_session()

    def _ask_login(self, error: str = "") -> None:
        """Show the login form (spec 2026-10-16); Esc there quits."""
        self.title = "hashpass"
        self.push_screen(LoginScreen(self.env, self.url, user=self.user, error=error),
                         callback=self._signed_in)

    def _signed_in(self, session: tuple[str, str, str] | None) -> None:
        if session is None:
            self.exit()
            return
        self._discard_downloads([])
        self.url, self.user, self.token = session
        self.client = RemoteRegistry(self.url, token=self.token)
        self.call_after_refresh(self._start_session)   # the login screen is off the stack by then

    @property
    def _staff(self) -> bool:
        """Edits the pool's catalog: the `content` box (2026-10-25); an old pool -- author/admin."""
        return "content" in self.perms if self.perms is not None else self.role in ("author", "admin")

    @property
    def _editor(self) -> bool:
        """Moderates and arranges anyone's task: `content`; an old pool -- its admin."""
        return "content" in self.perms if self.perms is not None else self.role == "admin"

    def _start_session(self) -> None:
        """Check the account, load the catalog, pull the solutions kept on the pool."""
        self.title = f"hashpass · {self.user}"
        self.role, self.perms = "student", None
        cache = course_cache.CourseCatalog(self.env.root, self.url, self.user)
        if (rows := cache.cached()) is not None:
            self._reload_catalog(cached=rows)
        self._check_connection()

    def _retry_offline(self) -> None:
        if not self.token:
            return
        if self._online:
            self._background_sync()
        else:
            self._check_connection()

    def _check_connection(self) -> None:
        if self._checking:
            return
        self._checking = True
        client, token = self.client, self.token

        def probe() -> None:
            me, listed, error = {}, None, None
            try:
                me = client.me(token=token)
            except (AttributeError, urllib.error.HTTPError) as exc:
                if getattr(exc, "code", None) == HTTPStatus.UNAUTHORIZED:
                    error = exc
            except (PoolUnavailableError, OSError) as exc:
                error = exc
            if error is None:
                with contextlib.suppress(Exception):  # an older pool may lack courses
                    listed = client.courses(token=token)
            if not self._stopping:
                with contextlib.suppress(RuntimeError):  # the app may already have closed
                    self.call_from_thread(self._session_checked, token, me, listed, error)
        threading.Thread(target=probe, daemon=True).start()

    def _session_checked(self, token: str, me: dict, listed: list | None, error: Exception | None) -> None:
        self._checking = False
        if self.token != token:
            if self.token:
                self._check_connection()
            return
        if error is not None:
            if isinstance(error, urllib.error.HTTPError) and error.code == HTTPStatus.UNAUTHORIZED:
                gone = self.user
                account.logout(self.env, self.url)
                self.token = ""
                self._discard_downloads([])
                self.rows = []
                self._paint_tree()
                self._ask_login(f"Аккаунта «{gone}» больше нет на пуле — войдите или зарегистрируйтесь заново.")
            else:
                cache = course_cache.CourseCatalog(self.env.root, self.url, self.user)
                self._reload_catalog(cached=cache.cached() or [], error=str(error))
            return
        self.role = str(me.get("role") or "student")
        boxes = me.get("perms")
        self.perms = frozenset(boxes) if isinstance(boxes, list) else None
        self.courses_mode = listed is not None
        if self.courses_mode:
            self._origins = {str(r["ref"]): r.get("origin") for r in listed}
            my_courses.follow(self.env.root, self.url, listed)    # a renamed course: its new name
            if my_courses.activate(self.env.root, self.url) is None and listed:
                self._picking = True                              # «скачать?» waits for the pick
                self.call_after_refresh(self.action_courses)      # first time: pick a course
            self._course_title()
        self.refresh_bindings()
        self._reload_catalog()
        # Textual toast in the corner -- friendly hello, not a modal
        self.notify(f"Добро пожаловать, {self.user}!", severity="information", timeout=4)

    def _background_sync(self, *, connected: bool = False) -> None:
        from hashpass.cli import pending_attempts  # noqa: PLC0415
        if self._sync_worker is not None and self._sync_worker.is_alive():
            return
        if self._sync_token == self.token and not connected and not any(pending_attempts(self.env, self.url, self.user)):
            return
        self._sync_token = self.token
        self._sync_worker = threading.Thread(target=self._sync_solutions, args=(self.url, self.user, self.token),
                                             daemon=True)
        self._sync_worker.start()

    def _sync_solutions(self, url: str, user: str, token: str) -> None:
        """
        Background: the two one-time recovery passes, sessions left offline, solutions from other devices.

        First the queued submissions of this account (`recover_login_grades`), then what the
        device proved without one (`restore_progress`): a «failed» the first pass leaves behind
        is overwritten by the second.
        """
        from hashpass.cli import (  # noqa: PLC0415
            load_solved,
            mark_solved,
            recover_login_grades,
            restore_progress,
        )
        client = RemoteRegistry(url)
        credited = recover_login_grades(self.env, url, user, token, include_pending=True)
        restored = restore_progress(self.env, url, user, token)
        solved = load_solved(self.env)
        marked: list[str] = []

        def mark(ref: str) -> None:
            if ref not in solved:
                mark_solved(self.env, ref)
                marked.append(ref)
        pulled = 0
        with contextlib.suppress(Exception):
            pulled = sync_solutions(self.env.root, client, token, mark)
        if (credited or restored or pulled or marked) and token == self.token:
            with contextlib.suppress(Exception):          # the app may be closing
                self.call_from_thread(self._credits_changed, restored)

    def _credits_changed(self, restored: int) -> None:
        """Redraw with what the pool now has; say when credits came back from this device."""
        self._reload_catalog()
        if restored:
            self.notify(f"Восстановлено зачётов: {restored}", severity="information", timeout=8)

    # -- courses (spec 2026-10-21 §9) ----------------------------------------

    def _course_title(self) -> None:
        course = my_courses.current(self.env.root, self.url)
        self.title = f"hashpass · {self.user}" + (f" · {course}" if course else "")
        said = origin_said(getattr(self, "_origins", {}).get(course or ""))    # spec 2026-10-31 §4
        with contextlib.suppress(Exception):            # before compose: nothing to show it in yet
            line = self.query_one("#origin", Static)
            line.update(escape(said))
            line.display = bool(said)

    def action_library(self) -> None:
        """/ or f: every task and image, here and on the pool; Enter runs one (no course credit)."""
        from hashpass.library import LibraryScreen, run_entry  # noqa: PLC0415

        def _chosen(entry: object) -> None:
            if entry is None:
                return
            with self.suspend(), self.downloads_paused():
                run_entry(self.env, entry)
            self._reload_catalog()              # a pass outside the course shows in it now
            self.action_library()
        self.push_screen(LibraryScreen(self.env, self.client, self.token), _chosen)

    def action_courses(self) -> None:
        """c: pick the course to work in (or paste a course link)."""
        self._picking = True
        self.push_screen(CoursePicker(self.client, self.token, my_courses.mine(self.env.root, self.url),
                                      my_courses.current(self.env.root, self.url)),
                         callback=self._course_picked)

    def _course_picked(self, choice: str | None) -> None:
        self._picking = False
        if not choice:
            self._ask_updates()
            return
        if choice.startswith(LINK_PREFIX):
            try:
                pool, ref, invite = my_courses.parse_link(choice.removeprefix(LINK_PREFIX))
            except ValueError as exc:
                self.notify(str(exc), severity="warning", timeout=6)
                return
            if registry_key(pool) not in (registry_key(POOL_URL), *LEGACY_POOL_HOSTS):
                self.notify(f"Нужна ссылка на курс с {POOL_URL}", timeout=10)
                return
            self._enter_course(ref, invite)
            return
        self._enter_course(choice)

    def _enter_course(self, ref: str, invite: str = "") -> None:
        """Make `ref` current: join (asking a comment for its team), use an invite, or ask for access."""
        try:
            view = self.client.course_view(ref, token=self.token)
        except urllib.error.HTTPError as exc:
            self.notify(f"{ref}: {'нет такого курса' if exc.code == HTTPStatus.NOT_FOUND else exc}",
                        severity="warning", timeout=6)
            return
        opened = "blocks" in view
        joining = (bool(view.get("invited")) or (not opened and bool(invite))
                   or (opened and view.get("visibility") == "public" and not view.get("role")
                       and not view.get("enrolled")))
        if joining:                    # user 2026-11-04: a comment the course's authors and admins see
            self._ask_and_join(ref, invite, view)
            return
        if not opened:                                     # private, no access yet
            if view.get("access") == "requested":
                self.notify(f"Заявка в {ref} уже отправлена — ждите ответа", timeout=6)
                return

            def send(comment: str | None) -> None:
                if comment is None:
                    return
                try:
                    self.client.request_access(ref, comment, token=self.token)
                except urllib.error.HTTPError as exc:
                    self.notify(f"заявку не отправить: {exc}", severity="warning", timeout=6)
                    return
                self.notify(f"Заявка в {ref} отправлена — курс откроется, когда её примут", timeout=8)
            self.push_screen(AskScreen(f"Курс [b]{escape(ref)}[/] закрытый. Пару слов о себе для заявки:",
                                       "кто вы, зачем курс"), callback=send)
            return
        self._open_course(ref, view)

    def _ask_and_join(self, ref: str, invite: str, view: dict) -> None:
        """Ask the comment for the course's team (Enter -- none, Esc -- cancel), then join and open."""
        def join(comment: str | None) -> None:
            if comment is None:
                return
            try:
                self.client.join(ref, invite, comment=comment or None, token=self.token)
                joined = self.client.course_view(ref, token=self.token)
            except urllib.error.HTTPError as exc:
                self.notify(f"{ref}: не вступить — {exc}", severity="warning", timeout=6)
                return
            self._open_course(ref, joined)
        by = (view.get("invited") or {}).get("by")
        head = f"[b]{escape(by)}[/] приглашает вас в курс [b]{escape(ref)}[/].\n" if by else ""
        self.push_screen(AskScreen(head + escape(JOIN_COMMENT_QUESTION) + " Enter — без комментария, Esc — отмена.",
                                   "например: Иванов И., группа ИУ7-31"), callback=join)

    def _open_course(self, ref: str, view: dict) -> None:
        """Make the course current and load its catalog."""
        self._discard_downloads([])
        my_courses.choose(self.env.root, self.url, ref)
        self._origins = getattr(self, "_origins", {}) | {ref: view.get("origin")}
        self._course_title()
        with self._rows_lock:
            self.rows = []
        self._reload_catalog()
        copy = origin_said(view.get("origin"))           # spec 2026-10-31 §4: whose course it is
        self.notify(f"Курс: {view.get('title') or ref}" + (f" — {copy}" if copy else ""), timeout=4)

    def action_relogin(self) -> None:
        """L: log out and sign in as someone else (spec 2026-10-16)."""
        def answer(yes: bool | None) -> None:  # noqa: FBT001
            if not yes:
                return
            account.logout(self.env, self.url)
            self.token = ""
            self._discard_downloads([])
            self.role, self.perms = "student", None
            with self._rows_lock:
                self.rows = []
            self._paint_tree()
            self._ask_login()
        self.push_screen(ConfirmScreen(f"Выйти из аккаунта [b]{escape(self.user)}[/]?"),
                         callback=answer)

    def action_solution(self) -> None:
        """p: the solution of the task under the cursor -- commands and their output."""
        from hashpass.cli import NO_SOLUTION, find_solution  # noqa: PLC0415
        row = self._cursor_row()
        if row is None:
            return
        if row.server != "passed" and not row.local:
            self._flash("Задание ещё не решено — решения нет")
            return
        record = find_solution(self.env, self.url, self.token, row.ref)
        if record is None:
            self.notify(NO_SOLUTION, timeout=5)
            return
        self.push_screen(SolutionViewer(record))

    def on_unmount(self) -> None:
        """Stop the download worker on quit (a layer in flight is abandoned with the process)."""
        with self._wake:
            self._stopping = True
            self._wake.notify()

    # -- data -------------------------------------------------------------

    def _download_state(self, entry: dict) -> str:
        from hashpass.cli import _offline_base  # noqa: PLC0415
        local = course_cache.local_revision(self.store, entry)
        if not local or not _offline_base(self.env, self.store, local):
            return "ожидает"
        if self._online and course_cache.revision(entry) != local:
            return "обновление"
        return "готово"

    def _catalog_entries(self, cached: list[dict] | None, error: str) -> tuple[list[dict], bool]:
        was_online = self._online
        try:
            cache = course_cache.CourseCatalog(self.env.root, self.url, self.user)
            entries, self._online = (cached, False) if cached is not None else cache.fetch(
                self.client, self.token, self.store)
            self._load_error = error or None
        except Exception as exc:                           # noqa: BLE001 (show the server's reason)
            entries, self._online = [], False
            self._load_error = str(exc) or type(exc).__name__
        self._discard_downloads(entries if self._online else [])
        self.sub_title = "" if self._online else "Офлайн · загруженные задания"
        return entries, self._online and not was_online

    def _reload_catalog(self, *, cached: list[dict] | None = None, error: str = "") -> None:
        """Fetch catalog + progress + local-solved, rebuild the rows and redraw the tree."""
        from hashpass.cli import load_solved, runnable  # noqa: PLC0415
        entries, connected = self._catalog_entries(cached, error)
        if self._online:
            self._background_sync(connected=connected)
        solved = load_solved(self.env)
        try:
            mine = self.client.progress(token=self.token).get(self.user, {}) if self._online else {}
        except Exception:                                  # noqa: BLE001
            mine = {}
        rows: list[TaskRow] = []
        for e in entries:
            ref = str(e["ref"])
            if e.get("rejected") and not self._show_rejected:
                continue
            hidden = not runnable(e)
            digest = str(e.get("digest", ""))
            state = self._download_state(e)
            server_status = "passed" if e.get("solved_n") else None
            if isinstance(mine.get(ref), dict):
                server_status = str(mine[ref].get("status") or "") or None
            job = self._jobs.get(ref)
            if job is not None:              # downloading right now: keep the live row object
                job.number, job.server, job.local = int(e.get("number") or 0), server_status, ref in solved
                job.solved_n = int(e.get("solved_n") or 0)
                job.outside, job.mine = bool(e.get("outside")), bool(e.get("mine"))
                rows.append(job)
                continue
            rows.append(TaskRow(
                ref=ref, number=int(e.get("number") or 0), block=str(e.get("block_name", "")),
                available=bool(e.get("available", True)), digest=digest,
                server=server_status, local=ref in solved,
                state=state, hidden=hidden,
                preview=bool(e.get("preview", False)), task_hidden=bool(e.get("hidden", False)),
                block_id=str(e.get("block_id", "")), block_open=bool(e.get("block_open", True)),
                moderation=str(e.get("state") or "approved"),
                pending_update=bool(e.get("pending_update", False)),
                reason=str(e.get("reason") or ""),
                expires_at=float(e["expires_at"]) if e.get("expires_at") else None,
                owner=str(e.get("owner") or ""),
                n=int(e.get("n") or 0), solved_n=int(e.get("solved_n") or 0),
                outside=bool(e.get("outside")), mine=bool(e.get("mine")),
                waiting_for=tuple(str(b) for b in e.get("waiting_for") or ()),
                block_waiting_for=tuple(str(b) for b in e.get("block_waiting_for") or ())))
        with self._rows_lock:
            self.rows = rows
        self._paint_tree()
        if connected:
            threading.Thread(target=self._clean_downloads, args=(rows,), daemon=True).start()
        if self._online and not self._picking:
            if self._autoload:
                self._autoqueue()
            self._ask_updates()

    def _clean_downloads(self, rows: list[TaskRow]) -> None:
        ready = [f"{r.ref}_v{r.n}" if r.n else r.ref for r in rows if r.state == "готово"]
        if ready:
            course_cache.prune_completed(self.store, ready)

    def _ask_updates(self) -> None:
        """Ask once «скачать?» about new versions of downloaded tasks (TODO 2026-10-22) -- never silently."""
        todo = updates_to_ask(self.rows, asked=self._asked)
        if not todo or self._picking or len(self.screen_stack) > 1:
            return                       # another window is open (the course picker): ask on the next reload
        self._asked.update((r.ref, r.digest) for r in todo)
        names = ", ".join(f"{r.ref} (версия {r.n})" if r.n else r.ref for r in todo[:5])
        more = f" и ещё {len(todo) - 5}" if len(todo) > 5 else ""  # noqa: PLR2004

        def _done(yes: bool | None) -> None:  # noqa: FBT001
            if yes:
                for row in todo:
                    if any(current is row for current in self.rows):
                        self._enqueue(row)
        self.push_screen(ConfirmScreen(f"Вышли новые версии: {escape(names)}{more}. Скачать?\n"
                                       "[dim]нет — останутся загруженные; решённое в них засчитывается[/]"),
                         _done)

    def _download_scope(self) -> tuple[str, str, str, str]:
        return (self.url, self.user, self.token, my_courses.current(self.env.root, self.url) or "")

    def _capture_download(self) -> QueuedDownload:
        scope = self._download_scope()
        client = self.client
        if isinstance(client, RemoteRegistry):
            client = replace(client, token=self.token, course_override=scope[3])
        return QueuedDownload(client, scope)

    def _discard_downloads(self, entries: list[dict]) -> None:
        """Withdraw jobs that the current account and catalog no longer offer in this revision."""
        from hashpass.cli import runnable  # noqa: PLC0415
        scope = self._download_scope()
        offered = {(e["ref"], int(e.get("n") or 0), e.get("digest") or "") for e in entries if runnable(e)}
        with self._wake, self._dl_lock:
            for ref, row in list(self._jobs.items()):
                job = row.download
                if job and (job.scope != scope or (ref, row.n, row.digest) not in offered):
                    job.cancelled = True
                    del self._jobs[ref]
            self._pending[:] = [row for row in self._pending if self._jobs.get(row.ref) is row]

    def _enqueue(self, row: TaskRow, *, first: bool = False) -> None:
        """Queue a task for background download (one task at a time); `first` jumps the queue."""
        with self._wake:
            row.download = self._capture_download()
            if row in self._pending:
                self._pending.remove(row)
            if first:
                self._pending.insert(0, row)
            else:
                self._pending.append(row)
            row.state = "в очереди"
            row.progress = 0.0
            with self._dl_lock:
                self._jobs[row.ref] = row
                self._dirty = True
            self._wake.notify()

    def _autoqueue(self) -> None:
        """Queue every runnable task that is not downloaded yet, in catalog order (docker-pull)."""
        with self._rows_lock:
            todo = [r for r in self.rows
                    if not r.hidden and r.state in ("ожидает", "ошибка") and r.ref not in self._jobs]
        for row in todo:
            self._enqueue(row)

    def _next_job(self) -> TaskRow | None:
        with self._wake:
            while (not self._pending or self._paused) and not self._stopping:
                self._wake.wait()
            return None if self._stopping else self._pending.pop(0)

    @contextlib.contextmanager
    def downloads_paused(self):
        """
        Hold the download queue while a task console is open (the one in flight still finishes).

        The console's typed theory is paced by the same process; background pulls (unpacking,
        sha256) made it stutter (user, 2026-10-15: «подлагивать чтение стало, рывками»).
        """
        with self._wake:
            self._paused = True
        try:
            yield
        finally:
            with self._wake:
                self._paused = False
                self._wake.notify_all()

    def _download_worker(self) -> None:
        """Worker thread: take queued tasks one by one and download each (its layers in parallel)."""
        while (row := self._next_job()) is not None:
            with self._dl_lock:
                self._active, self._layers = row, {}
                row.state = "грузится"
                self._dirty = True
            failed: BaseException | None = None
            try:
                self._download_row(row)
            except Exception as exc:                       # noqa: BLE001
                row.state, failed = "ошибка", exc
            with self._dl_lock:
                self._active = None
                if self._jobs.get(row.ref) is not row:
                    self._dirty = True
                    continue
                del self._jobs[row.ref]
                if row.state == "готово":
                    self._notes.append(f"{row.ref}: загружено — Enter, чтобы запустить")
                else:
                    note = failure_note(row.ref, failed or RuntimeError(""))
                    row.error = note.partition(" — ")[2]
                    self._notes.append(note)
                self._dirty = True

    def _on_layer(self, ref: str, done: int, total: int | None) -> None:
        """`pull_many` progress hook (worker threads): update the layer's bar and the row's %."""
        with self._dl_lock:
            bar = self._layers.setdefault(ref, LayerBar(ref))
            bar.done, bar.total = done, total
            bar.state = "ждёт" if total is None and not done else "качается"
            if total is not None and done >= total:
                bar.state = "готово"
            known = [b for b in self._layers.values() if b.total]
            if self._active is not None and known:
                self._active.progress = (sum(min(b.done, b.total or 0) for b in known)
                                         / sum(b.total or 0 for b in known))
            self._dirty = True

    def _download_row(self, row: TaskRow) -> None:
        """Install the effective image and matching grader before switching the local tag."""
        from hashpass.cli import base_ref, task_dir  # noqa: PLC0415

        job = row.download or self._capture_download()

        def check_current() -> None:
            if job.cancelled or job.scope != self._download_scope():
                msg = "загрузка отменена после изменения каталога или аккаунта"
                raise RuntimeError(msg)

        def install_grader(targets: dict[str, str]) -> None:
            check_current()
            target = targets[row.ref]
            if row.n and target != f"{row.ref}_v{row.n}":
                msg = f"{row.ref}: версия в каталоге изменилась; обновите список"
                raise ValueError(msg)
            tdir = task_dir(target, self.store)
            if not tdir.is_dir() or (row.digest and task_digest(tdir) != row.digest):
                self._on_layer(_TASK_LAYER, 0, None)
                job.client.pull_task(target, tdir, token=job.scope[2], expected_digest=row.digest)
                check_current()

        check_current()
        default = base_ref()
        job.client.pull_many([row.ref], self.store, workers=_DOWN_WORKERS, refresh=True,
                             progress=self._on_layer, fallback_base=default, before_alias=install_grader)
        with self._dl_lock:
            for bar in self._layers.values():
                bar.state = "готово"
            self._dirty = True
        if not self.store.exists(row.ref):
            row.state = "ошибка"
            return
        completed = [row.ref] if self.store.get(row.ref).base else [row.ref, default]
        course_cache.prune_completed(self.store, completed)
        row.progress = 1.0
        row.state = "готово"

    def _tick(self) -> None:
        """Timer (UI thread): if the worker changed anything, relabel rows and redraw the panel."""
        with self._dl_lock:
            if not self._dirty:
                return
            self._dirty = False
            notes, self._notes = self._notes, []
            text = self._downloads_text()
        for ref, node in self._leaf_nodes.items():
            row = node.data
            if isinstance(row, TaskRow) and (ref in self._jobs or row.state != "ожидает"):
                node.set_label(row.tree_label())
        panel = self.query_one("#downloads", Static)
        panel.update(text)
        panel.display = bool(text)
        for note in notes:
            self.notify(note, timeout=4)

    def _downloads_text(self) -> str:
        """Render the downloads panel: the current task's layers, `docker pull` style ('' when idle)."""
        row = self._active
        if row is None:
            return ""
        waiting = sum(1 for r in self._jobs.values() if r is not row)
        head = f"[b]Загрузка {escape(row.ref)}[/]"
        if waiting:
            head += f"   [dim]в очереди ещё: {waiting}[/]"
        if not self._layers:
            return head + "\n  [dim]проверяю слои…[/]"
        width = max(len(r) for r in self._layers)
        return "\n".join([head, *(b.line(width) for b in self._layers.values())])

    # -- render -----------------------------------------------------------

    def _paint_tree(self) -> None:
        """Rebuild the Tree from `self.rows`, grouping tasks under their block."""
        tree = self.query_one("#tasks", Tree)
        tree.clear()
        self._leaf_nodes = {}
        with self._rows_lock:
            rows_snapshot = list(self.rows)
        if not rows_snapshot:
            if self._load_error:
                tree.root.add_leaf(f"[red]{escape(self._load_error)}[/]")
            else:
                tree.root.add_leaf("[dim]в пуле пока нет заданий[/]")
            return
        by_block: dict[str, list[TaskRow]] = {}
        order: list[str] = []
        for row in rows_snapshot:
            key = row.block or "Задания"
            if key not in by_block:
                by_block[key] = []
                order.append(key)
            by_block[key].append(row)
        for block in order:
            block_rows = by_block[block]
            visible_open = sum(1 for r in block_rows if r.state == "готово" and not r.hidden)
            head = (f"[b cyan]{block}[/]  "
                    f"[dim]{visible_open}/{len(block_rows)} готово[/]")
            if block_rows[0].block_id == _PROPOSALS:
                head += "   [dim]· ваши задания, которых ещё нет в курсе[/]"
            elif not block_rows[0].block_open:
                head += "   [yellow]· закрыт для проходящих курс[/]"
            if block_rows[0].block_waiting_for:
                said = ", ".join(f"«{b}»" for b in block_rows[0].block_waiting_for)
                head += f"   [yellow]🔒 {escape('откроется, когда решите: ' + said)}[/]"
            b_node = tree.root.add(head, expand=True, data=block_rows[0].block_id or None)
            for row in block_rows:
                self._leaf_nodes[row.ref] = b_node.add_leaf(row.tree_label(), data=row)
        # focus the tree so arrow keys work immediately
        tree.focus()

    # -- catalog editing (staff) ------------------------------------------

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:  # noqa: PLR0911
        """
        Editing keys exist only for staff: hide/show for an author, moving too for the admin.

        Under another screen (the list of every task, a form) the main keys sleep: P there
        opened the course task's solution behind it (user 2026-10-25).
        """
        if len(self.screen_stack) > 1 and action in _MAIN_ACTIONS:
            return False
        if not self.token and action in _CATALOG_ACTIONS:
            return False                                  # signed out: only the login form
        if action == "courses":
            return self.courses_mode
        if self.courses_mode and action in _WEB_ONLY:
            return False                                  # a course is arranged on the web (TODO 2026-10-23)
        if action in ("toggle_hidden", "toggle_block"):
            return self._staff
        if action == "move":
            return self._staff   # an author is told why it is refused
        if action in ("approve", "reject"):
            return self._editor
        if action in ("delete_task", "toggle_rejected", "view"):
            return self._staff
        return super().check_action(action, parameters)

    # -- moderation ---------------------------------------------------------

    def _moderate(self, done: str, call) -> None:
        """Run one moderation call against the pool; flash the outcome; reload."""
        row = self._cursor_row()
        if row is None:
            return
        try:
            call(row)
        except Exception as exc:                           # noqa: BLE001
            self.notify(str(exc), severity="error", timeout=5)
            return
        self._flash(f"{row.ref}: {done}")
        self._after_edit(row.ref)

    def action_approve(self) -> None:
        """Approve the task's current version (a, admin) -- students get it."""
        if self._editor:
            # the digest the admin is looking at: a version re-pushed meanwhile is refused (409)
            self._moderate("одобрено", lambda row: self.client.approve(row.ref, digest=row.digest or None,
                                                                         token=self.token))

    def action_reject(self) -> None:
        """n: reject the task's current version (admin), with an optional reason."""
        row = self._cursor_row()
        if row is None or not self._editor:
            return

        def _done(reason: str | None) -> None:
            if reason is not None:
                self._moderate("отклонено", lambda r: self.client.reject(r.ref, reason, token=self.token))

        self.push_screen(ReasonScreen(row.ref), _done)

    def action_delete_task(self) -> None:
        """Delete: remove the task from the pool -- only your own (the admin: any), after a yes."""
        row = self._cursor_row()
        if row is None or not self._staff:
            return
        if not self._editor and row.owner != self.user:
            self.notify(f"Это задание автора {row.owner or 'admin'}: удалить его может только он "
                        "или администратор.", severity="warning", timeout=5)
            return

        def _done(yes: bool | None) -> None:  # noqa: FBT001
            if yes:
                self._moderate("удалено с пула", lambda r: self.client.delete_task(r.ref, token=self.token))

        self.push_screen(ConfirmScreen(f"Удалить [b]{escape(row.ref)}[/] с пула насовсем?"), _done)

    def action_view(self) -> None:
        """v: the task's files as its author wrote them (authors and admins)."""
        row = self._cursor_row()
        if row is None or not self._staff:
            return
        try:
            files, fetch = listing_or_taskfile(self.client, row.ref, self.token)
        except Exception as exc:                           # noqa: BLE001
            self.notify(f"исходники не открылись: {exc}", severity="error", timeout=5)
            return
        self.push_screen(SourceViewer(row.ref, files, fetch))

    def action_toggle_rejected(self) -> None:
        """z: show or hide the «Отклонённые» block (remembered, shown by default)."""
        self._show_rejected = not self._show_rejected
        self._save_prefs(show_rejected=self._show_rejected)
        self._reload_catalog()
        self._flash("отклонённые показаны" if self._show_rejected else "отклонённые скрыты")

    def _cursor_row(self) -> TaskRow | None:
        node = self.query_one("#tasks", Tree).cursor_node
        return node.data if node is not None and isinstance(node.data, TaskRow) else None

    def _after_edit(self, ref: str) -> None:
        """Reload the catalog from the pool and put the cursor back on the edited task."""
        self._reload_catalog()
        node = self._leaf_nodes.get(ref)
        if node is not None:      # the rebuilt tree has no line numbers until it is laid out
            tree = self.query_one("#tasks", Tree)
            self.call_after_refresh(tree.move_cursor, node)

    def action_vim(self, where: str) -> None:
        """Walk the tree with vim keys (j/k/h/l/g/G)."""
        vim_walk(self.query_one("#tasks", Tree), where)

    def action_toggle_hidden(self) -> None:
        """x: hide a task from students or show it again (an author -- only its own)."""
        row = self._cursor_row()
        if row is None or not self._staff:
            return
        hide = not row.task_hidden
        try:
            self.client.set_task_hidden(row.ref, hidden=hide, token=self.token)
        except Exception as exc:                           # noqa: BLE001
            self.notify(str(exc), severity="error", timeout=5)
            return
        self._after_edit(row.ref)
        self._flash(f"{row.ref}: {'скрыто от проходящих курс' if hide else 'показано проходящим курс'}")

    def action_toggle_block(self) -> None:
        """o: open or close for students the block under the cursor (or the cursor task's block)."""
        if not self._staff:
            return
        node = self.query_one("#tasks", Tree).cursor_node
        row = node.data if node is not None and isinstance(node.data, TaskRow) else None
        block_id = row.block_id if row is not None else (node.data if node is not None else None)
        if not block_id:
            return
        current = next((r for r in self.rows if r.block_id == block_id), None)
        if current is None:
            return
        if block_id in ("rejected", _PROPOSALS):
            self.notify("«Отклонённые» — служебный блок: проходящим курс он не показывается.",
                        severity="warning", timeout=5)
            return
        open_ = not current.block_open
        try:
            self.client.set_block_open(str(block_id), open_=open_, token=self.token)
        except Exception as exc:                           # noqa: BLE001
            self.notify(str(exc), severity="error", timeout=5)
            return
        self._after_edit(current.ref)
        self._flash(f"блок «{current.block}»: {'открыт' if open_ else 'закрыт'} для проходящих курс")

    def action_move(self, step: int) -> None:
        """Shift+↑/↓: move a task one place; at a block's edge it crosses into the next block."""
        row = self._cursor_row()
        if row is None or not self._staff:
            return
        if not self._editor:
            self.notify("Порядок заданий меняет только администратор", severity="warning",
                        timeout=4)
            return
        try:
            moved = self.client.move_task(row.ref, step, token=self.token)
        except Exception as exc:                           # noqa: BLE001
            self.notify(str(exc), severity="error", timeout=5)
            return
        if moved:
            self._after_edit(row.ref)

    def _flash(self, msg: str) -> None:
        """One-shot toast in the corner (no detail pane to overwrite any more)."""
        if msg:
            self.notify(msg, timeout=3)

    # -- events -----------------------------------------------------------

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        """Enter on a task -> download-if-needed + run. Enter on a block -> collapse/expand it."""
        row = event.node.data if isinstance(event.node.data, TaskRow) else None
        if row is None:
            # block header: toggle expand/collapse explicitly so Enter feels intuitive
            # (Tree.NodeSelected fires but Textual doesn't toggle on its own here)
            event.node.toggle()
            return
        if row.hidden:
            self._flash(row.locked_word().capitalize() if row.waiting_for else "Задание закрыто преподавателем")
            return
        if row.state == "грузится":
            self._flash(f"{row.ref} загружается — Enter, когда будет готово")
            return
        if row.state == "в очереди":
            self._enqueue(row, first=True)
            self._flash(f"{row.ref} — следующим в загрузке")
            return
        if row.state == "обновление":   # an older copy is here: download the new one or run this
            self._ask_row_update(row)
            return
        if row.state != "готово":   # ожидает / ошибка -> download in the background, UI stays live
            if self._online:
                self._enqueue(row, first=True)
                self._flash(f"Загружаю {row.ref} в фоне — можно выбирать другие задания")
            else:
                self._flash("Для загрузки этого задания нужна связь с пулом")
            return
        self._run_row(row)

    def _ask_row_update(self, row: TaskRow) -> None:
        """Offer the downloaded or updated revision while the same course row remains selected."""
        def _chosen(yes: bool | None) -> None:  # noqa: FBT001
            if not any(current is row for current in self.rows):
                return
            if yes:
                self._enqueue(row, first=True)
                self._flash(f"Загружаю новую версию {row.ref} в фоне")
            else:
                self._run_row(row, update=False)
        self.push_screen(ConfirmScreen(
            f"У [b]{escape(row.ref)}[/] есть версия {row.n}. Скачать?\n"
            "[dim]нет — пройти уже загруженную (зачёт за неё тоже засчитывается)[/]"), _chosen)

    def _run_row(self, row: TaskRow, *, update: bool = True) -> None:
        """Run a downloaded task in the real terminal; `update` off -- the copy here, as it is."""
        from hashpass.cli import Io, _now_iso, _run_pool_task, cmd_pool_run  # noqa: PLC0415
        # The run happens inside suspend(), where the real terminal is visible: messages go to
        # sys.stdout so the student sees «пул недоступен …» / «собираю локально» before a long
        # local base build (a silent Io hid them). `write` looks sys.stdout up per call --
        # Textual swaps sys.stdout while the app runs, so it must not be bound up front.
        # `read` is the real terminal: after the task the verdict screen asks «следующее
        # задание / в меню». `clock` must be a zero-arg callable returning an ISO stamp --
        # reuse cli._now_iso (time.strftime needs a format string).
        io = Io(read=_read_line, write=lambda s: sys.stdout.write(s),  # noqa: PLW0108
                clock=_now_iso)
        try:
            with self.suspend(), self.downloads_paused():
                self._task_frame_start(row)
                if self._online:
                    cmd_pool_run(self.env, row.ref, io, update=update)
                else:
                    _run_pool_task(self.env, self.url, self.user, self.token, row.ref, io, cached_only=True)
        except (RuntimeError, ValueError, OSError, subprocess.CalledProcessError) as exc:
            self.notify(escape(str(exc)), title=row.ref, severity="error", timeout=10)
            return
        # Textual's alt-screen buffer resumes on __exit__ — TUI is instantly back
        if self._online:
            self._reload_catalog()
        else:
            self._start_session()

    @staticmethod
    def _task_frame_start(row: TaskRow) -> None:
        """Clear the screen and print a thin ANSI banner before the task's own console starts."""
        title = f"{row.ref}  ·  блок «{row.block or 'Задания'}»"
        bar = "─" * min(len(title) + 4, 78)
        sys.stdout.write("\x1b[2J\x1b[H")                      # clear + home
        sys.stdout.write(f"\x1b[1;36m╭{bar}╮\x1b[0m\n")
        sys.stdout.write(f"\x1b[1;36m│\x1b[0m  \x1b[1m{title}\x1b[0m"
                         + " " * max(0, len(bar) - len(title) - 2)
                         + "\x1b[1;36m│\x1b[0m\n")
        sys.stdout.write(f"\x1b[1;36m╰{bar}╯\x1b[0m\n\n")
        sys.stdout.flush()

    def action_refresh(self) -> None:
        """r: reload the catalog; tasks not downloaded yet join the background queue."""
        if self._online:
            self._reload_catalog()
        else:
            self._check_connection()

    def action_resync(self) -> None:
        """s: re-submit tasks solved locally but not credited on the server."""
        from hashpass.cli import Io, _now_iso, _resync  # noqa: PLC0415
        buf: list[str] = []
        _resync(self.env, self.url, self.user, self.token,
                Io(read=lambda _p: None, write=buf.append, clock=_now_iso))
        self._flash("\n".join(buf).strip() or "готово")
        self._reload_catalog()


# Editing a course (hide, move, open blocks, moderate) is the web's job on a pool with courses:
# the client keeps solving, searching and running (user 2026-10-23: «остальное всё только через веб»).
_WEB_ONLY = frozenset({"toggle_hidden", "toggle_block", "move", "approve", "reject", "delete_task",
                       "toggle_rejected"})

# The catalog's own keys (not Textual's tab / quit): off while signed out (spec 2026-10-16).
_CATALOG_ACTIONS = frozenset(
    b.action.split("(")[0] for b in PoolTUI.BINDINGS if b.action != "quit")

# Every key of the main window: asleep while another screen is on top (see check_action).
_MAIN_ACTIONS = _CATALOG_ACTIONS | {"quit"}


def failure_note(ref: str, exc: BaseException) -> str:
    """Word the toast for a failed download: what failed and what to do, not a bare «не удалось»."""
    text = str(exc)
    if "password is required" in text or ("sudo" in text and "terminal is required" in text):
        why = "нужен пароль sudo — перезапусти hashpass и введи его"
    elif "подключиться к пулу" in text or "timed out" in text:
        why = "пул недоступен — проверь сеть и нажми r"
    else:
        why = text.splitlines()[0][:120] if text else type(exc).__name__
    return f"{ref}: не удалось загрузить — {why}"


def run_tui(env: Home, url: str, user: str = "", token: str = "") -> int:
    """Enter the Textual app (signed out -> the login form first); on quit say goodbye."""
    app = PoolTUI(env, url, user, token)
    app.run()
    if app.user and app.token:
        sys.stdout.write(f"\n\x1b[36mДо скорой встречи, {app.user}!\x1b[0m\n")
    sys.stdout.flush()
    return 0
