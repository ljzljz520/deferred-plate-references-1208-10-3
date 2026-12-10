import json
import os
import tempfile
import unittest

from magflow.cli import main as cli_main
from magflow.grammar import (
    AuthMarker,
    ChangeMarker,
    RevokeMarker,
    parse_auth_line,
    parse_change_line,
    parse_revoke_line,
    process_record,
)
from magflow.licensing import (
    CopyrightDesk,
    DecisionLocked,
    LicenseExhausted,
    LicenseRevoked,
    RecordRevoked,
    ReviewMismatch,
    ScopeViolation,
    caption_index_from_events,
    reconcile_markers,
)
from magflow.licenseperf import organize_conflicts
from magflow.parser import IncrementalParser


def parse_all(data: bytes, chunk_size: int | None = None) -> list:
    parser = IncrementalParser()
    events: list = []
    if chunk_size is None:
        events.extend(parser.feed(data))
    else:
        for offset in range(0, len(data), chunk_size):
            events.extend(parser.feed(data[offset:offset + chunk_size]))
    events.extend(parser.close())
    return events


LICENSE_FEED = (
    "正文《FIG001|春江花月夜|200|120》开篇\n"
    "@@PLATE|FIG001|200|120\n春江花月夜圖版正式題簽\n@@ENDPLATE\n"
    "@@AUTH|G1|2026-09|FIG001|封面|1\n"
    "@@AUTH|G2|2026-10|FIG002|内页|2\n"
    "@@AUTH|G3|2026-11|FIG003|封面|1\n"
    "@@REVOKE|G3|版权方撤签\n"
    "@@CHANGE|C1|G1|2026-09|FIG001|内页|1\n"
    "@@AUTH|G4|2026-12|FIG004|COVER|1\n"
).encode("utf-8")


def license_markers(events: list) -> list:
    return [e for e in events
            if isinstance(e, (AuthMarker, RevokeMarker, ChangeMarker))]


def issuance_view(data: bytes, chunk_size: int | None) -> list[tuple]:
    events = parse_all(data, chunk_size)
    markers = license_markers(events)
    desk = CopyrightDesk(caption_index=caption_index_from_events(events))
    desk.ingest_all(markers)
    for row in desk.actionable_rows():
        desk.confirm_issue(
            row.rid, confirmed=(row.issue, row.fig_id, row.usage))
    return [(e.rid, e.issue, e.fig_id, e.usage, e.times)
            for e in desk.issuance_events]


class GrammarWireTests(unittest.TestCase):
    def test_auth_fields_and_usage_aliases(self):
        marker = parse_auth_line("@@AUTH|G1|2026-09|FIG001|封面|1")
        self.assertEqual(
            marker, AuthMarker("G1", "2026-09", "FIG001", "cover", 1, 1))
        marker = parse_auth_line("@@AUTH|G2|ISSUE-2|FIG002|内页|3|2")
        self.assertEqual(
            marker, AuthMarker("G2", "ISSUE-2", "FIG002", "inner", 3, 2))
        for token, expected in (("COVER", "cover"), ("cover", "cover"),
                                ("C", "cover"), ("INNER", "inner"),
                                ("I", "inner")):
            self.assertEqual(
                parse_auth_line(f"@@AUTH|G|IS|FIG|{token}|1").usage,
                expected)

    def test_revoke_and_change(self):
        self.assertEqual(
            parse_revoke_line("@@REVOKE|G3|note|with|pipe"),
            RevokeMarker("G3", "note|with|pipe"))
        change = parse_change_line(
            "@@CHANGE|C1|G1|2026-09|FIG001|内页|1|2")
        self.assertEqual(
            change,
            ChangeMarker("C1", "G1", "2026-09", "FIG001", "inner", 1, 2))

    def test_malformed_lines_emit_nothing(self):
        for line in (
            "@@AUTH|G1|2026-09|FIG001|海报|1",   # unknown usage
            "@@AUTH|G1|2026-09|FIG001|COVER|0",  # zero times
            "@@AUTH|G1|2026-09|FIG001|COVER",     # missing times
            "@@AUTH||2026-09|FIG001|COVER|1",     # empty rid
            "@@REVOKE|",
            "@@CHANGE|C1|G1|IS|FIG|COVER",          # missing times field
            "@@CHANGE|C1|G1|IS|FIG|海报|1",         # unknown usage
        ):
            self.assertEqual(process_record([line]), [], line)

    def test_process_record_dispatches_license_directives(self):
        events = process_record([
            "@@AUTH|G1|2026-09|FIG001|COVER|1"])
        self.assertEqual(events, [AuthMarker(
            "G1", "2026-09", "FIG001", "cover", 1)])


class ByteGapEquivalenceTests(unittest.TestCase):
    def test_every_chunk_size_matches_one_shot_events(self):
        expected = parse_all(LICENSE_FEED)
        for chunk in (1, 2, 3, 5, 7, 16, 64, 4096):
            got = parse_all(LICENSE_FEED, chunk)
            self.assertEqual(got, expected, f"chunk={chunk}")

    def test_one_byte_at_a_time_full_stream(self):
        parser = IncrementalParser()
        events = []
        for byte in LICENSE_FEED:
            events.extend(parser.feed(bytes([byte])))
        events.extend(parser.close())
        self.assertEqual(events, parse_all(LICENSE_FEED))

    def test_issuance_events_identical_across_byte_interruptions(self):
        expected = issuance_view(LICENSE_FEED, None)
        self.assertEqual(expected, [
            ("G1", "2026-09", "FIG001", "inner", 1),
            ("G2", "2026-10", "FIG002", "inner", 2),
            ("G4", "2026-12", "FIG004", "cover", 1),
        ])
        for chunk in (1, 2, 3, 7, 37, 64):
            self.assertEqual(issuance_view(LICENSE_FEED, chunk), expected,
                             f"chunk={chunk}")

    def _pause_resume(self, line: str, cut: int, tail_piece: int = 1):
        data = line.encode("utf-8")
        parser = IncrementalParser()
        head_events = parser.feed(data[:cut])
        self.assertEqual(head_events, [])  # line never terminated
        got = head_events
        rest = data[cut:]
        for offset in range(0, len(rest), tail_piece):
            got.extend(parser.feed(rest[offset:offset + tail_piece]))
        got.extend(parser.close())
        return got

    def test_stall_inside_image_number_field(self):
        line = "@@AUTH|G9|2026-09|FIG9001|COVER|1\n"
        cut = line.index("FIG9001") + 3  # right after "FIG", inside 图片号
        events = self._pause_resume(line, cut)
        markers = license_markers(events)
        self.assertEqual(markers, [AuthMarker(
            "G9", "2026-09", "FIG9001", "cover", 1)])

    def test_stall_inside_multibyte_usage_field(self):
        line = "@@AUTH|G9|2026-09|FIG9001|封面|1\n"
        usage_bytes = "封面".encode("utf-8")
        pos = line.encode("utf-8").index(usage_bytes)
        cut = pos + 3  # between the two CJK characters' bytes
        events = self._pause_resume(line, cut, tail_piece=1)
        markers = license_markers(events)
        self.assertEqual(len(markers), 1)
        self.assertEqual(markers[0].usage, "cover")
        self.assertEqual(markers[0].times, 1)

    def test_stall_inside_revoke_marker(self):
        line = "@@REVOKE|G9|撤签\n"
        cut = line.index("REVOKE") + 2  # after "@@RE", inside 撤签标记 token
        events = self._pause_resume(line, cut, tail_piece=1)
        markers = license_markers(events)
        self.assertEqual(markers, [RevokeMarker("G9", "撤签")])

    def test_half_line_at_close_produces_no_marker(self):
        partial = "@@AUTH|G9|2026-09|FIG9|封面|".encode("utf-8")
        parser = IncrementalParser()
        events = parser.feed(partial)
        events.extend(parser.close())
        self.assertEqual(license_markers(events), [])


class PendingReviewTests(unittest.TestCase):
    def test_pending_record_queryable_when_caption_missing(self):
        data = b"@@AUTH|G9|2026-09|FIG999|COVER|1\n"
        events = parse_all(data)
        desk = CopyrightDesk(caption_index=caption_index_from_events(events))
        desk.ingest_all(license_markers(events))
        rows = desk.query(fig_id="FIG999")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row.rid, row.issue, row.usage, row.times),
                         ("G9", "2026-09", "cover", 1))
        self.assertIsNone(row.caption)
        self.assertFalse(row.caption_ready)
        # the editor can still open the record by id
        self.assertEqual(desk.get_pending("G9").rid, "G9")
        self.assertEqual(desk.query(caption_ready=False), rows)

    def test_truncated_plate_caption_does_not_satisfy_caption(self):
        feed = (
            "@@PLATE|FIGT|100|100\n"
            "沒傳完的題簽尾\n"
            "@@AUTH|GT|2026-09|FIGT|内页|1\n"
        ).encode("utf-8")
        events = parse_all(feed)
        captions = caption_index_from_events(events)
        self.assertNotIn("FIGT", captions)
        desk = CopyrightDesk(caption_index=captions)
        desk.ingest_all(license_markers(events))
        row = desk.get_pending("GT")
        self.assertFalse(row.caption_ready)
        self.assertIsNone(row.caption)

    def test_complete_plate_and_ref_enrich_caption(self):
        events = parse_all(LICENSE_FEED)
        captions = caption_index_from_events(events)
        self.assertEqual(captions["FIG001"], "春江花月夜圖版正式題簽")
        desk = CopyrightDesk(caption_index=captions)
        desk.ingest_all(license_markers(events))
        row = desk.get_pending("G1")
        self.assertTrue(row.caption_ready)
        self.assertTrue(row.amended)
        self.assertEqual(row.usage, "inner")  # effective after C1
        self.assertEqual(row.change_ids, ["C1"])

    def test_query_by_issue_and_usage(self):
        desk = CopyrightDesk()
        desk.ingest_all([
            AuthMarker("G1", "IS1", "FIG1", "cover", 1),
            AuthMarker("G2", "IS1", "FIG2", "inner", 1),
            AuthMarker("G3", "IS2", "FIG3", "cover", 1),
        ])
        self.assertEqual({r.rid for r in desk.query(issue="IS1")},
                         {"G1", "G2"})
        self.assertEqual({r.rid for r in desk.query(usage="封面")},
                         {"G1", "G3"})
        self.assertEqual({r.rid for r in desk.query(issue="IS1",
                                                    usage="inner")}, {"G2"})


class IssuanceAndQuotaTests(unittest.TestCase):
    def _desk_with(self, marker: AuthMarker) -> CopyrightDesk:
        desk = CopyrightDesk()
        desk.ingest(marker)
        return desk

    def test_confirm_issue_signs_one_time_license(self):
        desk = self._desk_with(AuthMarker(
            "G1", "2026-09", "FIG001", "cover", 1))
        license_obj = desk.confirm_issue(
            "G1", confirmed=("2026-09", "FIG001", "封面"))
        self.assertEqual(license_obj.license_id, "LIC-000001")
        self.assertEqual((license_obj.issue, license_obj.fig_id,
                           license_obj.usage, license_obj.quota),
                         ("2026-09", "FIG001", "cover", 1))
        event = desk.issuance_events[0]
        self.assertEqual(
            (event.rid, event.issue, event.fig_id, event.usage, event.times),
            ("G1", "2026-09", "FIG001", "cover", 1))

    def test_confirmation_mismatch_rejects_without_quota(self):
        desk = self._desk_with(AuthMarker(
            "G1", "2026-09", "FIG001", "cover", 1))
        with self.assertRaises(ReviewMismatch):
            desk.confirm_issue(
                "G1", confirmed=("2026-10", "FIG001", "封面"))
        self.assertEqual(desk.licenses, {})
        self.assertEqual(desk.issuance_events, [])
        # after re-checking the exact tuple the editor can still sign
        license_obj = desk.confirm_issue(
            "G1", confirmed=("2026-09", "FIG001", "COVER"))
        self.assertEqual(license_obj.rid, "G1")

    def test_other_issue_cannot_borrow_license_and_does_not_deduct(self):
        desk = self._desk_with(AuthMarker(
            "G1", "2026-09", "FIG001", "cover", 1))
        license_obj = desk.confirm_issue(
            "G1", confirmed=("2026-09", "FIG001", "封面"))
        with self.assertRaises(ScopeViolation) as ctx:
            desk.redeem(license_obj.license_id, "2026-10", "封面")
        self.assertEqual(ctx.exception.allowed_issue, "2026-09")
        self.assertEqual(license_obj.used, 0)
        receipt = desk.redeem(license_obj.license_id, "2026-09", "封面")
        self.assertEqual(receipt.use_no, 1)
        self.assertEqual(license_obj.remaining, 0)
        with self.assertRaises(LicenseExhausted):
            desk.redeem(license_obj.license_id, "2026-09", "封面")

    def test_cover_license_cannot_be_used_for_inner(self):
        desk = self._desk_with(AuthMarker(
            "G1", "2026-09", "FIG001", "cover", 1))
        license_obj = desk.confirm_issue("G1")
        with self.assertRaises(ScopeViolation) as ctx:
            desk.redeem(license_obj.license_id, "2026-09", "内页")
        self.assertEqual(ctx.exception.allowed_usage, "cover")
        self.assertEqual(license_obj.used, 0)
        desk.redeem(license_obj.license_id, "2026-09", "封面")
        self.assertEqual(license_obj.used, 1)

    def test_multi_use_count_allows_exactly_times(self):
        desk = self._desk_with(AuthMarker(
            "G2", "2026-10", "FIG002", "inner", 2))
        license_obj = desk.confirm_issue("G2")
        desk.redeem(license_obj.license_id, "2026-10", "INNER")
        desk.redeem(license_obj.license_id, "2026-10", "inner")
        self.assertEqual(license_obj.used, 2)
        with self.assertRaises(LicenseExhausted):
            desk.redeem(license_obj.license_id, "2026-10", "inner")

    def test_partial_license_bytes_never_touch_quota(self):
        line = "@@AUTH|G9|2026-09|FIG9001|封面|1\n".encode("utf-8")
        cut = line.index("封面".encode()) + 3
        parser = IncrementalParser()
        head = parser.feed(line[:cut])
        self.assertEqual(head, [])
        desk = CopyrightDesk()
        desk.ingest_all(license_markers(head))
        self.assertEqual(desk.pending_rows(), [])
        self.assertEqual(desk.licenses, {})

        tail_events = parser.feed(line[cut:])
        tail_events.extend(parser.close())
        markers = license_markers(tail_events)
        self.assertEqual(len(markers), 1)
        desk.ingest_all(markers)
        row = desk.get_pending("G9")
        self.assertEqual(row.times, 1)
        # quota is not reserved until the editor confirms the complete record
        self.assertEqual(desk.licenses, {})
        license_obj = desk.confirm_issue("G9", confirmed=(
            row.issue, row.fig_id, row.usage))
        self.assertEqual(license_obj.quota, 1)
        desk.redeem(license_obj.license_id, row.issue, "封面")
        self.assertEqual(license_obj.used, 1)


class DecisionAndLateArrivalTests(unittest.TestCase):
    def test_late_old_grant_and_change_cannot_overwrite_return(self):
        desk = CopyrightDesk()
        desk.ingest(AuthMarker("G1", "2026-09", "FIG001", "cover", 1))
        decision = desk.return_record("G1", reason="题签未收全，退回补核")
        self.assertEqual(decision.rid, "G1")

        # an old authorization loops in late, plus a late change declaration
        desk.ingest(AuthMarker("G1", "2026-09", "FIG001", "cover", 1,
                               version=1))
        desk.ingest(ChangeMarker("C9", "G1", "2026-09", "FIG001", "inner", 2))

        self.assertEqual(len(desk.return_decisions), 1)
        self.assertEqual(desk.return_decisions[0], decision)
        self.assertEqual(desk.issuance_events, [])
        self.assertEqual(desk.licenses, {})
        with self.assertRaises(DecisionLocked):
            desk.confirm_issue("G1")
        codes = desk.conflict_report().codes()
        self.assertIn("late_grant_after_return", codes)
        self.assertIn("change_vs_return", codes)
        snapshot = desk.snapshot()
        self.assertEqual(len(snapshot["return_decisions"]), 1)
        self.assertEqual(snapshot["licenses"], [])

    def test_return_after_issue_is_rejected(self):
        desk = CopyrightDesk()
        desk.ingest(AuthMarker("G1", "2026-09", "FIG001", "cover", 1))
        desk.confirm_issue("G1")
        with self.assertRaises(DecisionLocked):
            desk.return_record("G1")

    def test_revoke_before_issue_blocks_signing(self):
        desk = CopyrightDesk()
        desk.ingest(AuthMarker("G3", "2026-11", "FIG003", "cover", 1))
        desk.ingest(RevokeMarker("G3", "撤签"))
        self.assertTrue(desk.get_pending("G3").revoked)
        with self.assertRaises(RecordRevoked):
            desk.confirm_issue("G3")
        self.assertEqual(desk.licenses, {})

    def test_revoke_after_issue_withdraws_license(self):
        desk = CopyrightDesk()
        desk.ingest(AuthMarker("G1", "2026-09", "FIG001", "cover", 1))
        license_obj = desk.confirm_issue("G1")
        desk.redeem(license_obj.license_id, "2026-09", "封面")
        desk.ingest(RevokeMarker("G1", "版权方撤签"))
        self.assertEqual(license_obj.status, "revoked")
        self.assertEqual(license_obj.used, 1)  # the completed use stands
        with self.assertRaises(LicenseRevoked):
            desk.redeem(license_obj.license_id, "2026-09", "封面")
        self.assertEqual(len(desk.usage_receipts), 1)
        self.assertEqual(desk._revocation_events[0].license_id,
                         license_obj.license_id)

    def test_change_after_issue_never_mutates_signed_license(self):
        desk = CopyrightDesk()
        desk.ingest(AuthMarker("G1", "2026-09", "FIG001", "cover", 1))
        license_obj = desk.confirm_issue("G1")
        desk.ingest(ChangeMarker("C1", "G1", "2026-09", "FIG001", "inner", 2))
        self.assertEqual((license_obj.usage, license_obj.quota),
                         ("cover", 1))
        report = desk.conflict_report()
        self.assertIn("change_after_issue", report.codes())
        # the signed license still redeems under its original terms
        desk.redeem(license_obj.license_id, "2026-09", "封面")
        self.assertEqual(license_obj.used, 1)

    def test_out_of_order_old_version_keeps_new_terms(self):
        desk = CopyrightDesk()
        desk.ingest(AuthMarker("G1", "2026-09", "FIG001", "inner", 2,
                               version=2))
        desk.ingest(AuthMarker("G1", "2026-09", "FIG001", "cover", 1,
                               version=1))
        row = desk.get_pending("G1")
        self.assertEqual((row.usage, row.times, row.version),
                         ("inner", 2, 2))
        self.assertIn("stale_version", desk.conflict_report().codes())

    def test_state_roundtrip_preserves_decisions_and_quota(self):
        desk = CopyrightDesk()
        desk.ingest(AuthMarker("G1", "2026-09", "FIG001", "cover", 1))
        license_obj = desk.confirm_issue("G1")
        desk.redeem(license_obj.license_id, "2026-09", "封面")
        payload = desk.export_state()

        restored = CopyrightDesk()
        restored.load_state(payload)
        restored_license = restored.licenses[license_obj.license_id]
        self.assertEqual(restored_license.used, 1)
        self.assertEqual(restored_license.status, "issued")
        with self.assertRaises(LicenseExhausted):
            restored.redeem(license_obj.license_id, "2026-09", "封面")


class ReconcileTests(unittest.TestCase):
    def test_duplicate_business_key_is_blocking_collision(self):
        markers = [
            AuthMarker("G1", "2026-09", "FIG001", "cover", 1),
            AuthMarker("G2", "2026-09", "FIG001", "cover", 1),
        ]
        report = reconcile_markers(markers)
        collisions = report.by_code("business_key_collision")
        self.assertEqual(len(collisions), 1)
        item = collisions[0]
        self.assertEqual(item.severity, "blocking")
        self.assertEqual(item.key, "2026-09|FIG001|cover")
        self.assertEqual(set(item.related), {"G2"})

    def test_orphan_markers_are_conflicts(self):
        report = reconcile_markers([
            ChangeMarker("C1", "GHOST", "IS", "FIG", "cover", 1),
            RevokeMarker("GHOST2"),
        ])
        codes = report.codes()
        self.assertIn("change_without_record", codes)
        self.assertIn("revoke_without_record", codes)
        self.assertIn("change_declaration", codes)

    def test_parallel_shard_scan_matches_sequential_items(self):
        markers = [
            AuthMarker(f"G{i}", f"IS{i % 5}", f"FIG{i % 13}",
                       "cover" if i % 2 else "inner", 1 + i % 3)
            for i in range(60)
        ]
        markers.append(ChangeMarker("C9", "G3", "IS0", "FIG3", "cover", 1))
        sequential = reconcile_markers(markers)
        parallel = organize_conflicts(markers, workers=4)
        self.assertEqual(
            [(item.code, item.rid, item.key, item.seq)
             for item in parallel.items],
            [(item.code, item.rid, item.key, item.seq)
             for item in sequential.items])

    def test_report_sorted_and_deterministic(self):
        markers = [
            RevokeMarker("G2"),
            AuthMarker("G2", "IS", "FIG2", "cover", 1),
            AuthMarker("G1", "IS", "FIG1", "cover", 1),
        ]
        first = reconcile_markers(markers).items
        second = reconcile_markers(markers).items
        self.assertEqual(first, second)
        seqs = [item.seq for item in first]
        self.assertEqual(seqs, sorted(seqs))


class CliWorkflowTests(unittest.TestCase):
    def test_scan_issue_use_return_and_conflicts(self):
        with tempfile.TemporaryDirectory() as directory:
            feed = os.path.join(directory, "book.utf8")
            state = os.path.join(directory, "desk.json")
            scan_out = os.path.join(directory, "scan.json")
            with open(feed, "wb") as handle:
                handle.write(LICENSE_FEED)

            rc = cli_main(["license-scan", feed, "--out", scan_out])
            self.assertEqual(rc, 0)
            with open(scan_out, encoding="utf-8") as handle:
                scan = json.load(handle)
            rids = {row["rid"] for row in scan["pending"]}
            self.assertEqual(rids, {"G1", "G2", "G3", "G4"})
            self.assertIn("G2", rids)  # caption-less record still listed
            g2 = next(row for row in scan["pending"] if row["rid"] == "G2")
            self.assertFalse(g2["caption_ready"])

            rc = cli_main(["license-issue", feed, "--rid", "G1",
                           "--issue", "2026-09", "--fig", "FIG001",
                           "--usage", "封面", "--state", state])
            self.assertEqual(rc, 3)  # G1 was amended to inner

            rc = cli_main(["license-issue", feed, "--rid", "G1",
                           "--issue", "2026-09", "--fig", "FIG001",
                           "--usage", "内页", "--state", state])
            self.assertEqual(rc, 0)

            rc = cli_main(["license-use", "--state", state,
                           "--license", "LIC-000001",
                           "--issue", "2026-10", "--usage", "内页"])
            self.assertEqual(rc, 3)  # other issue blocked

            rc = cli_main(["license-use", "--state", state,
                           "--license", "LIC-000001",
                           "--issue", "2026-09", "--usage", "内页"])
            self.assertEqual(rc, 0)

            rc = cli_main(["license-return", feed, "--rid", "G4",
                           "--reason", "界面核对未通过", "--state", state])
            self.assertEqual(rc, 0)
            rc = cli_main(["license-issue", feed, "--rid", "G4",
                           "--issue", "2026-12", "--fig", "FIG004",
                           "--usage", "COVER", "--state", state])
            self.assertEqual(rc, 3)  # signed return is terminal

            conflicts_out = os.path.join(directory, "conflicts.json")
            rc = cli_main(["license-conflicts", feed, "--workers", "2",
                           "--out", conflicts_out])
            self.assertEqual(rc, 0)
            with open(conflicts_out, encoding="utf-8") as handle:
                conflicts = json.load(handle)
            self.assertIn("change_declaration", conflicts["counts"])

            sample_dir = os.path.join(directory, "sample")
            rc = cli_main(["license-sample", sample_dir])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(
                os.path.join(sample_dir, "license_book.utf8")))


if __name__ == "__main__":
    unittest.main()
