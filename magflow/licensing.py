"""Copyright desk: usage-right issuance from the plate marker stream.

The authorization book is parsed from the same byte stream as the layout
markers (``@@AUTH`` / ``@@REVOKE`` / ``@@CHANGE``).  Parsed markers are only
candidate copyright records: the editor checks image, issue number and
cover-vs-interior placement in the review interface, and the explicit
confirm is the act that signs a one-time :class:`License`.

Hard invariants enforced here:

* a line whose bytes have not all arrived never becomes a marker, so a
  half-transmitted license can never reserve or consume quota;
* a one-time license is bound to exactly one ``(issue, fig_id, usage)``
  triple -- redemption for another issue or the other placement is rejected
  without touching ``used``;
* a signed return decision (退回决定) is an append-only anchor: a stale
  grant that loops in late is parked as a conflict and can never overwrite it;
* a revocation signed into an issued license blocks further redemptions,
  while a change declaration never mutates an already signed license.

The stream-only conflict reducer (:func:`reconcile_markers`) is pure and
deterministic; :mod:`magflow.licenseperf` shards it across four processes for
the 100k-record stress ledger.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field

from .grammar import (
    AuthMarker,
    ChangeMarker,
    LICENSE_MARKER_TYPES,
    PlateInstruction,
    RevokeMarker,
    RefEvent,
    normalize_usage,
)
from .parser import IncrementalParser

CONFLICT_BUDGET_S = 2.0


class LicenseError(Exception):
    """Base class for copyright-desk and license enforcement failures."""


class ReviewMismatch(LicenseError):
    """The editor's confirmed image/issue/placement does not match the record."""


class DecisionLocked(LicenseError):
    """A rid already carries a signed decision that cannot be replaced."""


class RecordRevoked(LicenseError):
    """The authorization was withdrawn by a revocation marker before issue."""


class ScopeViolation(LicenseError):
    """A license is being used outside its approved issue/placement."""

    def __init__(self, message: str, *, allowed_issue: str,
                 allowed_usage: str, given_issue: str, given_usage: str) -> None:
        super().__init__(message)
        self.allowed_issue = allowed_issue
        self.allowed_usage = allowed_usage
        self.given_issue = given_issue
        self.given_usage = given_usage


class LicenseExhausted(LicenseError):
    """The license's authorized count has already been fully used."""


class LicenseRevoked(LicenseError):
    """The license was withdrawn by a revocation marker after issuance."""


@dataclass
class License:
    """A signed, bounded usage license (one-time licenses have quota == 1)."""

    license_id: str
    rid: str
    issue: str
    fig_id: str
    usage: str
    quota: int
    issued_seq: int
    editor: str
    status: str = "issued"  # "issued" | "revoked"
    used: int = 0

    @property
    def remaining(self) -> int:
        return max(0, self.quota - self.used)


@dataclass(frozen=True)
class IssuanceEvent:
    """The signed issuance event; equality covers issue/fig/count exactly."""

    seq: int
    license_id: str
    rid: str
    issue: str
    fig_id: str
    usage: str
    times: int
    editor: str


@dataclass(frozen=True)
class ReturnDecision:
    """A signed 退回决定; terminal against later stream arrivals."""

    seq: int
    rid: str
    editor: str
    reason: str
    issue: str
    fig_id: str
    usage: str
    times: int


@dataclass(frozen=True)
class RevocationEvent:
    seq: int
    rid: str
    license_id: str | None
    note: str


@dataclass(frozen=True)
class UsageReceipt:
    seq: int
    license_id: str
    rid: str
    issue: str
    fig_id: str
    usage: str
    use_no: int


@dataclass(frozen=True)
class ConflictItem:
    code: str
    severity: str  # "blocking" | "review" | "info"
    rid: str
    key: str
    seq: int
    message: str
    related: tuple[str, ...] = ()


@dataclass(frozen=True)
class Claim:
    """Per-rid effective terms after all its changes/revocations."""

    rid: str
    seq: int
    issue: str
    fig_id: str
    usage: str
    times: int
    version: int
    active: bool
    revoked: bool


@dataclass
class ConflictReport:
    items: list[ConflictItem] = field(default_factory=list)
    claims: list[Claim] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        return dict(sorted(Counter(item.code for item in self.items).items()))

    @property
    def severity_counts(self) -> dict[str, int]:
        return dict(sorted(Counter(item.severity for item in self.items).items()))

    def codes(self) -> set[str]:
        return {item.code for item in self.items}

    def by_code(self, code: str) -> list[ConflictItem]:
        return [item for item in self.items if item.code == code]

    def to_dict(self) -> dict:
        return {
            "ok": True,
            "conflict_count": len(self.items),
            "counts": self.counts,
            "severity_counts": self.severity_counts,
            "items": [asdict(item) for item in self.items],
        }


def business_key(issue: str, fig_id: str, usage: str) -> str:
    return f"{issue}|{fig_id}|{usage}"


def caption_index_from_events(events: list) -> dict[str, str]:
    """Best-known 题签 per figure from inline refs and complete plates.

    A truncated plate instruction is ignored (its caption tail never
    arrived), so a figure whose caption is still incomplete simply has no
    ready caption rather than a half caption.
    """
    index: dict[str, str] = {}
    for event in events:
        if isinstance(event, RefEvent):
            if event.caption and event.caption.strip():
                index.setdefault(event.fig_id, event.caption)
        elif isinstance(event, PlateInstruction) and not event.truncated:
            caption = event.caption.strip()
            if caption:
                index[event.fig_id] = caption
    return index


def parse_license_markers(data: bytes, chunk_size: int | None = None) -> list:
    """Parse the license markers from a feed, optionally byte-gap fed."""
    parser = IncrementalParser()
    events: list = []
    if chunk_size is None:
        events.extend(parser.feed(data))
    else:
        for offset in range(0, len(data), chunk_size):
            events.extend(parser.feed(data[offset:offset + chunk_size]))
    events.extend(parser.close())
    return [event for event in events
            if isinstance(event, LICENSE_MARKER_TYPES)]


def _marker_rid(marker) -> str:
    return getattr(marker, "rid", None) or marker.target


def reduce_bundle(bundle: list[tuple[int, object]]) -> ConflictReport:
    """Reduce one hash partition (or the whole ledger) in stream order.

    The bundle is a list of ``(stream_seq, marker)`` pairs; every marker
    referencing a rid shares its partition, so per-rid lifecycle state is
    complete inside the bundle.  Each rid is walked as a timeline: the
    record version advances through newer auth markers and change
    declarations, so an old grant arriving after a signed-in-stream change
    is flagged stale instead of regressing the terms.
    """
    groups: dict[str, list[tuple[int, object]]] = {}
    for seq, marker in bundle:
        groups.setdefault(_marker_rid(marker), []).append((seq, marker))

    items: list[ConflictItem] = []
    claims: list[Claim] = []

    for rid, entries in groups.items():
        has_auth = any(isinstance(m, AuthMarker) for _, m in entries)

        for seq, marker in entries:
            if isinstance(marker, ChangeMarker):
                items.append(ConflictItem(
                    code="change_declaration", severity="review", rid=rid,
                    key=business_key(marker.issue, marker.fig_id,
                                     marker.usage),
                    seq=seq,
                    message=(f"改签声明 {marker.cid} 修订 {rid}: "
                             f"{marker.issue}/{marker.fig_id}/"
                             f"{marker.usage} x{marker.times}")))

        if not has_auth:
            for seq, marker in entries:
                if isinstance(marker, ChangeMarker):
                    items.append(ConflictItem(
                        code="change_without_record", severity="blocking",
                        rid=rid,
                        key=business_key(marker.issue, marker.fig_id,
                                         marker.usage),
                        seq=seq,
                        message=f"改签声明 {marker.cid} 指向不存在的授权记录 {rid}"))
                elif isinstance(marker, RevokeMarker):
                    items.append(ConflictItem(
                        code="revoke_without_record", severity="blocking",
                        rid=rid, key="", seq=seq,
                        message=f"撤签标记指向不存在的授权记录 {rid}"))
            continue

        first_auth_seq = next(
            seq for seq, marker in entries if isinstance(marker, AuthMarker))
        cur_issue = cur_fig = cur_usage = ""
        cur_times = 0
        cur_version = 0
        revoked = False
        change_seen = False

        for seq, marker in entries:
            if isinstance(marker, AuthMarker):
                key = business_key(marker.issue, marker.fig_id, marker.usage)
                if cur_version == 0:
                    cur_issue, cur_fig, cur_usage = (
                        marker.issue, marker.fig_id, marker.usage)
                    cur_times, cur_version = marker.times, marker.version
                    continue
                if marker.version < cur_version:
                    items.append(ConflictItem(
                        code="stale_version", severity="review", rid=rid,
                        key=key, seq=seq,
                        message=(f"旧授权 v{marker.version} 晚到（当前版本 "
                                 f"v{cur_version}），保留较新条款，不回退")))
                elif marker.version == cur_version:
                    same = (marker.issue, marker.fig_id, marker.usage,
                            marker.times) == (
                        cur_issue, cur_fig, cur_usage, cur_times)
                    if same:
                        items.append(ConflictItem(
                            code="duplicate_delivery", severity="info",
                            rid=rid, key=key, seq=seq,
                            message=f"授权 {rid} 重复送达（v{marker.version}，"
                                    "条款相同）"))
                    else:
                        items.append(ConflictItem(
                            code="version_conflict", severity="blocking",
                            rid=rid, key=key, seq=seq,
                            message=f"授权 {rid} 同版本 v{marker.version} "
                                    "条款互相矛盾，需编辑核对"))
                else:
                    cur_issue, cur_fig, cur_usage = (
                        marker.issue, marker.fig_id, marker.usage)
                    cur_times, cur_version = marker.times, marker.version
            elif isinstance(marker, ChangeMarker):
                if revoked:
                    items.append(ConflictItem(
                        code="change_after_revoke", severity="review", rid=rid,
                        key=business_key(marker.issue, marker.fig_id,
                                         marker.usage),
                        seq=seq,
                        message=f"改签 {marker.cid} 晚于 {rid} 的撤签到达，"
                                "需核对效力"))
                cur_issue, cur_fig, cur_usage = (
                    marker.issue, marker.fig_id, marker.usage)
                cur_times = marker.times
                cur_version = max(cur_version, marker.version)
                change_seen = True
            elif isinstance(marker, RevokeMarker):
                if change_seen:
                    items.append(ConflictItem(
                        code="revoke_after_change", severity="review", rid=rid,
                        key=business_key(cur_issue, cur_fig, cur_usage),
                        seq=seq,
                        message=f"{rid} 撤签晚于其改签声明到达，以撤签为准"
                                "待编辑确认"))
                items.append(ConflictItem(
                    code="revocation_record", severity="info", rid=rid,
                    key=business_key(cur_issue, cur_fig, cur_usage), seq=seq,
                    message=f"收到 {rid} 的撤签标记"))
                revoked = True

        claims.append(Claim(
            rid=rid, seq=first_auth_seq, issue=cur_issue, fig_id=cur_fig,
            usage=cur_usage, times=cur_times, version=cur_version,
            active=not revoked, revoked=revoked))

    return ConflictReport(items=items, claims=claims)


def merge_reports(reports: list[ConflictReport]) -> ConflictReport:
    """Merge partition reductions and add cross-rid key collisions."""
    items: list[ConflictItem] = []
    claims: list[Claim] = []
    for report in reports:
        items.extend(report.items)
        claims.extend(report.claims)

    by_key: dict[str, list[Claim]] = {}
    for claim in claims:
        if claim.active:
            by_key.setdefault(
                business_key(claim.issue, claim.fig_id, claim.usage),
                []).append(claim)
    for key, group in by_key.items():
        rids = sorted({claim.rid for claim in group})
        if len(rids) > 1:
            primary = min(group, key=lambda c: (c.seq, c.rid))
            items.append(ConflictItem(
                code="business_key_collision", severity="blocking",
                rid=primary.rid, key=key, seq=primary.seq,
                message=(f"同一期号/图片/用途 {key} 存在 {len(rids)} 份有效授权："
                         f"{', '.join(rids)}，只能签发一份一次性许可"),
                related=tuple(r for r in rids if r != primary.rid)))

    items.sort(key=lambda item: (item.seq, item.code, item.rid, item.key))
    return ConflictReport(items=items, claims=claims)


def reconcile_markers(markers: list) -> ConflictReport:
    """Deterministic single-process reconciliation of a marker list."""
    bundle = list(enumerate(markers))
    return merge_reports([reduce_bundle(bundle)])


@dataclass
class PendingRow:
    rid: str
    issue: str
    fig_id: str
    usage: str
    times: int
    version: int
    seq: int
    caption: str | None
    caption_ready: bool
    amended: bool
    revoked: bool
    change_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


class CopyrightDesk:
    """Editor-facing review desk and signed-license authority."""

    def __init__(self, caption_index: dict[str, str] | None = None,
                 editor: str = "copyright-editor") -> None:
        self._captions: dict[str, str] = dict(caption_index or {})
        self._editor = editor
        self._markers: list = []
        self._auth: dict[str, AuthMarker] = {}
        self._auth_seq: dict[str, int] = {}
        self._changes: dict[str, list[ChangeMarker]] = {}
        self._revokes: list[RevokeMarker] = []
        self._revoked_rids: set[str] = set()
        self._decisions: dict[str, IssuanceEvent | ReturnDecision] = {}
        self._licenses: dict[str, License] = {}
        self._license_by_rid: dict[str, str] = {}
        self._issuances: list[IssuanceEvent] = []
        self._returns: list[ReturnDecision] = []
        self._revocation_events: list[RevocationEvent] = []
        self._usage: list[UsageReceipt] = []
        self._guard_conflicts: list[ConflictItem] = []
        self._issue_seq = 0
        self._signed_seq = 0

    # ------------------------------------------------------------------ #
    # stream ingestion
    # ------------------------------------------------------------------ #
    def ingest_all(self, markers: list) -> None:
        for marker in markers:
            self.ingest(marker)

    def ingest(self, marker) -> None:
        seq = len(self._markers)
        self._markers.append(marker)
        if isinstance(marker, AuthMarker):
            self._ingest_auth(marker, seq)
        elif isinstance(marker, ChangeMarker):
            self._ingest_change(marker, seq)
        elif isinstance(marker, RevokeMarker):
            self._ingest_revoke(marker, seq)

    def _guard(self, code: str, severity: str, rid: str, key: str,
               seq: int, message: str, related: tuple[str, ...] = ()) -> None:
        self._guard_conflicts.append(ConflictItem(
            code=code, severity=severity, rid=rid, key=key, seq=seq,
            message=message, related=related))

    def _ingest_auth(self, marker: AuthMarker, seq: int) -> None:
        decision = self._decisions.get(marker.rid)
        key = business_key(marker.issue, marker.fig_id, marker.usage)
        if isinstance(decision, ReturnDecision):
            # The signed return is a terminal anchor: no late grant, however
            # old or looped, may replace it.
            self._guard(
                "late_grant_after_return", "blocking", marker.rid, key, seq,
                f"旧授权 {marker.rid}（v{marker.version}）晚于退回决定 "
                f"#{decision.seq} 到达；退回决定保持有效，未签发许可、未扣名额",
                related=(str(decision.seq),))
            return
        if isinstance(decision, IssuanceEvent):
            self._guard(
                "grant_after_issue", "review", marker.rid, key, seq,
                f"授权 {marker.rid} 在许可 {decision.license_id} 签发后再次"
                "到达；已签许可条款不被覆盖")
            return
        prior = self._auth.get(marker.rid)
        if prior is None or marker.version > prior.version:
            self._auth[marker.rid] = marker
            self._auth_seq[marker.rid] = seq

    def _ingest_change(self, marker: ChangeMarker, seq: int) -> None:
        self._changes.setdefault(marker.target, []).append(marker)
        decision = self._decisions.get(marker.target)
        key = business_key(marker.issue, marker.fig_id, marker.usage)
        if isinstance(decision, ReturnDecision):
            self._guard(
                "change_vs_return", "blocking", marker.target, key, seq,
                f"改签 {marker.cid} 晚于 {marker.target} 的退回决定到达；"
                "退回决定保持有效")
        elif isinstance(decision, IssuanceEvent):
            self._guard(
                "change_after_issue", "review", marker.target, key, seq,
                f"改签 {marker.cid} 针对已签发许可 "
                f"{decision.license_id}；原许可条款不变，需编辑重新核对")

    def _ingest_revoke(self, marker: RevokeMarker, seq: int) -> None:
        self._revokes.append(marker)
        self._revoked_rids.add(marker.target)
        decision = self._decisions.get(marker.target)
        if isinstance(decision, IssuanceEvent):
            license_obj = self._licenses[decision.license_id]
            if license_obj.status == "issued":
                license_obj.status = "revoked"
                self._revocation_events.append(RevocationEvent(
                    seq=len(self._revocation_events) + 1,
                    rid=marker.target, license_id=license_obj.license_id,
                    note=marker.note))

    # ------------------------------------------------------------------ #
    # read side: the review interface
    # ------------------------------------------------------------------ #
    def _effective(self, rid: str) -> tuple[str, str, str, int, int, bool]:
        auth = self._auth[rid]
        issue, fig_id, usage, times = (
            auth.issue, auth.fig_id, auth.usage, auth.times)
        version = auth.version
        amended = False
        for change in self._changes.get(rid, []):
            issue, fig_id, usage, times = (
                change.issue, change.fig_id, change.usage, change.times)
            version = max(version, change.version)
            amended = True
        return issue, fig_id, usage, times, version, amended

    def get_pending(self, rid: str) -> PendingRow:
        if rid not in self._auth:
            raise KeyError(f"未知授权记录: {rid}")
        issue, fig_id, usage, times, version, amended = self._effective(rid)
        caption = self._captions.get(fig_id)
        return PendingRow(
            rid=rid, issue=issue, fig_id=fig_id, usage=usage, times=times,
            version=version, seq=self._auth_seq.get(rid, 0),
            caption=caption,
            caption_ready=bool(caption and caption.strip()),
            amended=amended, revoked=rid in self._revoked_rids,
            change_ids=[c.cid for c in self._changes.get(rid, [])])

    def pending_rows(self) -> list[PendingRow]:
        rows = [self.get_pending(rid) for rid in self._auth
                if rid not in self._decisions]
        rows.sort(key=lambda row: (row.seq, row.rid))
        return rows

    def actionable_rows(self) -> list[PendingRow]:
        return [row for row in self.pending_rows() if not row.revoked]

    def query(self, *, fig_id: str | None = None, issue: str | None = None,
              usage: str | None = None, caption_ready: bool | None = None,
              include_revoked: bool = True) -> list[PendingRow]:
        """Look up 待核记录; a missing caption never hides the record."""
        usage_code = normalize_usage(usage) if usage is not None else None
        rows = []
        for row in self.pending_rows():
            if not include_revoked and row.revoked:
                continue
            if fig_id is not None and row.fig_id != fig_id:
                continue
            if issue is not None and row.issue != issue:
                continue
            if usage_code is not None and row.usage != usage_code:
                continue
            if caption_ready is not None and \
                    row.caption_ready != caption_ready:
                continue
            rows.append(row)
        return rows

    @property
    def issuance_events(self) -> list[IssuanceEvent]:
        return list(self._issuances)

    @property
    def return_decisions(self) -> list[ReturnDecision]:
        return list(self._returns)

    @property
    def licenses(self) -> dict[str, License]:
        return dict(self._licenses)

    @property
    def usage_receipts(self) -> list[UsageReceipt]:
        return list(self._usage)

    def conflict_report(self) -> ConflictReport:
        report = reconcile_markers(self._markers)
        items = list(report.items) + list(self._guard_conflicts)
        items.sort(key=lambda item: (item.seq, item.code, item.rid, item.key))
        merged = ConflictReport(items=items, claims=report.claims)
        return merged

    def snapshot(self) -> dict:
        report = self.conflict_report()
        return {
            "pending": [row.to_dict() for row in self.pending_rows()],
            "licenses": [asdict(license_obj)
                         for license_obj in self._licenses.values()],
            "issuance_events": [asdict(event) for event in self._issuances],
            "return_decisions": [asdict(decision)
                                 for decision in self._returns],
            "revocation_events": [asdict(event)
                                  for event in self._revocation_events],
            "usage": [asdict(receipt) for receipt in self._usage],
            "conflicts": [asdict(item) for item in report.items],
            "counts": report.counts,
            "severity_counts": report.severity_counts,
        }

    # ------------------------------------------------------------------ #
    # editor decisions: confirm-issue and return
    # ------------------------------------------------------------------ #
    def confirm_issue(self, rid: str, *, editor: str | None = None,
                       confirmed: tuple[str, str, str] | None = None
                       ) -> License:
        editor = editor or self._editor
        decision = self._decisions.get(rid)
        if isinstance(decision, ReturnDecision):
            raise DecisionLocked(
                f"{rid} 已签署退回决定 #{decision.seq}，不能再签发")
        if isinstance(decision, IssuanceEvent):
            license_obj = self._licenses[decision.license_id]
            if confirmed is not None:
                self._check_confirmation(license_obj, confirmed)
            return license_obj

        row = self.get_pending(rid)
        if row.revoked:
            raise RecordRevoked(f"{rid} 已收到撤签标记，不能签发")
        if confirmed is not None:
            self._check_confirmation(row, confirmed)

        self._issue_seq += 1
        license_id = f"LIC-{self._issue_seq:06d}"
        license_obj = License(
            license_id=license_id, rid=rid, issue=row.issue,
            fig_id=row.fig_id, usage=row.usage, quota=row.times,
            issued_seq=self._issue_seq, editor=editor)
        event = IssuanceEvent(
            seq=self._issue_seq, license_id=license_id, rid=rid,
            issue=row.issue, fig_id=row.fig_id, usage=row.usage,
            times=row.times, editor=editor)
        self._licenses[license_id] = license_obj
        self._license_by_rid[rid] = license_id
        self._decisions[rid] = event
        self._issuances.append(event)
        return license_obj

    @staticmethod
    def _check_confirmation(target, confirmed: tuple[str, str, str]) -> None:
        issue, fig_id, usage_token = confirmed
        usage = normalize_usage(usage_token) or usage_token.strip()
        expected = (target.issue, target.fig_id, target.usage)
        given = (issue.strip(), fig_id.strip(), usage)
        if given != expected:
            raise ReviewMismatch(
                f"界面核对结果 {given} 与授权记录 {expected} 不一致，"
                "拒绝签发")

    def return_record(self, rid: str, *, editor: str | None = None,
                       reason: str = "") -> ReturnDecision:
        editor = editor or self._editor
        existing = self._decisions.get(rid)
        if isinstance(existing, ReturnDecision):
            return existing
        if isinstance(existing, IssuanceEvent):
            raise DecisionLocked(
                f"{rid} 已签发许可 {existing.license_id}；退回决定不能覆盖签发，"
                "如需撤回请使用撤签")
        row = self.get_pending(rid)
        self._signed_seq += 1
        decision = ReturnDecision(
            seq=self._signed_seq, rid=rid, editor=editor, reason=reason,
            issue=row.issue, fig_id=row.fig_id, usage=row.usage,
            times=row.times)
        self._decisions[rid] = decision
        self._returns.append(decision)
        return decision

    # ------------------------------------------------------------------ #
    # redemption / quota
    # ------------------------------------------------------------------ #
    def redeem(self, license_id: str, issue: str, usage: str
               ) -> UsageReceipt:
        license_obj = self._licenses.get(license_id)
        if license_obj is None:
            raise LicenseError(f"未知许可: {license_id}")
        usage_code = normalize_usage(usage) or usage.strip()
        given_issue = issue.strip()
        if license_obj.status == "revoked":
            raise LicenseRevoked(
                f"许可 {license_id} 已被撤签，不能用于 {given_issue}")
        if given_issue != license_obj.issue:
            raise ScopeViolation(
                f"许可 {license_id} 仅批准期号 {license_obj.issue}，"
                f"不能用于期号 {given_issue}",
                allowed_issue=license_obj.issue,
                allowed_usage=license_obj.usage,
                given_issue=given_issue, given_usage=usage_code)
        if usage_code != license_obj.usage:
            label = {"cover": "封面", "inner": "内页"}.get(
                license_obj.usage, license_obj.usage)
            raise ScopeViolation(
                f"许可 {license_id} 仅批准{label}用途，不能用于 {usage}",
                allowed_issue=license_obj.issue,
                allowed_usage=license_obj.usage,
                given_issue=given_issue, given_usage=usage_code)
        if license_obj.used >= license_obj.quota:
            raise LicenseExhausted(
                f"许可 {license_id} 的 {license_obj.quota} 次名额已用完")
        license_obj.used += 1
        receipt = UsageReceipt(
            seq=len(self._usage) + 1, license_id=license_id,
            rid=license_obj.rid, issue=license_obj.issue,
            fig_id=license_obj.fig_id, usage=license_obj.usage,
            use_no=license_obj.used)
        self._usage.append(receipt)
        return receipt

    def redeem_key(self, fig_id: str, issue: str, usage: str
                   ) -> UsageReceipt:
        candidates = [lic for lic in self._licenses.values()
                      if lic.fig_id == fig_id and lic.status == "issued"]
        if not candidates:
            raise LicenseError(f"图片 {fig_id} 没有有效许可")
        exact = [lic for lic in candidates if lic.issue == issue]
        target = (exact or candidates)[0]
        return self.redeem(target.license_id, issue, usage)

    # ------------------------------------------------------------------ #
    # durable state for the CLI workflow
    # ------------------------------------------------------------------ #
    def export_state(self) -> dict:
        return {
            "schema": "magflow-license-state/1",
            "issue_seq": self._issue_seq,
            "signed_seq": self._signed_seq,
            "decisions": [
                {"kind": "issue", "event": asdict(decision)}
                if isinstance(decision, IssuanceEvent)
                else {"kind": "return", "decision": asdict(decision)}
                for decision in self._decisions.values()],
            "licenses": [asdict(license_obj)
                         for license_obj in self._licenses.values()],
            "usage": [asdict(receipt) for receipt in self._usage],
        }

    def load_state(self, payload: dict) -> None:
        if payload.get("schema") != "magflow-license-state/1":
            raise LicenseError("无法识别的版权台状态文件")
        self._issue_seq = int(payload.get("issue_seq", 0))
        self._signed_seq = int(payload.get("signed_seq", 0))
        for raw_license in payload.get("licenses", []):
            license_obj = License(**raw_license)
            self._licenses[license_obj.license_id] = license_obj
            self._license_by_rid[license_obj.rid] = license_obj.license_id
        for raw_receipt in payload.get("usage", []):
            self._usage.append(UsageReceipt(**raw_receipt))
        for entry in payload.get("decisions", []):
            if entry["kind"] == "issue":
                event = IssuanceEvent(**entry["event"])
                self._decisions[event.rid] = event
                self._issuances.append(event)
            else:
                decision = ReturnDecision(**entry["decision"])
                self._decisions[decision.rid] = decision
                self._returns.append(decision)
