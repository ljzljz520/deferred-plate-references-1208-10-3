import unittest

from magflow.grammar import (
    PlateInstruction,
    RefEvent,
    TextEvent,
    parse_content,
    process_record,
)
from magflow.parser import IncrementalParser, RecordGrouper


class GrammarTests(unittest.TestCase):
    def test_reference_full_fields(self):
        events = parse_content("前文《FIG001|春江花月夜|200|120》後文")
        self.assertEqual(events[0], TextEvent("前文"))
        self.assertEqual(events[1], RefEvent("FIG001", "春江花月夜", 200, 120))
        self.assertEqual(events[2], TextEvent("後文"))

    def test_missing_tail_stays_text(self):
        events = parse_content("前文《FIG002|題簽|200")
        self.assertTrue(all(isinstance(e, TextEvent) for e in events))
        self.assertEqual("".join(e.text for e in events),
                         "前文《FIG002|題簽|200")

    def test_bad_dimensions_stays_text(self):
        events = parse_content("《FIG003|題簽|寬|120》")
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], TextEvent)

    def test_plate_block_complete(self):
        grouper = RecordGrouper()
        records = []
        for line in ("@@PLATE|FIG004|180|90", "說明文字", "@@ENDPLATE"):
            records.extend(grouper.push(line))
        self.assertEqual(len(records), 1)
        events = process_record(records[0])
        self.assertEqual(events, [
            PlateInstruction("FIG004", 180, 90, "說明文字")])

    def test_plate_block_truncated(self):
        grouper = RecordGrouper()
        records = []
        for line in ("@@PLATE|FIG005|180|90", "半截說明", "@@LOCK 1"):
            records.extend(grouper.push(line))
        plate_records = [r for r in records if r[0].startswith("@@PLATE")]
        self.assertEqual(len(plate_records), 1)
        events = process_record(plate_records[0])
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].truncated)
        self.assertEqual(events[0].fig_id, "FIG005")


class IncrementalByteGapTests(unittest.TestCase):
    FEED = (
        "首行正文\n"
        "《FIG001|題簽甲|200|120》接續\n"
        "@@PLATE|FIG001|200|120\n"
        "完整說明\n"
        "@@ENDPLATE\n"
        "@@PLATE|FIG002|100|80\n"
        "沒傳完的尾巴\n"
    ).encode("utf-8")

    def test_one_byte_at_a_time_matches_one_shot(self):
        one_shot = IncrementalParser()
        expected = one_shot.feed(self.FEED)
        expected.extend(one_shot.close())

        for chunk in (1, 2, 3, 5, 16):
            parser = IncrementalParser()
            got = []
            for offset in range(0, len(self.FEED), chunk):
                got.extend(parser.feed(self.FEED[offset:offset + chunk]))
            got.extend(parser.close())
            self.assertEqual(got, expected, f"chunk={chunk}")

    def test_split_inside_multibyte_bracket(self):
        # 《 is E3 80 8A: split across every possible byte boundary
        parser = IncrementalParser()
        events = []
        for byte in self.FEED:
            events.extend(parser.feed(bytes([byte])))
        events.extend(parser.close())
        self.assertIn(RefEvent("FIG001", "題簽甲", 200, 120), events)
        self.assertTrue(any(
            isinstance(e, PlateInstruction) and e.fig_id == "FIG002"
            and e.truncated for e in events))

    def test_closure_symbol_late(self):
        head = "正文《FIG009|春江花月夜|150|100".encode("utf-8")
        tail = "》尾句\n".encode("utf-8")
        parser = IncrementalParser()
        before = parser.feed(head)
        self.assertEqual(before, [])
        after = parser.feed(tail)
        self.assertIn(RefEvent("FIG009", "春江花月夜", 150, 100), after)


if __name__ == "__main__":
    unittest.main()
