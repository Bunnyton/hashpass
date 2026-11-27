"""Architecture selection for native runs and isolated per-platform build targets."""
import platform
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

SUPPORTED_ARCHES = ("amd64", "arm64")
_target: ContextVar[str | None] = ContextVar("hashpass_target_arch", default=None)


def normalize_arch(machine: str) -> str:
    names = {"amd64": "amd64", "x86_64": "amd64", "arm64": "arm64", "aarch64": "arm64"}
    try:
        return names[machine.lower()]
    except KeyError as exc:
        msg = f"неподдерживаемая архитектура: {machine}"
        raise ValueError(msg) from exc


def native_arch() -> str:
    return normalize_arch(platform.machine())


def current_arch() -> str:
    return _target.get() or native_arch()


@contextmanager
def target_arch(architecture: str) -> Iterator[None]:
    token = _target.set(normalize_arch(architecture))
    try:
        yield
    finally:
        _target.reset(token)
