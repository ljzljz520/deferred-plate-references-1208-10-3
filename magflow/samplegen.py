"""Deterministic 30-page sample magazine generator.

The feed deliberately exercises every required condition:

* plate declarations are emitted only after the whole body has flowed, so
  every figure is first seen as a reserved placeholder;
* two non-adjacent figures share the same Chinese caption title but carry
  distinct ids, and may never bind to the wrong reference;
* one plate block is cut off before its @@ENDPLATE, so its placeholder must
  remain untouched;
* page 5 is locked before a formal size correction reflows the suffix.
"""

from __future__ import annotations

import json

from .engine import LayoutEngine
from .grammar import (
    FIELD_SEP,
    PLATE_CLOSE,
    PLATE_OPEN,
    REF_CLOSE,
    REF_OPEN,
)
from .parser import IncrementalParser

GLYPHS = "雜誌排樣圖版題簽漢字聲韻墨香校對版式留白邊欄鋪陳章法"
COMMON_TITLE = "春江花月夜"
FIG_COUNT = 24
SECTIONS = 30
TARGET_PAGES = 30
TRUNCATED_FIG = "FIG021"
CORRECT_FIG = "FIG007"
LOCK_PAGE = 5


def _glyph_line(rng, length: int) -> str:
    return "".join(rng[i % len(GLYPHS)] for i in range(length))


def _ref(fig_id: str, caption: str, width: int, height: int) -> str:
    return (REF_OPEN + FIELD_SEP.join(
        (fig_id, caption, str(width), str(height))) + REF_CLOSE)


def _fig_specs(rng) -> dict[str, dict]:
    specs: dict[str, dict] = {}
    for index in range(1, FIG_COUNT + 1):
        fig_id = f"FIG{index:03d}"
        width = 180 + (index * 37) % 220
        height = 120 + (index * 53) % 260
        if fig_id == "FIG009":
            caption = COMMON_TITLE
        elif fig_id == "FIG014":
            caption = COMMON_TITLE
        else:
            caption = "題簽" + _glyph_line(rng, 4 + index % 5)
        specs[fig_id] = {"caption": caption, "width": width, "height": height}
    return specs


def _body_lines(specs: dict[str, dict], rng,
                height_scale: float = 1.0) -> list[str]:
    lines: list[str] = []
    truncated_refs = 0
    for section in range(1, SECTIONS + 1):
        paragraph_count = 1 + (section * 3) % 2
        for p in range(paragraph_count):
            lines.append(_glyph_line(rng, 28 + (section + p) % 12))
        refs = [
            f"FIG{1 + (section * 3 + k) % FIG_COUNT:03d}" for k in range(2)
        ]
        # guarantee the truncated figure has a live placeholder in the body
        if section == 11 and TRUNCATED_FIG not in refs:
            refs[1] = TRUNCATED_FIG
            truncated_refs += 1
        # guarantee both same-title figures are actually referenced, so the
        # no-usurpation rule is exercised on real placeholders
        if section == 3:
            refs[0] = "FIG009"
        if section == 6:
            refs[0] = "FIG014"
        ref_line = "引用" + "".join(
            _ref(fig, specs[fig]["caption"], specs[fig]["width"],
                 max(40, int(specs[fig]["height"] * height_scale)))
            for fig in refs) + "句讀"
        lines.append(ref_line)
    return lines


def _count_pages(lines: list[str]) -> int:
    parser = IncrementalParser()
    engine = LayoutEngine()
    for event in parser.feed(("\n".join(lines) + "\n").encode("utf-8")):
        engine.apply(event)
    for event in parser.close():
        engine.apply(event)
    engine.flush()
    return len(engine.body_pages())


def _with_filler(lines: list[str], filler: list[str], extra: int) -> list[str]:
    out = list(lines)
    for k in range(extra):
        out.insert(k * 5, filler[k % len(filler)])
    return out


def _tune_to_thirty_pages(specs: dict[str, dict],
                          rng) -> tuple[list[str], dict[str, int]]:
    """Return body lines plus the height map that yields exactly 30 pages."""
    scales = [1.0, 0.85, 0.7, 0.55, 0.45, 0.35, 0.28, 0.22, 0.18]
    chosen_lines: list[str] | None = None
    chosen_scale = 1.0
    for scale in scales:
        lines = _body_lines(specs, rng, height_scale=scale)
        if _count_pages(lines) <= TARGET_PAGES:
            chosen_lines, chosen_scale = lines, scale
            break
    if chosen_lines is None:
        raise RuntimeError("cannot fit sample into 30 pages at any scale")

    heights = {
        fig: max(40, int(spec["height"] * chosen_scale))
        for fig, spec in specs.items()}
    base_pages = _count_pages(chosen_lines)
    if base_pages == TARGET_PAGES:
        return chosen_lines, heights

    filler = [_glyph_line(rng, 60) for _ in range(8)]

    def page_count(extra: int) -> int:
        return _count_pages(_with_filler(chosen_lines, filler, extra))

    lo, hi = 0, 120
    if page_count(hi) < TARGET_PAGES:
        raise RuntimeError("sample cannot reach 30 pages with filler")
    while lo < hi:
        mid = (lo + hi) // 2
        if page_count(mid) < TARGET_PAGES:
            lo = mid + 1
        else:
            hi = mid
    if page_count(lo) != TARGET_PAGES:
        raise RuntimeError(
            f"no filler count yields {TARGET_PAGES} pages; "
            f"natural={base_pages}, nearest={page_count(lo)}")
    return _with_filler(chosen_lines, filler, lo), heights


def build_sample(seed: int = 20261210) -> tuple[bytes, dict]:
    rng = [chr((seed * (i + 7)) % 0x4E00 + 0x4E00) for i in range(64)]
    specs = _fig_specs(rng)
    body_lines, tuned_heights = _tune_to_thirty_pages(specs, rng)
    for fig_id, height in tuned_heights.items():
        specs[fig_id]["height"] = height

    stream_lines = list(body_lines)
    # late, well-formed plate declarations
    for fig_id, spec in specs.items():
        if fig_id == TRUNCATED_FIG:
            continue
        stream_lines.append(
            PLATE_OPEN + FIELD_SEP + FIELD_SEP.join(
                (fig_id, str(spec["width"]), str(spec["height"]))))
        stream_lines.append(spec["caption"] + "圖版說明補遲到場")
        stream_lines.append(PLATE_CLOSE)
    # truncated declaration: closing marker and part of the tail are missing
    bad = specs[TRUNCATED_FIG]
    stream_lines.append(
        PLATE_OPEN + FIELD_SEP + FIELD_SEP.join(
            (TRUNCATED_FIG, str(bad["width"]), str(bad["height"]))))
    stream_lines.append("未傳完的說明尾")
    stream_lines.append("@@LOCK " + str(LOCK_PAGE))
    corrected = dict(specs[CORRECT_FIG])
    corrected["new_width"] = min(440, corrected["width"] + 120)
    corrected["new_height"] = 560
    stream_lines.append(
        "@@CORRECT" + FIELD_SEP.join(
            (CORRECT_FIG, str(corrected["new_width"]),
             str(corrected["new_height"]))))

    metadata = {
        "pages": TARGET_PAGES,
        "lock_page": LOCK_PAGE,
        "figures": specs,
        "truncated_figure": TRUNCATED_FIG,
        "corrected_figure": {
            "fig_id": CORRECT_FIG,
            "old_width": corrected["width"],
            "old_height": corrected["height"],
            "new_width": corrected["new_width"],
            "new_height": corrected["new_height"],
        },
        "shared_title_figures": ["FIG009", "FIG014"],
        "shared_title": COMMON_TITLE,
        "forward_reference": {"fig_id": "FIG023", "lead_sections": 2},
        "encoding": "utf-8",
    }
    return ("\n".join(stream_lines) + "\n").encode("utf-8"), metadata


def build_large_sample(target_bytes: int = 8 * 1024 * 1024,
                       seed: int = 777) -> bytes:
    """Bulk body-only feed for throughput and latency benchmarks."""
    rng = [chr((seed * (i + 3)) % 0x4E00 + 0x4E00) for i in range(64)]
    specs = _fig_specs(rng)
    lines: list[str] = []
    total = 0
    section = 1
    while total < target_bytes:
        lines.append(_glyph_line(rng, 70))
        fig_id = f"FIG{1 + section % FIG_COUNT:03d}"
        spec = specs[fig_id]
        lines.append("引" + _ref(fig_id, spec["caption"], spec["width"],
                                 spec["height"]))
        total += len(lines[-2].encode()) + len(lines[-1].encode()) + 2
        if section % 12 == 0:
            lines.append("@@BREAK")
        section += 1
    for fig_id, spec in specs.items():
        lines.append(
            PLATE_OPEN + FIELD_SEP + FIELD_SEP.join(
                (fig_id, str(spec["width"]), str(spec["height"]))))
        lines.append(spec["caption"])
        lines.append(PLATE_CLOSE)
    return ("\n".join(lines) + "\n").encode("utf-8")


def write_sample(directory: str) -> tuple[str, str]:
    import os
    data, metadata = build_sample()
    feed_path = os.path.join(directory, "sample30.utf8")
    meta_path = os.path.join(directory, "sample30.meta.json")
    with open(feed_path, "wb") as handle:
        handle.write(data)
    with open(meta_path, "w", encoding="utf-8") as handle:
        json.dump(metadata, handle, ensure_ascii=False, indent=2, sort_keys=True)
    return feed_path, meta_path
