"""
A tiny Markdown -> ANSI renderer for terminal narrative (`read <file>`).

Deliberately small: headings, bold/italic, inline code, fenced code blocks, bullet and
numbered lists, and block quotes. A line on its own that is exactly `---` is NOT rendered
here -- it is a PAGE BREAK consumed by the pager before this runs.
"""
import re

_BOLD = "\x1b[1m"
_DIM = "\x1b[2m"
_ITAL = "\x1b[3m"
_UNDER = "\x1b[4m"
_CYAN = "\x1b[36m"
_GREEN = "\x1b[32m"
_YELLOW = "\x1b[33m"
_RESET = "\x1b[0m"
HEADING_STYLES = (_CYAN + _BOLD + _UNDER, _GREEN + _BOLD + _UNDER)
_H2 = 2   # heading level at/above which the brighter colour is used

_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_ITAL_RE = re.compile(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)")
_CODE_RE = re.compile(r"`([^`]+)`")
# `==found==` in a code line: what grep found in an example, painted as grep paints it
# (GREP_COLORS ms=01;31) -- the regex briefs show their examples' output like the console does.
_MATCH_RE = re.compile(r"==([^=\n]+?)==")
_MATCH = "\x1b[01;31m"


def _inline(text: str) -> str:
    """Apply inline markup: **bold**, *italic*, `code`."""
    text = _BOLD_RE.sub(_BOLD + r"\1" + _RESET, text)
    text = _ITAL_RE.sub(_ITAL + r"\1" + _RESET, text)
    return _CODE_RE.sub(_YELLOW + r"\1" + _RESET, text)


def _code(line: str) -> str:
    """Render a code line: dim, every `==match==` red, then dim again."""
    return _DIM + _MATCH_RE.sub(_RESET + _MATCH + r"\1" + _RESET + _DIM, line) + _RESET


def render_markdown(text: str) -> str:
    """Render a Markdown string to ANSI-styled terminal text."""
    out: list[str] = []
    in_code = False
    for raw in text.splitlines():
        line = raw.rstrip("\n")
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            out.append(_code("    " + line))
            continue
        # A 4-space (or tab) indented line after a blank line is a code block, as in every brief:
        # it is shown as typed -- `-iname "abc*"` lost its stars to italics (find, 2026-10-13).
        if re.match(r"^(?: {4}|\t)", line) and (not out or out[-1] == "" or out[-1].startswith(_DIM)):
            out.append(_code(line))
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading:
            level = len(heading.group(1))
            style = HEADING_STYLES[0] if level <= _H2 else HEADING_STYLES[1]
            out.append(style + heading.group(2).strip() + _RESET)
            continue
        bullet = re.match(r"^(\s*)[-*]\s+(.*)$", line)
        if bullet:
            out.append(f"{bullet.group(1)}{_GREEN}•{_RESET} {_inline(bullet.group(2))}")
            continue
        numbered = re.match(r"^(\s*)(\d+)\.\s+(.*)$", line)
        if numbered:
            out.append(f"{numbered.group(1)}{_GREEN}{numbered.group(2)}.{_RESET} "
                       f"{_inline(numbered.group(3))}")
            continue
        quote = re.match(r"^>\s?(.*)$", line)
        if quote:
            out.append(f"{_DIM}│ {_inline(quote.group(1))}{_RESET}")
            continue
        out.append(_inline(line))
    return "\n".join(out)
