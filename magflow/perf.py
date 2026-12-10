"""Throughput and late-declaration latency benchmarks."""

from __future__ import annotations

import statistics
import time

from .engine import LayoutEngine
from .grammar import PlateInstruction
from .run import run_baseline, run_streaming
from .samplegen import build_large_sample
from .streamer import RecordStreamer

PACE = 5 * 1024 * 1024  # 5 MiB per second
LATENCY_BUDGET_MS = 150.0


def benchmark_throughput(workers: int = 4, target_bytes: int = 8 * 1024 * 1024,
                         paced: bool = True) -> dict:
    data = build_large_sample(target_bytes)
    start = time.perf_counter()
    total_wait = len(data) / PACE  # precise paced duration, independent of
                                   # sleep() timer granularity
    streamer = RecordStreamer(workers=workers)
    engine = LayoutEngine()
    consumed = 0
    processing_s = 0.0
    chunk = 65536
    next_deadline = start
    for offset in range(0, len(data), chunk):
        piece = data[offset:offset + chunk]
        t0 = time.perf_counter()
        for event in streamer.feed(piece):
            engine.apply(event)
        processing_s += time.perf_counter() - t0
        consumed += len(piece)
        if paced:
            next_deadline += len(piece) / PACE
            wait = next_deadline - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
    t0 = time.perf_counter()
    for event in streamer.close():
        engine.apply(event)
    engine.flush()
    processing_s += time.perf_counter() - t0
    wall = time.perf_counter() - start
    mib = consumed / (1024 * 1024)
    paced_duration = total_wait if paced else wall
    return {
        "bytes": consumed,
        "elapsed_s": round(wall, 4),
        "processing_s": round(processing_s, 4),
        "target_rate_mib_s": round(PACE / (1024 * 1024), 2),
        "input_rate_mib_s": round(mib / paced_duration, 2),
        "throughput_mib_s": round(mib / processing_s, 2),
        "paced": paced,
        "workers": workers,
        "kept_up": processing_s <= paced_duration,
        "hash": engine.state_hash(),
    }


def _split_on_last_plate(data: bytes, fig_id: str) -> tuple[bytes, bytes]:
    marker = ("@@PLATE" + "|").encode()
    fig_marker = ("@@PLATE|" + fig_id + "|").encode("utf-8")
    pos = data.find(fig_marker)
    if pos < 0:
        raise ValueError(f"plate for {fig_id} not found")
    end = data.find(b"@@ENDPLATE\n", pos)
    if end < 0:
        raise ValueError("plate block incomplete")
    end += len(b"@@ENDPLATE\n")
    return data[:pos], data[pos:end], data[end:]


def benchmark_latency(workers: int = 4, runs: int = 40) -> dict:
    data = build_large_sample(2 * 1024 * 1024)
    baseline = run_baseline(data).state_hash()
    samples_ms: list[float] = []
    details = []
    for run_index in range(runs):
        fig_id = f"FIG{1 + run_index % 24:03d}"
        head, plate_block, tail = _split_on_last_plate(data, fig_id)
        engine = run_streaming(head, workers=workers, chunk_size=65536)
        # the placeholder already exists in the body, but no plate page resolves
        assert fig_id not in _all_plate_figs(engine), "placeholder precondition"

        streamer = RecordStreamer(workers=workers)
        latched: dict = {"t0": None}

        def watch(events):
            if not events:
                return
            for event in events:
                if isinstance(event, PlateInstruction) and \
                        event.fig_id == fig_id and not event.truncated:
                    latched["t0"] = time.perf_counter()

        for offset in range(0, len(plate_block), 4096):
            events = streamer.feed(plate_block[offset:offset + 4096])
            watch(events)
            for event in events:
                engine.apply(event)
        tail_events = streamer.close()
        watch(tail_events)
        for event in tail_events:
            engine.apply(event)
        engine.flush()
        target = _jump_for_figure(engine, fig_id)
        t1 = time.perf_counter()
        if latched["t0"] is None:
            raise RuntimeError(f"{fig_id} declaration never observed")
        latency_ms = (t1 - latched["t0"]) * 1000.0
        samples_ms.append(latency_ms)
        details.append({"fig_id": fig_id, "latency_ms": round(latency_ms, 3),
                        "jump": target})

        # drain the remainder so the finished document matches the baseline
        tail_streamer = RecordStreamer(workers=workers)
        for offset in range(0, len(tail), 65536):
            for event in tail_streamer.feed(tail[offset:offset + 65536]):
                engine.apply(event)
        for event in tail_streamer.close():
            engine.apply(event)
        engine.flush()
    result = {
        "runs": runs,
        "workers": workers,
        "p50_ms": round(statistics.median(samples_ms), 3),
        "p95_ms": round(statistics.quantiles(samples_ms, n=20)[18], 3),
        "max_ms": round(max(samples_ms), 3),
        "budget_ms": LATENCY_BUDGET_MS,
        "within_budget": max(samples_ms) < LATENCY_BUDGET_MS,
        "final_hash_matches_baseline": engine.state_hash() == baseline,
        "details": details,
    }
    return result


def _page_figs(page) -> set[str]:
    return {b.fig_id for b in page.blocks if b.fig_id}


def _all_plate_figs(engine: LayoutEngine) -> set[str]:
    figs: set[str] = set()
    for page in engine.plate_pages():
        figs.update(_page_figs(page))
    return figs


def _jump_for_figure(engine: LayoutEngine, fig_id: str) -> str | None:
    plate_no = None
    for page in engine.plate_pages():
        if fig_id in _page_figs(page):
            plate_no = page.number
            break
    if plate_no is None:
        return None
    target = f"plate{plate_no}"
    for jump_target in engine.jump_index().values():
        if jump_target == target:
            return target
    return None
