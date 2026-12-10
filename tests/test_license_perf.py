import time
import unittest

from magflow.licenseperf import (
    DEFAULT_CHANGES,
    DEFAULT_RECORDS,
    build_copyright_book,
    benchmark_conflict_scan,
    organize_conflicts,
    parse_book_markers,
)


class CopyrightConflictScaleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data, cls.plan = build_copyright_book(
            n=DEFAULT_RECORDS, change_count=DEFAULT_CHANGES)
        cls.markers = parse_book_markers(cls.data)

    def test_ledger_shape_is_100k_records_with_50_changes(self):
        from magflow.grammar import AuthMarker, ChangeMarker, RevokeMarker
        auth = [m for m in self.markers if isinstance(m, AuthMarker)]
        changes = [m for m in self.markers if isinstance(m, ChangeMarker)]
        revokes = [m for m in self.markers if isinstance(m, RevokeMarker)]
        # 100,000 distinct base copyright rids; extra auth lines are the
        # injected late redeliveries (10 stale versions + 8 duplicate
        # deliveries) reusing those same rids.
        self.assertEqual(len({m.rid for m in auth}), DEFAULT_RECORDS)
        self.assertEqual(
            sum(1 for m in auth if m.version == 1),
            DEFAULT_RECORDS + 8 + 10)
        self.assertEqual(len(changes), DEFAULT_CHANGES)
        self.assertEqual(len({m.cid for m in changes}), DEFAULT_CHANGES)
        self.assertGreater(len(revokes), 0)

    def test_all_conflict_items_organized_within_two_seconds_on_four_workers(self):
        report = benchmark_conflict_scan(
            n=DEFAULT_RECORDS, change_count=DEFAULT_CHANGES, workers=4)
        self.assertTrue(report["within_budget"], report)
        self.assertLess(report["elapsed_s"], 2.0, report)
        self.assertTrue(report["plan_matches"], report["counts"])
        self.assertTrue(report["all_change_declarations_found"],
                        report["missing_change_cids"])
        self.assertEqual(report["counts"]["change_declaration"], 50)
        # every injected conflict family is represented for editor review
        for code, expected in self.plan["expected_counts"].items():
            self.assertEqual(report["counts"].get(code, 0), expected, code)
        # the review list is non-empty and dominated by the 50 declarations
        self.assertGreaterEqual(report["conflict_items"], 50)

    def test_parallel_four_worker_result_matches_sequential(self):
        sequential = organize_conflicts(self.markers, workers=1)
        parallel = organize_conflicts(self.markers, workers=4)
        sig = lambda report: [
            (item.code, item.rid, item.key, item.seq, item.severity,
             item.message)
            for item in report.items]
        self.assertEqual(sig(parallel), sig(sequential))
        self.assertEqual(parallel.counts, sequential.counts)

    def test_chunked_byte_feed_yields_same_conflicts(self):
        from magflow.parser import IncrementalParser
        from magflow.grammar import LICENSE_MARKER_TYPES
        for chunk_size in (4096, 37):
            parser = IncrementalParser()
            events = []
            for offset in range(0, len(self.data), chunk_size):
                events.extend(
                    parser.feed(self.data[offset:offset + chunk_size]))
            events.extend(parser.close())
            from magflow.grammar import LICENSE_MARKER_TYPES
            markers = [e for e in events
                       if isinstance(e, LICENSE_MARKER_TYPES)]
            report = organize_conflicts(markers, workers=1)
            baseline = organize_conflicts(self.markers, workers=1)
            self.assertEqual(report.counts, baseline.counts,
                             f"chunk={chunk_size}")
            self.assertEqual(
                [i.code for i in report.items],
                [i.code for i in baseline.items], f"chunk={chunk_size}")

    def test_sequential_scan_budget_even_without_process_pool(self):
        t0 = time.perf_counter()
        report = organize_conflicts(self.markers, workers=1)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 2.0)
        self.assertEqual(report.counts["change_declaration"], 50)


if __name__ == "__main__":
    unittest.main()
