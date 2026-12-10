import time
import unittest

from magflow.engine import LayoutEngine
from magflow.grammar import PlateInstruction
from magflow.perf import (
    LATENCY_BUDGET_MS,
    PACE,
    benchmark_latency,
    benchmark_throughput,
)
from magflow.run import run_baseline
from magflow.samplegen import build_large_sample
from magflow.streamer import RecordStreamer


class PerformanceTests(unittest.TestCase):
    def test_paced_throughput_meets_five_mib(self):
        report = benchmark_throughput(workers=4, target_bytes=4 * 1024 * 1024,
                                      paced=True)
        # input injected at 5 MiB/s; processing must consume it within budget
        self.assertEqual(report["target_rate_mib_s"], 5.0)
        self.assertEqual(report["input_rate_mib_s"], 5.0)
        self.assertTrue(report["kept_up"], report)
        self.assertGreaterEqual(report["throughput_mib_s"], 5.0, report)

    def test_unpaced_throughput_keeps_correctness(self):
        report = benchmark_throughput(workers=4, target_bytes=4 * 1024 * 1024,
                                      paced=False)
        data = build_large_sample(4 * 1024 * 1024)
        self.assertEqual(report["hash"], run_baseline(data).state_hash())

    def test_latency_budget_after_late_declaration(self):
        report = benchmark_latency(workers=4, runs=40)
        self.assertTrue(report["within_budget"], report)
        self.assertLessEqual(report["p95_ms"], LATENCY_BUDGET_MS)
        self.assertTrue(report["final_hash_matches_baseline"])
        for detail in report["details"]:
            self.assertTrue(detail["jump"].startswith("plate"))

    def test_paced_feed_does_not_overrun_budget(self):
        # feed at exactly 5 MiB/s with 1 MiB chunks; processing must keep up
        data = build_large_sample(2 * 1024 * 1024)
        streamer = RecordStreamer(workers=4)
        engine = LayoutEngine()
        chunk = 1024 * 1024
        deadline = time.perf_counter()
        consumed = 0
        for offset in range(0, len(data), chunk):
            piece = data[offset:offset + chunk]
            for event in streamer.feed(piece):
                engine.apply(event)
            consumed += len(piece)
            deadline += len(piece) / PACE
            lag = time.perf_counter() - deadline
            self.assertLess(lag, 0.25, f"pipeline fell behind by {lag:.3f}s")
            wait = deadline - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
        for event in streamer.close():
            engine.apply(event)
        engine.flush()
        self.assertEqual(engine.state_hash(), run_baseline(data).state_hash())


if __name__ == "__main__":
    unittest.main()
