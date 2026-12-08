"""С1: no code path may skip TLS verification (curl -k, HASHPASS_TLS_INSECURE, unverified contexts)."""
import re
from pathlib import Path

import pytest

_SRC = Path(__file__).parent.parent / "src" / "hashpass"
_BYPASS = re.compile(r"-[a-zA-Z]*k[a-zA-Z]*\b.*https?://|fsSLk|--insecure|TLS_INSECURE|_create_unverified_context")


@pytest.mark.tier1
def test_sources_have_no_tls_bypass():
    hits = [f"{p.relative_to(_SRC)}:{n}: {line.strip()}"
            for p in _SRC.rglob("*")
            if p.suffix in {".py", ".j2", ".sh", ".html"} and p.is_file()
            for n, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1)
            if _BYPASS.search(line)]
    assert not hits, "\n".join(hits)
