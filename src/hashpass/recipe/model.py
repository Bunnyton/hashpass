"""Image/task recipe model: parsed Imagefile/Taskfile as frozen dataclasses."""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class CopyStep:
    """
    A `copy <src> <dst>` build step: host source and in-image destination.

    `owner` is the in-image user the files belong to: root by default (docker COPY), the name
    from the last `user <name>` directive before this copy otherwise.
    """

    src: str
    dst: str
    owner: str = "root"


@dataclass(frozen=True)
class RunStep:
    """A `run <command>` build step."""

    cmd: str


@dataclass(frozen=True)
class BlockRule:
    """
    A `block <cmd> match|unless "<ERE>" say "<msg>"` rule: refuse a command by its arguments.

    The console checks the raw command segment (as typed: `*` unexpanded, `sudo` kept) against
    `pattern` (bash ERE); `match` blocks when it matches, `unless` blocks when it does not. A
    blocked command does not run -- the shell prints `message` instead.
    """

    base: str
    mode: str          # "match" | "unless"
    pattern: str
    message: str


@dataclass(frozen=True)
class ExecAction:
    """An `exec <file-or-command>` action: run a hidden-layer script or shell command (§6)."""

    value: str


@dataclass(frozen=True)
class SayAction:
    """A `say [dramatic] "<text>"` action: render literal text (optionally with dramatic pacing)."""

    text: str
    dramatic: bool = False


@dataclass(frozen=True)
class ShowFileAction:
    """A `show file <path>` action: render a file's contents (large -> pager)."""

    path: str


@dataclass(frozen=True)
class ReadAction:
    """A `read <file>` action: render a Markdown file as paged, streamed narrative (§7)."""

    path: str


@dataclass(frozen=True)
class ApplyAction:
    """
    An `apply <file>` action: run a hidden-layer script INSIDE the student's live system (root).

    `exec` runs on a throwaway overlay with /hp bound -- its changes vanish by design. `apply`
    is for changes the student must see (move data, rewrite a file after a step): the host reads
    the script from the hidden layer and runs its text in the live machine, without /hp.
    """

    path: str


Action = ExecAction | SayAction | ShowFileAction | ReadAction | ApplyAction


@dataclass(frozen=True)
class TriesCond:
    """`tries N`: fires after N real (neutral-excluded) attempts on the stage."""

    n: int


@dataclass(frozen=True)
class IdleCond:
    """`idle N`: fires after N seconds without progress."""

    seconds: float


@dataclass(frozen=True)
class CmdCond:
    """`cmd <base> [has <f...>] [missing <f...>]`: fires on a matching student command."""

    base: str
    has: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class OutputCond:
    """`output "<substr>"`: fires when the last output contained the substring."""

    substr: str


Condition = TriesCond | IdleCond | CmdCond | OutputCond


@dataclass(frozen=True)
class HintRule:
    """One `hint <condition> <action>` rule (first-match-wins in source order, §7.1)."""

    condition: Condition
    action: Action


@dataclass(frozen=True)
class Voice:
    """Session voice: `hello` actions fired on first enter, `bye` actions on all-passed (§7.2)."""

    hello: tuple[Action, ...] = ()
    bye: tuple[Action, ...] = ()


@dataclass(frozen=True)
class Settings:
    """Render settings (§7.2): `type-mode`, `type-speed` chars/sec, `pager`, `workdir`."""

    type_mode: str = "normal"
    type_speed: int = 55    # chars/sec; a calm, readable default nobody needs to change (always char-by-char)
    user: str = "student"   # console login user for `run` (non-root by default; `root` for privileged tasks)
    sudo: bool = True       # whether that user is a (classic, password) sudoer in the container
    pager: bool = False
    similarity: int = 90    # percent (0-100): min output similarity to accept an `observe output` stage
    workdir: str = "/home/student"
    internet: bool = True   # labs: a NAT gateway out on each network's .1 (`internet off`: none)
    hosts: bool = True      # labs: write every machine's /etc/hosts (`hosts off` for DNS tasks)  # base for `read`/`show file` lookups that fall through to the system FS


@dataclass(frozen=True)
class StageSpec:
    """One `stage` block: reference solution, observed paths, delegated hooks, hint rules."""

    message: str
    solve: tuple[str, ...]
    observe: tuple[str, ...] = ()
    observe_bool: tuple[str, ...] = ()   # `observe bool <path>`: existence/kind only, no content
    exclude: tuple[str, ...] = ()
    neutral: tuple[str, ...] = ()
    check: ExecAction | None = None
    # `check live <cmd>`: a shell command run as root INSIDE the student's live machine (running
    # containers, services, open ports -- what a throwaway overlay cannot see); exit 0 = accepted.
    check_live: str | None = None
    check_node: str | None = None        # `check live on <machine>`: run it in that lab machine
    on_enter: tuple[Action, ...] = ()
    on_pass: tuple[Action, ...] = ()
    hints: tuple[HintRule, ...] = ()
    accept_cmds: tuple[str, ...] = ()   # `accept cmd "<start>"`: a command that passes the stage
    accept_ok: bool = False             # `accept cmd "…" ok`: … and it must have exited 0
    # `accept output "<ERE>"` / `accept output empty` / `accept file <path> "<ERE>"`: the output or a
    # file must contain the pattern (None = the output is empty). All must hold, with any other check.
    accept_texts: tuple[tuple[str, str | None], ...] = ()
    match_output: bool = False          # `observe output`: grade on command stdout (fuzzy, `similarity`)
    variants: tuple[tuple[str, ...], ...] = ()  # alt `variant` solutions; reference = output COMMON to all
    deny: tuple[str, ...] = ()           # `deny <cmd...>`: base commands forbidden to pass the stage
    allow: tuple[str, ...] = ()          # `allow <cmd...>`: ONLY these base commands may pass the stage
    blocks: tuple[BlockRule, ...] = ()   # `block <cmd> match|unless "<ERE>" say "<msg>"`


@dataclass(frozen=True)
class PublishedPort:
    """
    A `ports` entry: port `guest` of the machine, open on the student's computer as 127.0.0.1:`host`.

    Like a container port published by docker, it lives exactly as long as the console.
    """

    host: int
    guest: int
    proto: str = "tcp"    # "tcp" | "udp"


@dataclass(frozen=True)
class Recipe:
    """A parsed image/task recipe: self-name/version, parents, build steps, optional task logic."""

    name: str
    version: str
    parents: tuple[str, ...]
    steps: tuple[CopyStep | RunStep, ...]  # copy/run in SOURCE order
    stages: tuple[StageSpec, ...] = ()
    hidden: str | None = None
    readme: str | None = None
    voice: Voice = field(default_factory=Voice)
    settings: Settings = field(default_factory=Settings)
    react: tuple[Action, ...] = ()
    intro: tuple[Action, ...] = ()     # top-level actions before the first stage (session opener)
    outro: tuple[Action, ...] = ()     # top-level actions after the last stage (on all-passed)
    ports: tuple[PublishedPort, ...] = ()  # `ports`: what the machine may show the student's computer


def image_ref(r: Recipe) -> str:
    """Return the recipe's self-reference `name:version`."""
    return f"{r.name}:{r.version}"


def is_task(recipe: Recipe) -> bool:
    """Return True if the recipe carries task logic (has at least one stage)."""
    return bool(recipe.stages)
