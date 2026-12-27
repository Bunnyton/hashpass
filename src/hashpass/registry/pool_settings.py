"""
Pool-wide task auto-approval and web-terminal grants controlled by the pool administrator.

Off by default: every new or updated task waits for an admin's approval unless this switch or
the author's own flag (`UserStore.auto_approve`) is on.
"""
import json
from pathlib import Path

from hashpass.registry.course_people import _Files

_TERMINAL_GRANTS = "web-terminal-allowlist"


class PoolSettings:
    """Task auto-approval and the separate web-terminal allowlist next to the catalog."""

    def __init__(self, path: Path) -> None:
        """Open (creating on write) the settings file at `path`."""
        self._path = Path(path)

    def _load(self) -> dict[str, object]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @property
    def auto_approve(self) -> bool:
        """Whether every task on this pool approves itself on push."""
        return bool(self._load().get("auto_approve", False))

    def set_auto_approve(self, *, on: bool) -> None:
        """Switch pool-wide auto-approval."""
        data = self._load()
        data["auto_approve"] = on
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def terminal_grants(self) -> dict[str, str]:
        """Web-terminal grants, keyed by stable course ID or tagged task ref."""
        return _Files(self._path.parent).read(_TERMINAL_GRANTS)

    def set_terminal_grant(self, key: str, label: str | None) -> None:
        """Add one grant or revoke it atomically, retaining concurrent edits."""
        def update(grants: dict) -> None:
            if label is None:
                grants.pop(key, None)
            else:
                grants[key] = label
        _Files(self._path.parent).change(_TERMINAL_GRANTS, update)
