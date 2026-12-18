"""
Author and pool commands of the one `hashpass` binary (spec 2026-10-23 §1).

They used to be `hashengine`; now they sit next to the student's commands. Where a name meant
two things (`pull`, `run`, `login`), one command does both by its arguments -- see `run_any`.
"""
import argparse
import sys

from hashpass import cli
from hashpass.pool import POOL_URL


def add_author_commands(sub: argparse._SubParsersAction) -> None:  # noqa: PLR0915  (one line per option)
    """Add build/push/clone/serve/... to the `hashpass` parser."""
    sub.add_parser("work", help=argparse.SUPPRESS)                   # the list of everything (also `/` in hashpass)
    p_build = sub.add_parser("build", help="собрать из Taskfile: со stage — задание, без — образ; "
                                           "сразу можно запустить: hashpass run <имя>")
    p_build.add_argument("--arch", choices=cli.SUPPORTED_ARCHES, help="собрать одну архитектуру (по умолчанию обе)")
    p_build.add_argument("taskfile", help="Taskfile, папка задания или base для Debian")
    p_build.add_argument("-t", "--tag", help="имя[:тег] (переопределяет строку image в Taskfile)")
    p_push = sub.add_parser("push", help="отправить новую версию образа/задания на пул "
                                         "(без прав на чужой образ — предложение владельцу)")
    p_push.add_argument("ref", help="образ/задание, или `base` — базовый образ этого runtime")
    p_push.add_argument("registry", nargs="?", help=argparse.SUPPRESS)
    p_push.add_argument("-m", "--message", default="", help="что поменялось в этой версии")
    p_push.add_argument("--task", action="store_true", help=argparse.SUPPRESS)   # no longer needed: ignored
    p_push.add_argument("--block", help=argparse.SUPPRESS)
    p_push.add_argument("--force", action="store_true",
                        help="отправить даже без изменений (студенты скачают заново)")
    seen = p_push.add_mutually_exclusive_group()     # without either the push asks (a terminal)
    seen.add_argument("--public", dest="visibility", action="store_const", const="public",
                      help="образ видят все (без вопроса)")
    seen.add_argument("--private", dest="visibility", action="store_const", const="private",
                      help="образ видят только владелец, его люди и админы (без вопроса)")
    p_clone = sub.add_parser("clone", help="скачать файлы задания с пула в папку — чтобы править")
    p_clone.add_argument("ref", help="задание на пуле, например alice/lab:1")
    p_clone.add_argument("dest", nargs="?", help="куда (по умолчанию ./<имя задания>)")
    p_clone.add_argument("--registry", help=argparse.SUPPRESS)
    p_source = sub.add_parser("source", help=argparse.SUPPRESS)      # the old name of `clone`
    p_source.add_argument("ref")
    p_source.add_argument("dest", nargs="?")
    p_source.add_argument("--registry", help=argparse.SUPPRESS)
    # tags, forks, removing a version, visibility, people -- on the image's web page now
    p_tag = sub.add_parser("tag", help=argparse.SUPPRESS)
    p_tag.add_argument("src", help="версия x:1_v3 или тег x:1 (= последняя)")
    p_tag.add_argument("to", help="новый тег, например stable")
    p_tag.add_argument("--registry", help=argparse.SUPPRESS)
    p_rm = sub.add_parser("rm", help=argparse.SUPPRESS)                # --local still removes a copy here
    p_rm.add_argument("ref")
    p_rm.add_argument("--local", action="store_true", help="удалить только с этой машины")
    p_rm.add_argument("--registry", help=argparse.SUPPRESS)
    p_fork = sub.add_parser("fork", help=argparse.SUPPRESS)
    p_fork.add_argument("src", help="версия или тег, например alice/lab:1")
    p_fork.add_argument("name", nargs="?", help="имя форка (по умолчанию — как у исходного)")
    p_fork.add_argument("--registry", help=argparse.SUPPRESS)
    sub.add_parser("images", help=argparse.SUPPRESS)                 # `hashpass search` / `/` in hashpass
    p_remote = sub.add_parser("remote", help=argparse.SUPPRESS)
    p_remote.add_argument("registry", nargs="?", help=argparse.SUPPRESS)
    p_serve = sub.add_parser("serve", help="запустить пул (реестр + веб)")
    p_serve.add_argument("--host", help="адрес привязки (по умолчанию 127.0.0.1 или $HASHPASS_REGISTRY; "
                                        "0.0.0.0 — открыть пул в сеть)")
    p_serve.add_argument("--port", type=int, help="порт (по умолчанию 8080 или $HASHPASS_REGISTRY)")
    p_serve.add_argument("--web-terminal", "-web-terminal", action="store_true",
                         help="разрешить запуск заданий курса в браузере через ttyd")
    p_serve.add_argument("--tls-cert", help="TLS-сертификат (PEM) → работать по HTTPS")
    p_serve.add_argument("--tls-key", help="приватный TLS-ключ (PEM), вместе с --tls-cert")
    p_serve.add_argument("--tls-self-signed", action="store_true",
                         help="HTTPS с самоподписанным сертификатом (создастся при первом запуске)")
    p_serve.add_argument("--reset-admin", action="store_true",
                         help="сгенерировать новый пароль администратора")
    p_course = sub.add_parser("course", help="курс: блоки и задания в них — то же, что на странице курса "
                                             "(hashpass course help)", add_help=False)
    p_course.add_argument("words", nargs=argparse.REMAINDER)
    p_mig = sub.add_parser("migrate-courses", help=argparse.SUPPRESS)  # once, on an old pool's machine
    p_mig.add_argument("--owner", default="bunnyton", help="владелец курса по умолчанию (администратор)")
    p_cat = sub.add_parser("catalog", help=argparse.SUPPRESS)        # a pool not on courses only
    p_cat.add_argument("action", choices=["layout"])
    p_cat.add_argument("specs", nargs="+")
    p_cat.add_argument("--registry", help=argparse.SUPPRESS)


def dispatch_author(env: cli.Home, args: argparse.Namespace) -> int | None:  # noqa: PLR0911, PLR0912, C901
    """Run an author/pool command; None -- not one of them."""
    command = args.command
    if command == "work":
        from hashpass.library import run_library  # noqa: PLC0415
        return run_library(env)
    if command == "build":
        return cli.build_targets(env, args.taskfile, args.tag, args.arch)
    if command == "push":
        if args.ref == "base":
            return cli.cmd_push_base(env, force=args.force)
        _say_no_more_flags(args)
        return cli.cmd_push(env, args.ref, force=args.force, message=args.message,
                            visibility=args.visibility)
    if command in ("clone", "source"):
        return cli.cmd_source(env, args.ref, args.dest)
    if command == "serve":
        return cli.cmd_serve(env, args.host, args.port, certfile=args.tls_cert, keyfile=args.tls_key,
                             self_signed=args.tls_self_signed, reset_admin=args.reset_admin, web_terminal=args.web_terminal)
    if command == "remote":
        return cli.cmd_remote_images(env)
    if command == "catalog":
        return cli.cmd_catalog_layout(env, args.specs)
    if command == "images":
        return cli.cmd_images(env)
    if command == "rm" and args.local:
        return cli.cmd_rm(env, args.ref, local=True)
    if command in ("tag", "fork", "rm"):
        return _on_the_web(command, args)
    if command == "course":
        return _course(env, args.words)
    if command == "migrate-courses":
        return cli.cmd_migrate_courses(env, args.owner)
    return None


def _on_the_web(command: str, args: argparse.Namespace) -> int:
    """
    Point a tag / fork / removal of a pool version to the web page doing it (user 2026-10-23).

    The client builds and pushes; the rest of the work with an image is on its page.
    """
    ref = args.src if command in ("tag", "fork") else args.ref
    if command == "rm":
        page, what = f"{POOL_URL}/web/versions/{ref.partition(':')[0]}", "удалить версию"
    else:
        page, what = f"{POOL_URL}/web/image/{ref}", {"tag": "навесить тег", "fork": "форкнуть"}[command]
    sys.stdout.write(f"{what} — теперь на странице образа в вебе:\n  {page}\n"
                     "\x1b[2mв терминале остались build и push (и clone, pull, run)\x1b[0m\n")
    return 1


def _say_no_more_flags(args: argparse.Namespace) -> None:
    if args.task or args.block:
        sys.stderr.write("\x1b[2m--task и --block больше не нужны: задание — то, что собрано из "
                         "Taskfile, место в курсе задаётся в вебе.\x1b[0m\n")


def say_moved(old: str) -> None:
    """Tell a `hashengine …` user where the command lives now (once, on stderr)."""
    sys.stderr.write(f"\x1b[2mhashengine больше не нужен — это теперь `hashpass {old}`.\x1b[0m\n")


def _course(env: cli.Home, words: list[str]) -> int:
    """`hashpass course …` through the pool's course API, as the logged-in author."""
    from hashpass.course_cli import USAGE, CourseApi, run_course  # noqa: PLC0415
    from hashpass.registry.creds import CredentialCache  # noqa: PLC0415
    from hashpass.registry.remote import RemoteRegistry  # noqa: PLC0415
    if words[:1] in (["help"], ["-h"], ["--help"]):
        sys.stdout.write(USAGE)
        return 0
    url = cli._ensure_registry_login(env, None, cli._default_io())  # noqa: SLF001
    client = RemoteRegistry(url, cache=CredentialCache(env.creds))
    api = CourseApi(client, client._auth_token(None))  # noqa: SLF001
    return run_course(api, cli.load_pool(env).get("user", ""), words, out=sys.stdout)

