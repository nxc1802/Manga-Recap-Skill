"""Versioned production visual contract. Legacy camera enums are not accepted."""
from __future__ import annotations
import json
import math
from enum import Enum
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Region(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    x_min: float = Field(default=0, ge=0, le=1)
    y_min: float = Field(default=0, ge=0, le=1)
    x_max: float = Field(default=1, ge=0, le=1)
    y_max: float = Field(default=1, ge=0, le=1)

    @model_validator(mode="after")
    def ordered(self):
        if self.x_min >= self.x_max or self.y_min >= self.y_max:
            raise ValueError("Region must have positive width and height")
        return self


class ProductionMotion(str, Enum):
    STATIC = "static"
    SLOW_PAN_DOWN = "slow_pan_down"
    STATIC_FOCUS = "static_focus"


ASPECT_CONTEXT_ONLY_MAX = 0.5
ASPECT_FOCUS_MAX = 1.3
ASPECT_SCROLL_MAX = 2.0
ASPECT_REVIEW_MIN = 2.0


class AspectTier(str, Enum):
    CONTEXT_ONLY_CANDIDATE = "context_only_candidate"
    FOCUS = "focus"
    SCROLL = "scroll"
    REVIEW_TALL = "review_tall"


class MotionEasing(str, Enum):
    LINEAR = "linear"
    EASE_IN_OUT = "ease_in_out"


def classify_panel_aspect(
    width: int,
    height: int,
    display_crop: dict | Region | None = None,
) -> dict:
    """Classify panel effective H/W into 4 deterministic aspect tiers."""
    if width <= 0 or height <= 0:
        raise ValueError("Panel width and height must be positive")
    if display_crop is None:
        eff_w, eff_h = float(width), float(height)
    else:
        reg = display_crop if isinstance(display_crop, Region) else Region.model_validate(display_crop)
        eff_w = max(1.0, float(width) * (reg.x_max - reg.x_min))
        eff_h = max(1.0, float(height) * (reg.y_max - reg.y_min))
    h_over_w = round(eff_h / eff_w, 4)
    if h_over_w < ASPECT_CONTEXT_ONLY_MAX:
        return {
            "h_over_w": h_over_w,
            "tier": AspectTier.CONTEXT_ONLY_CANDIDATE.value,
            "recommended_group": "context_only",
            "recommended_motion": "static",
            "needs_tall_review": False,
        }
    if h_over_w <= ASPECT_FOCUS_MAX:
        return {
            "h_over_w": h_over_w,
            "tier": AspectTier.FOCUS.value,
            "recommended_group": "active",
            "recommended_motion": "focus",
            "needs_tall_review": False,
        }
    if h_over_w < ASPECT_SCROLL_MAX:
        return {
            "h_over_w": h_over_w,
            "tier": AspectTier.SCROLL.value,
            "recommended_group": "active",
            "recommended_motion": "scroll",
            "needs_tall_review": False,
        }
    return {
        "h_over_w": h_over_w,
        "tier": AspectTier.REVIEW_TALL.value,
        "recommended_group": "active",
        "recommended_motion": "review",
        "needs_tall_review": True,
    }


def apply_easing(progress: float, easing: MotionEasing = MotionEasing.EASE_IN_OUT) -> float:
    """Map normalized progress [0, 1] through the requested easing curve."""
    p = max(0.0, min(1.0, float(progress)))
    if easing == MotionEasing.EASE_IN_OUT:
        return 0.5 * (1.0 - math.cos(math.pi * p))
    return p


def interpolate_region(
    start_box: Region,
    end_box: Region,
    progress: float,
    easing: MotionEasing = MotionEasing.EASE_IN_OUT,
) -> Region:
    """Interpolate smoothly between start_box and end_box."""
    t = apply_easing(progress, easing)
    return Region(
        x_min=round(start_box.x_min + (end_box.x_min - start_box.x_min) * t, 6),
        y_min=round(start_box.y_min + (end_box.y_min - start_box.y_min) * t, 6),
        x_max=round(start_box.x_max + (end_box.x_max - start_box.x_max) * t, 6),
        y_max=round(start_box.y_max + (end_box.y_max - start_box.y_max) * t, 6),
    )


class VisualRole(str, Enum):
    SHOW = "show"
    CONTEXT_ONLY = "context_only"
    OMIT_VISUAL = "omit_visual"


class Shot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    shot_id: str = Field(min_length=1)
    segment_id: str = Field(min_length=1)
    source_panel_id: str = Field(min_length=1)
    substitute_panel_id: str | None = None
    source_box: Region = Field(default_factory=Region)
    focus_regions: list[Region] = Field(default_factory=list)
    avoid_regions: list[Region] = Field(default_factory=list)
    visual_role: VisualRole = VisualRole.SHOW
    visual_omit_reason: str | None = None
    substitution_reason: str | None = None
    motion_type: ProductionMotion = ProductionMotion.STATIC
    scroll_fraction_per_second: float = Field(default=0, ge=0, le=0.12)
    duration_sec: float = Field(gt=0)
    start_box: Region | None = None
    end_box: Region | None = None
    easing: MotionEasing = MotionEasing.EASE_IN_OUT
    transition_in: Literal["cut", "crossfade"] = "cut"
    transition_duration_sec: float = Field(default=0.0, ge=0.0, le=0.5)

    @model_validator(mode="after")
    def coherent(self):
        if self.visual_role == VisualRole.CONTEXT_ONLY:
            raise ValueError("Context-only evidence must be substituted before rendering")
        if self.visual_role == VisualRole.OMIT_VISUAL:
            if not self.visual_omit_reason or not self.substitute_panel_id or not self.substitution_reason:
                raise ValueError("Omitted visuals require an evidenced substitute and reason")
        elif self.substitute_panel_id or self.substitution_reason:
            raise ValueError("Substitutes require an omitted source")
        if self.substitute_panel_id == self.source_panel_id:
            raise ValueError("A source cannot substitute itself")
        if self.motion_type != ProductionMotion.SLOW_PAN_DOWN and self.scroll_fraction_per_second:
            raise ValueError("Only downward motion may scroll")
        if (self.start_box is None) != (self.end_box is None):
            raise ValueError("start_box and end_box must either both be set or both be None")
        if self.transition_in == "cut" and self.transition_duration_sec > 0.0:
            raise ValueError("cut transition must have transition_duration_sec == 0.0")
        return self


class VisualPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    schema_version: Literal["4.1.0"] = "4.1.0"
    chapter_number: str = Field(min_length=1)
    input_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    motion_enabled: bool | None = None
    shots: list[Shot] = Field(min_length=1)
    target_width: int = Field(default=1920, gt=0, multiple_of=2)
    target_height: int = Field(default=1080, gt=0, multiple_of=2)
    fps: int = Field(default=30, ge=1, le=60)
    total_duration_sec: float = Field(gt=0)

    @model_validator(mode="after")
    def timeline(self):
        if len({s.shot_id for s in self.shots}) != len(self.shots):
            raise ValueError("Duplicate shot IDs")
        if not math.isclose(sum(s.duration_sec for s in self.shots), self.total_duration_sec, abs_tol=1e-6):
            raise ValueError("Shot timeline differs from expected duration")
        closed, current = set(), None
        previous = None
        boundary, elapsed = 0, 0.0
        for shot in self.shots:
            elapsed += shot.duration_sec
            next_boundary = round(elapsed * self.fps)
            if next_boundary <= boundary:
                raise ValueError("Shot duration is shorter than one output frame")
            boundary = next_boundary
            if previous and previous.segment_id == shot.segment_id and previous.source_panel_id == shot.source_panel_id:
                if shot.source_box.y_min < previous.source_box.y_min - 1e-9:
                    raise ValueError("Panel decomposition reverses vertically")
            previous = shot
            if current != shot.segment_id:
                if shot.segment_id in closed:
                    raise ValueError("Segment shots must be contiguous")
                if current is not None:
                    closed.add(current)
                current = shot.segment_id
        return self

    def get_shots_for_segment(self, segment_id):
        return [s for s in self.shots if s.segment_id == str(segment_id)]

    def get_shots_for_panel(self, panel_id):
        return [s for s in self.shots if s.source_panel_id == str(panel_id)]

    def save(self, path):
        from src.core.storage import atomic_write_json
        atomic_write_json(Path(path), self)
        return Path(path)

    @classmethod
    def load(cls, path):
        return cls.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))
