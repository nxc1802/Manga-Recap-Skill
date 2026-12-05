"""Regression tests for tall-panel (H/W >= 3.0) hard gates and review-pack reporting."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from PIL import Image

from src.core.errors import DomainValidationError
from src.core.human_review import approve_preview, review_fingerprint
from src.core.panel_repack import (
    PanelPlan,
    PanelPlanItem,
    PanelPlanOp,
    apply_panel_plan,
)
from src.core.review_pack import build_review_pack_data, generate_markdown_review_pack
from src.core.schemas import (
    ChapterMetadata,
    PanelItem,
    PanelManifest,
    PanelStatus,
    ProjectConfig,
    RecapScript,
    ScriptSegment,
    VoiceSelectionApproval,
)
from src.core.series_setup import record_series_setup
from src.core.storage import atomic_write_json, calculate_sha256
from src.core.workflow import produce_chapters, validate_project_or_chapter
from src.render.visual_policy import validate_narration_evidence


def _make_panel_image(path: Path, width: int = 400, height: int = 1300) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (width, height), (40, 80, 120))
    from PIL import ImageDraw

    draw = ImageDraw.Draw(im)
    draw.rectangle([40, 80, width - 40, height - 80], fill=(220, 160, 90))
    im.save(path)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _setup_project_with_tall_panel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    slug: str = "tall-gate-proj",
    tall_resolution: str | None = None,
    focus_regions: list[dict[str, float]] | None = None,
) -> tuple[Path, Path]:
    monkeypatch.setattr("src.core.project.get_project_dir", lambda slug_arg: tmp_path / "projects" / slug_arg)
    monkeypatch.setattr("src.core.project.resolve_existing_project_dir", lambda slug_arg, **kw: tmp_path / "projects" / slug_arg)
    monkeypatch.setattr("src.core.workflow.get_project_dir", lambda slug_arg: tmp_path / "projects" / slug_arg, raising=False)
    monkeypatch.setattr("src.core.workflow.resolve_existing_project_dir", lambda slug_arg, **kw: tmp_path / "projects" / slug_arg, raising=False)
    monkeypatch.setattr("src.core.series_setup.get_project_dir", lambda slug_arg: tmp_path / "projects" / slug_arg, raising=False)
    monkeypatch.setattr("src.core.series_setup.resolve_existing_project_dir", lambda slug_arg, **kw: tmp_path / "projects" / slug_arg, raising=False)

    proj_dir = tmp_path / "projects" / slug
    chap_dir = proj_dir / "chapters" / "1"
    (chap_dir / "panels").mkdir(parents=True, exist_ok=True)

    atomic_write_json(
        proj_dir / "project.json",
        ProjectConfig(
            project_id=slug,
            slug=slug,
            title="Tall Gate Test",
            source_url="https://example.com/manga",
        ),
    )
    record_series_setup(
        slug,
        {
            "Q01": {"answer_source": "user", "user_answer": {"source": "https://example.com/manga", "chapters": "1"}},
            "Q02": {"answer_source": "user", "user_answer": "marimo"},
            "Q03": {"answer_source": "user", "user_answer": "Ngọc Huyền"},
            "Q04": {"answer_source": "user", "user_answer": "1.0"},
            "Q05": {"answer_source": "user", "user_answer": "Có"},
            "Q08": {"answer_source": "user", "user_answer": {"no_upload": True}},
            "Q09": {"answer_source": "user", "user_answer": "1080p"},
            "Q10": {"answer_source": "user", "user_answer": "none"},
        },
        project_dir=proj_dir,
    )
    atomic_write_json(
        proj_dir / "voice_selection.json",
        VoiceSelectionApproval(
            project_slug=slug,
            voice_strategy="single_narrator",
            primary_voice="Ngọc Huyền",
            speed=1.0,
            approved=True,
            approved_by="user",
        ),
    )

    p_path = chap_dir / "panels" / "panel_001.jpg"
    sha = _make_panel_image(p_path, 400, 1300)
    meta: dict = {"text_detection_uncertain": False}
    if tall_resolution is not None:
        meta["tall_resolution"] = tall_resolution
    if focus_regions is not None:
        meta["focus_regions"] = focus_regions

    manifest = PanelManifest(
        project_slug=slug,
        chapter_number="1",
        panels=[
            PanelItem(
                panel_id="panel_001",
                sequence_number=1,
                filename="panel_001.jpg",
                relative_path="panels/panel_001.jpg",
                source_image="raw_001.jpg",
                crop_box=(0, 0, 400, 1300),
                width=400,
                height=1300,
                aspect_ratio=round(400 / 1300, 3),
                sha256=sha,
                status=PanelStatus.ACTIVE,
                evidence_metadata=meta,
            )
        ],
    )
    atomic_write_json(chap_dir / "manifest.json", manifest)
    atomic_write_json(
        chap_dir / "chapter.json",
        ChapterMetadata(chapter_id="ch_1", project_slug=slug, chapter_number="1", title="Chapter 1"),
    )
    atomic_write_json(
        chap_dir / "script.json",
        RecapScript(
            project_slug=slug,
            chapter_number="1",
            segments=[
                ScriptSegment(
                    seq_id="001",
                    evidence_panel_ids=["panel_001.jpg"],
                    narrator_text="Nhân vật chính vung kiếm chém tan đòn tấn công.",
                    voice_id="Ngọc Huyền",
                    camera_motion="slow_pan_down",
                )
            ],
        ),
    )
    return proj_dir, chap_dir


def test_validate_narration_evidence_blocks_unresolved_tall_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _, chap_dir = _setup_project_with_tall_panel(tmp_path, monkeypatch, slug="gate-vis")
    with pytest.raises(ValueError, match="Unresolved tall panel 'panel_001'"):
        validate_narration_evidence(
            chap_dir,
            RecapScript.model_validate_json((chap_dir / "script.json").read_text(encoding="utf-8")),
        )

    _, chap_dir_ok = _setup_project_with_tall_panel(
        tmp_path / "ok",
        monkeypatch,
        slug="gate-vis-ok",
        tall_resolution="single_focus_clamp",
    )
    manifest = validate_narration_evidence(
        chap_dir_ok,
        RecapScript.model_validate_json((chap_dir_ok / "script.json").read_text(encoding="utf-8")),
    )
    assert len(manifest.panels) == 1


def test_validate_project_or_chapter_blocks_unresolved_tall_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _, chap_dir = _setup_project_with_tall_panel(tmp_path, monkeypatch, slug="gate-val")
    with pytest.raises(DomainValidationError) as exc_info:
        validate_project_or_chapter("gate-val", chapter="1")
    assert any("aspect_review:panel_001" in e["target"] for e in exc_info.value.details)

    apply_panel_plan(
        chap_dir,
        PanelPlan(
            project_slug="gate-val",
            chapter_number="1",
            items=[
                PanelPlanItem(
                    op=PanelPlanOp.KEEP,
                    source_panel_ids=["panel_001"],
                    group=PanelStatus.ACTIVE,
                    tall_resolution="single_focus_clamp",
                )
            ],
        ),
        regenerate_sheets=False,
    )
    res = validate_project_or_chapter("gate-val", chapter="1")
    assert res["valid"] is True
    assert res["aspect_review"]["1"]["needs_review"] is False


def test_produce_chapters_blocks_unresolved_tall_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    proj_dir, chap_dir = _setup_project_with_tall_panel(tmp_path, monkeypatch, slug="gate-prod")
    (chap_dir / "video").mkdir(parents=True, exist_ok=True)
    (chap_dir / "subtitles").mkdir(parents=True, exist_ok=True)
    (chap_dir / "video" / "preview.mp4").write_bytes(b"fake-mp4")
    (chap_dir / "subtitles" / "preview.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nTest\n", encoding="utf-8")
    (chap_dir / "visual_plan.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr("src.core.workflow.require_preview_approval", lambda *a, **k: None)

    with pytest.raises(DomainValidationError, match="unresolved tall panel") as exc_info:
        produce_chapters("gate-prod", chapters="1")
    assert "panel_001" in str(exc_info.value)


def test_approve_preview_blocks_unresolved_tall_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    proj_dir, chap_dir = _setup_project_with_tall_panel(tmp_path, monkeypatch, slug="gate-appr")
    (chap_dir / "video").mkdir(parents=True, exist_ok=True)
    (chap_dir / "subtitles").mkdir(parents=True, exist_ok=True)
    preview_mp4 = chap_dir / "video" / "preview.mp4"
    preview_mp4.write_bytes(b"fake-mp4")
    (chap_dir / "subtitles" / "preview.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nTest\n", encoding="utf-8")
    (chap_dir / "visual_plan.json").write_text("{}", encoding="utf-8")

    cfg_fp = review_fingerprint(proj_dir)
    art_hash = calculate_sha256(preview_mp4)
    with pytest.raises(DomainValidationError, match="unresolved tall panel"):
        approve_preview(proj_dir, "user", cfg_fp, art_hash)


def test_review_pack_surfaces_unresolved_tall_panels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    proj_dir, chap_dir = _setup_project_with_tall_panel(tmp_path, monkeypatch, slug="gate-rp")
    data = build_review_pack_data(proj_dir, chap_dir, "gate-rp", "1")
    assert data["summary"]["unresolved_tall_panels_count"] == 1
    assert data["summary"]["tall_panels_needs_review"] is True
    assert data["aspect_review"]["review_tall_panels"][0]["panel_id"] == "panel_001"

    md = generate_markdown_review_pack(data, chap_dir)
    assert "Unresolved Tall Panels (H/W >= 3.0)" in md
    assert "Tall Panel & Aspect Ratio Audit" in md
    assert "Unresolved Tall Panels (`H/W >= 3.0` — Blocking Gate)" in md
    assert "`panel_001`" in md
