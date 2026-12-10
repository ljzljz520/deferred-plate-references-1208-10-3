"""Command line entry points."""

from __future__ import annotations

import argparse
import json
import os
import sys

from .perf import benchmark_latency, benchmark_throughput
from .licenseperf import (
    benchmark_conflict_scan,
    organize_conflicts,
    write_license_sample,
)
from .licensing import (
    CopyrightDesk,
    LicenseError,
    caption_index_from_events,
)
from .proof import (
    build_locked_proof,
    build_revised_proof,
    compare_proofs,
    verify_proof,
)
from .run import equivalence_report, run_baseline, run_incremental, run_streaming
from .samplegen import write_sample


def _load(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def _dump_json(payload, path: str | None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    if path:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
    else:
        print(text)


def cmd_sample(args) -> int:
    feed_path, meta_path = write_sample(args.directory)
    print(json.dumps({"feed": feed_path, "metadata": meta_path},
                     ensure_ascii=False))
    return 0


def _snapshot(engine) -> dict:
    return {
        "hash": engine.state_hash(),
        "body_pages": len(engine.body_pages()),
        "plate_pages": len(engine.plate_pages()),
        "locked_pages": engine.locked_pages,
        "references": engine.reference_table(),
        "jumps": engine.jump_index(),
    }


def cmd_parse(args) -> int:
    data = _load(args.feed)
    if args.mode == "baseline":
        engine = run_baseline(data)
    elif args.mode == "incremental":
        engine = run_incremental(data, chunk_size=args.chunk)
    else:
        engine = run_streaming(data, workers=args.workers,
                               chunk_size=args.chunk)
        reference = run_baseline(data)
        report = equivalence_report(reference, engine)
        if not report["ok"]:
            print(json.dumps(report, ensure_ascii=False), file=sys.stderr)
            return 2
    _dump_json(_snapshot(engine), args.out)
    return 0


def cmd_verify(args) -> int:
    data = _load(args.feed)
    reference = run_baseline(data)
    results = {}
    for chunk in args.chunks:
        candidate = run_incremental(data, chunk_size=chunk)
        results[f"chunk_{chunk}"] = equivalence_report(reference, candidate)
    candidate = run_streaming(data, workers=args.workers)
    results[f"streaming_{args.workers}w"] = equivalence_report(
        reference, candidate)
    ok = all(item["ok"] for item in results.values())
    _dump_json({"ok": ok, "baseline_hash": reference.state_hash(),
                "runs": results}, args.out)
    return 0 if ok else 2


def cmd_proof(args) -> int:
    data = _load(args.feed)
    engine = run_streaming(data, workers=args.workers)
    locked = build_locked_proof(engine)
    revised = build_revised_proof(engine)
    cross_errors = compare_proofs(locked, revised)
    payload = {
        "locked": locked,
        "revised": revised,
        "verification": {
            "locked": verify_proof(locked),
            "revised": verify_proof(revised),
            "cross_check_errors": cross_errors,
        },
    }
    payload["verification"]["ok"] = (
        payload["verification"]["locked"]["ok"]
        and payload["verification"]["revised"]["ok"]
        and not cross_errors)
    _dump_json(payload, args.out)
    return 0 if payload["verification"]["ok"] else 2


def cmd_check_proof(args) -> int:
    with open(args.proof, encoding="utf-8") as handle:
        payload = json.load(handle)
    report = verify_proof(payload)
    _dump_json(report, args.out)
    return 0 if report["ok"] else 2


def cmd_perf(args) -> int:
    report = {
        "throughput_paced": benchmark_throughput(
            workers=args.workers, paced=True),
        "throughput_unpaced": benchmark_throughput(
            workers=args.workers, paced=False),
        "latency": benchmark_latency(workers=args.workers, runs=args.runs),
    }
    report["meets_requirements"] = (
        report["throughput_paced"]["target_rate_mib_s"] >= 5.0
        and report["throughput_paced"]["kept_up"]
        and report["throughput_paced"]["throughput_mib_s"] >= 5.0
        and report["latency"]["within_budget"]
        and report["latency"]["final_hash_matches_baseline"])
    _dump_json(report, args.out)
    return 0 if report["meets_requirements"] else 2


def _parse_license_feed(path: str):
    data = _load(path)
    from .parser import IncrementalParser
    parser = IncrementalParser()
    events = parser.feed(data)
    events.extend(parser.close())
    from .grammar import LICENSE_MARKER_TYPES
    markers = [event for event in events
               if isinstance(event, LICENSE_MARKER_TYPES)]
    captions = caption_index_from_events(events)
    return data, events, markers, captions


def _load_desk_state(desk: CopyrightDesk, state_path: str | None) -> None:
    if not state_path or not os.path.exists(state_path):
        return
    try:
        with open(state_path, encoding="utf-8") as handle:
            desk.load_state(json.load(handle))
    except (OSError, json.JSONDecodeError, LicenseError) as exc:
        raise LicenseError(f"状态文件无法读取 {state_path}: {exc}") from exc


def _save_desk_state(desk: CopyrightDesk, state_path: str | None) -> None:
    if not state_path:
        return
    payload = json.dumps(desk.export_state(), ensure_ascii=False, indent=2,
                         sort_keys=True)
    directory = os.path.dirname(os.path.abspath(state_path))
    os.makedirs(directory, exist_ok=True)
    tmp_path = f"{state_path}.tmp-{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        handle.write(payload)
    os.replace(tmp_path, state_path)


def _license_error(exc: Exception, args, code: int = 3) -> int:
    payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    _dump_json(payload, getattr(args, "out", None))
    return code


def cmd_license_scan(args) -> int:
    _, _, markers, captions = _parse_license_feed(args.feed)
    desk = CopyrightDesk(caption_index=captions)
    desk.ingest_all(markers)
    snapshot = desk.snapshot()
    snapshot["marker_counts"] = {
        "auth": sum(1 for m in markers if type(m).__name__ == "AuthMarker"),
        "revoke": sum(1 for m in markers
                      if type(m).__name__ == "RevokeMarker"),
        "change": sum(1 for m in markers
                      if type(m).__name__ == "ChangeMarker"),
    }
    snapshot["caption_index"] = captions
    _dump_json(snapshot, args.out)
    return 0


def cmd_license_issue(args) -> int:
    _, _, markers, captions = _parse_license_feed(args.feed)
    desk = CopyrightDesk(caption_index=captions, editor=args.editor)
    desk.ingest_all(markers)
    try:
        _load_desk_state(desk, args.state)
        license_obj = desk.confirm_issue(
            args.rid, editor=args.editor,
            confirmed=(args.issue, args.fig, args.usage))
        _save_desk_state(desk, args.state)
    except LicenseError as exc:
        return _license_error(exc, args)
    payload = {
        "ok": True,
        "license": license_obj.__dict__,
        "issuance_events": [e.__dict__ for e in desk.issuance_events],
        "pending_count": len(desk.actionable_rows()),
    }
    _dump_json(payload, args.out)
    return 0


def cmd_license_return(args) -> int:
    _, _, markers, captions = _parse_license_feed(args.feed)
    desk = CopyrightDesk(caption_index=captions, editor=args.editor)
    desk.ingest_all(markers)
    try:
        _load_desk_state(desk, args.state)
        decision = desk.return_record(args.rid, editor=args.editor,
                                      reason=args.reason or "")
        _save_desk_state(desk, args.state)
    except LicenseError as exc:
        return _license_error(exc, args)
    _dump_json({"ok": True, "return_decision": decision.__dict__}, args.out)
    return 0


def cmd_license_use(args) -> int:
    desk = CopyrightDesk(editor=args.editor)
    try:
        _load_desk_state(desk, args.state)
        receipt = desk.redeem(args.license, args.issue, args.usage)
        _save_desk_state(desk, args.state)
    except LicenseError as exc:
        return _license_error(exc, args)
    license_obj = desk.licenses[args.license]
    _dump_json({
        "ok": True,
        "receipt": receipt.__dict__,
        "license": {"license_id": license_obj.license_id,
                    "used": license_obj.used,
                    "quota": license_obj.quota,
                    "remaining": license_obj.remaining,
                    "status": license_obj.status},
    }, args.out)
    return 0


def cmd_license_conflicts(args) -> int:
    _, _, markers, _ = _parse_license_feed(args.feed)
    report = organize_conflicts(markers, workers=args.workers)
    payload = report.to_dict()
    payload["workers"] = args.workers
    payload["markers"] = len(markers)
    _dump_json(payload, args.out)
    if args.fail_on_blocking and report.severity_counts.get("blocking", 0):
        return 2
    return 0


def cmd_license_perf(args) -> int:
    report = benchmark_conflict_scan(
        n=args.records, change_count=args.changes, workers=args.workers)
    _dump_json(report, args.out)
    return 0 if report["within_budget"] and report["plan_matches"] \
        and report["all_change_declarations_found"] else 2


def cmd_license_sample(args) -> int:
    feed_path, meta_path = write_license_sample(args.directory)
    print(json.dumps({"feed": feed_path, "metadata": meta_path},
                     ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="magflow")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("sample", help="write the 30-page sample feed")
    p.add_argument("directory")
    p.set_defaults(func=cmd_sample)

    p = sub.add_parser("parse", help="parse a feed and dump the snapshot")
    p.add_argument("feed")
    p.add_argument("--mode", choices=["baseline", "incremental", "streaming"],
                   default="streaming")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--chunk", type=int, default=1)
    p.add_argument("--out")
    p.set_defaults(func=cmd_parse)

    p = sub.add_parser("verify", help="equivalence across byte-gap runs")
    p.add_argument("feed")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--chunks", type=int, nargs="+", default=[1, 7, 64, 4096])
    p.add_argument("--out")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("proof", help="build locked and revised proofs")
    p.add_argument("feed")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--out")
    p.set_defaults(func=cmd_proof)

    p = sub.add_parser("check-proof", help="re-verify an exported proof file")
    p.add_argument("proof")
    p.add_argument("--out")
    p.set_defaults(func=cmd_check_proof)

    p = sub.add_parser("perf", help="throughput and latency benchmarks")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--runs", type=int, default=40)
    p.add_argument("--out")
    p.set_defaults(func=cmd_perf)

    p = sub.add_parser("license-sample",
                       help="write a small authorization ledger sample")
    p.add_argument("directory")
    p.set_defaults(func=cmd_license_sample)

    p = sub.add_parser("license-scan",
                       help="parse license markers and list pending reviews")
    p.add_argument("feed")
    p.add_argument("--out")
    p.set_defaults(func=cmd_license_scan)

    p = sub.add_parser("license-issue",
                       help="editor confirms image/issue/placement and signs")
    p.add_argument("feed")
    p.add_argument("--rid", required=True)
    p.add_argument("--issue", required=True)
    p.add_argument("--fig", required=True)
    p.add_argument("--usage", required=True,
                   help="cover / inner or 封面 / 内页")
    p.add_argument("--editor", default="copyright-editor")
    p.add_argument("--state", help="JSON workspace state for decisions")
    p.add_argument("--out")
    p.set_defaults(func=cmd_license_issue)

    p = sub.add_parser("license-return",
                       help="sign a return decision for a pending record")
    p.add_argument("feed")
    p.add_argument("--rid", required=True)
    p.add_argument("--reason", default="")
    p.add_argument("--editor", default="copyright-editor")
    p.add_argument("--state")
    p.add_argument("--out")
    p.set_defaults(func=cmd_license_return)

    p = sub.add_parser("license-use",
                       help="redeem a signed license for one issue/placement")
    p.add_argument("--state", required=True)
    p.add_argument("--license", required=True)
    p.add_argument("--issue", required=True)
    p.add_argument("--usage", required=True)
    p.add_argument("--editor", default="copyright-editor")
    p.add_argument("--out")
    p.set_defaults(func=cmd_license_use)

    p = sub.add_parser("license-conflicts",
                       help="organize all conflict items from a ledger feed")
    p.add_argument("feed")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--fail-on-blocking", action="store_true")
    p.add_argument("--out")
    p.set_defaults(func=cmd_license_conflicts)

    p = sub.add_parser("license-perf",
                       help="100k records + 50 changes conflict scan SLO")
    p.add_argument("--records", type=int, default=100_000)
    p.add_argument("--changes", type=int, default=50)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--out")
    p.set_defaults(func=cmd_license_perf)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)
