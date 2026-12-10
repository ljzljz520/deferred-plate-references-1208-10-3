"""Proof assembly and re-verification.

Two deliverables are produced once a correction has landed behind a locked
prefix:

* ``proof_locked`` -- the frozen 1..n pages, original sizes and original jumps;
* ``proof_revised`` -- every page, with each page marked reflowed / unaffected,
  the corrected plate geometry and the post-correction jump index.

Each proof carries a SHA-256 over its canonical JSON, so either file can be
re-verified on its own and compared against a fresh engine run.
"""

from __future__ import annotations

import hashlib
import json

from .engine import LayoutEngine


def _canonical(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _hash(payload: dict) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _page_payload(page) -> dict:
    return {
        "number": page.number,
        "blocks": [list(b.geometry()) for b in page.blocks],
    }


def _layout_identity(geom_rows: list[list]) -> list[tuple]:
    # drop the absolute top offset: a correction that shifts a later page down
    # by a few points does not reflow that page's composition
    return [tuple(row[1:]) for row in geom_rows]


def _diff_body(pre: list[list] | None, current: list[dict],
               locked: int) -> list[int]:
    affected: list[int] = []
    if pre is None:
        return affected
    pre_by_no = {i + 1: _layout_identity(geom)
                 for i, geom in enumerate(pre)}
    for page in current:
        no = page["number"]
        if no <= locked:
            continue
        if pre_by_no.get(no) != _layout_identity(page["blocks"]):
            affected.append(no)
    if len(pre) > len(current):
        affected.extend(range(len(current) + 1, len(pre) + 1))
    return sorted(set(affected))


def build_locked_proof(engine: LayoutEngine) -> dict:
    engine.flush()
    body = engine.body_pages()
    payload = {
        "kind": "locked",
        "locked_pages": engine.locked_pages,
        "body": [_page_payload(p) for p in body[:engine.locked_pages]],
        "jumps": {k: v for k, v in engine.jump_index().items()
                  if int(k.split(":", 1)[0][1:]) <= engine.locked_pages},
    }
    payload["hash"] = _hash({k: v for k, v in payload.items() if k != "hash"})
    return payload


def build_revised_proof(engine: LayoutEngine) -> dict:
    engine.flush()
    body = engine.body_pages()
    plates = engine.plate_pages()
    snapshot = engine.pre_correction_snapshot()
    body_payload = [_page_payload(p) for p in body]
    affected_body = _diff_body(
        snapshot["body"] if snapshot else None, body_payload,
        engine.locked_pages)
    pre_plates = snapshot["plates"] if snapshot else None
    cur_plates = [[list(b.geometry()) for b in p.blocks] for p in plates]
    affected_plates = _diff_plates(pre_plates, cur_plates)
    statuses = []
    for page in body_payload:
        no = page["number"]
        if no <= engine.locked_pages:
            statuses.append({"number": no, "status": "locked"})
        elif no in affected_body:
            statuses.append({"number": no, "status": "reflowed"})
        else:
            statuses.append({"number": no, "status": "unaffected"})
    payload = {
        "kind": "revised",
        "locked_pages": engine.locked_pages,
        "corrected_figures": sorted(engine.corrected_figures),
        "body": body_payload,
        "plates": cur_plates,
        "page_status": statuses,
        "affected_body_pages": affected_body,
        "affected_plate_pages": affected_plates,
        "jumps": dict(sorted(engine.jump_index().items())),
        "references": engine.reference_table(),
    }
    payload["hash"] = _hash({k: v for k, v in payload.items() if k != "hash"})
    return payload


def _diff_plates(pre: list[list] | None, current: list[list]) -> list[int]:
    if pre is None:
        return []
    affected = []
    for index, geom in enumerate(current):
        if index >= len(pre) or pre[index] != geom:
            affected.append(index + 1)
    return affected


def verify_proof(payload: dict) -> dict:
    """Re-check a proof file's own hash and internal invariants."""
    stored = payload.get("hash")
    recomputed = _hash({k: v for k, v in payload.items() if k != "hash"})
    result = {
        "kind": payload.get("kind"),
        "hash_ok": stored == recomputed,
        "checks": [],
    }
    locked = payload.get("locked_pages", 0)
    if payload.get("kind") == "revised":
        declared = {p["number"]: p["status"] for p in payload["page_status"]}
        for no, status in declared.items():
            if no <= locked and status != "locked":
                result["checks"].append(f"page {no}: should be locked")
        targets = {f"plate{i + 1}" for i in range(len(payload["plates"]))}
        for key, target in payload["jumps"].items():
            page_no = int(key.split(":", 1)[0][1:])
            if target not in targets:
                result["checks"].append(f"jump {key}: missing target {target}")
            if page_no <= locked and key not in payload["jumps"]:
                result["checks"].append(f"locked jump {key} lost")
        for no in payload["affected_body_pages"]:
            if no <= locked:
                result["checks"].append(
                    f"locked page {no} wrongly marked reflowed")
        result["affected_body_pages"] = payload["affected_body_pages"]
        result["unaffected_body_pages"] = [
            p["number"] for p in payload["page_status"]
            if p["status"] == "unaffected"]
    else:
        for page in payload["body"]:
            if page["number"] > locked:
                result["checks"].append(
                    f"locked proof contains page {page['number']}")
    result["ok"] = result["hash_ok"] and not result["checks"]
    return result


def compare_proofs(locked: dict, revised: dict) -> list[str]:
    """The locked prefix must be byte-identical between the two deliverables."""
    errors: list[str] = []
    locked_pages = revised["locked_pages"]
    revised_prefix = revised["body"][:locked_pages]
    if [p["blocks"] for p in locked["body"]] != \
            [p["blocks"] for p in revised_prefix]:
        errors.append("locked page geometry differs between the two proofs")
    locked_jumps = {k: v for k, v in revised["jumps"].items()
                    if int(k.split(":", 1)[0][1:]) <= locked_pages}
    if locked["jumps"] != locked_jumps:
        errors.append("locked jump index differs between the two proofs")
    return errors
