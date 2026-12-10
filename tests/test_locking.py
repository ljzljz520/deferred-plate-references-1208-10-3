import copy
import unittest

from magflow.engine import LayoutEngine
from magflow.grammar import (
    BreakEvent,
    CorrectInstruction,
    LockInstruction,
    PlateInstruction,
    RefEvent,
    TextEvent,
)
from magflow.proof import (
    build_locked_proof,
    build_revised_proof,
    compare_proofs,
    verify_proof,
)


def build_locked_document():
    """Five body pages; FIG007 sits after the lock boundary."""
    engine = LayoutEngine()
    engine.apply(RefEvent("FIG001", "甲", 200, 120))
    for _ in range(4):
        engine.apply(BreakEvent())
    engine.apply(TextEvent("第五頁正文"))
    engine.apply(RefEvent("FIG005", "戊", 160, 100))
    engine.apply(BreakEvent())
    engine.apply(TextEvent("第六頁正文"))
    engine.apply(RefEvent("FIG007", "庚", 180, 120))
    for fig_id, w, h in (("FIG001", 200, 120), ("FIG005", 160, 100),
                         ("FIG007", 180, 120)):
        engine.apply(PlateInstruction(fig_id, w, h, f"說明{fig_id}"))
    engine.flush()
    return engine


class LockAndCorrectionTests(unittest.TestCase):
    def test_lock_freezes_prefix_geometry(self):
        engine = build_locked_document()
        before = copy.deepcopy(engine.body_pages()[:5])
        engine.apply(LockInstruction(5))
        engine.apply(CorrectInstruction("FIG007", 420, 520))
        engine.flush()
        after = engine.body_pages()[:5]
        self.assertEqual(
            [[b.geometry() for b in p.blocks] for p in before],
            [[b.geometry() for b in p.blocks] for p in after])
        self.assertEqual(engine.locked_pages, 5)

    def test_correction_changes_editable_suffix_only(self):
        engine = build_locked_document()
        engine.apply(LockInstruction(5))
        engine.apply(CorrectInstruction("FIG007", 420, 520))
        engine.flush()
        suffix_blocks = [
            b for p in engine.body_pages()[5:] for b in p.blocks
            if b.kind == "figure" and b.fig_id == "FIG007"]
        self.assertTrue(suffix_blocks)
        self.assertEqual(
            {(b.width, b.height) for b in suffix_blocks}, {(420, 520)})
        # corrected figure appears on a plate slot with the new dimensions
        plate_geom = [
            (b.fig_id, b.width) for p in engine.plate_pages() for b in p.blocks]
        self.assertIn(("FIG007", 420), plate_geom)

    def test_page_drift_never_reaches_locked_pages(self):
        engine = build_locked_document()
        engine.apply(LockInstruction(5))
        pre_total = len(engine.body_pages())
        engine.apply(CorrectInstruction("FIG007", 420, 600))
        # add more suffix content after the correction to force an extra page
        for _ in range(6):
            engine.apply(TextEvent("後續可編輯頁的追加正文內容，足以佔行。"))
        engine.flush()
        self.assertEqual(
            [p.number for p in engine.body_pages()[:5]], [1, 2, 3, 4, 5])
        self.assertGreaterEqual(len(engine.body_pages()), pre_total)
        first_suffix = engine.body_pages()[5]
        self.assertEqual(first_suffix.number, 6)

    def test_locked_jump_index_preserved_suffix_rebuilt(self):
        engine = build_locked_document()
        engine.apply(LockInstruction(5))
        locked_jumps = dict(engine.jump_index())
        engine.apply(CorrectInstruction("FIG007", 420, 520))
        engine.flush()
        jumps = engine.jump_index()
        # locked pages keep their original, pre-correction targets
        for key, target in locked_jumps.items():
            page_no = int(key.split(":", 1)[0][1:])
            if page_no <= 5:
                self.assertEqual(jumps[key], target)
        # the corrected, now larger plate overflows onto its own plate page,
        # and the editable suffix adopts that new target
        suffix_jumps = {
            k: v for k, v in jumps.items()
            if int(k.split(":", 1)[0][1:]) > 5}
        self.assertEqual(suffix_jumps, {"p6:b2": "plate2"})

    def test_lock_can_only_deepen_never_roll_back(self):
        engine = build_locked_document()
        engine.apply(LockInstruction(3))
        frozen3 = [
            list(b.geometry())
            for p in engine.body_pages()[:3] for b in p.blocks]
        engine.apply(LockInstruction(5))
        engine.apply(LockInstruction(2))  # must be ignored
        self.assertEqual(engine.locked_pages, 5)
        engine.apply(CorrectInstruction("FIG007", 420, 520))
        engine.flush()
        after3 = [
            list(b.geometry())
            for p in engine.body_pages()[:3] for b in p.blocks]
        self.assertEqual(frozen3, after3)

    def test_correction_on_figure_spanning_lock_boundary(self):
        # one figure id appears both on a locked page and an editable page
        engine = LayoutEngine()
        engine.apply(RefEvent("FIG009", "同題", 200, 150))
        engine.apply(BreakEvent())
        engine.apply(RefEvent("FIG009", "同題", 200, 150))
        engine.apply(PlateInstruction("FIG009", 200, 150, "說明"))
        engine.flush()
        engine.apply(LockInstruction(1))
        engine.apply(CorrectInstruction("FIG009", 360, 600))
        engine.flush()
        first, second = engine.body_pages()[0], engine.body_pages()[1]
        locked_block = next(b for b in first.blocks if b.fig_id == "FIG009")
        suffix_block = next(b for b in second.blocks if b.fig_id == "FIG009")
        self.assertEqual((locked_block.width, locked_block.height), (200, 150))
        self.assertEqual((suffix_block.width, suffix_block.height), (360, 600))

    def test_reference_table_rows_split_at_lock_boundary(self):
        engine = LayoutEngine()
        engine.apply(RefEvent("FIG009", "同題", 200, 150))
        engine.apply(BreakEvent())
        engine.apply(RefEvent("FIG009", "同題", 200, 150))
        engine.apply(PlateInstruction("FIG009", 200, 150, "說明"))
        engine.apply(LockInstruction(1))
        engine.apply(CorrectInstruction("FIG009", 360, 600))
        engine.flush()
        rows = {r["ref_seq"]: (r["width"], r["height"])
                for r in engine.reference_table() if r["fig_id"] == "FIG009"}
        self.assertEqual(rows[1], (200, 150))   # locked occurrence
        self.assertEqual(rows[2], (360, 600))   # editable occurrence

    def test_two_proofs_independently_verifiable(self):
        engine = build_locked_document()
        engine.apply(LockInstruction(5))
        engine.apply(CorrectInstruction("FIG007", 420, 520))
        locked = build_locked_proof(engine)
        revised = build_revised_proof(engine)
        self.assertTrue(verify_proof(locked)["ok"])
        revised_report = verify_proof(revised)
        self.assertTrue(revised_report["ok"])
        self.assertIn(6, revised_report["affected_body_pages"])
        self.assertEqual(
            [p["number"] for p in revised["page_status"] if p["status"] == "locked"],
            [1, 2, 3, 4, 5])
        self.assertEqual(compare_proofs(locked, revised), [])
        # tampering must be detectable
        tampered = copy.deepcopy(revised)
        tampered["body"][0]["blocks"][0][2] += 1
        self.assertFalse(verify_proof(tampered)["ok"])


if __name__ == "__main__":
    unittest.main()
