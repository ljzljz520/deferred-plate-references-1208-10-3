"""Incremental layout engine.

Body pages flow vertically; every inline figure reference reserves a slot
identified by figure id, so a same-named plate two pages away can never usurp
it.  Plate declarations arriving late only fill an already reserved slot.
A LOCK freezes the 1..n page prefix as a proof: later size corrections reflow
the editable suffix only, and the locked pages keep their original geometry
and their original jump indices.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field

from .grammar import (
    BreakEvent,
    CorrectInstruction,
    LockInstruction,
    PlateInstruction,
    RefEvent,
    TextEvent,
)

PAGE_WIDTH = 480
PAGE_HEIGHT = 680
MARGIN = 24
LINE_HEIGHT = 16
TEXT_COLUMN = PAGE_WIDTH - 2 * MARGIN
FULLWIDTH = 2.0
HALFWIDTH = 1.0
BLOCK_GAP = 10


@dataclass
class Block:
    kind: str  # "text" | "figure"
    top: int
    height: int
    width: int
    fig_id: str | None = None
    caption: str = ""
    declared: bool = False
    truncated: bool = False
    seq: int = 0

    def geometry(self) -> tuple:
        return (self.kind, self.top, self.height, self.width, self.fig_id,
                self.caption, self.declared, self.truncated, self.seq)


@dataclass
class Page:
    number: int
    blocks: list[Block] = field(default_factory=list)


def char_width(ch: str) -> float:
    code = ord(ch)
    if code < 0x20 or (0xFF01 <= code <= 0xFF60) or code >= 0x2E80:
        return FULLWIDTH
    return HALFWIDTH


def wrap_lines(text: str) -> list[str]:
    lines: list[str] = []
    current = ""
    used = 0.0
    for ch in text:
        w = char_width(ch)
        if used + w > TEXT_COLUMN and current:
            lines.append(current)
            current, used = "", 0.0
        current += ch
        used += w
    if current:
        lines.append(current)
    return lines


class LayoutEngine:
    def __init__(self) -> None:
        # canonical flow: Block ("text"/"figure") or BreakEvent
        self._items: list = []
        self._figures: dict[str, Block] = {}
        self._body_pages: list[Page] = []
        self._plate_pages: list[Page] = []
        self._jumps: dict[str, str] = {}
        self._locked_pages = 0
        self._frozen_pages: list[Page] = []
        self._frozen_jumps: dict[str, str] = {}
        self._flow_cut = 0
        self._locked_ref_seq = 0
        self._dirty = False
        self._ref_seq = 0
        self._ref_table: list[dict] = []
        self._corrected: set[str] = set()
        self._pre_correction: dict | None = None

    # ------------------------------------------------------------------ #
    # event ingestion
    # ------------------------------------------------------------------ #
    def apply(self, event) -> None:
        if isinstance(event, TextEvent):
            for line in wrap_lines(event.text):
                self._items.append(Block("text", 0, LINE_HEIGHT, TEXT_COLUMN,
                                         caption=line))
            self._dirty = True
        elif isinstance(event, BreakEvent):
            self._items.append(BreakEvent())
            self._dirty = True
        elif isinstance(event, RefEvent):
            self._ref_seq += 1
            block = Block(
                kind="figure", top=0, height=event.height, width=event.width,
                fig_id=event.fig_id, caption=event.caption, seq=self._ref_seq)
            self._figures[event.fig_id] = block
            self._items.append(block)
            self._ref_table.append({
                "fig_id": event.fig_id,
                "caption": event.caption,
                "width": event.width,
                "height": event.height,
                "declared": False,
                "truncated": False,
                "ref_seq": self._ref_seq,
            })
            self._dirty = True
        elif isinstance(event, PlateInstruction):
            if event.truncated:
                # tail never finished: keep whatever placeholder already exists
                return
            block = self._figures.get(event.fig_id)
            if block is None:
                # plate declared before any body reference: reserve it anyway
                self._ref_seq += 1
                block = Block(
                    kind="figure", top=0, height=event.height, width=event.width,
                    fig_id=event.fig_id, caption=event.caption, seq=self._ref_seq)
                self._figures[event.fig_id] = block
                self._ref_table.append({
                    "fig_id": event.fig_id, "caption": event.caption,
                    "width": event.width, "height": event.height,
                    "declared": True, "truncated": False, "ref_seq": self._ref_seq})
            else:
                block.declared = True
                block.caption = event.caption
                for row in self._ref_table:
                    if row["fig_id"] == event.fig_id and not row["declared"]:
                        row["declared"] = True
                        row["caption"] = event.caption
                        break
            self._dirty = True
        elif isinstance(event, CorrectInstruction):
            self._register_correction(event.fig_id)
            block = self._figures.get(event.fig_id)
            if block is not None:
                block.width = event.width
                block.height = event.height
            for row in self._ref_table:
                if row["fig_id"] == event.fig_id and \
                        row["ref_seq"] > self._locked_ref_seq:
                    row["width"] = event.width
                    row["height"] = event.height
            self._corrected.add(event.fig_id)
            self._dirty = True
        elif isinstance(event, LockInstruction):
            self._lock(event.page)

    # ------------------------------------------------------------------ #
    # locking and corrections
    # ------------------------------------------------------------------ #
    def _register_correction(self, fig_id: str) -> None:
        if self._pre_correction is not None or self._corrected:
            return
        self.flush()
        self._pre_correction = {
            "body": [[b.geometry() for b in p.blocks] for p in self._body_pages],
            "plates": [[b.geometry() for b in p.blocks] for p in self._plate_pages],
        }

    def _lock(self, page: int) -> None:
        self.flush()
        if page <= self._locked_pages or page > len(self._body_pages):
            return
        cut = 0
        for number in range(1, page + 1):
            cut += len(self._body_pages[number - 1].blocks)
        # include break markers sitting between prefix blocks
        blocks_seen = 0
        cut_index = len(self._items)
        for index, item in enumerate(self._items):
            if isinstance(item, Block):
                blocks_seen += 1
                if blocks_seen == cut:
                    cut_index = index + 1
                    break
        self._flow_cut = cut_index
        self._locked_pages = page
        self._frozen_pages = copy.deepcopy(self._body_pages[:page])
        self._frozen_jumps = dict(self._jumps)
        self._locked_ref_seq = max(
            (block.seq for frozen in self._frozen_pages
             for block in frozen.blocks if block.kind == "figure"),
            default=0)
        # Detach frozen blocks from the mutable canonical flow.  A figure id
        # can occur both inside the locked prefix and on later editable pages,
        # so every suffix occurrence is swapped onto its own mutable copy that
        # the figure registry keeps pointing at; later corrections then update
        # the editable copy while the frozen copy keeps its original size.
        frozen_ids = {
            block.fig_id for frozen in self._frozen_pages
            for block in frozen.blocks if block.fig_id}
        for index in range(cut_index, len(self._items)):
            item = self._items[index]
            if isinstance(item, Block) and item.fig_id in frozen_ids:
                detached = copy.deepcopy(item)
                self._items[index] = detached
                self._figures[item.fig_id] = detached
        self._dirty = False

    # ------------------------------------------------------------------ #
    # reflow
    # ------------------------------------------------------------------ #
    def flush(self) -> None:
        if not self._dirty:
            return
        self._reflow_body()
        self._reflow_plates()
        self._rebuild_jumps()
        self._dirty = False

    def _reflow_body(self) -> None:
        pages: list[Page] = []
        if self._locked_pages:
            pages = copy.deepcopy(self._frozen_pages)
        items = self._items[self._flow_cut:] if self._locked_pages else self._items

        def new_page() -> Page:
            page = Page(len(pages) + 1)
            pages.append(page)
            return page

        page = pages[-1] if pages else new_page()
        cursor = MARGIN + sum(b.height + BLOCK_GAP for b in page.blocks)
        for item in items:
            if isinstance(item, BreakEvent):
                page = new_page()
                cursor = MARGIN
                continue
            height = item.height
            if cursor + height > PAGE_HEIGHT - MARGIN:
                page = new_page()
                cursor = MARGIN
            item.top = cursor
            page.blocks.append(item)
            cursor += height + BLOCK_GAP
        self._body_pages = pages

    def _reflow_plates(self) -> None:
        # slots are reserved in reference order (block.seq), so a plate page
        # number never shifts when another declaration arrives late
        ordered = sorted(
            (b for b in self._figures.values() if b.declared),
            key=lambda b: b.seq)
        pages: list[Page] = []
        page = Page(1)
        cursor = MARGIN
        for block in ordered:
            height = block.height + 2 * LINE_HEIGHT + BLOCK_GAP
            if cursor + height > PAGE_HEIGHT - MARGIN:
                pages.append(page)
                page = Page(len(pages) + 1)
                cursor = MARGIN
            slot = Block(
                kind="figure", top=cursor, height=height, width=block.width,
                fig_id=block.fig_id, caption=block.caption,
                declared=True, truncated=block.truncated, seq=block.seq)
            page.blocks.append(slot)
            cursor += height + BLOCK_GAP
        pages.append(page)
        self._plate_pages = pages

    def _page_jumps(self, pages: list[Page],
                    plate_page: dict[str, int]) -> dict[str, str]:
        jumps: dict[str, str] = {}
        for page in pages:
            for slot, block in enumerate(page.blocks, start=1):
                if block.kind == "figure" and block.fig_id in plate_page:
                    jumps[f"p{page.number}:b{slot}"] = (
                        f"plate{plate_page[block.fig_id]}")
        return jumps

    def _rebuild_jumps(self) -> None:
        plate_page: dict[str, int] = {}
        for page in self._plate_pages:
            for block in page.blocks:
                plate_page[block.fig_id] = page.number
        if self._locked_pages:
            # discard every stale suffix key first: reflow can remove or
            # renumber in-page slots, then rebuild the editable prefix against
            # the post-correction plate layout; the frozen prefix is untouched
            jumps = {
                key: target for key, target in self._frozen_jumps.items()
                if int(key.split(":", 1)[0][1:]) <= self._locked_pages}
            jumps.update(self._page_jumps(
                self._body_pages[self._locked_pages:], plate_page))
        else:
            jumps = self._page_jumps(self._body_pages, plate_page)
        self._jumps = jumps

    # ------------------------------------------------------------------ #
    # read side
    # ------------------------------------------------------------------ #
    def reference_table(self) -> list[dict]:
        self.flush()
        return copy.deepcopy(self._ref_table)

    def jump_index(self) -> dict[str, str]:
        self.flush()
        return dict(self._jumps)

    def body_pages(self) -> list[Page]:
        self.flush()
        return self._body_pages

    def plate_pages(self) -> list[Page]:
        self.flush()
        return self._plate_pages

    @property
    def locked_pages(self) -> int:
        return self._locked_pages

    @property
    def corrected_figures(self) -> set[str]:
        return set(self._corrected)

    def pre_correction_snapshot(self) -> dict | None:
        return copy.deepcopy(self._pre_correction)

    def state_hash(self) -> str:
        import hashlib
        import json
        self.flush()
        payload = {
            "references": self._ref_table,
            "body": [[b.geometry() for b in p.blocks] for p in self._body_pages],
            "plates": [[b.geometry() for b in p.blocks] for p in self._plate_pages],
            "jumps": dict(sorted(self._jumps.items())),
            "locked": self._locked_pages,
        }
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")).encode("utf-8")).hexdigest()
