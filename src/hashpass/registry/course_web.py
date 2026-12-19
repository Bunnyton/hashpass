"""
Course pages (spec 2026-10-21 §11): `/c` (list + create) and `/c/<owner>/<name>` (the course).

Pages are server-rendered from the same data the JSON API serves (`CourseApi._view`); every
action on them is a `fetch` into that API (static/api.js), so permissions live in one place.
"""
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import quote

from flask import Flask, Response, request

from hashpass.registry import perms
from hashpass.registry.access import can, course_perms
from hashpass.registry.course_terminal import CourseTerminal
from hashpass.registry.progress_store import outside_course
from hashpass.registry.web import _env, history_href, pasted_in, pasted_word, render_profile
from hashpass.registry.wiki_render import render_page, snippet

if TYPE_CHECKING:
    from hashpass.registry.server import PoolServer

_ROLE_RU = {"owner": "владелец", "admin": "админ", "author": "автор", "member": "участник"}


def render_courses(rows: list[dict], *, q: str, signed_in: str | None, message: str = "") -> str:  # noqa: ARG001
    """Render «Мои курсы» empty but for a message (a course that is not there)."""
    return _env.get_template("courses.html.j2").render(
        title="Мои курсы — hashpass", nav=True, active="/c", taking=[], runs=[], signed_in=signed_in,
        role_ru=_ROLE_RU, message=message)


def render_course(view: dict, **ctx: object) -> str:
    """Render one course page (what is shown depends on the viewer's rights in `ctx`)."""
    return _env.get_template("course.html.j2").render(
        title=f"{view.get('title') or view['ref']} — hashpass", nav=True, active="/c", c=view,
        role_ru=_ROLE_RU, perm_labels=perms.LABELS, extra_labels=perms.EXTRA_LABELS,
        extra_hints=perms.EXTRA_HINTS, extra_needs=perms.EXTRA_NEEDS, default_boxes=perms.DEFAULT, **ctx)


class CourseWeb:
    """The course pages, bound to a PoolServer."""

    def __init__(self, server: "PoolServer") -> None:
        """Bind to `server` (its CourseApi is the data source)."""
        self.server = server
        self.terminal = CourseTerminal(server)

    def register(self, app: Flask) -> None:
        self.terminal.register(app)
        app.add_url_rule("/c", "web_courses", self.courses, methods=["GET"])
        app.add_url_rule("/c/<owner>/<name>", "web_course", self.course, methods=["GET"])
        app.add_url_rule("/c/<owner>/<name>/u/<login>", "web_course_student", self.student, methods=["GET"])
        app.add_url_rule("/c/<owner>/<name>/wiki", "web_course_wiki", self.course_wiki, methods=["GET"])

    def course_wiki(self, owner: str, name: str) -> Response:
        """
        Show the wikis of a course's tasks, by block -- or of one block (`?block=`) -- with links.

        User 2026-11-05: «wiki ссылки курса и блока — нажимаешь на wiki блока — показывает все wiki
        заданий со ссылками; аналогично с курсом». Only what this viewer sees in the course itself.
        """
        user, role = self._viewer()
        if user is None:
            return self.server._redirect(f"/web/login?next={quote(request.full_path, safe='')}")  # noqa: SLF001
        api = self.server.course_api
        course = api.courses.get(f"{owner}/{name}")
        if course is None or not can(user, self.server.pool_perms(user), course, "view"):
            return self.server._empty(HTTPStatus.NOT_FOUND)                     # noqa: SLF001
        want = request.args.get("block", "")
        blocks = []
        for block in api._view(course, user, role).get("blocks") or []:        # noqa: SLF001
            if want and block["id"] != want:
                continue
            items = []
            for task in block.get("tasks", []):
                repo = task["repo"]
                if not self.server._wiki_exists(repo) or not self.server._may_see_repo(user, repo):  # noqa: SLF001
                    continue
                try:
                    text = self.server.wiki(repo).read("wiki.md").decode("utf-8")
                except (ValueError, OSError, KeyError, UnicodeDecodeError):
                    continue
                _html, tags, title = render_page(text)
                items.append({"repo": repo, "page": "wiki.md", "title": title or repo.rpartition("/")[2],
                              "tags": tags, "snippet": snippet(text, "", 220), "href": f"/web/wiki/{repo}",
                              # unfolded in place: read the whole course on one page (user 2026-11-05)
                              "html": self.server._wiki_main(repo)})                  # noqa: SLF001
            if items:
                blocks.append({"id": block["id"], "name": block["name"], "wikis": items})
        one = next((b["name"] for b in course.blocks if b["id"] == want), "") if want else ""
        return self.server._html(_env.get_template("course_wiki.html.j2").render(  # noqa: SLF001
            title=f"Wiki — {course.title or course.ref}", nav=True, active="/c", course=course,
            block_name=one, blocks=blocks))

    def student(self, owner: str, name: str, login: str) -> Response:
        """One student inside a course: its tasks with status, tries, time -- for whoever holds `progress` here."""
        user, _role = self._viewer()
        course = self.server.course_api.courses.get(f"{owner}/{name}")
        if course is None or not self.server.users.has(login):
            return self.server._empty(HTTPStatus.NOT_FOUND)                     # noqa: SLF001
        if user is None:
            return self.server._redirect(f"/web/login?next={quote(request.path, safe='')}")  # noqa: SLF001
        if not can(user, self.server.pool_perms(user), course, "progress"):   # spec 2026-10-25 §4
            return self.server._empty(HTTPStatus.FORBIDDEN)                     # noqa: SLF001
        entries = [{"ref": f"{t['repo']}:{t['tag']}", "number": i}
                   for i, (_b, t) in enumerate(course.tasks(), 1)]
        attempts = self.server.attempts()
        attempts.prune(login)
        return self.server._html(render_profile(                                 # noqa: SLF001
            # in a course the comment is the one written to THIS course on joining (2026-11-04)
            {**(self.server.users.get(login) or {"user": login}),
             "comment": self.server.course_api.notes.of_course(course.id).get(login, "")}, entries,
            self.server.progress().get(login), attempts.by_task(login),
            course={"ref": course.ref, "title": course.title},
            about={e["ref"]: self.server.people.about(self.server._live_ref(e["ref"])) for e in entries}))  # noqa: SLF001

    def _viewer(self) -> tuple[str | None, str | None]:
        user = self.server._session_user()          # noqa: SLF001  (same package)
        return user, (self.server.users.role(user) if user else None)

    def courses(self) -> Response:
        """
        «Мои курсы» (user 2026-10-23): the courses one takes, with progress, and the ones one runs.

        Finding other courses is the home page's job (it is the search).
        """
        user, _role = self._viewer()
        if user is None:
            return self.server._redirect("/web/login?next=%2Fc")              # noqa: SLF001
        people = self.server.people
        runs = [people._course_row(c, role_of=user) for c in self.server.course_api.courses.all()  # noqa: SLF001
                if c.role_of(user) in ("owner", "admin", "author")]
        api = self.server.course_api
        invites = [{"ref": c.ref, "title": c.title, "by": r.get("by", ""), "at": r.get("at")}
                   for cid, r in api.invites.of(user).items()
                   if (c := api.courses.by_id(cid)) is not None and not c.closed]
        return self.server._html(_env.get_template("courses.html.j2").render(  # noqa: SLF001
            title="Мои курсы — hashpass", nav=True, active="/c", signed_in=user, role_ru=_ROLE_RU,
            invites=invites,
            taking=people._taking(user), runs=sorted(runs, key=lambda r: r["ref"]),  # noqa: SLF001
            message=request.args.get("message", "")))

    def course(self, owner: str, name: str) -> Response:
        user, role = self._viewer()
        api = self.server.course_api
        course = api.courses.get(f"{owner}/{name}")
        if course is None:
            return self.server._html(  # noqa: SLF001
                render_courses([], q="", signed_in=user, message=f"Курса {owner}/{name} нет."),
                status=HTTPStatus.NOT_FOUND)
        pool = self.server.pool_perms(user)
        may = {a: can(user, pool, course, a)
               for a in ("view", "play", "propose", "add", "content", "people", "progress", "admins", "delete")}
        may["students"] = may["progress"]     # spec 2026-10-25 §4: owner, admins/authors with `progress`
        mirror = course.kind == "mirror"      # spec 2026-10-31 §2: its tasks and order are its parent's
        may["edit"] = may["content"] and not mirror
        may["propose"] = may["propose"] and not mirror
        may["add"] = may["add"] and not mirror
        givable = perms.givable_extras(course_perms(course, user) | pool)
        view = api._view(course, user, role) if may["view"] else api._peek(course, user)  # noqa: SLF001
        playable = self.terminal.playable(course, user) if may["play"] else set()
        for block in view.get("blocks") or []:        # «what is this task» for the hover card
            for task in block.get("tasks", []):
                task["web_run"] = task["ref"] in playable
                task["about"] = self.server.people.about(str(task.get("revision") or task["ref"]))
                task["has_wiki"] = self.server._wiki_exists(task["repo"])   # noqa: SLF001  (a «wiki» link in the list)
        pool = self.server._pool_url()                                         # noqa: SLF001
        link = f"{pool}/c/{course.ref}"
        invite_link = f"{link}?invite={quote(course.invite)}" if may["people"] else ""
        students = self._students(course) if may["students"] else []
        waiting = ([{"user": u, **r} for u, r in sorted(api.invites.to_course(course.id).items())]
                   if may["people"] else [])
        joined = user is not None and course.id in api.enrollments.of(user)
        return self.server._html(render_course(  # noqa: SLF001
            view, may=may, signed_in=user, link=link, invite_link=invite_link, pool=pool,
            curl_flags="-fsSL",
            invite=request.args.get("invite", ""), students=students, waiting=waiting, joined=joined, givable=givable,
            copy=self.server.copy_api.page(course, user),
            api=f"/courses/{course.ref}", next_url=quote(request.full_path.rstrip("?"), safe="")))

    def _students(self, course: object) -> list[dict]:
        """Who started the course and how far they got in it (its tasks only)."""
        api = self.server.course_api
        refs = [f"{t['repo']}:{t['tag']}" for _b, t in course.tasks()]
        about = {r: self.server.people.about(self.server._live_ref(r)) for r in refs}  # noqa: SLF001
        rows = []
        notes = api.notes.of_course(course.id)          # what each told the team on joining (2026-11-04)
        for student in api.enrollments.users_of(course.id):
            if course.role_of(student) in ("owner", "admin", "author"):
                continue                                  # staff are not students of their course
            progress = self.server.progress().get(student)
            done = [r for r in refs if (progress.get(r) or {}).get("status") == "passed"]
            cells = []
            for i, r in enumerate(refs, 1):
                status = (progress.get(r) or {}).get("status", "")
                mark, word = ("✓", "решено") if status == "passed" else (("◐", "начато") if status else ("·", "не начато"))
                if status == "passed" and outside_course(progress.get(r), course.ref):
                    word = "решено не в курсе"
                cls = status or "none"
                if status == "passed" and (pasted := pasted_in(progress.get(r))):
                    mark, word, cls = "⚠", f"{word}, {pasted_word(pasted)}", "passed pasted"
                cells.append({"n": i, "ref": r, "mark": mark, "word": word, "cls": cls,
                              "about": about[r],
                              "href": history_href(student, r, solved=status == "passed") if status
                              else f"/c/{course.ref}/u/{quote(student, safe='')}#t{i}"})
            rows.append({"user": student, "comment": notes.get(student, ""),
                         "done": len(done), "total": len(refs),
                         "pct": round(100 * len(done) / len(refs)) if refs else 0, "cells": cells})
        return sorted(rows, key=lambda r: (-r["done"], r["user"]))
