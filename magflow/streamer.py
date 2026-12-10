"""Ordered multi-core record pipeline.

Records are batched before being dispatched to a pool of workers; results are
reclaimed strictly in submission order, so the event stream seen by the layout
engine is byte for byte identical to single-threaded parsing.  A bounded
in-flight window applies backpressure on ``feed`` when the producer outruns
the four workers.
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

from .grammar import process_record
from .parser import LineChunker, RecordGrouper


def _worker(batch: list[list[str]]) -> list:
    events: list = []
    for record in batch:
        events.extend(process_record(record))
    return events


class RecordStreamer:
    def __init__(self, workers: int = 4, window: int | None = None,
                 batch_size: int = 256) -> None:
        self.workers = max(1, workers)
        self.window = window or max(4, self.workers * 2)
        self.batch_size = batch_size
        self._chunker = LineChunker()
        self._grouper = RecordGrouper()
        if self.workers == 1:
            self._pool = ThreadPoolExecutor(max_workers=1)
        else:
            self._pool = ProcessPoolExecutor(max_workers=self.workers)
        self._pending: deque = deque()
        self._batch: list[list[str]] = []

    def _flush_batch(self, events: list) -> None:
        if not self._batch:
            return
        self._pending.append(self._pool.submit(_worker, self._batch))
        self._batch = []
        if len(self._pending) >= self.window:
            events.extend(self._pending.popleft().result())

    def _dispatch(self, record: list[str], events: list) -> None:
        self._batch.append(record)
        if len(self._batch) >= self.batch_size:
            self._flush_batch(events)

    def feed(self, data: bytes) -> list:
        events: list = []
        for line in self._chunker.feed(data):
            for record in self._grouper.push(line):
                self._dispatch(record, events)
        return events

    def close(self) -> list:
        events: list = []
        for line in self._chunker.close():
            for record in self._grouper.push(line):
                self._dispatch(record, events)
        for record in self._grouper.close():
            self._dispatch(record, events)
        self._flush_batch(events)
        while self._pending:
            events.extend(self._pending.popleft().result())
        self._pool.shutdown(wait=True)
        return events
