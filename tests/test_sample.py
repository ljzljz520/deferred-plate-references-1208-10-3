import unittest

from magflow.grammar import PlateInstruction
from magflow.run import (
    equivalence_report,
    run_baseline,
    run_incremental,
    run_streaming,
)
from magflow.samplegen import build_sample
from magflow.streamer import RecordStreamer
from magflow.engine import LayoutEngine
from magflow.proof import (
    build_locked_proof,
    build_revised_proof,
    compare_proofs,
    verify_proof,
)


class Sample30Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data, cls.meta = build_sample()

    def test_exactly_thirty_body_pages(self):
        engine = run_baseline(self.data)
        self.assertEqual(len(engine.body_pages()), self.meta["pages"])

    def test_every_figure_id_and_slot_matches_baseline(self):
        baseline = run_baseline(self.data)
        for chunk in (1, 2, 3, 7, 64, 4096):
            candidate = run_incremental(self.data, chunk_size=chunk)
            report = equivalence_report(baseline, candidate)
            self.assertTrue(report["ok"], f"chunk={chunk}: {report['errors']}")
        streaming = run_streaming(self.data, workers=4)
        report = equivalence_report(baseline, streaming)
        self.assertTrue(report["ok"], report["errors"])

    def test_shared_title_figures_keep_distinct_ids(self):
        engine = run_baseline(self.data)
        titles: dict[str, set[str]] = {}
        for row in engine.reference_table():
            if row["fig_id"] in self.meta["shared_title_figures"]:
                titles.setdefault(row["fig_id"], set()).add(row["caption"])
        self.assertEqual(set(titles), set(self.meta["shared_title_figures"]))
        # each id keeps its own rows; every caption starts from the shared title
        for captions in titles.values():
            self.assertTrue(
                all(c.startswith(self.meta["shared_title"]) for c in captions))

    def test_truncated_figure_placeholder_untouched(self):
        baseline = run_baseline(self.data)
        fig_id = self.meta["truncated_figure"]
        row = next(r for r in baseline.reference_table()
                   if r["fig_id"] == fig_id)
        spec = self.meta["figures"][fig_id]
        self.assertFalse(row["declared"])
        self.assertEqual((row["width"], row["height"]),
                         (spec["width"], spec["height"]))
        plate_figs = {
            b.fig_id for p in baseline.plate_pages() for b in p.blocks}
        self.assertNotIn(fig_id, plate_figs)

        # truncation at every byte offset around the unfinished block keeps
        # the placeholder identical to the one-shot baseline
        marker = ("@@PLATE|" + fig_id + "|").encode("utf-8")
        pos = self.data.find(marker)
        for delta in (0, 1, 5, 20, 40):
            cut = min(len(self.data), pos + delta)
            partial = run_baseline(self.data[:cut])
            partial_row = next(r for r in partial.reference_table()
                               if r["fig_id"] == fig_id)
            self.assertEqual(
                (partial_row["width"], partial_row["height"],
                 partial_row["caption"], partial_row["declared"]),
                (row["width"], row["height"], row["caption"], False))

    def test_locked_and_revised_proofs_on_sample(self):
        engine = run_streaming(self.data, workers=4)
        locked = build_locked_proof(engine)
        revised = build_revised_proof(engine)
        self.assertTrue(verify_proof(locked)["ok"])
        self.assertTrue(verify_proof(revised)["ok"])
        self.assertEqual(compare_proofs(locked, revised), [])
        corrected = self.meta["corrected_figure"]["fig_id"]
        self.assertIn(corrected, revised["corrected_figures"])
        affected = revised["affected_body_pages"]
        self.assertTrue(affected)
        self.assertNotIn(self.meta["lock_page"], affected)
        self.assertEqual(
            [p["number"] for p in revised["page_status"]
             if p["status"] == "locked"],
            list(range(1, self.meta["lock_page"] + 1)))

    def test_pipeline_event_order_identical_to_parser(self):
        streamer = RecordStreamer(workers=4)
        streamed = []
        for offset in range(0, len(self.data), 37):
            streamed.extend(streamer.feed(self.data[offset:offset + 37]))
        streamed.extend(streamer.close())

        from magflow.parser import IncrementalParser
        parser = IncrementalParser()
        baseline_events = parser.feed(self.data)
        baseline_events.extend(parser.close())
        self.assertEqual(streamed, baseline_events)
        self.assertFalse(any(
            isinstance(e, PlateInstruction) and e.truncated and e.fig_id
            != self.meta["truncated_figure"] for e in streamed))


if __name__ == "__main__":
    unittest.main()
