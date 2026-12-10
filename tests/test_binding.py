import unittest

from magflow.engine import LayoutEngine
from magflow.grammar import (
    BreakEvent,
    CorrectInstruction,
    PlateInstruction,
    RefEvent,
    TextEvent,
)


def figure_slots(engine: LayoutEngine) -> dict:
    engine.flush()
    slots = {}
    for page in engine.body_pages():
        for block in page.blocks:
            if block.kind == "figure":
                slots[(page.number, block.seq)] = block
    return slots


class PlaceholderBindingTests(unittest.TestCase):
    def test_placeholder_visible_before_declaration(self):
        engine = LayoutEngine()
        engine.apply(TextEvent("編者按"))
        engine.apply(RefEvent("FIG001", "原定題簽", 200, 120))
        engine.flush()
        slots = figure_slots(engine)
        self.assertEqual(len(slots), 1)
        block = next(iter(slots.values()))
        self.assertEqual(block.fig_id, "FIG001")
        self.assertEqual((block.width, block.height), (200, 120))
        self.assertFalse(block.declared)
        self.assertEqual(engine.jump_index(), {})

    def test_late_declaration_fills_same_slot(self):
        engine = LayoutEngine()
        engine.apply(RefEvent("FIG001", "原定題簽", 200, 120))
        engine.apply(PlateInstruction("FIG001", 200, 120, "正式說明"))
        engine.flush()
        block = next(iter(figure_slots(engine).values()))
        self.assertTrue(block.declared)
        self.assertEqual(block.caption, "正式說明")
        jump = engine.jump_index()
        self.assertEqual(set(jump.values()), {"plate1"})

    def test_same_title_distinct_ids_never_swap(self):
        engine = LayoutEngine()
        engine.apply(RefEvent("FIG009", "春江花月夜", 200, 120))
        engine.apply(BreakEvent())
        engine.apply(RefEvent("FIG014", "春江花月夜", 260, 180))
        engine.apply(PlateInstruction("FIG014", 260, 180, "春江花月夜"))
        engine.apply(PlateInstruction("FIG009", 200, 120, "春江花月夜"))
        engine.flush()
        slots = figure_slots(engine)
        first = slots[(1, 1)]
        second = slots[(2, 2)]
        self.assertEqual(first.fig_id, "FIG009")
        self.assertEqual(second.fig_id, "FIG014")
        self.assertEqual(first.width, 200)
        self.assertEqual(second.width, 260)
        # jump targets must point at each figure's own plate slot, even with
        # identical captions
        jumps = engine.jump_index()
        targets = set(jumps.values())
        self.assertEqual(targets, {"plate1"})
        plate_figs = [
            b.fig_id for p in engine.plate_pages() for b in p.blocks]
        self.assertEqual(plate_figs, ["FIG009", "FIG014"])

    def test_truncated_declaration_keeps_placeholder(self):
        engine = LayoutEngine()
        engine.apply(RefEvent("FIG021", "原題簽", 180, 90))
        engine.apply(PlateInstruction("FIG021", 999, 999, "半截",
                                      truncated=True))
        engine.flush()
        block = next(iter(figure_slots(engine).values()))
        self.assertEqual((block.width, block.height), (180, 90))
        self.assertEqual(block.caption, "原題簽")
        self.assertFalse(block.declared)
        rows = engine.reference_table()
        self.assertEqual(rows[0]["truncated"], False)

    def test_forward_reference_reserves_space_two_pages_early(self):
        engine = LayoutEngine()
        engine.apply(RefEvent("FIG023", "前瞻題簽", 240, 300))
        for _ in range(6):
            engine.apply(BreakEvent())
        engine.apply(TextEvent("兩頁之後的位置"))
        engine.apply(PlateInstruction("FIG023", 240, 300, "遲來的說明"))
        engine.flush()
        block = next(iter(figure_slots(engine).values()))
        self.assertEqual(block.fig_id, "FIG023")
        self.assertEqual(block.height, 300)
        self.assertTrue(block.declared)

    def test_correction_before_any_lock_applies_everywhere(self):
        engine = LayoutEngine()
        engine.apply(RefEvent("FIG007", "題簽", 100, 100))
        engine.apply(PlateInstruction("FIG007", 100, 100, "說明"))
        engine.apply(CorrectInstruction("FIG007", 320, 260))
        engine.flush()
        block = next(iter(figure_slots(engine).values()))
        self.assertEqual((block.width, block.height), (320, 260))


if __name__ == "__main__":
    unittest.main()
