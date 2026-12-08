import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hashpass.registry.passwords import (
    UserStore,
    WeakPasswordError,
    hash_password,
    validate_password,
    verify_password,
)

_RECORD_FIELDS = 4


@pytest.mark.tier1
def test_password_policy_accepts_a_strong_password():
    validate_password("pass123!")   # length 8, letter + digit + special -> no raise


@pytest.mark.tier1
@pytest.mark.parametrize(("password", "reason"), [
    ("aB3!", "короче"),          # too short
    ("12345678!", "букв"),       # no letter
    ("password!", "цифр"),       # no digit
    ("password1", "спецсимвол"),  # no special character
])
def test_password_policy_rejects_weak_passwords(password, reason):
    with pytest.raises(WeakPasswordError, match=reason):
        validate_password(password)


@pytest.mark.tier1
def test_hash_and_verify_roundtrip():
    record = hash_password("hunter2")
    assert record.startswith("pbkdf2_sha256$600000$")
    assert len(record.split("$")) == _RECORD_FIELDS
    assert verify_password("hunter2", record) is True
    assert verify_password("wrong", record) is False


@pytest.mark.tier1
def test_verify_rejects_malformed_record():
    assert verify_password("x", "garbage") is False
    assert verify_password("x", "md5$1$aa$bb") is False


@pytest.mark.tier1
def test_has_reports_registration(tmp_path):
    # `has` drives auto-register-on-first-login: unknown users are added, known ones kept.
    store = UserStore(tmp_path / "users.json")
    assert store.has("dev") is False
    store.add("dev", "pw")
    assert store.has("dev") is True


@pytest.mark.tier1
def test_hash_uses_random_salt():
    assert hash_password("hunter2") != hash_password("hunter2")


@pytest.mark.tier1
def test_hash_is_deterministic_with_fixed_salt():
    a = hash_password("pw", iterations=1000, salt=b"0123456789abcdef")
    b = hash_password("pw", iterations=1000, salt=b"0123456789abcdef")
    assert a == b
    assert verify_password("pw", a) is True


@pytest.mark.tier1
def test_user_store_add_verify_persist_replace(tmp_path):
    path = tmp_path / "users.json"
    store = UserStore(path)
    store.add("alice", "s3cr3t")
    assert store.verify("alice", "s3cr3t") is True
    assert store.verify("alice", "nope") is False
    assert store.verify("bob", "whatever") is False
    assert UserStore(path).verify("alice", "s3cr3t") is True  # persisted
    store.add("alice", "rotated")
    assert UserStore(path).verify("alice", "rotated") is True
    assert UserStore(path).verify("alice", "s3cr3t") is False


def test_user_store_replaces_with_private_complete_json(tmp_path, monkeypatch):
    path = tmp_path / "users.json"
    original_replace = os.replace
    observed = []

    def checked_replace(source, destination) -> None:
        source = Path(source)
        observed.append((stat.S_IMODE(source.stat().st_mode), json.loads(source.read_text())))
        original_replace(source, destination)

    monkeypatch.setattr(os, "replace", checked_replace)
    UserStore(path).add("alice", "s3cr3t!!")
    assert observed and observed[0][0] == stat.S_IRUSR | stat.S_IWUSR
    assert "alice" in observed[0][1]
    assert stat.S_IMODE(path.stat().st_mode) == stat.S_IRUSR | stat.S_IWUSR


@pytest.mark.tier1
def test_concurrent_registration_keeps_both_users(tmp_path):
    """Two simultaneous registrations must not silently drop one user."""
    path = tmp_path / "users.json"
    store = UserStore(path)

    def register(name: str) -> None:
        store.add(name, "P@ss1234")

    with ThreadPoolExecutor(max_workers=2) as ex:
        list(ex.map(register, ["alice", "bob"]))

    assert store.has("alice") and store.has("bob")
