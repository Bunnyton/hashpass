"""Tier1: course pages render what the viewer may see (spec 2026-10-21 §11)."""
import http.cookiejar
import urllib.parse
import urllib.request
from http import HTTPStatus
from pathlib import Path

import pytest

from hashpass.registry import era
from tests.registry.test_course_api import _Courses


def _browser(pool: _Courses, user: str | None) -> urllib.request.OpenerDirector:
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    if user:
        data = urllib.parse.urlencode({"user": user, "password": "pw-correct1"}).encode()
        opener.open(urllib.request.Request(f"{pool.url}/web/login", data=data), timeout=10)  # noqa: S310
    return opener


def _page(opener: urllib.request.OpenerDirector, url: str) -> tuple[int, str]:
    try:
        with opener.open(url, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


@pytest.fixture
def pool(registry, tmp_path: Path) -> _Courses:
    p = _Courses(registry, tmp_path)
    p.push("bob/git-init", "1", image="one", task="t1")
    p.call("POST", "/courses", "bob", {"name": "linux", "title": "Linux для всех"})
    p.call("POST", "/courses", "bob", {"name": "closed", "title": "Секретный", "visibility": "private"})
    block = p.call("POST", "/courses/bob/linux/blocks", "bob", {"name": "Git"})[1]["id"]
    p.call("POST", "/courses/bob/linux/tasks", "bob", {"repo": "bob/git-init", "tag": "1", "block_id": block})
    return p


@pytest.mark.tier1
def test_any_user_signs_in_and_finds_courses_on_the_home_page(pool: _Courses) -> None:
    status, html = _page(_browser(pool, "kid"), f"{pool.url}/?type=courses")
    assert status == 200  # noqa: PLR2004
    assert "Linux для всех" in html
    assert "Секретный" not in html                       # a private course is not listed
    assert ">Прогресс<" not in html                       # staff pages stay off a student's nav
    assert ">Главная<" in html and ">Мои курсы<" in html


@pytest.mark.tier1
def test_course_page_for_a_student_and_for_the_owner(pool: _Courses) -> None:
    status, html = _page(_browser(pool, "kid"), f"{pool.url}/c/bob/linux")
    assert status == 200  # noqa: PLR2004
    assert "bob/git-init:1_v1" in html and "Пройти курс" in html
    assert "id='settings-tab'" not in html and "data-layout-url" not in html
    assert "id='people'" in html                                          # everyone sees who is in
    owner = _page(_browser(pool, "bob"), f"{pool.url}/c/bob/linux")[1]
    assert "data-layout-url='/courses/bob/linux/layout'" in owner
    assert "id='settings-tab'" in owner and "/members/__LOGIN__" in owner


@pytest.mark.tier1
def test_private_course_shows_only_the_request_form(pool: _Courses) -> None:
    html = _page(_browser(pool, "kid"), f"{pool.url}/c/bob/closed")[1]
    assert "Запросить доступ" in html
    assert "Задания" not in html
    invite = pool.call("GET", "/courses/bob/closed", "bob")[1]["invite"]
    html = _page(_browser(pool, "kid"), f"{pool.url}/c/bob/closed?invite={invite}")[1]
    assert "Вступить по приглашению" in html


@pytest.mark.tier1
def test_login_returns_to_the_invite_link(pool: _Courses) -> None:
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    target = "/c/bob/closed?invite=abc"
    data = urllib.parse.urlencode({"user": "kid", "password": "pw-correct1", "next": target}).encode()
    with opener.open(urllib.request.Request(f"{pool.url}/web/login", data=data), timeout=10) as resp:  # noqa: S310
        assert resp.url.endswith(target)
    data = urllib.parse.urlencode({"user": "kid", "password": "pw-correct1",
                                   "next": "https://evil.example/"}).encode()
    with opener.open(urllib.request.Request(f"{pool.url}/web/login", data=data), timeout=10) as resp:  # noqa: S310
        assert resp.url.endswith("/u/kid")                  # never off-site: home is one's own page


@pytest.mark.tier1
def test_course_pages_are_off_without_the_switch(pool: _Courses, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(era, "COURSES", False)
    assert _page(_browser(pool, None), f"{pool.url}/c")[0] == 404  # noqa: PLR2004


@pytest.mark.tier1
def test_image_card_for_its_owner_and_for_others(pool: _Courses) -> None:
    owner = _page(_browser(pool, "bob"), f"{pool.url}/web/image/bob/git-init:1")[1]
    # user 2026-10-23: «не вкладками, а как на github» -- one page, the versions a page of their own
    assert "data-tab" not in owner and "class='repo-grid'" in owner
    assert "href='/web/versions/bob/git-init'" in owner
    for cmd in ("hashpass run bob/git-init:1", "hashpass pull bob/git-init:1", "hashpass clone bob/git-init:1"):
        assert cmd in owner
    assert "hpcopy(this)" in owner
    versions = _page(_browser(pool, "bob"), f"{pool.url}/web/versions/bob/git-init")[1]
    assert "id='revisions'" in versions and "1_v1" in versions and "версия 1" in versions
    # user 2026-10-22: «не ревизия, а версия» (the `_vN` tag stays under the hood, shown as a
    # version beside the tag); «файлы и исходники одно и то же» -- one sources box
    assert "версия 1" in owner and "Версии" in owner
    assert "евизи" not in owner
    assert "<h2>Файлы</h2>" not in owner and "Прикрепить" not in owner
    assert "href='/web/settings/bob/git-init'" in owner                   # settings: a page of their own
    assert "data-api='PUT /revisions/bob/git-init'" in _page(_browser(pool, "bob"), f"{pool.url}/web/settings/bob/git-init")[1]
    assert "Используется в" in owner and "/c/bob/linux" in owner
    other = _page(_browser(pool, "eve"), f"{pool.url}/web/image/bob/git-init:1")[1]
    assert "Форкнуть" in other
    assert "/web/settings/" not in other
    pool.push("bob/solo", "1", image="s")
    assert pool.call("PUT", "/revisions/bob/solo", "bob", {"visibility": "private"})[0] == 200  # noqa: PLR2004
    assert _page(_browser(pool, "eve"), f"{pool.url}/web/image/bob/solo:1")[0] == 404  # noqa: PLR2004


@pytest.mark.tier1
def test_admin_users_page_searches_and_lists_deletion_requests(pool: _Courses) -> None:
    pool.r.users.set_comment("kid", "ИТ-21 староста")
    pool.push("eve/regex", "1", image="r", task="t", user="eve")
    pool.call("POST", "/courses/bob/linux/tasks", "bob", {"repo": "eve/regex", "tag": "1"})
    assert pool.call("DELETE", "/revisions/eve/regex/1/1", "eve")[0] == 202  # noqa: PLR2004
    html = _page(_browser(pool, "bunnyton"), f"{pool.url}/web/users?q=%D0%98%D0%A2-21")[1]
    assert ">kid<" in html and ">max<" not in html
    assert "Запросы на удаление версий" in html and "eve/regex:1" in html and "версия 1" in html
    assert "евизи" not in html


@pytest.mark.tier1
def test_staff_are_not_listed_as_students(pool: _Courses) -> None:
    pool.call("POST", "/courses/bob/linux/join", "kid", {})
    html = _page(_browser(pool, "bunnyton"), f"{pool.url}/c/bob/linux")[1]
    students = html.split("id='students'", 1)[1].split("</table>", 1)[0]
    assert ">kid<" in students and ">bob<" not in students


@pytest.mark.tier1
def test_the_course_owner_sees_its_students(pool: _Courses) -> None:
    """
    Spec 2026-10-25 §3-§4: who takes a course -- its owner, its admins with `progress`, a pool admin.

    (ed39fb6 had the pool admin alone: nobody was an admin in a course then.)
    """
    pool.call("POST", "/courses/bob/linux/join", "kid", {})
    owner = _page(_browser(pool, "bob"), f"{pool.url}/c/bob/linux")[1]
    assert "id='students'" in owner and ">kid<" in owner.split("id='students'", 1)[1]
    assert _page(_browser(pool, "bob"), f"{pool.url}/c/bob/linux/u/kid")[0] == 200  # noqa: PLR2004
    pool.r.users.set_role("bob", "user")                           # no pool rights: the course's own
    seen = pool.call("GET", "/progress", "bob")[1]["progress"]
    assert set(seen) == {"bob", "kid"}
    assert _page(_browser(pool, "bob"), f"{pool.url}/web/history?user=kid&ref=bob/git-init:1")[0] == 200  # noqa: PLR2004


@pytest.mark.tier1
@pytest.mark.parametrize(("role", "boxes"), [("admin", ["content", "people"]), ("author", None)])
def test_a_course_admin_without_progress_or_an_author_does_not(pool: _Courses, role: str,
                                                                boxes: list[str] | None) -> None:
    pool.call("POST", "/courses/bob/linux/join", "kid", {})
    body = {"role": role} | ({"perms": boxes} if boxes is not None else {})
    assert pool.call("PUT", "/courses/bob/linux/members/eve", "bob", body)[0] == 200  # noqa: PLR2004
    page = _page(_browser(pool, "eve"), f"{pool.url}/c/bob/linux")[1]
    assert "id='students'" not in page
    assert _page(_browser(pool, "eve"), f"{pool.url}/c/bob/linux/u/kid")[0] == 403  # noqa: PLR2004
    assert set(pool.call("GET", "/progress", "eve")[1]["progress"]) == {"eve"}
    assert pool.call("GET", "/solution/bob/git-init:1?user=kid", "eve")[0] == 403  # noqa: PLR2004


@pytest.mark.tier1
def test_a_pool_admin_without_progress_does_not(pool: _Courses) -> None:
    pool.call("POST", "/courses/bob/linux/join", "kid", {})
    pool.r.users.add("clerk", "pw-correct1", role="admin")
    pool.r.users.set_perms("clerk", ["people", "content"])
    page = _page(_browser(pool, "clerk"), f"{pool.url}/c/bob/linux")[1]
    assert "id='students'" not in page
    assert "id='invite-tab'" in page and "POST /courses/bob/linux/invites" in page   # invites, no progress
    assert _page(_browser(pool, "clerk"), f"{pool.url}/c/bob/linux/u/kid")[0] == 403  # noqa: PLR2004


@pytest.mark.tier1
def test_only_the_owner_sees_the_address_field(pool: _Courses) -> None:
    owner = _page(_browser(pool, "bob"), f"{pool.url}/c/bob/linux")[1]
    assert "name='name' value='linux'" in owner and "data-then='go:/c/{ref}'" in owner
    pool.call("PUT", "/courses/bob/linux/members/max", "bob", {"role": "admin", "perms": ["content"]})
    admin = _page(_browser(pool, "max"), f"{pool.url}/c/bob/linux")[1]
    assert "id='settings-tab'" in admin and "name='name' value='linux'" not in admin
    pool.call("PUT", "/courses/bob/linux", "bob", {"name": "base"})
    assert _page(_browser(pool, "kid"), f"{pool.url}/c/bob/linux")[0] == 404  # noqa: PLR2004
    assert "Linux для всех" in _page(_browser(pool, "kid"), f"{pool.url}/c/bob/base")[1]


# -- mirrors and forks (spec 2026-10-31) ---------------------------------------

def _copies(pool: _Courses) -> None:
    pool.call("PUT", "/courses/bob/linux", "bob", {"allow_forks": True})
    assert pool.call("POST", "/courses/bob/linux/mirror", "kid", {"name": "m"})[0] == 201  # noqa: PLR2004
    assert pool.call("POST", "/courses/bob/linux/fork", "max", {"name": "f"})[0] == 201  # noqa: PLR2004


@pytest.mark.tier1
def test_copy_pages_say_where_they_come_from(pool: _Courses) -> None:
    _copies(pool)
    _status, html = _page(_browser(pool, "ann"), f"{pool.url}/c/kid/m")
    assert "Зеркало курса <a href='/c/bob/linux'>Linux для всех</a> от <a href='/u/bob'>bob</a>" in html
    _status, html = _page(_browser(pool, None), f"{pool.url}/c/max/f")
    assert "Форк курса <a href='/c/bob/linux'>Linux для всех</a> от <a href='/u/bob'>bob</a>" in html


@pytest.mark.tier1
def test_mirror_page_has_no_structure_editing(pool: _Courses) -> None:
    _copies(pool)
    _status, html = _page(_browser(pool, "kid"), f"{pool.url}/c/kid/m")
    assert "data-api='POST /courses/kid/m/tasks'" not in html
    assert "data-api='POST /courses/kid/m/blocks'" not in html
    assert "data-layout-url" not in html
    assert "block-rename" not in html
    assert "Скрыть от проходящих курс" in html                     # its own schedule stays
    _status, html = _page(_browser(pool, "max"), f"{pool.url}/c/max/f")
    assert "data-api='POST /courses/max/f/tasks'" in html           # a fork is one's own


@pytest.mark.tier1
def test_copy_buttons_follow_the_settings(pool: _Courses) -> None:
    _status, html = _page(_browser(pool, "kid"), f"{pool.url}/c/bob/linux")
    assert "data-api='POST /courses/bob/linux/mirror'" in html
    assert "data-api='POST /courses/bob/linux/fork'" not in html     # forks are off by default
    pool.call("PUT", "/courses/bob/linux", "bob", {"allow_forks": True, "allow_mirrors": False})
    _status, html = _page(_browser(pool, "kid"), f"{pool.url}/c/bob/linux")
    assert "data-api='POST /courses/bob/linux/mirror'" not in html
    assert "data-api='POST /courses/bob/linux/fork'" in html
    _status, html = _page(_browser(pool, None), f"{pool.url}/c/bob/linux")
    assert "/fork'" not in html                                      # signed in only


@pytest.mark.tier1
def test_fork_shows_parent_changes_and_parent_its_requests(pool: _Courses) -> None:
    _copies(pool)
    block = pool.call("GET", "/courses/bob/linux", "bob")[1]["blocks"][0]["id"]
    pool.call("PUT", f"/courses/bob/linux/blocks/{block}", "bob", {"name": "Гит"})
    _status, html = _page(_browser(pool, "max"), f"{pool.url}/c/max/f")
    assert "В исходном курсе есть изменения: 1" in html
    assert "блок «Git» → «Гит»" in html
    assert "data-api='POST /courses/max/f/sync'" in html
    _status, html = _page(_browser(pool, "ann"), f"{pool.url}/c/max/f")
    assert "В исходном курсе есть изменения" not in html             # the fork's staff only
    pool.call("POST", "/courses/max/f/sync", "max", {})
    assert pool.call("POST", "/courses/max/f/merge", "max", {"comment": "моё"})[0] == 201  # noqa: PLR2004
    _status, html = _page(_browser(pool, "max"), f"{pool.url}/c/max/f")
    assert "Запрос в исходный курс открыт" in html
    _status, html = _page(_browser(pool, "bob"), f"{pool.url}/c/bob/linux")
    assert "Запросы слияния" in html and "max/f" in html
    _status, html = _page(_browser(pool, "ann"), f"{pool.url}/c/bob/linux")
    assert "Запросы слияния" not in html
    assert "Зеркала: 1 · Форки: 1" in html


@pytest.mark.tier1
def test_settings_offer_copy_switches_and_deleting_them(pool: _Courses) -> None:
    _copies(pool)
    _status, html = _page(_browser(pool, "bob"), f"{pool.url}/c/bob/linux")
    assert "name='allow_mirrors'" in html and "name='allow_forks'" in html
    assert "Запретить зеркала и удалить существующие: 1 курс, 1 участник" in html


@pytest.mark.tier1
def test_course_cards_mark_copies(pool: _Courses) -> None:
    _copies(pool)
    _status, html = _page(_browser(pool, "ann"), f"{pool.url}/?type=courses")
    assert "зеркало bob/linux" in html and "форк bob/linux" in html


@pytest.mark.tier1
def test_the_owner_hides_and_moves_tasks_in_place(pool: _Courses) -> None:
    """User 2026-11-06: «сделай удобнее интерфейс управления порядком и сокрытием тасков»."""
    owner = _page(_browser(pool, "bob"), f"{pool.url}/c/bob/linux")[1]
    assert "data-toggle-url='/courses/bob/linux/tasks/bob/git-init:1' data-field='hidden'" in owner
    assert "data-field='open'" in owner                                   # the block's eye
    assert "data-move='up'" in owner and "data-move='down'" in owner     # in the row, not in ⋯
    assert "class='tsel'" in owner and "class='bulkbar card'" in owner
    assert "/static/courseedit.js" in owner
    kid = _page(_browser(pool, "kid"), f"{pool.url}/c/bob/linux")[1]
    assert "data-toggle-url" not in kid and "courseedit.js" not in kid
    code, body = pool.call("PUT", "/courses/bob/linux/tasks/bob/git-init:1", "bob", {"hidden": True})
    assert code == 200 and body["task"]["hidden"] is True  # noqa: PLR2004
    rev = body["rev"]                                                     # the page saves the layout with it
    block = pool.call("GET", "/courses/bob/linux", "bob")[1]["blocks"][0]["id"]
    code, body = pool.call("PUT", f"/courses/bob/linux/blocks/{block}", "bob", {"open": False})
    assert code == 200 and body["rev"] == rev + 1  # noqa: PLR2004


@pytest.mark.tier1
def test_course_terminal_disabled_without_flag(pool: _Courses, monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/c/bob/linux/terminal/bob/git-init:1/"
    monkeypatch.setenv("HASHPASS_WEB_TERMINAL", "1")
    detail = _page(_browser(pool, "kid"), pool.url + "/web/image/bob/git-init:1")[1]
    assert path not in detail and "У себя в терминале" in detail
    assert "hashpass run bob/git-init:1</code>" in detail
    assert path not in _page(_browser(pool, "kid"), pool.url + "/?type=tasks")[1]
    assert path not in _page(_browser(pool, "kid"), f"{pool.url}/c/bob/linux")[1]
    assert _page(_browser(pool, "kid"), pool.url + path)[0] == HTTPStatus.NOT_FOUND
    assert _page(_browser(pool, None), pool.url + path + "token")[0] == HTTPStatus.NOT_FOUND


@pytest.mark.tier1
@pytest.mark.parametrize("registry", [True], indirect=True)
def test_course_terminal_follows_task_access(pool: _Courses) -> None:
    path = "/c/bob/linux/terminal/bob/git-init:1/"
    for user in ("kid", "max"):
        html = _page(_browser(pool, user), f"{pool.url}/c/bob/linux")[1]
        link = next(tag for tag in html.split("<a ") if f"href='{path}'" in tag.split(">")[0])
        assert "target='_blank'" in link.split(">")[0]
    _, terminal = _page(_browser(pool, "kid"), pool.url + path)
    assert "Вернуться к курсу" in terminal and "exit" in terminal
    assert path not in _page(_browser(pool, None), f"{pool.url}/c/bob/linux")[1]
    assert _page(_browser(pool, None), pool.url + path)[0] == HTTPStatus.UNAUTHORIZED
    assert _page(_browser(pool, "kid"), pool.url + path.replace("linux", "closed"))[0] == HTTPStatus.NOT_FOUND
    assert _page(_browser(pool, "kid"), pool.url + path.replace("git-init", "else"))[0] == HTTPStatus.NOT_FOUND
    pool.call("PUT", "/courses/bob/linux/tasks/bob/git-init:1", "bob", {"hidden": True})
    assert path not in _page(_browser(pool, "kid"), f"{pool.url}/c/bob/linux")[1]
    assert _page(_browser(pool, "kid"), pool.url + path)[0] == HTTPStatus.NOT_FOUND

    assert path not in _page(_browser(pool, "kid"), pool.url + "/?type=tasks")[1]
    assert path not in _page(_browser(pool, "kid"), pool.url + "/web/image/bob/git-init:1")[1]


@pytest.mark.tier1
@pytest.mark.parametrize("registry", [True], indirect=True)
def test_home_card_launches_an_accessible_course(pool: _Courses) -> None:
    public = "/c/bob/linux/terminal/bob/git-init:1/"
    guest = _browser(pool, None)
    kid = _browser(pool, "kid")
    assert public not in _page(guest, pool.url + "/")[1]
    for path in ("/", "/?type=tasks&partial=1", "/c/bob/linux"):
        html = _page(kid, pool.url + path)[1]
        assert f"href='{public}'" in html and "Запустить в терминале" in html
        assert "Открыть в браузере</a>" not in html
        assert "<span>Запустить в терминале</span>" in html
    detail = _page(kid, pool.url + "/web/image/bob/git-init:1_v1")[1]
    assert f"href='{public}'" in detail and "Запустить в браузере" in detail
    assert "У себя в терминале" in detail and "hashpass run bob/git-init:1</code>" in detail
    pool.call("POST", "/courses", "bob", {"name": "second", "visibility": "public"})
    block = pool.call("POST", "/courses/bob/second/blocks", "bob", {"name": "Git"})[1]["id"]
    pool.call("POST", "/courses/bob/second/tasks", "bob", {"repo": "bob/git-init", "tag": "1", "block_id": block})
    pool.call("POST", "/courses/bob/second/join", "kid", {})
    assert public.replace("/linux/", "/second/") in _page(kid, pool.url + "/?type=tasks")[1]


@pytest.mark.tier1
@pytest.mark.parametrize("registry", [True], indirect=True)
def test_task_page_offers_the_revision_it_displays(pool: _Courses) -> None:
    kid = _browser(pool, "kid")
    pool.push("bob/git-init", "1", image="two", task="t2")
    old = _page(kid, pool.url + "/web/image/bob/git-init:1_v1")[1]
    assert "Запустить в браузере" not in old
    assert "hashpass run bob/git-init:1_v1</code>" in old
    latest = _page(kid, pool.url + "/web/image/bob/git-init:1_v2")[1]
    assert "Запустить в браузере" in latest


@pytest.mark.tier1
@pytest.mark.parametrize("registry", [True], indirect=True)
@pytest.mark.parametrize(("error", "reason"), [(FileNotFoundError(2, "missing", "ttyd"), "missing"),
                                               (OSError("socket not ready"), "startup")])
def test_terminal_startup_failure(pool: _Courses, monkeypatch: pytest.MonkeyPatch, error: OSError, reason: str) -> None:
    def failed_index() -> bytes:
        raise error

    monkeypatch.setattr("hashpass.registry.course_terminal._index", failed_index)
    status, page = _page(_browser(pool, "kid"), pool.url + "/c/bob/linux/terminal/bob/git-init:1/?run=abc")
    assert status == HTTPStatus.SERVICE_UNAVAILABLE
    assert f'data-terminal-error="{reason}"' in page
