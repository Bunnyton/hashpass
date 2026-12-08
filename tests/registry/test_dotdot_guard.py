"""Tier1: `..` in an image name or a login never reaches another user's data (audit 2026-12)."""
import pytest

from hashpass.registry.attempt_store import AttemptStore, safe_name
from hashpass.registry.passwords import BadLoginError, validate_login
from hashpass.registry.revisions import RepoIndex
from tests.registry.test_course_api import _Courses


@pytest.fixture
def lab(registry, tmp_path) -> _Courses:
    p = _Courses(registry, tmp_path)
    p.push("bob/lab", "1", image="one", task="t1")
    assert p.call("PUT", "/revisions/bob/lab", "bob", {"visibility": "private"})[0] == 200  # noqa: PLR2004
    p.push("eve/mine", "1", image="two", task="t2", user="eve")
    return p


@pytest.mark.tier1
def test_dotdot_name_cannot_grant_a_role_in_someone_elses_image(lab: _Courses) -> None:
    code, _ = lab.call("PUT", "/repo-members/eve/../bob/lab/kid", "eve", {"role": "maintainer"})
    assert code in (400, 403, 404)
    assert RepoIndex(lab.r.store.root / ".repos", "bob/lab").members == {}


@pytest.mark.tier1
def test_dotdot_name_cannot_read_a_private_image_settings(lab: _Courses) -> None:
    code, _ = lab.call("GET", "/revisions/eve/../bob/lab", "eve")
    assert code in (400, 403, 404)


@pytest.mark.tier1
def test_dotdot_name_cannot_delete_a_revision_of_someone_elses_image(lab: _Courses) -> None:
    code, _ = lab.call("DELETE", "/revisions/eve/../bob/lab/1_v1", "eve")
    assert code in (400, 403, 404)
    assert RepoIndex(lab.r.store.root / ".repos", "bob/lab").latest("1") is not None


@pytest.mark.tier1
def test_repo_index_refuses_a_traversing_name(tmp_path) -> None:
    with pytest.raises(ValueError, match="unsafe"):
        RepoIndex(tmp_path, "eve/../bob/lab")


@pytest.mark.tier1
@pytest.mark.parametrize("login", [".", "..", ".hidden", "-x"])
def test_logins_made_of_dots_are_rejected(login: str) -> None:
    with pytest.raises(BadLoginError):
        validate_login(login)


@pytest.mark.tier1
@pytest.mark.parametrize("login", ["a.b", "bob-1", "a_b", "x"])
def test_ordinary_logins_still_pass(login: str) -> None:
    validate_login(login)


@pytest.mark.tier1
def test_safe_name_is_never_a_dot_component() -> None:
    assert safe_name("..") not in (".", "..")
    assert safe_name(".") not in (".", "..")


@pytest.mark.tier1
def test_delete_user_with_a_dotted_name_keeps_the_store(tmp_path) -> None:
    root = tmp_path / "attempts"
    (root / "alice").mkdir(parents=True)
    keep = tmp_path / "users.json"
    keep.write_text("{}")
    AttemptStore(root).delete_user("..")
    assert keep.exists()
    assert (root / "alice").exists()
