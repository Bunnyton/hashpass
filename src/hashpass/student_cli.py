"""hashpass student CLI: register/login on the pool, pull tasks, run them (no authoring)."""
import argparse
import os
import sys
from collections.abc import Sequence
from typing import NoReturn

from hashpass import cli, my_courses, uninstall, version
from hashpass.architecture import SUPPORTED_ARCHES, current_arch, target_arch
from hashpass.author_cli import add_author_commands, dispatch_author
from hashpass.pool import POOL_URL
from hashpass.sudo import ensure_sudo

_NEEDS_SUDO = (None, "run", "pull")   # these unpack/run containers via `sudo …`

_MAX_PORT = 65535


class _ShowVersion(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None) -> None:  # noqa: ARG002
        print(f"{parser.prog} {version.display_version()}")
        parser.exit()


def build_parser() -> argparse.ArgumentParser:
    """Build the one `hashpass` parser: courses for students + build/push/clone/serve for authors."""
    parser = argparse.ArgumentParser(prog="hashpass",
                                     description="Курсы, задания и образы hashpass: проходить, "
                                                 "собирать, публиковать.")
    parser.add_argument("--version", action=_ShowVersion, nargs=0, help="показать версию и ревизию клиента")
    parser.add_argument("--no-update", action="store_true",
                        help="не обновляться при запуске (иначе ставится свежий main с GitHub)")
    sub = parser.add_subparsers(dest="command", metavar="<команда>")
    p_reg = sub.add_parser("register", help="регистрация на пуле (логин и пароль)")
    p_reg.add_argument("--pool", help=argparse.SUPPRESS)
    p_login = sub.add_parser("login", help="вход на пул")
    p_login.add_argument("registry", nargs="?", help=argparse.SUPPRESS)
    p_login.add_argument("--pool", help=argparse.SUPPRESS)
    p_login.add_argument("--if-needed", action="store_true",
                         help="ничего не спрашивать, если уже вошли (для скриптов)")
    p_logout = sub.add_parser("logout", help="выйти с пула (забыть токен)")
    p_logout.add_argument("registry", nargs="?", help=argparse.SUPPRESS)
    p_logout.add_argument("--pool", help=argparse.SUPPRESS)
    p_pull = sub.add_parser("pull", help="без аргумента — задания текущего курса; с ref — образ/задание")
    p_pull.add_argument("ref", nargs="?", help="образ или задание на пуле, например alice/lab:1")
    p_pull.add_argument("--if-missing", action="store_true", help="использовать уже загруженную версию и её слои")
    p_pull.add_argument("--arch", choices=SUPPORTED_ARCHES, help="архитектура для сборщика (по умолчанию архитектура хоста)")
    p_pull.add_argument("registry", nargs="?", help=argparse.SUPPRESS)
    p_run = sub.add_parser("run", help="запустить: номер или задание курса — с зачётом; "
                                       "другой образ — без зачёта")
    p_run.add_argument("task", help="номер в курсе (напр. 1) или ref (имя:тег)")
    p_run.add_argument("registry", nargs="?", help=argparse.SUPPRESS)
    p_run.add_argument("--unstricked", action="store_true", dest="unstricked",
                       help="запустить без проброса портов задания на этот компьютер")
    p_web = sub.add_parser("web-run", help="открыть одно задание курса в браузере через ttyd")
    p_web.add_argument("task", metavar="номер", help="номер задания в текущем курсе")
    p_web.add_argument("--port", type=int, default=7681, help="порт на 127.0.0.1 (по умолчанию 7681)")
    p_sol = sub.add_parser("solution", help="показать своё решение задания (команды и вывод)")
    p_sol.add_argument("task", help="номер из каталога (напр. 1) или ref (имя:версия)")
    p_search = sub.add_parser("search", help="найти курсы, задания и образы — на пуле и здесь: hashpass search git")
    p_search.add_argument("query", nargs="?", default="", help="что искать (пусто — всё)")
    p_courses = sub.add_parser("courses", help="мои курсы; с именем — сделать курс текущим")
    p_courses.add_argument("course", nargs="?", help="владелец/курс")
    p_cfg = sub.add_parser("config", help="показать настройки")
    cfg_sub = p_cfg.add_subparsers(dest="config_key")
    cfg_sub.add_parser("pool", help="показать адрес пула")
    p_un = sub.add_parser("uninstall", help="удалить hashpass с этой машины (аккаунт на пуле останется)")
    p_un.add_argument("-y", "--yes", action="store_true", help="не спрашивать подтверждения")
    add_author_commands(sub)
    # argparse lists a SUPPRESSed sub-command as «==SUPPRESS==» -- drop it from the help instead
    sub._choices_actions = [a for a in sub._choices_actions if a.help != argparse.SUPPRESS]  # noqa: SLF001
    return parser


def _web_run(task: str, port: int) -> NoReturn:
    if not task.isascii() or not task.isdecimal():
        msg = "Укажите номер задания в текущем курсе"
        raise ValueError(msg)
    if not 1 <= port <= _MAX_PORT:
        msg = f"Укажите порт в диапазоне 1–{_MAX_PORT}"
        raise ValueError(msg)
    # On disconnect SIGINT lets the course runner unwind and clean up its machine and overlay.
    argv = ["ttyd", "-i", "127.0.0.1", "-p", str(port), "-W", "-O", "-m", "1", "-s", "SIGINT",
            "--", sys.executable, "-m", "hashpass", "--no-update", "run", task]
    try:
        # A web console has its browser on another computer: the task's ports stay inside.
        os.execvpe("ttyd", argv, {**os.environ, "HASHPASS_NO_PORTS": "1"})  # noqa: S606 — fixed executable, no shell
    except FileNotFoundError as exc:
        msg = "Установите ttyd на сервере и добавьте его в PATH"
        raise RuntimeError(msg) from exc


def _dispatch(env: cli.Home, args: argparse.Namespace) -> int:   # noqa: PLR0911, PLR0912, C901
    """Route a parsed student sub-command (no sub-command → pool home: pull + list)."""
    command = args.command
    if command == "web-run":
        _web_run(args.task, args.port)
    if command == "uninstall":                    # before the local pool starts or courses load
        return uninstall.run(yes=args.yes)
    if isinstance(env, cli.Home) and command not in ("serve", "migrate-courses"):
        cli.migrate_pool(env)
        my_courses.activate(env.root, POOL_URL)
    if command in _NEEDS_SUDO:   # ask for the password HERE, in the plain terminal, not under the TUI
        say = lambda s: (sys.stdout.write(s), sys.stdout.flush())  # noqa: E731
        ensure_sudo(say)
    if getattr(args, "unstricked", False):
        os.environ["HASHPASS_NO_PORTS"] = "1"   # `run --unstricked`: the same switch as a web console's
    if command is None:
        return cli.cmd_pool_home(env)
    authored = dispatch_author(env, args)
    if authored is not None:
        return authored
    if command == "register":
        return cli.cmd_register(env)
    if command == "login":
        if args.if_needed:
            return cli.cmd_login(env, if_needed=True)
        return cli.cmd_pool_login(env)
    if command == "logout":
        return cli.cmd_logout(env)
    if command == "pull":
        if args.ref:
            with target_arch(args.arch or current_arch()):
                if args.if_missing and cli.has_local_closure(env, args.ref):
                    return 0
                return cli.cmd_pull(env, args.ref)
        if args.arch or args.if_missing:
            msg = "--arch и --if-missing применяются к явной ссылке на образ"
            raise ValueError(msg)
        return cli.cmd_pool_pull(env)
    if command == "solution":
        return cli.cmd_solution(env, args.task)
    if command == "config":
        return cli.cmd_config_pool(env)
    if command == "courses":
        return cli.cmd_courses(env, args.course)
    if command == "search":
        return cli.cmd_course_search(env, args.query)
    return cli.cmd_run_any(env, args.task)


def main(argv: Sequence[str] | None = None) -> int:
    """Parse args and dispatch under the shared error boundary."""
    return cli.run_main(build_parser(), _dispatch, argv)
