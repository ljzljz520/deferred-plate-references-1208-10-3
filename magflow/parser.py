"""Incremental byte-stream parser.

Bytes may arrive one at a time.  A complete UTF-8 line always ends on an LF
byte that cannot occur inside a multibyte sequence, so lines are decoded
independently; the undecodable tail of a stream is reported as a truncated
text record rather than corrupting prior state.
"""

from __future__ import annotations

from .grammar import PLATE_CLOSE, PLATE_OPEN, process_record


class LineChunker:
    """Cursor-based splitter: whole lines are sliced without recopying any
    retained tail; only a line spanning two feeds requires a concatenation."""

    def __init__(self) -> None:
        self._buf = b""

    def feed(self, data: bytes) -> list[str]:
        if self._buf:
            data = self._buf + data
            self._buf = b""
        lines: list[str] = []
        start = 0
        while True:
            nl = data.find(b"\n", start)
            if nl < 0:
                self._buf = data[start:]
                break
            lines.append(data[start:nl].decode("utf-8"))
            start = nl + 1
        return lines

    def close(self) -> list[str]:
        if not self._buf:
            return []
        tail = self._buf.decode("utf-8", errors="replace")
        self._buf = b""
        return [tail]


class RecordGrouper:
    """Group decoded lines into records (one or more lines) for dispatch."""

    def __init__(self) -> None:
        self._plate: list[str] | None = None

    def push(self, line: str) -> list[list[str]]:
        records: list[list[str]] = []
        if self._plate is not None:
            if line == PLATE_CLOSE:
                self._plate.append(PLATE_CLOSE)
                records.append(self._plate)
                self._plate = None
                return records
            if line.startswith("@@"):
                # a directive terminates an unterminated plate block:
                # its tail never arrived
                records.append(self._plate)
                self._plate = None
                # fall through and process the new directive below
            else:
                self._plate.append(line)
                return records
        if line.startswith(PLATE_OPEN):
            self._plate = [line]
            return records
        records.append([line])
        return records

    def close(self) -> list[list[str]]:
        if self._plate is None:
            return []
        pending = self._plate
        self._plate = None
        return [pending]


class IncrementalParser:
    """Single-threaded baseline parser: bytes in, events out."""

    def __init__(self) -> None:
        self._chunker = LineChunker()
        self._grouper = RecordGrouper()

    def feed(self, data: bytes) -> list:
        events: list = []
        for line in self._chunker.feed(data):
            for record in self._grouper.push(line):
                events.extend(process_record(record))
        return events

    def close(self) -> list:
        events: list = []
        for line in self._chunker.close():
            for record in self._grouper.push(line):
                events.extend(process_record(record))
        for record in self._grouper.close():
            events.extend(process_record(record))
        return events
