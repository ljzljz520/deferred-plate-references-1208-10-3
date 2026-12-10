"""Scale harness for the copyright conflict review.

Generates a deterministic authorization book with 100,000 copyright records
and exactly 50 interspersed change declarations (plus the revocation and
late-redelivery edge cases the desk must survive), then organizes every
conflict item with a four-worker hash-sharded reduction.  The acceptance
budget is 2 seconds on a four-core environment (see
:func:`benchmark_conflict_scan`).
"""

from __future__ import annotations

import json
import os
import time
import zlib
from concurrent.futures import ProcessPoolExecutor

from .grammar import (
    DIRECTIVE_AUTH,
    DIRECTIVE_CHANGE,
    DIRECTIVE_REVOKE,
    FIELD_SEP,
)
from .licensing import (
    CONFLICT_BUDGET_S,
    ConflictReport,
    merge_reports,
    reduce_bundle,
)
from .parser import IncrementalParser

DEFAULT_RECORDS = 100_000
DEFAULT_CHANGES = 50
WORKERS = 4


def _auth_line(rid: str, issue: str, fig_id: str, usage: str,
               times: int, version: int = 1) -> str:
    return FIELD_SEP.join((DIRECTIVE_AUTH, rid, issue, fig_id, usage,
                           str(times), str(version)))


def _change_line(cid: str, target: str, issue: str, fig_id: str,
                 usage: str, times: int, version: int = 2) -> str:
    return FIELD_SEP.join((DIRECTIVE_CHANGE, cid, target, issue, fig_id,
                           usage, str(times), str(version)))


def _revoke_line(target: str, note: str = "") -> str:
    return DIRECTIVE_REVOKE + FIELD_SEP + target + (
        FIELD_SEP + note if note else "")


def row_terms(index: int) -> tuple[str, str, str, int, str]:
    """Canonical terms of base copyright record ``index`` (unique figure)."""
    issue = f"IS{100 + (index % 24):03d}"
    fig_id = f"FIG{index + 1:06d}"
    usage = "COVER" if index % 3 == 0 else "INNER"
    times = 2 if index % 17 == 0 else 1
    rid = f"CR{index:06d}"
    return issue, fig_id, usage, times, rid


def special_positions(n: int, change_count: int) -> list[int]:
    """Evenly spaced, distinct positions for the change declarations."""
    if change_count <= 0:
        return []
    return [min(n - 1, int((i + 0.5) * n / change_count))
            for i in range(change_count)]


def _stride_indices(n: int, count: int) -> list[int]:
    return [min(n - 1, int((k + 1) * n / (count + 1))) for k in range(count)]


def build_copyright_book(n: int = DEFAULT_RECORDS,
                         change_count: int = DEFAULT_CHANGES,
                         seed: int = 20261210) -> tuple[bytes, dict]:
    """Build the ledger bytes and the deterministic conflict plan."""
    positions = special_positions(n, change_count)
    special = {index: i for i, index in enumerate(positions)}
    reserved = set(positions)
    normal_revokes = [idx for idx in _stride_indices(n, 12)
                      if idx not in reserved]
    for idx in normal_revokes:
        reserved.add(idx)
    redelivery_indices = [idx for idx in _stride_indices(n, 8)
                         if idx not in reserved]
    for idx in redelivery_indices:
        reserved.add(idx)

    expected: dict[str, int] = {"change_declaration": change_count}
    change_cids: list[str] = [f"CHG{i:04d}" for i in range(change_count)]
    change_plan: list[dict] = []
    lines: list[str] = []

    def bump(code: str, count: int = 1) -> None:
        expected[code] = expected.get(code, 0) + count

    normal_revoke_set = set(normal_revokes)
    redelivery_set = set(redelivery_indices)

    for i in range(n):
        issue, fig_id, usage, times, rid = row_terms(i)
        lines.append(_auth_line(rid, issue, fig_id, usage, times))

        if i in normal_revoke_set:
            lines.append(_revoke_line(rid, "例行撤签"))
            bump("revocation_record")

        if i in special:
            ci = special[i]
            cid = f"CHG{ci:04d}"
            category = ci % 5
            entry = {"cid": cid, "index": i, "rid": rid, "category": category}

            if category == 0:
                # clean amendment: flip placement / count, unique figure key
                new_usage = "INNER" if usage == "COVER" else "COVER"
                new_times = 2 if times == 1 else 1
                lines.append(_change_line(
                    cid, rid, issue, fig_id, new_usage, new_times))
                entry.update(new_usage=new_usage, new_times=new_times)

            elif category == 1:
                # amendment lands on another live record's business key
                j = (i + 1) % n
                j_issue, j_fig, j_usage, _, j_rid = row_terms(j)
                lines.append(_change_line(
                    cid, rid, j_issue, j_fig, j_usage, 1))
                bump("business_key_collision")
                entry.update(collides_with=j_rid,
                             key=f"{j_issue}|{j_fig}|{j_usage}")

            elif category == 2:
                # revocation lands first, then the change: ordering conflict
                lines.append(_revoke_line(rid, "撤签后又改签"))
                lines.append(_change_line(cid, rid, issue, fig_id, usage,
                                          times))
                bump("change_after_revoke")
                bump("revocation_record")
                entry.update(order="revoke_then_change")

            elif category == 3:
                # change declaration points at a rid that never existed
                ghost = f"GHOST-CHG-{ci:04d}"
                lines.append(_change_line(
                    cid, ghost, "IS200", f"FIGG{ci:05d}", "COVER", 1))
                bump("change_without_record")
                entry.update(target=ghost)

            else:
                # change advances the record version; an old v1 grant then
                # loops in late and must be reported stale, not regress terms
                lines.append(_change_line(cid, rid, issue, fig_id, usage,
                                          times, version=2))
                lines.append(_auth_line(rid, issue, fig_id, usage, times,
                                       version=1))
                bump("stale_version")
                entry.update(order="change_then_old_grant")

            change_plan.append(entry)

    for ghost in ("GHOST-REV-01", "GHOST-REV-02"):
        lines.append(_revoke_line(ghost, "无主撤签"))
        bump("revoke_without_record", 1)

    for i in redelivery_set:
        issue, fig_id, usage, times, rid = row_terms(i)
        lines.append(_auth_line(rid, issue, fig_id, usage, times, version=1))
        bump("duplicate_delivery")

    data = ("\n".join(lines) + "\n").encode("utf-8")
    plan = {
        "seed": seed,
        "records": n,
        "changes": change_count,
        "change_cids": change_cids,
        "change_plan": change_plan,
        "expected_counts": expected,
        "special_positions": positions,
        "normal_revokes": normal_revokes,
        "orphan_revokes": ["GHOST-REV-01", "GHOST-REV-02"],
        "redelivery_indices": redelivery_indices,
        "bytes": len(data),
    }
    return data, plan


def shard_index(rid: str, workers: int) -> int:
    return zlib.crc32(rid.encode("utf-8")) % workers


def _reduce_shard(bundle: list[tuple[int, object]]) -> ConflictReport:
    return reduce_bundle(bundle)


def organize_conflicts(markers: list, workers: int = WORKERS) -> ConflictReport:
    """Partition markers by rid hash, reduce shards in parallel, merge."""
    workers = max(1, workers)
    shards: list[list[tuple[int, object]]] = [[] for _ in range(workers)]
    for seq, marker in enumerate(markers):
        rid = getattr(marker, "rid", None) or marker.target
        shards[shard_index(rid, workers)].append((seq, marker))

    if workers == 1:
        reports = [_reduce_shard(bundle) for bundle in shards if bundle]
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            reports = list(pool.map(_reduce_shard,
                                    [bundle for bundle in shards if bundle]))
    return merge_reports(reports)


def parse_book_markers(data: bytes) -> list:
    parser = IncrementalParser()
    events = parser.feed(data)
    events.extend(parser.close())
    from .grammar import LICENSE_MARKER_TYPES
    return [event for event in events
            if isinstance(event, LICENSE_MARKER_TYPES)]


def benchmark_conflict_scan(n: int = DEFAULT_RECORDS,
                            change_count: int = DEFAULT_CHANGES,
                            workers: int = WORKERS) -> dict:
    """Generate, parse and organize the ledger; report the 2s SLO."""
    data, plan = build_copyright_book(n, change_count)

    t0 = time.perf_counter()
    markers = parse_book_markers(data)
    t_parsed = time.perf_counter()
    report = organize_conflicts(markers, workers=workers)
    t_done = time.perf_counter()

    parse_s = t_parsed - t0
    scan_s = t_done - t_parsed
    elapsed_s = t_done - t0
    actual_counts = report.counts
    expected = plan["expected_counts"]
    plan_matches = all(actual_counts.get(code, 0) == count
                      for code, count in expected.items())
    change_items = report.by_code("change_declaration")
    change_cids_seen = {
        item.message.split("改签声明 ", 1)[1].split(" ", 1)[0]
        for item in change_items}
    expected_cids = set(plan["change_cids"])

    return {
        "records": n,
        "changes": change_count,
        "markers": len(markers),
        "bytes": len(data),
        "workers": workers,
        "parse_s": round(parse_s, 4),
        "scan_s": round(scan_s, 4),
        "elapsed_s": round(elapsed_s, 4),
        "budget_s": CONFLICT_BUDGET_S,
        "within_budget": elapsed_s < CONFLICT_BUDGET_S,
        "conflict_items": len(report.items),
        "counts": actual_counts,
        "severity_counts": report.severity_counts,
        "expected_counts": expected,
        "plan_matches": plan_matches,
        "all_change_declarations_found": expected_cids <= change_cids_seen,
        "missing_change_cids": sorted(expected_cids - change_cids_seen),
    }


def write_license_sample(directory: str) -> tuple[str, str]:
    os.makedirs(directory, exist_ok=True)
    data, plan = build_copyright_book(n=240, change_count=6)
    feed_path = os.path.join(directory, "license_book.utf8")
    meta_path = os.path.join(directory, "license_book.meta.json")
    with open(feed_path, "wb") as handle:
        handle.write(data)
    with open(meta_path, "w", encoding="utf-8") as handle:
        json.dump(plan, handle, ensure_ascii=False, indent=2, sort_keys=True)
    return feed_path, meta_path
