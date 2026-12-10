"""Shared drivers feeding a feed into the layout engine."""

from __future__ import annotations

from .engine import LayoutEngine
from .parser import IncrementalParser
from .streamer import RecordStreamer


def run_baseline(data: bytes) -> LayoutEngine:
    """Whole-document, single-threaded parse -- the reference run."""
    parser = IncrementalParser()
    engine = LayoutEngine()
    for event in parser.feed(data):
        engine.apply(event)
    for event in parser.close():
        engine.apply(event)
    engine.flush()
    return engine


def run_incremental(data: bytes, chunk_size: int = 1) -> LayoutEngine:
    """Byte-gap run: every chunk boundary is a possible stall point."""
    parser = IncrementalParser()
    engine = LayoutEngine()
    for offset in range(0, len(data), chunk_size):
        for event in parser.feed(data[offset:offset + chunk_size]):
            engine.apply(event)
    for event in parser.close():
        engine.apply(event)
    engine.flush()
    return engine


def run_streaming(data: bytes, workers: int = 4, chunk_size: int = 65536,
                  engine: LayoutEngine | None = None) -> LayoutEngine:
    """Multi-core ordered pipeline feeding the same engine."""
    streamer = RecordStreamer(workers=workers)
    engine = engine or LayoutEngine()
    for offset in range(0, len(data), chunk_size):
        for event in streamer.feed(data[offset:offset + chunk_size]):
            engine.apply(event)
    for event in streamer.close():
        engine.apply(event)
    engine.flush()
    return engine


def equivalence_report(reference: LayoutEngine, candidate: LayoutEngine) -> dict:
    """Figure ids and plate slots must match the one-shot baseline exactly."""
    ref_rows = reference.reference_table()
    cand_rows = candidate.reference_table()
    errors: list[str] = []
    if [(r["fig_id"], r["ref_seq"]) for r in ref_rows] != \
            [(r["fig_id"], r["ref_seq"]) for r in cand_rows]:
        errors.append("reference table figure ids/order differ")
    if [(r["width"], r["height"], r["declared"], r["truncated"])
            for r in ref_rows] != \
            [(r["width"], r["height"], r["declared"], r["truncated"])
             for r in cand_rows]:
        errors.append("reference table geometry/state differs")

    def slot_map(engine: LayoutEngine) -> dict:
        out = {}
        for page in engine.body_pages():
            for block in page.blocks:
                if block.kind == "figure":
                    out[(page.number, block.seq)] = (
                        block.fig_id, block.top, block.height, block.width)
        return out

    if slot_map(reference) != slot_map(candidate):
        errors.append("body figure slots differ")
    if reference.jump_index() != candidate.jump_index():
        errors.append("jump index differs")
    if reference.state_hash() != candidate.state_hash():
        errors.append("state hash differs")
    return {"ok": not errors, "errors": errors}
