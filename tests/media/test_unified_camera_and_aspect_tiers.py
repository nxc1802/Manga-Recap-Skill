"""Tests for 4-tier aspect classification, aspect review queue, unified camera rig, and fast_renderer."""
from __future__ import annotations

import json
from pathlib import Path
import numpy as np
from PIL import Image
import pytest

from src.core.panel_repack import (
    PanelPlan,
    PanelPlanItem,
    PanelPlanOp,
    apply_panel_plan,
    summarize_panel_aspect_review,
)
from src.core.schemas import PanelItem, PanelManifest, PanelStatus, RecapScript, ScriptSegment
from src.core.storage import atomic_write_json, calculate_sha256
from src.core.visual_contract import (
    AspectTier,
    MotionEasing,
    ProductionMotion,
    Region,
    Shot,
    VisualPlan,
    apply_easing,
    classify_panel_aspect,
    interpolate_region,
)
from src.render.fast_renderer import render_frame, render_visual_plan_fast
from src.render.visual_policy import (
    detect_salient_focus_center,
    detect_uniform_border_trim,
    generate_visual_plan,
)


def _make_panel_file(path: Path, width: int, height: int, *, border: int = 0) -> str:
    arr = np.full((height, width, 3), 255, dtype=np.uint8)
    rng = np.random.default_rng(42)
    y0, y1 = border, max(border + 1, height - border)
    x0, x1 = border, max(border + 1, width - border)
    arr[y0:y1, x0:x1] = rng.integers(20, 200, (y1 - y0, x1 - x0, 3), dtype=np.uint8)
    Image.fromarray(arr).save(path)
    return calculate_sha256(path)


def test_classify_panel_aspect_four_tiers():
    assert classify_panel_aspect(1000, 400)["tier"] == AspectTier.CONTEXT_ONLY_CANDIDATE.value
    assert classify_panel_aspect(1000, 1000)["tier"] == AspectTier.FOCUS.value
    assert classify_panel_aspect(1000, 1300)["tier"] == AspectTier.FOCUS.value
    assert classify_panel_aspect(1000, 1600)["tier"] == AspectTier.SCROLL.value
    assert classify_panel_aspect(1000, 2500)["tier"] == AspectTier.SCROLL.value
    assert classify_panel_aspect(1000, 3000)["tier"] == AspectTier.REVIEW_TALL.value
    assert classify_panel_aspect(1000, 3500)["needs_tall_review"] is True


def test_easing_and_region_interpolation():
    assert apply_easing(0.0, MotionEasing.EASE_IN_OUT) == pytest.approx(0.0)
    assert apply_easing(0.5, MotionEasing.EASE_IN_OUT) == pytest.approx(0.5)
    assert apply_easing(1.0, MotionEasing.EASE_IN_OUT) == pytest.approx(1.0)
    assert apply_easing(0.25, MotionEasing.EASE_IN_OUT) < 0.25

    s = Region(x_min=0.0, y_min=0.0, x_max=1.0, y_max=1.0)
    e = Region(x_min=0.1, y_min=0.1, x_max=0.9, y_max=0.9)
    mid = interpolate_region(s, e, 0.5, MotionEasing.EASE_IN_OUT)
    assert mid.x_min == pytest.approx(0.05)
    assert mid.y_max == pytest.approx(0.95)


def test_summarize_panel_aspect_review_flags_context_and_tall(tmp_path: Path):
    (tmp_path / "panels").mkdir()
    specs = [
        ("p1", 1000, 300),   # < 0.5 -> context_only_candidate
        ("p2", 1000, 1000),  # 1.0 -> focus
        ("p3", 1000, 1600),  # 1.6 -> scroll
        ("p4", 1000, 3400),  # >= 3.0 -> review_tall
    ]
    panels = []
    for i, (pid, w, h) in enumerate(specs, 1):
        p_path = tmp_path / "panels" / f"{pid}.png"
        sha = _make_panel_file(p_path, w, h)
        panels.append(
            PanelItem(
                panel_id=pid,
                sequence_number=i,
                filename=p_path.name,
                relative_path=f"panels/{p_path.name}",
                source_image="page1.png",
                crop_box=(0, 0, w, h),
                width=w,
                height=h,
                aspect_ratio=round(w / h, 3),
                sha256=sha,
                evidence_metadata={"text_detection_uncertain": False},
            )
        )
    review = summarize_panel_aspect_review(panels)
    assert review["needs_review"] is True
    assert [x["panel_id"] for x in review["context_only_candidates"]] == ["p1"]
    assert [x["panel_id"] for x in review["review_tall_panels"]] == ["p4"]

    manifest = PanelManifest(project_slug="u", chapter_number="1", panels=panels)
    atomic_write_json(tmp_path / "manifest.json", manifest)
    res = apply_panel_plan(
        tmp_path,
        PanelPlan(
            project_slug="u",
            chapter_number="1",
            items=[
                PanelPlanItem(op=PanelPlanOp.KEEP, source_panel_ids=["p1"], group=PanelStatus.CONTEXT_ONLY),
                PanelPlanItem(op=PanelPlanOp.KEEP, source_panel_ids=["p2"], group=PanelStatus.ACTIVE),
                PanelPlanItem(op=PanelPlanOp.KEEP, source_panel_ids=["p3"], group=PanelStatus.ACTIVE),
                PanelPlanItem(
                    op=PanelPlanOp.KEEP,
                    source_panel_ids=["p4"],
                    group=PanelStatus.ACTIVE,
                    tall_resolution="single_focus_clamp",
                ),
            ],
        ),
        regenerate_sheets=False,
    )
    assert res["aspect_review"]["needs_review"] is False
    assert (tmp_path / "aspect_review.json").is_file()


def test_uniform_border_trim_and_focus_center():
    arr = np.full((200, 200, 3), 255, dtype=np.uint8)
    arr[12:188, 12:188] = 40
    arr[50:90, 120:160] = 200
    im = Image.fromarray(arr)
    trimmed = detect_uniform_border_trim(im)
    assert trimmed.x_min > 0.04 and trimmed.x_max < 0.96
    assert trimmed.y_min > 0.04 and trimmed.y_max < 0.96

    fx, fy = detect_salient_focus_center(im, trimmed)
    assert fx > 0.5 and fy < 0.5


def test_unified_camera_motion_tiers_and_weighted_pacing(tmp_path: Path):
    (tmp_path / "panels").mkdir()
    p_focus_path = tmp_path / "panels" / "p_focus.png"
    p_scroll_path = tmp_path / "panels" / "p_scroll.png"
    p_tall_2f_path = tmp_path / "panels" / "p_tall2f.png"
    p_tall_1f_path = tmp_path / "panels" / "p_tall1f.png"

    panels = [
        PanelItem(
            panel_id="p_focus",
            sequence_number=1,
            filename="p_focus.png",
            relative_path="panels/p_focus.png",
            source_image="p1.png",
            crop_box=(0, 0, 400, 400),
            width=400,
            height=400,
            aspect_ratio=1.0,
            sha256=_make_panel_file(p_focus_path, 400, 400),
            evidence_metadata={"text_detection_uncertain": False},
        ),
        PanelItem(
            panel_id="p_scroll",
            sequence_number=2,
            filename="p_scroll.png",
            relative_path="panels/p_scroll.png",
            source_image="p2.png",
            crop_box=(0, 0, 400, 720),
            width=400,
            height=720,
            aspect_ratio=0.556,
            sha256=_make_panel_file(p_scroll_path, 400, 720),
            evidence_metadata={"text_detection_uncertain": False},
        ),
        PanelItem(
            panel_id="p_tall2f",
            sequence_number=3,
            filename="p_tall2f.png",
            relative_path="panels/p_tall2f.png",
            source_image="p3.png",
            crop_box=(0, 0, 400, 1300),
            width=400,
            height=1300,
            aspect_ratio=0.308,
            sha256=_make_panel_file(p_tall_2f_path, 400, 1300),
            evidence_metadata={
                "text_detection_uncertain": False,
                "focus_regions": [
                    {"x_min": 0.1, "y_min": 0.05, "x_max": 0.9, "y_max": 0.35},
                    {"x_min": 0.1, "y_min": 0.65, "x_max": 0.9, "y_max": 0.95},
                ],
            },
        ),
        PanelItem(
            panel_id="p_tall1f",
            sequence_number=4,
            filename="p_tall1f.png",
            relative_path="panels/p_tall1f.png",
            source_image="p4.png",
            crop_box=(0, 0, 400, 1300),
            width=400,
            height=1300,
            aspect_ratio=0.308,
            sha256=_make_panel_file(p_tall_1f_path, 400, 1300),
            evidence_metadata={
                "text_detection_uncertain": False,
                "tall_resolution": "single_focus_clamp",
                "focus_regions": [{"x_min": 0.2, "y_min": 0.2, "x_max": 0.8, "y_max": 0.5}],
            },
        ),
    ]
    manifest = PanelManifest(project_slug="unit", chapter_number="1", panels=panels)
    script = RecapScript(
        project_slug="unit",
        chapter_number="1",
        segments=[
            ScriptSegment(
                seq_id="seg1",
                evidence_panel_ids=["p_focus", "p_scroll", "p_tall2f", "p_tall1f"],
                narrator_text="narration",
                duration=10.0,
            )
        ],
    )
    plan = generate_visual_plan(tmp_path, manifest, script, target_width=640, target_height=360, motion_enabled=True)
    assert sum(s.duration_sec for s in plan.shots) == pytest.approx(10.0)

    focus_shots = plan.get_shots_for_panel("p_focus")
    assert len(focus_shots) == 1
    assert focus_shots[0].motion_type == ProductionMotion.STATIC_FOCUS
    assert focus_shots[0].start_box is not None and focus_shots[0].end_box is not None
    assert focus_shots[0].start_box != focus_shots[0].end_box

    scroll_shots = plan.get_shots_for_panel("p_scroll")
    assert len(scroll_shots) == 1
    assert scroll_shots[0].motion_type == ProductionMotion.SLOW_PAN_DOWN
    assert scroll_shots[0].transition_in == "crossfade"

    tall2_shots = plan.get_shots_for_panel("p_tall2f")
    assert len(tall2_shots) == 2
    assert tall2_shots[0].source_box.y_min < tall2_shots[1].source_box.y_min

    tall1_shots = plan.get_shots_for_panel("p_tall1f")
    assert len(tall1_shots) == 1
    assert tall1_shots[0].motion_type == ProductionMotion.STATIC_FOCUS
    assert (tall1_shots[0].source_box.y_max - tall1_shots[0].source_box.y_min) < 0.7

    # Verify render_frame produces distinct frames for micro-motion zoom
    with Image.open(p_focus_path) as im:
        f0 = np.asarray(render_frame(im, focus_shots[0], plan, 0.0))
        f1 = np.asarray(render_frame(im, focus_shots[0], plan, focus_shots[0].duration_sec))
        assert not np.array_equal(f0, f1)

    # End-to-end FFmpeg fast render
    out_mp4 = tmp_path / "out.mp4"
    rendered = render_visual_plan_fast(plan, tmp_path, manifest, out_mp4, max_workers=2)
    assert rendered.is_file() and rendered.stat().st_size > 0

    # Verify default render_pan_mode is animation
    from src.core.schemas import RenderSettings
    assert RenderSettings().render_pan_mode == "animation"

    # Extract two frames inside the first focus shot and verify actual pixel motion in MP4
    import subprocess
    f_start = tmp_path / "frame_start.png"
    f_mid = tmp_path / "frame_mid.png"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "0.05", "-i", str(rendered), "-frames:v", "1", str(f_start)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "1.20", "-i", str(rendered), "-frames:v", "1", str(f_mid)], check=True)
    with Image.open(f_start) as im0, Image.open(f_mid) as im1:
        diff = np.mean(np.abs(np.asarray(im1, dtype=np.float32) - np.asarray(im0, dtype=np.float32)))
        assert diff > 1.0


def test_resolve_visual_plan_auto_upgrades_legacy_policy_fingerprint(tmp_path: Path):
    from src.render.visual_policy import _compute_legacy_input_fingerprint, resolve_visual_plan

    (tmp_path / "panels").mkdir()
    p_path = tmp_path / "panels" / "p1.png"
    sha = _make_panel_file(p_path, 400, 400)
    panels = [
        PanelItem(
            panel_id="p1",
            sequence_number=1,
            filename="p1.png",
            relative_path="panels/p1.png",
            source_image="page1.png",
            crop_box=(0, 0, 400, 400),
            width=400,
            height=400,
            aspect_ratio=1.0,
            sha256=sha,
            evidence_metadata={"text_detection_uncertain": False},
        )
    ]
    manifest = PanelManifest(project_slug="unit", chapter_number="1", panels=panels)
    script = RecapScript(
        project_slug="unit",
        chapter_number="1",
        segments=[ScriptSegment(seq_id="s1", evidence_panel_ids=["p1"], narrator_text="hi", duration=2.0)],
    )
    legacy_fp = _compute_legacy_input_fingerprint(manifest, script, 640, 360, 30, True)
    legacy_plan = VisualPlan(
        chapter_number="1",
        input_fingerprint=legacy_fp,
        motion_enabled=True,
        shots=[Shot(shot_id="shot_00001", segment_id="s1", source_panel_id="p1", duration_sec=2.0)],
        target_width=640,
        target_height=360,
        fps=30,
        total_duration_sec=2.0,
    )
    legacy_plan.save(tmp_path / "visual_plan.json")

    upgraded = resolve_visual_plan(tmp_path, manifest, script, target_width=640, target_height=360, fps=30, motion_enabled=True)
    assert upgraded.input_fingerprint != legacy_fp
    assert upgraded.shots[0].motion_type == ProductionMotion.STATIC_FOCUS
    assert upgraded.shots[0].start_box is not None

    script.segments[0].narrator_text = "changed narration"
    with pytest.raises(ValueError, match="VisualPlan source/config is stale: input_fingerprint"):
        resolve_visual_plan(tmp_path, manifest, script, target_width=640, target_height=360, fps=30, motion_enabled=True)
