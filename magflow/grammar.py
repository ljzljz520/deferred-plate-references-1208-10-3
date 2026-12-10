"""Stream grammar for the magazine layout feed.

The wire format is UTF-8 text, LF terminated.  Inline figure references are
delimited by three-byte CJK brackets so that splitting the byte stream in the
middle of a field (the requirement's "byte gaps") leaves an unfinished record
that must not disturb an existing placeholder.

Grammar:
    普通正文行              -> text event
    @@BREAK                -> forced page break
    @@LOCK n               -> freeze the 1..n body-page prefix
    @@CORRECT FIG|w|h      -> formal size correction for a figure id
    @@PLATE FIG|w|h        -> start of a plate declaration block; body lines
                              follow, terminated by @@ENDPLATE
    正文内引用：《FIG|题签|w|h》

Copyright authorization book rides the same marker stream (one LF-terminated
directive per record, so a byte stall inside any field only retains the
unfinished line and never emits a half record):
    @@AUTH rid|issue|fig|usage|times[|version]
        版权授权记录（授权簿条目）；usage 为 COVER/INNER 或 封面/内页；
        times 为授权次数，一次性许可为 1；version 可选，默认 1。
    @@REVOKE target[|note]
        撤签标记，target 为被撤授权记录的 rid。
    @@CHANGE cid|target|issue|fig|usage|times[|version]
        改签声明，用新条款修订 target 指向的授权记录。
"""

from __future__ import annotations

from dataclasses import dataclass

REF_OPEN = "《"
REF_CLOSE = "》"
FIELD_SEP = "|"
PLATE_OPEN = "@@PLATE"
PLATE_CLOSE = "@@ENDPLATE"
DIRECTIVE_BREAK = "@@BREAK"
DIRECTIVE_LOCK = "@@LOCK"
DIRECTIVE_CORRECT = "@@CORRECT"
DIRECTIVE_AUTH = "@@AUTH"
DIRECTIVE_REVOKE = "@@REVOKE"
DIRECTIVE_CHANGE = "@@CHANGE"

USAGE_COVER = "cover"
USAGE_INNER = "inner"
USAGE_ALIASES = {
    "COVER": USAGE_COVER, "COVER ": USAGE_COVER, "C": USAGE_COVER,
    "封面": USAGE_COVER, "封": USAGE_COVER,
    "INNER": USAGE_INNER, "I": USAGE_INNER,
    "内页": USAGE_INNER, "内": USAGE_INNER,
}


def normalize_usage(token: str) -> str | None:
    """Map a wire usage field to the canonical cover/inner code."""
    value = token.strip()
    if not value:
        return None
    upper = value.upper()
    if upper in USAGE_ALIASES:
        return USAGE_ALIASES[upper]
    return USAGE_ALIASES.get(value)


def _parse_version(token: str | None, default: int = 1) -> int | None:
    if token is None or token == "":
        return default
    try:
        version = int(token)
    except ValueError:
        return None
    return version if version >= 1 else None


@dataclass(frozen=True)
class TextEvent:
    text: str


@dataclass(frozen=True)
class BreakEvent:
    pass


@dataclass(frozen=True)
class RefEvent:
    fig_id: str
    caption: str
    width: int
    height: int


@dataclass(frozen=True)
class PlateInstruction:
    fig_id: str
    width: int
    height: int
    caption: str
    truncated: bool = False


@dataclass(frozen=True)
class CorrectInstruction:
    fig_id: str
    width: int
    height: int


@dataclass(frozen=True)
class LockInstruction:
    page: int


@dataclass(frozen=True)
class AuthMarker:
    """One complete copyright authorization record (a license candidate)."""

    rid: str
    issue: str
    fig_id: str
    usage: str
    times: int
    version: int = 1


@dataclass(frozen=True)
class RevokeMarker:
    """A withdrawal marker cancelling the authorization ``target`` rid."""

    target: str
    note: str = ""


@dataclass(frozen=True)
class ChangeMarker:
    """A signed change declaration amending the record ``target`` rid."""

    cid: str
    target: str
    issue: str
    fig_id: str
    usage: str
    times: int
    version: int = 2


LICENSE_MARKER_TYPES = (AuthMarker, RevokeMarker, ChangeMarker)


def _directive_fields(line: str, directive: str) -> list[str]:
    """Split fields after ``directive``, accepting ``@@D|a|b`` and
    ``@@Da|b`` spellings (the leading separator is optional)."""
    rest = line[len(directive):].strip()
    if rest.startswith(FIELD_SEP):
        rest = rest[len(FIELD_SEP):]
    return rest.split(FIELD_SEP)


def parse_auth_line(line: str) -> AuthMarker | None:
    """Parse ``@@AUTH|rid|issue|fig|usage|times[|version]``."""
    parts = _directive_fields(line, DIRECTIVE_AUTH)
    if len(parts) not in (5, 6):
        return None
    rid, issue, fig_id, usage_token, times_token = (p.strip() for p in parts[:5])
    if not rid or not issue or not fig_id:
        return None
    usage = normalize_usage(usage_token)
    if usage is None:
        return None
    try:
        times = int(times_token)
    except ValueError:
        return None
    if times < 1:
        return None
    version = _parse_version(parts[5].strip() if len(parts) == 6 else None)
    if version is None:
        return None
    return AuthMarker(rid, issue, fig_id, usage, times, version)


def parse_revoke_line(line: str) -> RevokeMarker | None:
    """Parse ``@@REVOKE|target[|note]``."""
    parts = _directive_fields(line, DIRECTIVE_REVOKE)
    target = parts[0].strip() if parts else ""
    if not target:
        return None
    note = FIELD_SEP.join(parts[1:]).strip() if len(parts) > 1 else ""
    return RevokeMarker(target, note)


def parse_change_line(line: str) -> ChangeMarker | None:
    """Parse ``@@CHANGE|cid|target|issue|fig|usage|times[|version]``."""
    parts = _directive_fields(line, DIRECTIVE_CHANGE)
    if len(parts) not in (6, 7):
        return None
    cid, target, issue, fig_id, usage_token, times_token = (
        p.strip() for p in parts[:6])
    if not cid or not target or not issue or not fig_id:
        return None
    usage = normalize_usage(usage_token)
    if usage is None:
        return None
    try:
        times = int(times_token)
    except ValueError:
        return None
    if times < 1:
        return None
    version = _parse_version(parts[6].strip() if len(parts) == 7 else None,
                             default=2)
    if version is None:
        return None
    return ChangeMarker(cid, target, issue, fig_id, usage, times, version)


def parse_ref(fields: str) -> RefEvent | None:
    """Parse the inside of a 《...》 reference; None when the tail is missing."""
    parts = fields.split(FIELD_SEP)
    if len(parts) != 4:
        return None
    fig_id, caption, w, h = parts
    if not fig_id or not w or not h:
        return None
    try:
        return RefEvent(fig_id, caption, int(w), int(h))
    except ValueError:
        return None


def parse_content(line: str) -> list:
    """Split one body line into TextEvent/RefEvent pieces."""
    events: list = []
    pos = 0
    while True:
        start = line.find(REF_OPEN, pos)
        if start < 0:
            tail = line[pos:]
            if tail:
                events.append(TextEvent(tail))
            return events
        if start > pos:
            events.append(TextEvent(line[pos:start]))
        end = line.find(REF_CLOSE, start + len(REF_OPEN))
        if end < 0:
            # closure symbol never arrived: treat the dangling run as plain text
            events.append(TextEvent(line[start:]))
            return events
        ref = parse_ref(line[start + len(REF_OPEN):end])
        if ref is None:
            events.append(TextEvent(line[start:end + len(REF_CLOSE)]))
        else:
            events.append(ref)
        pos = end + len(REF_CLOSE)


def parse_plate_body(lines: list[str]) -> PlateInstruction | None:
    """Parse the complete @@PLATE ... @@ENDPLATE block into one instruction."""
    head = lines[0][len(PLATE_OPEN) + len(FIELD_SEP):].strip()
    parts = head.split(FIELD_SEP)
    if len(parts) != 3 or not parts[0]:
        return None
    try:
        width, height = int(parts[1]), int(parts[2])
    except ValueError:
        return None
    caption = "".join(lines[1:-1])
    return PlateInstruction(parts[0], width, height, caption)


def process_record(lines: list[str]) -> list:
    """Worker entry: turn one complete record (one or more lines) into events."""
    first = lines[0]
    if first == DIRECTIVE_BREAK:
        return [BreakEvent()]
    if first.startswith(DIRECTIVE_LOCK):
        try:
            return [LockInstruction(int(first[len(DIRECTIVE_LOCK):].strip()))]
        except ValueError:
            return []
    if first.startswith(DIRECTIVE_CORRECT):
        parts = first[len(DIRECTIVE_CORRECT):].strip().split(FIELD_SEP)
        if len(parts) != 3:
            return []
        try:
            return [CorrectInstruction(parts[0], int(parts[1]), int(parts[2]))]
        except ValueError:
            return []
    if first.startswith(DIRECTIVE_AUTH):
        marker = parse_auth_line(first)
        return [marker] if marker is not None else []
    if first.startswith(DIRECTIVE_REVOKE):
        marker = parse_revoke_line(first)
        return [marker] if marker is not None else []
    if first.startswith(DIRECTIVE_CHANGE):
        marker = parse_change_line(first)
        return [marker] if marker is not None else []
    if first.startswith(PLATE_OPEN):
        if lines[-1] != PLATE_CLOSE:
            # block terminated without its closing marker: tail never arrived
            parts = first[len(PLATE_OPEN) + len(FIELD_SEP):].strip().split(FIELD_SEP)
            fig_id = parts[0] if parts and parts[0] else "?"
            try:
                w = int(parts[1])
            except (IndexError, ValueError):
                w = 0
            try:
                h = int(parts[2])
            except (IndexError, ValueError):
                h = 0
            return [PlateInstruction(fig_id, w, h, "".join(lines[1:]),
                                     truncated=True)]
        plate = parse_plate_body(lines)
        return [plate] if plate is not None else []
    return parse_content(first)
