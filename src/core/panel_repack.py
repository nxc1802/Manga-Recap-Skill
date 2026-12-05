"""
src/core/panel_repack.py
Minimal deterministic VCS repack engine applying AI VLM `panel_plan.json` decisions:
only merge, split, keep, and 3-group classification (active / context_only / skip).
"""

from __future__ import annotations

from enum import Enum
from pathlib import Path
import shutil
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.core.contact_sheet import ContactSheetGenerator
from src.core.schemas import PanelItem, PanelManifest, PanelStatus, utc_iso_now
from src.core.storage import atomic_write_json, calculate_sha256, load_manifest
from src.core.streaming_segmenter import StreamingSegmenter
from src.core.visual_contract import (
    ASPECT_CONTEXT_ONLY_MAX,
    ASPECT_FOCUS_MAX,
    ASPECT_REVIEW_MIN,
    ASPECT_SCROLL_MAX,
    AspectTier,
    Region,
    classify_panel_aspect,
)

SCROLL_VIEWPORT_H_OVER_W = ASPECT_FOCUS_MAX
VALID_CROP_EDGES = ("left", "top", "right", "bottom")
MAX_EDGE_TRIM_PCT = 40
MAX_AXIS_TRIM_PCT = 60
MIN_CROP_SPAN = 0.40


def compute_deterministic_motion(width: int, height: int, display_crop: Dict[str, float]) -> str:
    """Derive deterministic motion hint from accepted crop geometry using 4 aspect tiers."""
    info = classify_panel_aspect(width, height, display_crop)
    tier = info["tier"]
    if tier == AspectTier.FOCUS.value:
        return "focus"
    if tier in (AspectTier.SCROLL.value, AspectTier.REVIEW_TALL.value):
        return "scroll"
    return "static"


def summarize_panel_aspect_review(panels: Sequence[PanelItem]) -> Dict[str, Any]:
    """Summarize segmented or repacked panels across the 4 H/W aspect tiers and flag tall panels for review."""
    tier_counts = {
        AspectTier.CONTEXT_ONLY_CANDIDATE.value: 0,
        AspectTier.FOCUS.value: 0,
        AspectTier.SCROLL.value: 0,
        AspectTier.REVIEW_TALL.value: 0,
    }
    context_only_candidates: List[Dict[str, Any]] = []
    review_tall_panels: List[Dict[str, Any]] = []

    for panel in panels:
        if panel.status == PanelStatus.SKIP:
            continue
        meta = panel.evidence_metadata or {}
        display_crop = meta.get("display_crop") if isinstance(meta.get("display_crop"), dict) else None
        info = classify_panel_aspect(panel.width, panel.height, display_crop)
        tier = info["tier"]
        tier_counts[tier] = tier_counts.get(tier, 0) + 1

        if tier == AspectTier.CONTEXT_ONLY_CANDIDATE.value and panel.status == PanelStatus.ACTIVE:
            context_only_candidates.append({
                "panel_id": panel.panel_id,
                "h_over_w": info["h_over_w"],
                "suggested_group": PanelStatus.CONTEXT_ONLY.value,
            })
        elif tier == AspectTier.REVIEW_TALL.value and panel.status == PanelStatus.ACTIVE:
            has_focus_regions = isinstance(meta.get("focus_regions"), list) and len(meta.get("focus_regions")) > 0
            if not meta.get("tall_resolution") and not meta.get("tall_motion_hint") and not has_focus_regions:
                review_tall_panels.append({
                    "panel_id": panel.panel_id,
                    "h_over_w": info["h_over_w"],
                    "suggested_actions": ["single_focus_clamp", "split_at"],
                })

    return {
        "thresholds": {
            "context_only_max": ASPECT_CONTEXT_ONLY_MAX,
            "focus_max": ASPECT_FOCUS_MAX,
            "scroll_max": ASPECT_SCROLL_MAX,
            "review_min": ASPECT_REVIEW_MIN,
        },
        "tier_counts": tier_counts,
        "context_only_candidates": context_only_candidates,
        "review_tall_panels": review_tall_panels,
        "needs_review": bool(review_tall_panels),
    }


class PanelPlanOp(str, Enum):
    KEEP = "keep"
    MERGE = "merge"
    SPLIT = "split"
    SPLIT_AT = "split_at"
    DROP = "drop"


class PanelPlanItem(BaseModel):
    """Single AI VLM structural + classification decision over 1+ raw segmented panels."""

    model_config = ConfigDict(extra="forbid")

    op: PanelPlanOp = PanelPlanOp.KEEP
    source_panel_ids: List[str] = Field(..., min_length=1)
    group: PanelStatus = PanelStatus.ACTIVE
    split_parts: int = Field(default=2, ge=2, le=8)
    split_ratios: Optional[List[float]] = None
    cut_ratios: Optional[List[float]] = None
    tall_motion_hint: Optional[str] = Field(default=None, pattern=r"^(scroll|static|focus)$")
    tall_resolution: Optional[Literal["single_focus_clamp", "scroll", "static"]] = None
    focus_regions: Optional[List[Dict[str, float]]] = None
    crop_edges_pct: Optional[Dict[str, int]] = None
    display_crop: Optional[Dict[str, float]] = None
    crop_safe: bool = True
    text_detection_uncertain: bool = False
    reason: Optional[str] = None

    @model_validator(mode="after")
    def validate_item(self) -> "PanelPlanItem":
        if self.op == PanelPlanOp.MERGE and len(self.source_panel_ids) < 2:
            raise ValueError("merge op requires at least 2 source_panel_ids")
        if self.op != PanelPlanOp.MERGE and len(self.source_panel_ids) != 1:
            raise ValueError(f"{self.op.value} op requires exactly 1 source_panel_id")
        if self.op == PanelPlanOp.DROP:
            self.group = PanelStatus.SKIP
        ratios = self.cut_ratios if self.cut_ratios is not None else self.split_ratios
        if self.op == PanelPlanOp.SPLIT_AT and not ratios:
            raise ValueError("split_at op requires cut_ratios (or split_ratios)")
        if ratios is not None:
            if not ratios or any(r <= 0.0 or r >= 1.0 for r in ratios):
                raise ValueError("cut_ratios/split_ratios values must be strictly between 0.0 and 1.0")
            if sorted(ratios) != list(ratios) or len(set(ratios)) != len(ratios):
                raise ValueError("cut_ratios/split_ratios must be strictly increasing")
        if self.crop_edges_pct is not None and self.display_crop is not None:
            raise ValueError("Specify either crop_edges_pct or display_crop, not both")
        if self.crop_edges_pct is not None:
            unknown = set(self.crop_edges_pct.keys()) - set(VALID_CROP_EDGES)
            if unknown:
                raise ValueError(f"Unknown crop_edges_pct keys: {sorted(unknown)}")
            for edge, val in self.crop_edges_pct.items():
                if isinstance(val, bool) or not isinstance(val, int) or not (0 <= val <= MAX_EDGE_TRIM_PCT):
                    raise ValueError(f"crop_edges_pct[{edge!r}] must be an int in 0..{MAX_EDGE_TRIM_PCT}")
            left = self.crop_edges_pct.get("left", 0)
            right = self.crop_edges_pct.get("right", 0)
            top = self.crop_edges_pct.get("top", 0)
            bottom = self.crop_edges_pct.get("bottom", 0)
            if left + right > MAX_AXIS_TRIM_PCT:
                raise ValueError(f"Horizontal crop_edges_pct sum (left+right={left + right}) exceeds {MAX_AXIS_TRIM_PCT}%")
            if top + bottom > MAX_AXIS_TRIM_PCT:
                raise ValueError(f"Vertical crop_edges_pct sum (top+bottom={top + bottom}) exceeds {MAX_AXIS_TRIM_PCT}%")
        if self.display_crop is not None:
            reg = Region.model_validate(self.display_crop)
            if (reg.x_max - reg.x_min) < MIN_CROP_SPAN or (reg.y_max - reg.y_min) < MIN_CROP_SPAN:
                raise ValueError(f"display_crop span must be >= {MIN_CROP_SPAN} on both axes")
        if self.focus_regions is not None:
            for reg_dict in self.focus_regions:
                Region.model_validate(reg_dict)
        return self


class PanelPlan(BaseModel):
    """Chapter-level AI VLM panel repack & 3-group classification plan."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "4.1.0"
    project_slug: str
    chapter_number: str
    items: List[PanelPlanItem] = Field(..., min_length=1)


def _apply_vlm_crop_metadata(
    meta: Dict[str, Any],
    item: PanelPlanItem,
    width: int,
    height: int,
) -> None:
    """Populate VLM-authored classification & crop metadata and strip legacy Decision API keys."""
    meta["authored_by"] = "vlm"
    meta["decision_valid"] = True
    meta["crop_safe"] = item.crop_safe
    meta["text_detection_uncertain"] = item.text_detection_uncertain
    for legacy_key in (
        "decision_model",
        "decision_policy",
        "crop_confidence",
        "raw_crop_edges_pct",
        "group_confidence",
        "crop_policy_version",
        "review_reason",
    ):
        meta.pop(legacy_key, None)

    if item.group == PanelStatus.ACTIVE:
        if item.crop_edges_pct is not None:
            edges = {k: int(item.crop_edges_pct.get(k, 0)) for k in VALID_CROP_EDGES}
            box = {
                "x_min": round(edges["left"] / 100.0, 4),
                "y_min": round(edges["top"] / 100.0, 4),
                "x_max": round(1.0 - edges["right"] / 100.0, 4),
                "y_max": round(1.0 - edges["bottom"] / 100.0, 4),
            }
            meta["crop_edges_pct"] = edges
            meta["display_crop"] = box
            meta["crop_method"] = "vlm_4sided_pct"
        elif item.display_crop is not None:
            reg = Region.model_validate(item.display_crop)
            box = {
                "x_min": round(reg.x_min, 4),
                "y_min": round(reg.y_min, 4),
                "x_max": round(reg.x_max, 4),
                "y_max": round(reg.y_max, 4),
            }
            meta["display_crop"] = box
            meta["crop_method"] = "vlm_display_crop"
            meta.pop("crop_edges_pct", None)
        else:
            box = {"x_min": 0.0, "y_min": 0.0, "x_max": 1.0, "y_max": 1.0}
            meta["display_crop"] = box
            meta["crop_method"] = "vlm_full_frame"
            meta.pop("crop_edges_pct", None)
        aspect_info = classify_panel_aspect(width, height, box)
        meta["aspect_tier"] = aspect_info["tier"]
        meta["h_over_w"] = aspect_info["h_over_w"]
        if item.tall_resolution is not None:
            meta["tall_resolution"] = item.tall_resolution
        if item.focus_regions is not None:
            meta["focus_regions"] = [Region.model_validate(r).model_dump() for r in item.focus_regions]
        meta["tall_motion_hint"] = item.tall_motion_hint or compute_deterministic_motion(width, height, box)
    else:
        for crop_key in ("display_crop", "crop_edges_pct", "crop_method", "tall_motion_hint", "aspect_tier", "h_over_w", "tall_resolution"):
            meta.pop(crop_key, None)


def _compute_split_intervals(
    v_start: int,
    v_end: int,
    split_parts: int,
    split_ratios: Optional[List[float]],
    row_vars: Optional[np.ndarray],
) -> List[Tuple[int, int]]:
    """Computes balanced or ratio-guided VCS sub-intervals, snapping slightly to local min variance."""
    height = v_end - v_start
    if height < 16:
        return [(v_start, v_end)]

    ratios = split_ratios if split_ratios else [i / float(split_parts) for i in range(1, split_parts)]
    cuts = [v_start]
    snap_radius = max(12, int(round(height * 0.03)))

    for r in ratios:
        target_y = v_start + int(round(height * r))
        if row_vars is not None and len(row_vars) > 0:
            lo = max(cuts[-1] + 8, target_y - snap_radius)
            hi = min(v_end - 8, target_y + snap_radius)
            if hi > lo and hi <= len(row_vars):
                best_offset = int(np.argmin(row_vars[lo:hi]))
                target_y = lo + best_offset
        if cuts[-1] < target_y < v_end:
            cuts.append(target_y)
    cuts.append(v_end)
    return [(cuts[i], cuts[i + 1]) for i in range(len(cuts) - 1) if cuts[i + 1] > cuts[i]]


def _recover_interrupted_repack(chap_dir: Path) -> None:
    """Restores backup directories if a prior repack crashed mid-swap and prunes stale staging dirs."""
    panels_dir = chap_dir / "panels"
    sheets_dir = chap_dir / "contact_sheets"
    backup_panels = chap_dir / ".repack_backup_panels"
    backup_sheets = chap_dir / ".repack_backup_sheets"
    if backup_panels.exists() and not panels_dir.exists():
        backup_panels.replace(panels_dir)
    elif backup_panels.exists():
        shutil.rmtree(backup_panels, ignore_errors=True)
    if backup_sheets.exists() and not sheets_dir.exists():
        backup_sheets.replace(sheets_dir)
    elif backup_sheets.exists():
        shutil.rmtree(backup_sheets, ignore_errors=True)
    for stale in (
        chap_dir / ".repack_panels_tmp",
        chap_dir / ".repack_stage_panels",
        chap_dir / ".repack_stage_sheets",
    ):
        if stale.exists():
            shutil.rmtree(stale, ignore_errors=True)


def apply_panel_plan(
    chapter_dir: Path,
    plan: PanelPlan,
    target_width: int = 1080,
    cell_size: int = 480,
    grid_cols: int = 4,
    grid_rows: int = 4,
    regenerate_sheets: bool = True,
) -> Dict[str, Any]:
    """
    Applies AI VLM `panel_plan.json` directly against raw pages via VCS coordinates.
    Uses a metadata-only fast path when no split/merge structural changes occur, and stages
    multi-file structural repacks with backup/restore recovery before atomic swap.
    """
    chap_dir = Path(chapter_dir)
    _recover_interrupted_repack(chap_dir)

    manifest = load_manifest(chap_dir)
    if manifest is None or not manifest.panels:
        raise ValueError(f"Missing or empty manifest.json in {chap_dir}")
    if plan.project_slug != manifest.project_slug or str(plan.chapter_number) != str(manifest.chapter_number):
        raise ValueError("PanelPlan project/chapter mismatch with manifest.json")

    by_id: Dict[str, PanelItem] = {p.panel_id: p for p in manifest.panels}
    order_idx: Dict[str, int] = {p.panel_id: i for i, p in enumerate(manifest.panels)}

    seen: List[str] = []
    for item in plan.items:
        for pid in item.source_panel_ids:
            if pid not in by_id:
                raise ValueError(f"Unknown panel_id in panel_plan: {pid}")
            seen.append(pid)
        if item.op == PanelPlanOp.MERGE:
            idxs = [order_idx[pid] for pid in item.source_panel_ids]
            if sorted(idxs) != list(range(min(idxs), max(idxs) + 1)):
                raise ValueError(f"merge source_panel_ids must be contiguous: {item.source_panel_ids}")

    if len(seen) != len(set(seen)):
        raise ValueError("Duplicate panel_id references in panel_plan")
    missing = [p.panel_id for p in manifest.panels if p.panel_id not in set(seen)]
    if missing:
        raise ValueError(f"panel_plan must cover all manifest panels; missing: {missing[:10]}")

    panels_dir = chap_dir / "panels"
    panels_dir.mkdir(parents=True, exist_ok=True)
    sheets_dir = chap_dir / "contact_sheets"
    sheets_dir.mkdir(parents=True, exist_ok=True)

    has_structural_ops = any(
        item.op in (PanelPlanOp.SPLIT, PanelPlanOp.SPLIT_AT, PanelPlanOp.MERGE)
        for item in plan.items
    )
    can_fast_metadata = (
        not has_structural_ops
        and [item.source_panel_ids[0] for item in plan.items] == [p.panel_id for p in manifest.panels]
        and all((chap_dir / p.relative_path).is_file() and (chap_dir / p.relative_path).stat().st_size > 0 for p in manifest.panels)
    )

    new_panels: List[PanelItem] = []
    split_diagnostics: Dict[str, Dict[str, Any]] = {}

    if can_fast_metadata:
        for item, orig in zip(plan.items, manifest.panels):
            meta = dict(orig.evidence_metadata or {})
            prior_op = meta.get("repack_op")
            meta["classification_group"] = item.group.value
            if prior_op in ("split_at", "merge") and item.op == PanelPlanOp.KEEP:
                meta.setdefault("source_raw_panels", list(item.source_panel_ids))
                meta.setdefault("source_raw_sha256s", [orig.sha256])
            else:
                meta["repack_op"] = item.op.value
                if not meta.get("source_raw_panels") or not meta.get("source_raw_sha256s"):
                    meta["source_raw_panels"] = list(item.source_panel_ids)
                    meta["source_raw_sha256s"] = [orig.sha256]
            if orig.vcs_start is not None and orig.vcs_end is not None and "source_vcs_range" not in meta:
                meta["source_vcs_range"] = [orig.vcs_start, orig.vcs_end]
            _apply_vlm_crop_metadata(meta, item, orig.width, orig.height)
            notes = item.reason or f"repack:{item.op.value}"
            if item.group == PanelStatus.CONTEXT_ONLY and "text_only" not in notes.lower():
                notes = f"text_only | {notes}"
            new_panels.append(
                orig.model_copy(
                    update={
                        "status": item.group,
                        "evidence_metadata": meta,
                        "notes": notes,
                    }
                )
            )
        contact_sheets = manifest.contact_sheets
        if regenerate_sheets:
            stage_sheets = chap_dir / ".repack_stage_sheets"
            backup_sheets = chap_dir / ".repack_backup_sheets"
            stage_sheets.mkdir(parents=True, exist_ok=True)
            try:
                reviewable_panels = [p for p in new_panels if p.status != PanelStatus.SKIP]
                sheet_gen = ContactSheetGenerator(cell_size=cell_size, columns=grid_cols, rows=grid_rows)
                contact_sheets = sheet_gen.generate_sheets(reviewable_panels, panels_dir, stage_sheets)
                if sheets_dir.exists():
                    sheets_dir.replace(backup_sheets)
                stage_sheets.replace(sheets_dir)
            except Exception:
                if backup_sheets.exists() and not sheets_dir.exists():
                    backup_sheets.replace(sheets_dir)
                shutil.rmtree(stage_sheets, ignore_errors=True)
                raise
            finally:
                shutil.rmtree(backup_sheets, ignore_errors=True)
        updated_manifest = PanelManifest(
            schema_version=manifest.schema_version,
            project_slug=manifest.project_slug,
            chapter_number=manifest.chapter_number,
            source_url=manifest.source_url,
            created_at=utc_iso_now(),
            total_raw_images=manifest.total_raw_images,
            total_panels=len(new_panels),
            raw_images=manifest.raw_images,
            panels=new_panels,
            contact_sheets=contact_sheets,
            panel_plan_applied=True,
        )
        atomic_write_json(chap_dir / "manifest.json", updated_manifest)
        aspect_review = summarize_panel_aspect_review(new_panels)
        atomic_write_json(chap_dir / "aspect_review.json", aspect_review)
        counts = {
            "active": sum(1 for p in new_panels if p.status == PanelStatus.ACTIVE),
            "context_only": sum(1 for p in new_panels if p.status == PanelStatus.CONTEXT_ONLY),
            "skip": sum(1 for p in new_panels if p.status == PanelStatus.SKIP),
        }
        return {
            "project_slug": manifest.project_slug,
            "chapter_number": manifest.chapter_number,
            "total_panels": len(new_panels),
            "counts_by_group": counts,
            "total_contact_sheets": len(contact_sheets),
            "panel_plan_applied": True,
            "fast_path": "metadata_only",
            "split_diagnostics": split_diagnostics,
            "aspect_review": aspect_review,
        }

    needs_raw_extract = any(
        item.op in (PanelPlanOp.SPLIT, PanelPlanOp.SPLIT_AT, PanelPlanOp.MERGE)
        or not (chap_dir / by_id[item.source_panel_ids[0]].relative_path).is_file()
        for item in plan.items
    )
    segmenter = None
    page_maps = None
    row_vars = None
    if needs_raw_extract:
        raw_dir = chap_dir / "raw"
        valid_exts = {".jpg", ".jpeg", ".png", ".webp"}
        raw_files = [f for f in raw_dir.iterdir() if f.suffix.lower() in valid_exts and f.is_file()]
        segmenter = StreamingSegmenter(target_width=target_width)
        page_maps = segmenter.build_page_maps(raw_files)
        _, row_vars = segmenter.compute_1d_profiles(page_maps)

    stage_panels = chap_dir / ".repack_stage_panels"
    stage_panels.mkdir(parents=True, exist_ok=True)
    seq = 1
    try:
        for item in plan.items:
            src_items = [by_id[pid] for pid in item.source_panel_ids]
            v_starts = [p.vcs_start for p in src_items if p.vcs_start is not None]
            v_ends = [p.vcs_end for p in src_items if p.vcs_end is not None]
            if len(v_starts) != len(src_items) or len(v_ends) != len(src_items):
                raise ValueError(f"Missing VCS coordinates on source panels {item.source_panel_ids}; re-run segment first.")

            v_top, v_bottom = min(v_starts), max(v_ends)
            # Reuse existing bytes for unsplit/unmerged KEEP/DROP panels when file exists cleanly.
            if item.op in (PanelPlanOp.KEEP, PanelPlanOp.DROP) and len(src_items) == 1:
                src = src_items[0]
                src_path = chap_dir / src.relative_path
                if src_path.is_file() and src_path.stat().st_size > 0:
                    panel_id = f"panel_{seq:03d}"
                    filename = f"{panel_id}.jpg"
                    out_file = stage_panels / filename
                    shutil.copy2(src_path, out_file)
                    orig_meta = dict(src.evidence_metadata or {})
                    prior_op = orig_meta.get("repack_op")
                    meta: Dict[str, Any] = dict(orig_meta)
                    meta["classification_group"] = item.group.value
                    if prior_op in ("split_at", "merge") and item.op == PanelPlanOp.KEEP:
                        meta.setdefault("source_raw_panels", list(item.source_panel_ids))
                        meta.setdefault("source_raw_sha256s", [src.sha256])
                        meta.setdefault("source_vcs_range", [v_top, v_bottom])
                    else:
                        meta["repack_op"] = item.op.value
                        if not meta.get("source_raw_panels") or not meta.get("source_raw_sha256s"):
                            meta["source_raw_panels"] = list(item.source_panel_ids)
                            meta["source_raw_sha256s"] = [src.sha256]
                        meta.setdefault("source_vcs_range", [v_top, v_bottom])
                    _apply_vlm_crop_metadata(meta, item, src.width, src.height)
                    notes = item.reason or f"repack:{item.op.value}"
                    if item.group == PanelStatus.CONTEXT_ONLY and "text_only" not in notes.lower():
                        notes = f"text_only | {notes}"
                    new_panels.append(
                        PanelItem(
                            panel_id=panel_id,
                            sequence_number=seq,
                            filename=filename,
                            relative_path=f"panels/{filename}",
                            source_image=src.source_image,
                            crop_box=src.crop_box,
                            vcs_start=src.vcs_start,
                            vcs_end=src.vcs_end,
                            width=src.width,
                            height=src.height,
                            aspect_ratio=src.aspect_ratio,
                            sha256=src.sha256,
                            status=item.group,
                            evidence_metadata=meta,
                            notes=notes,
                        )
                    )
                    seq += 1
                    continue

            assert segmenter is not None and page_maps is not None
            if item.op in (PanelPlanOp.SPLIT, PanelPlanOp.SPLIT_AT):
                ratios = item.cut_ratios if item.cut_ratios is not None else item.split_ratios
                sub_intervals = _compute_split_intervals(
                    v_top, v_bottom, item.split_parts, ratios, row_vars
                )
            else:
                ratios = None
                sub_intervals = [(v_top, v_bottom)]

            created_ids: List[str] = []
            for sub_top, sub_bottom in sub_intervals:
                extracted = segmenter.extract_vcs_crop(page_maps, sub_top, sub_bottom)
                if extracted is None:
                    continue
                crop_img, source_name, crop_box = extracted
                final_w, final_h = crop_img.size

                panel_id = f"panel_{seq:03d}"
                filename = f"{panel_id}.jpg"
                out_file = stage_panels / filename
                crop_img.save(out_file, "JPEG", quality=90, progressive=True)
                crop_img.close()

                meta = {
                    "classification_group": item.group.value,
                    "repack_op": item.op.value,
                    "source_raw_panels": list(item.source_panel_ids),
                    "source_raw_sha256s": [s.sha256 for s in src_items],
                    "source_vcs_range": [v_top, v_bottom],
                }
                _apply_vlm_crop_metadata(meta, item, final_w, final_h)

                notes = item.reason or f"repack:{item.op.value}"
                if item.group == PanelStatus.CONTEXT_ONLY and "text_only" not in notes.lower():
                    notes = f"text_only | {notes}"

                new_panels.append(
                    PanelItem(
                        panel_id=panel_id,
                        sequence_number=seq,
                        filename=filename,
                        relative_path=f"panels/{filename}",
                        source_image=source_name,
                        crop_box=crop_box,
                        vcs_start=sub_top,
                        vcs_end=sub_bottom,
                        width=final_w,
                        height=final_h,
                        aspect_ratio=round(float(final_w) / float(final_h), 3) if final_h > 0 else 1.0,
                        sha256=calculate_sha256(out_file),
                        status=item.group,
                        evidence_metadata=meta,
                        notes=notes,
                    )
                )
                created_ids.append(panel_id)
                seq += 1

            if item.op in (PanelPlanOp.SPLIT, PanelPlanOp.SPLIT_AT) and v_bottom > v_top:
                applied_cuts = [
                    round((sub_top - v_top) / float(v_bottom - v_top), 4)
                    for sub_top, _ in sub_intervals[1:]
                ]
                split_diagnostics[item.source_panel_ids[0]] = {
                    "predicted_cut_ratios": list(ratios or []),
                    "applied_cut_ratios": applied_cuts,
                    "child_panel_ids": created_ids,
                }

        if not new_panels:
            raise ValueError("Repack produced 0 valid panels; aborting commit cleanly.")
        for p in new_panels:
            staged_file = stage_panels / p.filename
            if not staged_file.is_file() or staged_file.stat().st_size == 0:
                raise RuntimeError(f"Staged panel file missing or empty: {p.filename}")

        contact_sheets = manifest.contact_sheets
        stage_sheets = chap_dir / ".repack_stage_sheets"
        if regenerate_sheets:
            stage_sheets.mkdir(parents=True, exist_ok=True)
            reviewable_panels = [p for p in new_panels if p.status != PanelStatus.SKIP]
            sheet_gen = ContactSheetGenerator(cell_size=cell_size, columns=grid_cols, rows=grid_rows)
            contact_sheets = sheet_gen.generate_sheets(reviewable_panels, stage_panels, stage_sheets)

        backup_panels = chap_dir / ".repack_backup_panels"
        backup_sheets = chap_dir / ".repack_backup_sheets"
        try:
            if panels_dir.exists():
                panels_dir.replace(backup_panels)
            stage_panels.replace(panels_dir)
            if regenerate_sheets:
                if sheets_dir.exists():
                    sheets_dir.replace(backup_sheets)
                stage_sheets.replace(sheets_dir)
            updated_manifest = PanelManifest(
                schema_version=manifest.schema_version,
                project_slug=manifest.project_slug,
                chapter_number=manifest.chapter_number,
                source_url=manifest.source_url,
                created_at=utc_iso_now(),
                total_raw_images=manifest.total_raw_images,
                total_panels=len(new_panels),
                raw_images=manifest.raw_images,
                panels=new_panels,
                contact_sheets=contact_sheets,
                panel_plan_applied=True,
            )
            atomic_write_json(chap_dir / "manifest.json", updated_manifest)
        except Exception:
            if backup_panels.exists():
                if panels_dir.exists():
                    shutil.rmtree(panels_dir, ignore_errors=True)
                backup_panels.replace(panels_dir)
            if regenerate_sheets and backup_sheets.exists():
                if sheets_dir.exists():
                    shutil.rmtree(sheets_dir, ignore_errors=True)
                backup_sheets.replace(sheets_dir)
            raise
        finally:
            shutil.rmtree(backup_panels, ignore_errors=True)
            shutil.rmtree(backup_sheets, ignore_errors=True)
    finally:
        shutil.rmtree(stage_panels, ignore_errors=True)
        shutil.rmtree(chap_dir / ".repack_stage_sheets", ignore_errors=True)

    aspect_review = summarize_panel_aspect_review(new_panels)
    atomic_write_json(chap_dir / "aspect_review.json", aspect_review)
    counts = {
        "active": sum(1 for p in new_panels if p.status == PanelStatus.ACTIVE),
        "context_only": sum(1 for p in new_panels if p.status == PanelStatus.CONTEXT_ONLY),
        "skip": sum(1 for p in new_panels if p.status == PanelStatus.SKIP),
    }
    return {
        "project_slug": manifest.project_slug,
        "chapter_number": manifest.chapter_number,
        "total_panels": len(new_panels),
        "counts_by_group": counts,
        "total_contact_sheets": len(contact_sheets),
        "panel_plan_applied": True,
        "fast_path": "structural_staged",
        "split_diagnostics": split_diagnostics,
        "aspect_review": aspect_review,
    }


def inspect_panels_with_candidates(
    chapter_dir: Path,
    panel_ids: List[str],
    max_candidates: int = 8,
) -> Dict[str, Any]:
    """
    Renders readable inspection images for flagged panels with numbered candidate cut lines
    (at local row-variance minima) so VLM can choose exact `cut_ratios` for `split_at`.
    """
    from PIL import Image, ImageDraw

    chap_dir = Path(chapter_dir)
    manifest = load_manifest(chap_dir)
    if manifest is None:
        raise ValueError(f"Missing manifest.json in {chap_dir}")
    by_id = {p.panel_id: p for p in manifest.panels}
    inspect_dir = chap_dir / "panel_inspect"
    inspect_dir.mkdir(parents=True, exist_ok=True)

    results: List[Dict[str, Any]] = []
    for pid in panel_ids:
        norm_pid = pid if pid in by_id else Path(pid).stem
        if norm_pid not in by_id:
            raise ValueError(f"Unknown panel_id: {pid}")
        panel = by_id[norm_pid]
        img_path = chap_dir / panel.relative_path
        with Image.open(img_path) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            gray = np.asarray(rgb.convert("L"), dtype=np.float32)
            row_var = np.var(gray, axis=1)

            # Find well-spaced local minima (ignoring top/bottom 10% edges)
            lo, hi = int(h * 0.10), int(h * 0.90)
            min_sep = max(60, int(h * 0.08))
            order = np.argsort(row_var[lo:hi]) + lo
            chosen_y: List[int] = []
            for y in order:
                if all(abs(int(y) - cy) >= min_sep for cy in chosen_y):
                    chosen_y.append(int(y))
                    if len(chosen_y) >= max_candidates:
                        break
            chosen_y.sort()

            draw = ImageDraw.Draw(rgb)
            candidates: List[Dict[str, Any]] = []
            for idx, cy in enumerate(chosen_y, start=1):
                ratio = round(cy / float(h), 3)
                candidates.append({"index": idx, "y": cy, "ratio": ratio})
                draw.line([(0, cy), (w, cy)], fill=(255, 60, 0), width=4)
                # Alternate tag x-offset when adjacent cuts are close so labels never obscure content or collide
                tag_w, tag_h = 164, 24
                x_left = 10 if (idx % 2 == 1) else max(10, min(w - tag_w - 10, w // 3))
                y_top = max(0, cy - tag_h) if cy >= tag_h else min(h - tag_h, cy + 4)
                draw.rectangle([(x_left, y_top), (min(w - 1, x_left + tag_w), y_top + tag_h)], fill=(255, 60, 0))
                draw.text((x_left + 6, y_top + 4), f"CUT #{idx} ({ratio:.2f})", fill=(255, 255, 255))

            out_img = inspect_dir / f"inspect_{norm_pid}.jpg"
            rgb.save(out_img, "JPEG", quality=88)

        results.append({
            "panel_id": norm_pid,
            "width": w,
            "height": h,
            "inspect_image": str(out_img.relative_to(chap_dir)),
            "candidates": candidates,
        })
    return {"chapter_number": manifest.chapter_number, "inspected": results}

