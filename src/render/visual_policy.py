"""Deterministic evidence-to-VisualPlan compiler shared by all backends."""
from __future__ import annotations
import math
import hashlib
import json
from pathlib import Path
import numpy as np
from PIL import Image
from src.core.schemas import PanelStatus, VoiceStrategy
from src.core.visual_contract import (
    ASPECT_CONTEXT_ONLY_MAX,
    ASPECT_FOCUS_MAX,
    ASPECT_REVIEW_MIN,
    ASPECT_SCROLL_MAX,
    AspectTier,
    MotionEasing,
    ProductionMotion,
    Region,
    Shot,
    VisualPlan,
    VisualRole,
    classify_panel_aspect,
)
from src.core.storage import load_manifest, load_recap_script, calculate_sha256
SCROLL_VIEWPORT_H_OVER_W = ASPECT_FOCUS_MAX
MAX_SCROLL_TRAVEL_FRAC = 0.40

TALL_PANEL_THRESHOLD = 1.8


def _reject_incompatible_legacy_crop(metadata: dict | None) -> None:
    if not metadata:
        return
    if (
        metadata.get("crop_method") == "legacy_9preset"
        or metadata.get("decision_policy") in ("legacy_9preset", "9preset_safe")
        or (
            "center_crop_preset" in metadata
            and metadata.get("crop_method") not in ("4sided_pct", "vlm_4sided_pct", "vlm_display_crop", "vlm_full_frame")
        )
    ):
        raise ValueError(
            "Incompatible legacy 9-preset crop metadata detected; run "
            "'python scripts/migrate_legacy_project.py --project-dir <dir> --apply' "
            "or 'manga-recap repack' before rendering."
        )


def resolve_accepted_display_box(width: int, height: int, metadata: dict | None = None) -> Region:
    """
    Resolves accepted render-only display crop while enforcing safety booleans and
    rejecting incompatible legacy 9-preset crop metadata without silent fallback.
    """
    _reject_incompatible_legacy_crop(metadata)
    if not metadata:
        return Region()
    if metadata.get("decision_valid") is False or metadata.get("crop_safe") is False:
        return Region()
    if isinstance(metadata.get("display_crop"), dict):
        return Region.model_validate(metadata["display_crop"])
    return Region()


def _map_subbox_into_region(parent: Region, child: Region) -> Region:
    w = parent.x_max - parent.x_min
    h = parent.y_max - parent.y_min
    return Region(
        x_min=round(parent.x_min + child.x_min * w, 6),
        y_min=round(parent.y_min + child.y_min * h, 6),
        x_max=round(min(1.0, parent.x_min + child.x_max * w), 6),
        y_max=round(min(1.0, parent.y_min + child.y_max * h), 6),
    )


def detect_uniform_border_trim(
    img_path_or_image,
    tolerance: float = 12.0,
    max_trim_frac: float = 0.08,
) -> Region:
    """Detect uniform white/black borders around a panel without touching disk files."""
    if isinstance(img_path_or_image, Image.Image):
        gray = np.asarray(img_path_or_image.convert("L"), dtype=np.float32)
    else:
        with Image.open(img_path_or_image) as im:
            gray = np.asarray(im.convert("L"), dtype=np.float32)
    h, w = gray.shape
    if h < 20 or w < 20:
        return Region()

    max_dx = max(1, int(w * max_trim_frac))
    max_dy = max(1, int(h * max_trim_frac))

    row_std = np.std(gray, axis=1)
    col_std = np.std(gray, axis=0)

    top = 0
    while top < max_dy and row_std[top] <= tolerance:
        top += 1
    bottom = h
    while (h - bottom) < max_dy and row_std[bottom - 1] <= tolerance:
        bottom -= 1
    left = 0
    while left < max_dx and col_std[left] <= tolerance:
        left += 1
    right = w
    while (w - right) < max_dx and col_std[right - 1] <= tolerance:
        right -= 1

    if left >= right or top >= bottom:
        return Region()
    if left == 0 and top == 0 and right == w and bottom == h:
        return Region()
    return Region(
        x_min=round(left / float(w), 4),
        y_min=round(top / float(h), 4),
        x_max=round(right / float(w), 4),
        y_max=round(bottom / float(h), 4),
    )


def detect_salient_focus_center(
    img_path_or_image,
    bounds: Region | None = None,
) -> tuple[float, float]:
    """Estimate salient focus center (fx, fy) in normalized [0, 1] coordinates via edge energy."""
    bounds = bounds or Region()
    if isinstance(img_path_or_image, Image.Image):
        gray = np.asarray(img_path_or_image.convert("L"), dtype=np.float32)
    else:
        with Image.open(img_path_or_image) as im:
            gray = np.asarray(im.convert("L"), dtype=np.float32)
    h, w = gray.shape
    x0 = max(0, min(w - 1, int(round(bounds.x_min * w))))
    y0 = max(0, min(h - 1, int(round(bounds.y_min * h))))
    x1 = max(x0 + 1, min(w, int(round(bounds.x_max * w))))
    y1 = max(y0 + 1, min(h, int(round(bounds.y_max * h))))
    sub = gray[y0:y1, x0:x1]
    if sub.shape[0] < 4 or sub.shape[1] < 4:
        return (round((bounds.x_min + bounds.x_max) / 2.0, 4), round((bounds.y_min + bounds.y_max) / 2.0, 4))

    gx = np.abs(np.diff(sub, axis=1, prepend=sub[:, :1]))
    gy = np.abs(np.diff(sub, axis=0, prepend=sub[:1, :]))
    energy = gx + gy
    total = float(np.sum(energy))
    if total <= 1e-6:
        return (round((bounds.x_min + bounds.x_max) / 2.0, 4), round((bounds.y_min + bounds.y_max) / 2.0, 4))

    ys, xs = np.indices(energy.shape, dtype=np.float32)
    cx_local = float(np.sum(xs * energy) / total) / float(max(1, sub.shape[1] - 1))
    cy_local = float(np.sum(ys * energy) / total) / float(max(1, sub.shape[0] - 1))
    fx = bounds.x_min + cx_local * (bounds.x_max - bounds.x_min)
    fy = bounds.y_min + cy_local * (bounds.y_max - bounds.y_min)
    return (round(max(bounds.x_min, min(bounds.x_max, fx)), 4), round(max(bounds.y_min, min(bounds.y_max, fy)), 4))


def _build_focus_micro_motion_boxes(
    bounds: Region,
    focus_center: tuple[float, float],
    zoom_factor: float = 1.05,
) -> tuple[Region, Region]:
    """Create (start_box, end_box) for subtle zoom-in toward focus_center inside bounds."""
    bw = bounds.x_max - bounds.x_min
    bh = bounds.y_max - bounds.y_min
    inv = 1.0 / max(1.01, float(zoom_factor))
    ew = bw * inv
    eh = bh * inv
    fx = max(bounds.x_min, min(bounds.x_max, float(focus_center[0])))
    fy = max(bounds.y_min, min(bounds.y_max, float(focus_center[1])))
    x0 = max(bounds.x_min, min(bounds.x_max - ew, fx - ew / 2.0))
    y0 = max(bounds.y_min, min(bounds.y_max - eh, fy - eh / 2.0))
    end_box = Region(
        x_min=round(x0, 6),
        y_min=round(y0, 6),
        x_max=round(min(bounds.x_max, x0 + ew), 6),
        y_max=round(min(bounds.y_max, y0 + eh), 6),
    )
    return bounds, end_box


def _build_single_focus_clamp_box(
    width: int,
    height: int,
    bounds: Region,
    focus_center: tuple[float, float],
    max_h_over_w: float = ASPECT_FOCUS_MAX,
) -> Region:
    """Clamp tall panel viewport height <= max_h_over_w * bounds_width around focus_center."""
    bw_px = max(1.0, (bounds.x_max - bounds.x_min) * float(width))
    bh_px = max(1.0, (bounds.y_max - bounds.y_min) * float(height))
    max_h_px = bw_px * float(max_h_over_w)
    if bh_px <= max_h_px:
        return bounds
    target_frac_h = max_h_px / float(max(1, height))
    fy = max(bounds.y_min, min(bounds.y_max, float(focus_center[1])))
    y0 = max(bounds.y_min, min(bounds.y_max - target_frac_h, fy - target_frac_h / 2.0))
    return Region(
        x_min=bounds.x_min,
        y_min=round(y0, 6),
        x_max=bounds.x_max,
        y_max=round(min(bounds.y_max, y0 + target_frac_h), 6),
    )


def _build_scroll_keyframe_boxes(
    width: int,
    height: int,
    bounds: Region,
    target_width: int,
    target_height: int,
    travel_frac: float,
) -> tuple[Region, Region]:
    """Compute top-to-bottom viewport (start_box, end_box) for slow_pan_down inside bounds."""
    crop_w_px = max(1.0, (bounds.x_max - bounds.x_min) * float(width))
    crop_h_px = max(1.0, (bounds.y_max - bounds.y_min) * float(height))
    viewport_aspect = max(target_height / float(max(1, target_width)), SCROLL_VIEWPORT_H_OVER_W)
    vis_h_px = min(crop_h_px, crop_w_px * viewport_aspect)
    vis_h_frac = min(bounds.y_max - bounds.y_min, vis_h_px / float(max(1, height)))
    start_box = Region(
        x_min=bounds.x_min,
        y_min=bounds.y_min,
        x_max=bounds.x_max,
        y_max=round(min(bounds.y_max, bounds.y_min + vis_h_frac), 6),
    )
    end_y0 = min(bounds.y_max - vis_h_frac, bounds.y_min + max(0.0, travel_frac))
    end_box = Region(
        x_min=bounds.x_min,
        y_min=round(max(bounds.y_min, end_y0), 6),
        x_max=bounds.x_max,
        y_max=round(min(bounds.y_max, end_y0 + vis_h_frac), 6),
    )
    return start_box, end_box


def _allocate_weighted_durations(
    total_duration: float,
    weights: list[float],
    fps: int = 30,
) -> list[float]:
    """Allocate total_duration across shots by visual weight while keeping exact sum."""
    n = len(weights)
    if n == 0:
        return []
    if n == 1:
        return [float(total_duration)]
    safe_weights = [max(0.1, float(w)) for w in weights]
    min_dur = max(2.0 / float(max(1, fps)), min(1.2, float(total_duration) / float(n) * 0.6))
    if min_dur * n >= total_duration:
        equal = float(total_duration) / float(n)
        durs = [equal] * n
        durs[-1] += float(total_duration) - sum(durs)
        return durs

    rem = float(total_duration) - min_dur * n
    w_sum = sum(safe_weights)
    durs = [min_dur + rem * (w / w_sum) for w in safe_weights]
    diff = float(total_duration) - sum(durs)
    max_idx = max(range(n), key=lambda i: durs[i])
    durs[max_idx] += diff
    return durs


def compute_adaptive_display_box(width: int, height: int, metadata: dict | None = None) -> Region:
    """
    Computes render-only display crop: rejects incompatible legacy crop metadata, respects
    explicit trusted `display_crop`, or trims up to 10% top/bottom (`keep = max(0.80, min(1.0, W/H))`).
    """
    _reject_incompatible_legacy_crop(metadata)
    if metadata and (metadata.get("decision_valid") is False or metadata.get("crop_safe") is False):
        return Region()
    if metadata and isinstance(metadata.get("display_crop"), dict):
        return Region.model_validate(metadata["display_crop"])
    if width <= 0 or height <= 0:
        return Region()
    keep = max(0.80, min(1.0, float(width) / float(height)))
    trim_each = round((1.0 - keep) / 2.0, 4)
    if trim_each <= 0.001:
        return Region()
    return Region(y_min=trim_each, y_max=round(1.0 - trim_each, 4))


def is_tall_panel(width, height, threshold_h_over_w=TALL_PANEL_THRESHOLD):
    if width <= 0 or height <= 0:
        raise ValueError("Invalid panel dimensions")
    return height / width > threshold_h_over_w


def decompose_tall_panel(panel_id, width, height, **_):
    if not is_tall_panel(width, height):
        return [Region()]
    count = max(2, math.ceil(height / (width * 1.1)))
    span = width * 1.4 / height
    return [Region(y_min=i * (1 - span) / (count - 1),
                   y_max=min(1.0, i * (1 - span) / (count - 1) + span))
            for i in range(count)]


def evidence_path(chap_dir, panel):
    root = Path(chap_dir).resolve()
    path = (root / panel.relative_path).resolve()
    if not path.is_relative_to(root / "panels") or not path.is_file():
        raise ValueError(f"Missing or unsafe panel evidence: {panel.panel_id}")
    if calculate_sha256(path) != panel.sha256:
        raise ValueError(f"Panel evidence hash mismatch: {panel.panel_id}")
    with Image.open(path) as image:
        image.load()
        if image.size != (panel.width, panel.height):
            raise ValueError(f"Panel dimensions mismatch: {panel.panel_id}")
    return path


def detect_omit_visual_band(img_path_or_crop=None, panel_item=None, min_height_px=80, variance_threshold=100):
    # Text classification must be explicit agent evidence. Pixel heuristics cannot
    # distinguish sparse artwork from text with adequate confidence.
    if panel_item is not None:
        if panel_item.status == PanelStatus.NEEDS_REVIEW:
            raise ValueError(f"Panel needs human review: {panel_item.panel_id}")
        if panel_item.status in {PanelStatus.SKIP, PanelStatus.CONTEXT_ONLY}:
            return True, panel_item.notes or "source_not_for_display"
        if panel_item.notes and "text_only" in panel_item.notes.lower():
            return True, "text_only_agent_evidence"
    if panel_item is not None and panel_item.height < min_height_px:
        return True, "short_sliver"
    if img_path_or_crop is not None:
        if isinstance(img_path_or_crop, Image.Image):
            pixels = np.asarray(img_path_or_crop.convert("L"), dtype=float)
        else:
            with Image.open(img_path_or_crop) as image:
                pixels = np.asarray(image.convert("L"), dtype=float)
        if pixels.shape[0] < min_height_px:
            return True, "short_sliver"
        if float(pixels.var()) < variance_threshold:
            return True, "blank_band"
    return False, None


def validate_narration_evidence(chapter_dir, script, manifest=None):
    manifest = manifest if manifest is not None else load_manifest(chapter_dir)
    if script is None or manifest is None or not script.segments or not manifest.panels:
        raise ValueError("Narration and real panel evidence are required")
    if script.voice_strategy != VoiceStrategy.SINGLE_NARRATOR:
        raise ValueError("Only single_narrator voice_strategy is supported")
    if script.project_slug != manifest.project_slug or script.chapter_number != manifest.chapter_number:
        raise ValueError("Narration/evidence identity mismatch")
    root = Path(chapter_dir).resolve()
    known = set()
    panel_by_key = {}
    verified_paths = {}
    for panel in manifest.panels:
        if panel.status == PanelStatus.NEEDS_REVIEW:
            raise ValueError(f"Panel needs review: {panel.panel_id}")
        if panel.status in {PanelStatus.SKIP, PanelStatus.CONTEXT_ONLY}:
            panel_path = (root / panel.relative_path).resolve()
            if not panel_path.is_relative_to(root / "panels"):
                raise ValueError(f"Missing or unsafe panel evidence: {panel.panel_id}")
            if panel_path.is_file():
                evidence_path(chapter_dir, panel)
        else:
            verified_paths[panel.panel_id] = evidence_path(chapter_dir, panel)
        for key in (panel.panel_id, panel.filename, Path(panel.filename).stem):
            known.add(key)
            panel_by_key[key] = panel
    for segment in script.segments:
        ProductionMotion(getattr(segment.camera_motion, "value", segment.camera_motion))
        if segment.panel_ids != segment.evidence_panel_ids:
            raise ValueError("Narration evidence aliases conflict")
        if segment.status == "needs_review" or "[CAN_XAC_MINH" in segment.narrator_text:
            raise ValueError(f"Unresolved narration: {segment.seq_id}")
        if not segment.evidence_panel_ids or any(pid not in known for pid in segment.evidence_panel_ids):
            raise ValueError(f"Narration lacks panel evidence: {segment.seq_id}")
        active_in_seg = []
        for pid in segment.evidence_panel_ids:
            p = panel_by_key[pid]
            if p.status == PanelStatus.SKIP:
                raise ValueError(f"Segment {segment.seq_id} references Group 3 SKIP panel: {pid}")
            if p.status == PanelStatus.ACTIVE:
                omit, reason = detect_omit_visual_band(verified_paths[p.panel_id], p)
                if omit:
                    raise ValueError(
                        f"Evidence panel '{p.panel_id}' in segment '{segment.seq_id}' is non-renderable ({reason}); "
                        "Agent must repair panel_plan.json or script.json."
                    )
                meta = p.evidence_metadata or {}
                display_crop = meta.get("display_crop") if isinstance(meta.get("display_crop"), dict) else None
                info = classify_panel_aspect(p.width, p.height, display_crop)
                has_focus_regions = isinstance(meta.get("focus_regions"), list) and len(meta.get("focus_regions")) > 0
                if info["tier"] == AspectTier.REVIEW_TALL.value and not meta.get("tall_resolution") and not meta.get("tall_motion_hint") and not has_focus_regions:
                    raise ValueError(
                        f"Unresolved tall panel '{p.panel_id}' (H/W={info['h_over_w']} >= {ASPECT_REVIEW_MIN}) in segment '{segment.seq_id}'; "
                        "Agent must resolve via split_at, crop_edges_pct/display_crop, tall_resolution, or focus_regions in panel_plan.json and re-run repack."
                    )
                active_in_seg.append(p)
        if not active_in_seg:
            raise ValueError(
                f"Segment '{segment.seq_id}' has no renderable ACTIVE panel in evidence_panel_ids; "
                "Agent must update script.json without relying on panel substitution."
            )
    return manifest


def iter_segment_shots(chap_dir, manifest, script, target_width, target_height, motion_enabled):
    """Yield shots in narration order. Never automatically substitutes missing/non-renderable panels."""
    root = Path(chap_dir)
    manifest = manifest if manifest is not None else load_manifest(root)
    script = script if script is not None else load_recap_script(root)
    validate_narration_evidence(root, script, manifest)
    if str(script.chapter_number) != str(manifest.chapter_number):
        raise ValueError("Script/manifest chapter mismatch")
    if script.project_slug != manifest.project_slug:
        raise ValueError("Script/manifest project mismatch")
    by_id = {}
    for panel in manifest.panels:
        for key in {panel.panel_id, panel.filename, Path(panel.filename).stem}:
            if key in by_id and by_id[key] != panel:
                raise ValueError(f"Ambiguous panel identifier: {key}")
            by_id[key] = panel

    resolved = []
    for segment in script.segments:
        if segment.status == "needs_review" or "[CAN_XAC_MINH" in segment.narrator_text:
            raise ValueError(f"Unresolved narration: {segment.seq_id}")
        if not segment.evidence_panel_ids:
            raise ValueError(f"Narration has no evidence: {segment.seq_id}")
        try:
            panels = [by_id[pid] for pid in segment.evidence_panel_ids]
        except KeyError as exc:
            raise ValueError(f"Unknown evidence panel: {exc}") from exc
        resolved.append((segment, panels))

    shots = []
    for segment, panels in resolved:
        if not segment.duration or not math.isfinite(segment.duration) or segment.duration <= 0:
            raise ValueError(f"Measured audio duration required: {segment.seq_id}")
        first_shot = len(shots)
        if segment.shots:
            raise ValueError("Legacy embedded shots must be migrated to canonical VisualPlan")
        motion = ProductionMotion(segment.camera_motion.value)
        if motion_enabled is False and motion == ProductionMotion.SLOW_PAN_DOWN:
            raise ValueError("Motion conflicts with explicitly static setup")
        active_panels = [p for p in panels if p.status == PanelStatus.ACTIVE]
        if not active_panels:
            raise ValueError(f"Segment '{segment.seq_id}' has no renderable ACTIVE panel")
        candidates = []
        last_global_displayed_id = shots[-1].source_panel_id if shots else None
        for idx, displayed in enumerate(active_panels):
            if motion_enabled is True:
                prev_seg_displayed_id = candidates[-1]["source_panel_id"] if candidates else None
                if prev_seg_displayed_id == displayed.panel_id:
                    continue
                if (
                    not candidates
                    and last_global_displayed_id == displayed.panel_id
                    and any(p.panel_id != displayed.panel_id for p in active_panels[idx + 1 :])
                ):
                    continue
            metadata = displayed.evidence_metadata
            if not isinstance(metadata.get("text_detection_uncertain", True), bool):
                raise ValueError("text_detection_uncertain must be an explicit boolean")
            if not isinstance(metadata.get("crop_safe", True), bool):
                raise ValueError("crop_safe must be an explicit boolean")
            if not isinstance(metadata.get("decision_valid", True), bool):
                raise ValueError("decision_valid must be an explicit boolean")
            focus = [Region.model_validate(x) for x in metadata.get("focus_regions", [])]
            avoid = [Region.model_validate(x) for x in metadata.get("avoid_regions", [])]
            crop_safe = metadata.get("crop_safe", True)
            decision_valid = metadata.get("decision_valid", True)
            text_uncertain = (metadata.get("text_detection_uncertain") is True) if (motion_enabled is True) else metadata.get("text_detection_uncertain", True)
            uncertain = text_uncertain or (not decision_valid) or bool(avoid and not focus)
            tall_hint = metadata.get("tall_motion_hint")
            tall_resolution = metadata.get("tall_resolution")
            custom_scroll_rate = None
            travel_frac_for_scroll = None
            shot_specs: list[dict] = []
            if uncertain:
                boxes, used_motion = [Region()], ProductionMotion.STATIC
                shot_specs = [{"source_box": Region(), "start_box": None, "end_box": None, "motion_type": used_motion}]
            elif avoid:
                safe = [f for f in focus if not any(_intersects(f, a) for a in avoid)]
                if safe:
                    boxes, used_motion = safe[:1], ProductionMotion.STATIC_FOCUS
                    shot_specs = [{"source_box": safe[0], "start_box": None, "end_box": None, "motion_type": used_motion}]
                else:
                    boxes, used_motion = [Region()], ProductionMotion.STATIC
                    shot_specs = [{"source_box": Region(), "start_box": None, "end_box": None, "motion_type": used_motion}]
            elif motion_enabled is True:
                explicit_display = resolve_accepted_display_box(displayed.width, displayed.height, metadata)
                panel_file = Path(chap_dir) / displayed.relative_path
                if not panel_file.is_file():
                    panel_file = None
                if explicit_display != Region():
                    safe_bounds = explicit_display
                else:
                    safe_bounds = detect_uniform_border_trim(panel_file) if panel_file is not None else Region()

                aspect_info = classify_panel_aspect(displayed.width, displayed.height, safe_bounds)
                tier = aspect_info["tier"]

                if tier == AspectTier.CONTEXT_ONLY_CANDIDATE.value or tall_hint == "static" or tall_resolution == "static":
                    shot_specs = [{
                        "source_box": safe_bounds,
                        "start_box": safe_bounds,
                        "end_box": safe_bounds,
                        "motion_type": ProductionMotion.STATIC,
                        "weight": 0.8,
                    }]
                elif tier == AspectTier.FOCUS.value:
                    if focus:
                        fc = ((focus[0].x_min + focus[0].x_max) / 2.0, (focus[0].y_min + focus[0].y_max) / 2.0)
                    elif panel_file is not None:
                        fc = detect_salient_focus_center(panel_file, safe_bounds)
                    else:
                        fc = ((safe_bounds.x_min + safe_bounds.x_max) / 2.0, (safe_bounds.y_min + safe_bounds.y_max) / 2.0)
                    s_box, e_box = _build_focus_micro_motion_boxes(safe_bounds, fc, zoom_factor=1.05)
                    shot_specs = [{
                        "source_box": safe_bounds,
                        "start_box": s_box,
                        "end_box": e_box,
                        "motion_type": ProductionMotion.STATIC_FOCUS,
                        "weight": 1.0,
                    }]
                elif tier == AspectTier.REVIEW_TALL.value and len(focus) >= 2:
                    ordered_focus = sorted(focus, key=lambda r: (r.y_min, r.y_max))
                    for f_reg in ordered_focus:
                        fc = ((f_reg.x_min + f_reg.x_max) / 2.0, (f_reg.y_min + f_reg.y_max) / 2.0)
                        clamped = _build_single_focus_clamp_box(displayed.width, displayed.height, safe_bounds, fc)
                        s_box, e_box = _build_focus_micro_motion_boxes(clamped, fc, zoom_factor=1.05)
                        shot_specs.append({
                            "source_box": clamped,
                            "start_box": s_box,
                            "end_box": e_box,
                            "motion_type": ProductionMotion.STATIC_FOCUS,
                            "weight": 1.0,
                        })
                elif tier == AspectTier.REVIEW_TALL.value and (tall_resolution == "single_focus_clamp" or len(focus) == 1):
                    if focus:
                        fc = ((focus[0].x_min + focus[0].x_max) / 2.0, (focus[0].y_min + focus[0].y_max) / 2.0)
                    elif panel_file is not None:
                        fc = detect_salient_focus_center(panel_file, safe_bounds)
                    else:
                        fc = ((safe_bounds.x_min + safe_bounds.x_max) / 2.0, (safe_bounds.y_min + safe_bounds.y_max) / 2.0)
                    clamped = _build_single_focus_clamp_box(displayed.width, displayed.height, safe_bounds, fc)
                    s_box, e_box = _build_focus_micro_motion_boxes(clamped, fc, zoom_factor=1.05)
                    shot_specs = [{
                        "source_box": clamped,
                        "start_box": s_box,
                        "end_box": e_box,
                        "motion_type": ProductionMotion.STATIC_FOCUS,
                        "weight": 1.1,
                    }]
                else:
                    crop_w_px = max(1.0, (safe_bounds.x_max - safe_bounds.x_min) * float(displayed.width))
                    crop_h_px = max(1.0, (safe_bounds.y_max - safe_bounds.y_min) * float(displayed.height))
                    viewport_aspect = max(target_height / float(max(1, target_width)), SCROLL_VIEWPORT_H_OVER_W)
                    visible_h_px = min(crop_h_px, crop_w_px * viewport_aspect)
                    travel_frac = min(MAX_SCROLL_TRAVEL_FRAC, max(0.0, (crop_h_px - visible_h_px) / float(max(1, displayed.height))))
                    est_dur = float(segment.duration) / float(max(1, len(active_panels)))
                    if travel_frac > 0.01:
                        req_rate = travel_frac / max(0.001, est_dur)
                        s_box, e_box = _build_scroll_keyframe_boxes(
                            displayed.width, displayed.height, safe_bounds, target_width, target_height, travel_frac
                        )
                        shot_specs = [{
                            "source_box": safe_bounds,
                            "start_box": s_box,
                            "end_box": e_box,
                            "motion_type": ProductionMotion.SLOW_PAN_DOWN,
                            "scroll_fraction_per_second": min(0.12, max(0.005, round(req_rate, 6))),
                            "_travel_frac": travel_frac,
                            "weight": 1.35,
                        }]
                    else:
                        shot_specs = [{
                            "source_box": safe_bounds,
                            "start_box": safe_bounds,
                            "end_box": safe_bounds,
                            "motion_type": ProductionMotion.STATIC,
                            "weight": 1.0,
                        }]
            elif segment.focus_box is not None:
                box = Region.model_validate(segment.focus_box.model_dump())
                shot_specs = [{"source_box": box, "start_box": None, "end_box": None, "motion_type": motion}]
            else:
                display_box = resolve_accepted_display_box(displayed.width, displayed.height, metadata)
                eff_w = max(1, round((display_box.x_max - display_box.x_min) * float(displayed.width)))
                eff_h = max(1, round((display_box.y_max - display_box.y_min) * float(displayed.height)))
                if is_tall_panel(eff_w, eff_h):
                    sub_tiles = decompose_tall_panel(displayed.panel_id, eff_w, eff_h)
                    boxes = (
                        sub_tiles
                        if display_box == Region()
                        else [_map_subbox_into_region(display_box, t) for t in sub_tiles]
                    )
                    shot_specs = [{"source_box": b, "start_box": None, "end_box": None, "motion_type": ProductionMotion.STATIC} for b in boxes]
                elif metadata.get("display_crop") is not None and crop_safe:
                    shot_specs = [{"source_box": display_box, "start_box": None, "end_box": None, "motion_type": motion}]
                else:
                    shot_specs = [{"source_box": Region(), "start_box": None, "end_box": None, "motion_type": motion}]

            for spec in shot_specs:
                used_motion = spec["motion_type"]
                scroll_val = spec.get("scroll_fraction_per_second")
                if scroll_val is None:
                    scroll_val = 0.12 if used_motion == ProductionMotion.SLOW_PAN_DOWN else 0.0
                candidates.append(dict(
                    source_panel_id=displayed.panel_id,
                    substitute_panel_id=None,
                    source_box=spec["source_box"],
                    start_box=spec.get("start_box"),
                    end_box=spec.get("end_box"),
                    easing=MotionEasing.EASE_IN_OUT,
                    focus_regions=focus, avoid_regions=avoid,
                    visual_role=VisualRole.SHOW,
                    visual_omit_reason=None, substitution_reason=None,
                    motion_type=used_motion,
                    scroll_fraction_per_second=scroll_val,
                    _travel_frac=spec.get("_travel_frac"),
                    _weight=spec.get("weight", 1.0),
                ))

        if motion_enabled is True:
            durations = _allocate_weighted_durations(segment.duration, [c.pop("_weight", 1.0) for c in candidates])
        else:
            for c in candidates:
                c.pop("_weight", None)
            durations = [segment.duration / len(candidates)] * len(candidates)

        for item, duration in zip(candidates, durations):
            travel_frac = item.pop("_travel_frac", None)
            if travel_frac is not None and item["motion_type"] == ProductionMotion.SLOW_PAN_DOWN:
                item["scroll_fraction_per_second"] = min(0.12, max(0.005, round(travel_frac / max(0.001, duration), 6)))
            prev_shot = shots[-1] if shots else None
            if (
                motion_enabled is True
                and prev_shot is not None
                and prev_shot.source_panel_id != item["source_panel_id"]
            ):
                trans_in = "crossfade"
                trans_dur = round(min(0.18, 0.25 * min(prev_shot.duration_sec, duration)), 4)
            else:
                trans_in = "cut"
                trans_dur = 0.0
            shots.append(Shot(
                shot_id=f"shot_{len(shots)+1:05d}",
                segment_id=segment.seq_id,
                duration_sec=duration,
                transition_in=trans_in,
                transition_duration_sec=trans_dur,
                **item,
            ))
        yield shots[first_shot:]


def generate_visual_plan(chap_dir, manifest=None, script=None, target_width=1920,
                         target_height=1080, fps=30, motion_enabled=None,
                         max_panel_aspect_h_over_w=TALL_PANEL_THRESHOLD):
    if max_panel_aspect_h_over_w != TALL_PANEL_THRESHOLD:
        raise ValueError("Production tall-panel threshold must be H/W > 2.4")
    manifest = manifest if manifest is not None else load_manifest(chap_dir)
    script = script if script is not None else load_recap_script(chap_dir)
    shots = [shot for group in iter_segment_shots(chap_dir, manifest, script, target_width,
             target_height, motion_enabled) for shot in group]
    return assemble_visual_plan(manifest, script, shots, target_width, target_height, fps, motion_enabled)


def assemble_visual_plan(manifest, script, shots, target_width, target_height, fps, motion_enabled):
    inputs = dict(script=script.model_dump(mode="json"), manifest=manifest.model_dump(mode="json"),
                  width=target_width, height=target_height, fps=fps, motion_enabled=motion_enabled,
                  policy_version="v7.3_unified_camera")
    input_fingerprint = hashlib.sha256(json.dumps(inputs, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    return VisualPlan(chapter_number=manifest.chapter_number, input_fingerprint=input_fingerprint, motion_enabled=motion_enabled, shots=shots,
                      fps=fps, target_width=target_width, target_height=target_height,
                      total_duration_sec=sum(s.duration for s in script.segments))


def _intersects(a, b):
    return a.x_min < b.x_max and a.x_max > b.x_min and a.y_min < b.y_max and a.y_max > b.y_min


def validate_visual_plan(plan, chapter_dir, manifest, script, target_width, target_height, fps, motion_enabled):
    """Validate authored N:M shots independently of narration evidence coverage.

    An evidence panel need not appear in the visual sequence. Each rendered shot
    must still be supported by its segment, safe source metadata, and timeline.
    """
    plan = VisualPlan.model_validate(plan.model_dump(mode="json"))
    baseline = generate_visual_plan(chapter_dir, manifest, script, target_width=target_width,
        target_height=target_height, fps=fps, motion_enabled=motion_enabled)
    for field in ("input_fingerprint", "motion_enabled", "chapter_number", "target_width", "target_height", "fps", "total_duration_sec"):
        if getattr(plan, field) != getattr(baseline, field):
            raise ValueError(f"VisualPlan source/config is stale: {field}")
    sequence = list(dict.fromkeys(s.segment_id for s in plan.shots))
    if sequence != [s.seq_id for s in script.segments]:
        raise ValueError("VisualPlan segment sequence differs from script")
    for segment in script.segments:
        expected_shots = baseline.get_shots_for_segment(segment.seq_id)
        by_panel = {}
        for reference in expected_shots:
            by_panel.setdefault(reference.source_panel_id, []).append(reference)
        last_tall_box = {}
        shots = plan.get_shots_for_segment(segment.seq_id)
        if not math.isclose(sum(s.duration_sec for s in shots), segment.duration, abs_tol=1e-6):
            raise ValueError("Segment duration differs from measured narration")
        for shot in shots:
            if shot.source_panel_id not in by_panel:
                raise ValueError("Rendered source lacks segment evidence")
            references = by_panel[shot.source_panel_id]
            reference = references[0]
            displayed_id = shot.substitute_panel_id or shot.source_panel_id
            panel = next(p for p in manifest.panels if p.panel_id == displayed_id)
            if is_tall_panel(panel.width, panel.height):
                # An authored hold may retain the whole panel. Crops must be
                # evidenced canonical regions (including approved safe focus).
                if shot.source_box == Region():
                    if shot.motion_type != ProductionMotion.STATIC and motion_enabled is not True:
                        raise ValueError("Tall full-panel hold must remain static")
                elif not any(shot.source_box == ref.source_box for ref in references):
                    raise ValueError("Tall crop is not a canonical safe region")
                if not shot.substitute_panel_id:
                    previous_box = last_tall_box.get(displayed_id)
                    if previous_box is not None and (shot.source_box.y_min < previous_box.y_min - 1e-9
                            or shot.source_box.y_max < previous_box.y_max - 1e-9):
                        raise ValueError("Tall shot sequence reverses vertical order")
                    last_tall_box[displayed_id] = shot.source_box
            for field in ("visual_role", "visual_omit_reason", "substitute_panel_id", "substitution_reason", "focus_regions", "avoid_regions"):
                if getattr(shot, field) != getattr(reference, field):
                    raise ValueError(f"VisualPlan changes evidenced visual classification: {field}")
            if motion_enabled is False and shot.motion_type == ProductionMotion.SLOW_PAN_DOWN:
                raise ValueError("Motion conflicts with static series setup")
            # A reference full static frame is a conservative safety decision.
            # An authored plan cannot use uncertain text evidence to crop harder.
            if reference.source_box == Region() and reference.motion_type == ProductionMotion.STATIC:
                panel = next(p for p in manifest.panels if p.panel_id == (shot.substitute_panel_id or shot.source_panel_id))
                uncertain = (panel.evidence_metadata.get("text_detection_uncertain") is True) if (motion_enabled is True) else panel.evidence_metadata.get("text_detection_uncertain", True)
                crop_unsafe = (panel.evidence_metadata.get("crop_safe") is False) or (panel.evidence_metadata.get("decision_valid") is False)
                if uncertain or crop_unsafe or shot.substitute_panel_id or (shot.avoid_regions and reference.source_box == Region()):
                    if shot.source_box != Region() or shot.motion_type != ProductionMotion.STATIC:
                        raise ValueError("Unsafe crop/motion for uncertain text or substitute")
            if shot.source_box != Region() and any(_intersects(shot.source_box, region) for region in shot.avoid_regions):
                raise ValueError("Authored crop intersects avoid region")
            if shot.avoid_regions and shot.source_box == Region() and shot.motion_type != ProductionMotion.STATIC:
                raise ValueError("Full-panel text fallback must remain static")
        for previous, current in zip(shots, shots[1:]):
            if previous.source_panel_id == current.source_panel_id and previous.motion_type == ProductionMotion.SLOW_PAN_DOWN:
                panel = next(p for p in manifest.panels if p.panel_id == previous.source_panel_id)
                box = previous.source_box
                visible = min(box.y_max - box.y_min,
                    (box.x_max - box.x_min) * panel.width * plan.target_height / (plan.target_width * panel.height))
                travel = min(box.y_max - box.y_min - visible, previous.scroll_fraction_per_second * previous.duration_sec)
                if current.source_box.y_min < box.y_min + travel - 1e-9:
                    raise ValueError("Authored shot sequence reverses vertical motion")
    return plan


def _compute_legacy_input_fingerprint(manifest, script, target_width, target_height, fps, motion_enabled) -> str:
    inputs = dict(script=script.model_dump(mode="json"), manifest=manifest.model_dump(mode="json"),
                  width=target_width, height=target_height, fps=fps, motion_enabled=motion_enabled)
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def resolve_visual_plan(chapter_dir, manifest, script, **settings):
    path = Path(chapter_dir) / "visual_plan.json"
    if not path.exists():
        return generate_visual_plan(chapter_dir, manifest, script, **settings)
    loaded = VisualPlan.load(path)
    legacy_fp = _compute_legacy_input_fingerprint(
        manifest,
        script,
        settings.get("target_width", 1920),
        settings.get("target_height", 1080),
        settings.get("fps", 30),
        settings.get("motion_enabled", None),
    )
    if loaded.input_fingerprint == legacy_fp:
        upgraded = generate_visual_plan(chapter_dir, manifest, script, **settings)
        upgraded.save(path)
        return upgraded
    return validate_visual_plan(loaded, chapter_dir, manifest, script, **settings)
