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
