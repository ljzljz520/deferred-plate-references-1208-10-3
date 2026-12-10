"""Command line entry points."""

from __future__ import annotations

import argparse
import json
import sys

from .perf import benchmark_latency, benchmark_throughput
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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)
