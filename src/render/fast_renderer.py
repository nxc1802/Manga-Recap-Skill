"""Fast-path canonical VisualPlan renderer, parallel shot encoder, and zero-reencode assembler."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from src.core.logger import logger
from src.core.schemas import PanelManifest
from src.core.utils import DependencyNotFoundError, assert_file_nonempty
from src.core.visual_contract import (
    MotionEasing,
    ProductionMotion,
    Region,
    Shot,
    VisualPlan,
    apply_easing,
    interpolate_region,
)
from src.media.ffmpeg import run_ffmpeg
from src.production.hardware import (
    get_encoder_codec_args,
    get_hardware_encoder_lock,
    probe_ffmpeg_capabilities,
    resolve_video_encoder,
)
from src.render.subtitle import SubtitleCue, SubtitleGenerator, sanitize_subtitle_text
from src.render.visual_policy import SCROLL_VIEWPORT_H_OVER_W, evidence_path

MAX_CANVAS_CACHE_ENTRIES = 512
_CANVAS_LOCK = threading.Lock()
_CANVAS_KEY_LOCKS: Dict[str, threading.Lock] = {}
_CAPABILITY_CACHE_LOCK = threading.Lock()
_FFMPEG_CAPS_CACHE: Optional[Dict[str, bool]] = None


def _fast_blurred_background(
    image: Image.Image,
    size: Tuple[int, int],
    *,
    fit: bool = False,
    radius: int = 20,
    downscale: int = 4,
) -> Image.Image:
    """Builds a smooth Gaussian-blurred backdrop by blurring at 1/4 resolution then upscaling."""
    target_w, target_h = int(size[0]), int(size[1])
    scale = max(1, int(downscale))
    small_w = max(1, target_w // scale)
    small_h = max(1, target_h // scale)
    if fit:
        small = ImageOps.fit(image, (small_w, small_h), Image.Resampling.BILINEAR)
    else:
        small = image.resize((small_w, small_h), Image.Resampling.BILINEAR)
    blurred = small.filter(ImageFilter.GaussianBlur(radius=max(1.0, float(radius) / scale)))
    return blurred.resize((target_w, target_h), Image.Resampling.BILINEAR)


def render_frame(image: Image.Image, shot, plan: VisualPlan, elapsed: float) -> Image.Image:
    if not 0 <= elapsed <= shot.duration_sec:
        raise ValueError("Frame time outside shot")
    image = image.convert("RGB")
    width, height = image.size
    easing = getattr(shot, "easing", MotionEasing.LINEAR)
    start_box = getattr(shot, "start_box", None)
    end_box = getattr(shot, "end_box", None)

    if start_box is not None and end_box is not None:
        progress = elapsed / max(1e-6, float(shot.duration_sec))
        cur_box = interpolate_region(start_box, end_box, progress, easing)
        left, top, right, bottom = (
            cur_box.x_min * width,
            cur_box.y_min * height,
            cur_box.x_max * width,
            cur_box.y_max * height,
        )
    else:
        box = shot.source_box
        left, top, right, bottom = box.x_min * width, box.y_min * height, box.x_max * width, box.y_max * height
        if shot.motion_type == ProductionMotion.SLOW_PAN_DOWN:
            viewport_aspect = max(plan.target_height / float(max(1, plan.target_width)), SCROLL_VIEWPORT_H_OVER_W)
            visible_height = min(bottom - top, (right - left) * viewport_aspect)
            max_travel = max(0.0, bottom - top - visible_height)
            if easing == MotionEasing.EASE_IN_OUT and shot.duration_sec > 0:
                total_travel = min(max_travel, shot.scroll_fraction_per_second * height * shot.duration_sec)
                travel = total_travel * apply_easing(elapsed / float(shot.duration_sec), easing)
            else:
                travel = min(max_travel, shot.scroll_fraction_per_second * height * elapsed)
            top += travel
            bottom = top + visible_height
    crop = image.crop((round(left), round(top), max(round(left)+1, round(right)), max(round(top)+1, round(bottom))))
    size = (plan.target_width, plan.target_height)
    canvas = _fast_blurred_background(
        crop,
        size,
        fit=(shot.motion_type != ProductionMotion.SLOW_PAN_DOWN),
        radius=20,
    )
    subject = ImageOps.contain(crop, size, Image.Resampling.LANCZOS)
    canvas.paste(subject, ((size[0] - subject.width) // 2, (size[1] - subject.height) // 2))
    return canvas


def frame_schedule(plan, start_seconds=0.0):
    # Quantize cumulative boundaries, never round each shot independently.
    elapsed = start_seconds
    end = round(elapsed * plan.fps)
    for shot in plan.shots:
        elapsed += shot.duration_sec
        next_end = round(elapsed * plan.fps)
        count = next_end - end
        if count <= 0:
            raise ValueError(f"Shot too short for requested fps: {shot.shot_id}")
        yield shot, count
        end = next_end


def _get_ffmpeg_capabilities(force_refresh: bool = False) -> Dict[str, bool]:
    global _FFMPEG_CAPS_CACHE
    with _CAPABILITY_CACHE_LOCK:
        if _FFMPEG_CAPS_CACHE is None or force_refresh:
            _FFMPEG_CAPS_CACHE = probe_ffmpeg_capabilities()
        return dict(_FFMPEG_CAPS_CACHE)


def _escape_concat_path(path: Path) -> str:
    return str(path.resolve()).replace("'", "'\\''")


def _resolve_encoder_name(encoder: Optional[str]) -> str:
    req = (encoder or "libx264").strip().lower()
    if req == "auto":
        resolved, _, _ = resolve_video_encoder("auto")
        return resolved
    if req == "nvenc":
        return "h264_nvenc"
    if req == "videotoolbox":
        return "h264_videotoolbox"
    return req


def _region_from_any(value: Any) -> Region:
    if isinstance(value, Region):
        return value
    if isinstance(value, dict):
        return Region.model_validate(value)
    return Region()


def _motion_from_any(value: Any) -> ProductionMotion:
    if isinstance(value, ProductionMotion):
        return value
    return ProductionMotion(str(value))


def _compute_canvas_key(
    panel_id: str,
    panel_sha256: str,
    box: Region,
    target_width: int,
    target_height: int,
) -> str:
    raw = (
        f"{panel_id}:{panel_sha256}:"
        f"{box.x_min:.8f},{box.y_min:.8f},{box.x_max:.8f},{box.y_max:.8f}:"
        f"{target_width}x{target_height}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _compute_pan_geometry(
    img_w: int,
    img_h: int,
    box: Region,
    target_width: int,
    target_height: int,
    scroll_fraction_per_second: float,
) -> Dict[str, Any]:
    left = box.x_min * img_w
    top = box.y_min * img_h
    right = box.x_max * img_w
    bottom = box.y_max * img_h

    crop_w_f = right - left
    crop_h_f = bottom - top
    viewport_aspect = max(target_height / float(max(1, target_width)), SCROLL_VIEWPORT_H_OVER_W)
    vis_h_f = min(crop_h_f, crop_w_f * viewport_aspect)
    raw_max_travel = max(0.0, crop_h_f - vis_h_f)

    x0 = max(0, min(img_w - 1, round(left)))
    crop_w = max(1, min(img_w - x0, round(right) - x0))
    y0 = max(0, min(img_h - 1, round(top)))
    crop_h = max(1, min(img_h - y0, round(vis_h_f)))
    safe_max_travel = max(0.0, min(raw_max_travel, float(img_h - y0 - crop_h)))
    rate_px_per_sec = max(0.0, float(scroll_fraction_per_second) * float(img_h))

    is_animated = safe_max_travel > 0.5 and rate_px_per_sec > 1e-6
    return {
        "x0": x0,
        "y0": y0,
        "crop_w": crop_w,
        "crop_h": crop_h,
        "safe_max_travel": safe_max_travel,
        "rate_px_per_sec": rate_px_per_sec,
        "is_animated": is_animated,
        "img_h": img_h,
    }


def _get_or_create_static_canvas_png(
    panel_path: Path,
    box: Region,
    target_width: int,
    target_height: int,
    canvas_key: str,
    canvas_dir: Path,
    canvas_cache: Optional[Dict[str, Any]] = None,
    watermark_png: Optional[Path] = None,
    watermark_xy: Tuple[int, int] = (0, 0),
) -> Path:
    effective_key = (
        f"{canvas_key}_wm_{int(watermark_xy[0])}_{int(watermark_xy[1])}"
        if watermark_png is not None
        else canvas_key
    )
    with _CANVAS_LOCK:
        if canvas_cache is not None and effective_key in canvas_cache:
            cached = Path(canvas_cache[effective_key])
            if cached.is_file():
                return cached
        key_lock = _CANVAS_KEY_LOCKS.setdefault(effective_key, threading.Lock())
        if len(_CANVAS_KEY_LOCKS) > MAX_CANVAS_CACHE_ENTRIES * 2:
            # Prune only unlocked/old entries when dictionary grows large.
            _CANVAS_KEY_LOCKS.clear()
            _CANVAS_KEY_LOCKS[effective_key] = key_lock

    with key_lock:
        canvas_dir.mkdir(parents=True, exist_ok=True)
        png_path = canvas_dir / f"canvas_{effective_key}.png"

        with _CANVAS_LOCK:
            if png_path.is_file() and png_path.stat().st_size > 0:
                if canvas_cache is not None:
                    _remember_canvas(canvas_cache, effective_key, png_path)
                return png_path

        shot_proxy = Shot(
            shot_id="static_canvas",
            segment_id="canvas",
            source_panel_id="panel",
            source_box=box,
            motion_type=ProductionMotion.STATIC,
            duration_sec=1.0,
        )
        plan_proxy = VisualPlan(
            chapter_number="1",
            shots=[shot_proxy],
            target_width=target_width,
            target_height=target_height,
            fps=30,
            total_duration_sec=1.0,
        )
        with Image.open(panel_path) as image:
            rendered = render_frame(image, shot_proxy, plan_proxy, 0.0)
            if watermark_png is not None and watermark_png.is_file():
                with Image.open(watermark_png) as w_im:
                    c_rgba = rendered.convert("RGBA")
                    c_rgba.alpha_composite(w_im.convert("RGBA"), dest=(int(watermark_xy[0]), int(watermark_xy[1])))
                    rendered = c_rgba.convert("RGB")
            tmp_png = canvas_dir / f".canvas_{effective_key}.{os.getpid()}.{threading.get_ident()}.tmp.png"
            try:
                rendered.save(tmp_png, format="PNG", compress_level=1)
                with _CANVAS_LOCK:
                    if not png_path.is_file() or png_path.stat().st_size == 0:
                        tmp_png.replace(png_path)
                    else:
                        tmp_png.unlink(missing_ok=True)
                    if canvas_cache is not None:
                        _remember_canvas(canvas_cache, effective_key, png_path)
            finally:
                tmp_png.unlink(missing_ok=True)

    return png_path


def _remember_canvas(cache: Dict[str, Any], key: str, path: Path) -> None:
    if len(cache) >= MAX_CANVAS_CACHE_ENTRIES and key not in cache:
        oldest = next(iter(cache), None)
        if oldest is not None:
            cache.pop(oldest, None)
    cache[key] = path


def _get_or_create_pan_strip_png(
    panel_path: Path,
    pan_geom: Dict[str, Any],
    target_width: int,
    target_height: int,
    canvas_key: str,
    canvas_dir: Path,
) -> Tuple[Path, float, float]:
    """
    Pre-crops the horizontal region and scales it once to `target_width` so FFmpeg
    only needs a single PNG decode + memory loop + fast 1920x1080 crop (zero per-frame Lanczos).
    Returns (strip_png_path, scaled_max_travel, scaled_rate_px_per_sec).
    """
    import math

    x0 = int(pan_geom["x0"])
    y0 = int(pan_geom["y0"])
    crop_w = int(pan_geom["crop_w"])
    crop_h = int(pan_geom["crop_h"])
    safe_max_travel = float(pan_geom["safe_max_travel"])
    rate_px_per_sec = float(pan_geom["rate_px_per_sec"])

    scale_factor = target_height / float(max(1, crop_h))
    raw_strip_h = min(
        int(math.ceil(crop_h + safe_max_travel)),
        max(1, int(pan_geom.get("img_h", crop_h + math.ceil(safe_max_travel))) - y0),
    )
    subject_w = min(int(target_width), max(1, int(round(crop_w * scale_factor))))
    scaled_w = int(target_width)
    scaled_h = max(int(target_height), int(round(raw_strip_h * scale_factor)))
    scaled_max_travel = max(0.0, float(scaled_h - target_height))
    scaled_rate = rate_px_per_sec * scale_factor

    canvas_dir.mkdir(parents=True, exist_ok=True)
    strip_path = canvas_dir / f"pan_{canvas_key}_{scaled_w}x{scaled_h}.png"
    key_lock = _CANVAS_KEY_LOCKS.setdefault(f"pan_{canvas_key}", threading.Lock())
    with key_lock:
        if strip_path.is_file() and strip_path.stat().st_size > 0:
            return strip_path, scaled_max_travel, scaled_rate
        with Image.open(panel_path) as im:
            rgb = im.convert("RGB")
            crop_box = (x0, y0, min(rgb.width, x0 + crop_w), min(rgb.height, y0 + raw_strip_h))
            cropped = rgb.crop(crop_box)
            subject = cropped.resize((subject_w, scaled_h), Image.Resampling.LANCZOS)
            if subject_w < scaled_w:
                bg = _fast_blurred_background(cropped, (scaled_w, scaled_h), fit=False, radius=20)
                bg.paste(subject, ((scaled_w - subject_w) // 2, 0))
                final_strip = bg
            else:
                final_strip = subject
            tmp = strip_path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp.png")
            try:
                final_strip.save(tmp, format="PNG", compress_level=1)
                tmp.replace(strip_path)
            finally:
                tmp.unlink(missing_ok=True)
    return strip_path, scaled_max_travel, scaled_rate


def _build_static_subtitle_intervals(
    canvas_png: Path,
    cues: Sequence[Dict[str, Any]],
    frame_count: int,
    fps: int,
    canvas_width: int,
    canvas_height: int,
    font_size: int,
    overlay_dir: Path,
    canvas_key: str,
) -> Optional[List[Tuple[Path, int]]]:
    """
    Composites each subtitle cue directly onto the static canvas once in PIL and returns
    frame-exact `(image_path, n_frames)` intervals whose sum equals `frame_count`.
    Eliminates per-frame FFmpeg RGBA `overlay` CPU alpha-blending on static shots.
    """
    if not cues or frame_count <= 0:
        return None

    overlay_dir.mkdir(parents=True, exist_ok=True)
    raw_intervals: List[Tuple[Optional[str], int]] = []
    cursor_f = 0
    for cue in cues:
        s_f = max(cursor_f, min(frame_count, int(round(float(cue["start_sec"]) * fps))))
        e_f = max(s_f, min(frame_count, int(round(float(cue["end_sec"]) * fps))))
        if e_f <= s_f:
            continue
        if s_f > cursor_f:
            raw_intervals.append((None, s_f - cursor_f))
        raw_intervals.append((str(cue["text"]), e_f - s_f))
        cursor_f = e_f

    if not raw_intervals:
        return None
    if cursor_f < frame_count:
        raw_intervals.append((None, frame_count - cursor_f))

    # Merge adjacent identical intervals and limit complexity
    merged: List[Tuple[Optional[str], int]] = []
    for txt, nf in raw_intervals:
        if nf <= 0:
            continue
        if merged and merged[-1][0] == txt:
            merged[-1] = (txt, merged[-1][1] + nf)
        else:
            merged.append((txt, nf))

    if not merged or len(merged) > 16:
        return None

    result: List[Tuple[Path, int]] = []
    base_rgba: Optional[Image.Image] = None
    for idx, (txt, nf) in enumerate(merged):
        if not txt or not sanitize_subtitle_text(txt):
            result.append((canvas_png, nf))
            continue
        cue_hash = hashlib.sha256(
            f"{canvas_key}:{canvas_width}x{canvas_height}:{font_size}:{txt}".encode("utf-8")
        ).hexdigest()[:16]
        comp_png = overlay_dir / f"static_sub_{cue_hash}.png"
        if not comp_png.is_file():
            cue_ov = overlay_dir / f"ov_{cue_hash}.png"
            if not cue_ov.is_file():
                _render_cue_overlay_png(txt, cue_ov, canvas_width, canvas_height, font_size=font_size)
            if base_rgba is None:
                with Image.open(canvas_png) as c_im:
                    base_rgba = c_im.convert("RGBA")
            with Image.open(cue_ov) as o_im:
                composited = Image.alpha_composite(base_rgba, o_im.convert("RGBA")).convert("RGB")
            tmp = comp_png.with_suffix(".tmp.png")
            try:
                composited.save(tmp, format="PNG", compress_level=1)
                tmp.replace(comp_png)
            finally:
                tmp.unlink(missing_ok=True)
        result.append((comp_png, nf))
    return result


def _resolve_ttf_font(font_size: int) -> ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/Supplemental/Arial Unicode MS.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/Library/Fonts/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ]
    fc_match = shutil.which("fc-match")
    if fc_match:
        try:
            res = subprocess.run(
                [fc_match, "-f", "%{file}", "DejaVu Sans:lang=vi"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            matched = res.stdout.strip()
            if matched and Path(matched).is_file():
                candidates.insert(0, matched)
        except Exception:
            pass
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, font_size)
            except Exception:
                continue
    return ImageFont.load_default()


def _render_cue_overlay_png(
    text: str,
    output_path: Path,
    canvas_width: int,
    canvas_height: int,
    font_size: int = 24,
) -> Path:
    output_path = Path(output_path).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    clean_text = sanitize_subtitle_text(text)
    img = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 0))
    if not clean_text:
        img.save(output_path, format="PNG", compress_level=1)
        return output_path

    draw = ImageDraw.Draw(img)
    scaled_px = max(14, int(round(float(font_size) * (canvas_height / 720.0))))
    font = _resolve_ttf_font(scaled_px)

    lines = [ln.strip() for ln in clean_text.split("\n") if ln.strip()] or [clean_text]
    max_allowed_w = max(40, canvas_width - 32)
    while scaled_px > 12:
        widths = [draw.textbbox((0, 0), ln, font=font)[2] - draw.textbbox((0, 0), ln, font=font)[0] for ln in lines]
        if max(widths, default=0) <= max_allowed_w:
            break
        scaled_px -= 2
        font = _resolve_ttf_font(scaled_px)

    line_boxes = [draw.textbbox((0, 0), ln, font=font) for ln in lines]
    line_widths = [b[2] - b[0] for b in line_boxes]
    line_heights = [max(scaled_px, b[3] - b[1]) for b in line_boxes]

    line_gap = max(4, scaled_px // 5)
    total_text_h = sum(line_heights) + max(0, len(lines) - 1) * line_gap
    max_text_w = max(line_widths, default=0)
    pad_x = max(12, int(round(scaled_px * 0.7)))
    pad_y = max(6, int(round(scaled_px * 0.35)))
    box_w = min(canvas_width - 16, max_text_w + pad_x * 2)
    box_h = total_text_h + pad_y * 2
    margin_bottom = max(10, int(round(canvas_height * 0.045)))

    box_x0 = max(8, (canvas_width - box_w) // 2)
    box_y0 = max(8, canvas_height - margin_bottom - box_h)
    box_x1 = min(canvas_width - 8, box_x0 + box_w)
    box_y1 = min(canvas_height - 8, box_y0 + box_h)

    curr_y = box_y0 + pad_y
    outline = max(2, scaled_px // 12)
    for idx, line in enumerate(lines):
        lx = max(box_x0 + 4, (canvas_width - line_widths[idx]) // 2)
        for dx in range(-outline, outline + 1):
            for dy in range(-outline, outline + 1):
                if dx == 0 and dy == 0:
                    continue
                draw.text((lx + dx, curr_y + dy), line, font=font, fill=(0, 0, 0, 240))
        draw.text((lx, curr_y), line, font=font, fill=(255, 255, 255, 255))
        curr_y += line_heights[idx] + line_gap

    # Condense horizontally by 10% (0.90x) to tighten word spacing and line width
    condensed_w = max(1, int(round(canvas_width * 0.90)))
    condensed = img.resize((condensed_w, canvas_height), Image.Resampling.LANCZOS)
    final_img = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 0))
    final_img.paste(condensed, ((canvas_width - condensed_w) // 2, 0))
    final_img.save(output_path, format="PNG", compress_level=1)
    return output_path


def slice_cues_for_window(
    cues: Sequence[SubtitleCue],
    win_start: float,
    win_end: float,
) -> List[Dict[str, Any]]:
    sliced: List[Dict[str, Any]] = []
    for cue in cues:
        s = max(win_start, float(cue.start_seconds))
        e = min(win_end, float(cue.end_seconds))
        if e - s > 0.005:
            sliced.append(
                {
                    "start_sec": round(s - win_start, 6),
                    "end_sec": round(e - win_start, 6),
                    "text": cue.text,
                }
            )
    return sliced


def _build_overlay_concat_manifest(
    cues: Sequence[Dict[str, Any]],
    total_duration_sec: float,
    canvas_width: int,
    canvas_height: int,
    font_size: int,
    overlay_dir: Path,
) -> Optional[Path]:
    if not cues:
        return None

    overlay_dir.mkdir(parents=True, exist_ok=True)
    blank_png = overlay_dir / "blank.png"
    if not blank_png.is_file():
        Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 0)).save(blank_png, format="PNG", compress_level=1)

    timeline: List[Tuple[Path, float]] = []
    cursor = 0.0
    for idx, cue in enumerate(cues):
        s = max(cursor, min(total_duration_sec, float(cue["start_sec"])))
        e = max(s, min(total_duration_sec, float(cue["end_sec"])))
        if e - s <= 0.005:
            continue
        if s - cursor > 0.002:
            timeline.append((blank_png, s - cursor))
        cue_text = str(cue["text"])
        cue_hash = hashlib.sha256(f"{canvas_width}x{canvas_height}:{font_size}:{cue_text}".encode("utf-8")).hexdigest()[:16]
        cue_png = overlay_dir / f"cue_{idx:04d}_{cue_hash}.png"
        if not cue_png.is_file():
            _render_cue_overlay_png(cue_text, cue_png, canvas_width, canvas_height, font_size=font_size)
        timeline.append((cue_png, e - s))
        cursor = e

    if not timeline:
        return None
    if total_duration_sec - cursor > 0.002:
        timeline.append((blank_png, total_duration_sec - cursor))

    manifest_path = overlay_dir / "subs_concat.txt"
    lines: List[str] = []
    for png_p, dur in timeline:
        lines.append(f"file '{_escape_concat_path(png_p)}'\n")
        lines.append(f"duration {dur:.6f}\n")
    lines.append(f"file '{_escape_concat_path(timeline[-1][0])}'\n")
    manifest_path.write_text("".join(lines), encoding="utf-8")
    return manifest_path


def _write_local_srt(cues: Sequence[Dict[str, Any]], srt_path: Path) -> Path:
    from src.render.subtitle import format_srt_time

    lines: List[str] = []
    for idx, cue in enumerate(cues, 1):
        st = format_srt_time(float(cue["start_sec"]))
        et = format_srt_time(float(cue["end_sec"]))
        lines.append(f"{idx}\n{st} --> {et}\n{cue['text']}\n\n")
    srt_path.write_text("".join(lines), encoding="utf-8")
    return srt_path


def _run_ffmpeg_checked(cmd: List[str], *, cwd: Optional[Path] = None, encoder: str = "libx264", timeout: int = 600) -> None:
    lock = get_hardware_encoder_lock() if encoder == "h264_videotoolbox" else None
    run_ffmpeg(cmd, description="FFmpeg fast renderer", cwd=cwd, timeout=timeout, lock=lock)


def build_shot_render_tasks(
    chapter_dir: Path,
    plan: VisualPlan,
    manifest: PanelManifest,
    *,
    work_dir: Path,
    encoder: str = "libx264",
    fps_override: Optional[int] = None,
    subtitle_cues: Optional[Sequence[SubtitleCue]] = None,
    burn_subtitles: bool = False,
    subtitle_font_size: int = 24,
    quality_mode: Optional[str] = None,
    watermark_png_path: Optional[Path] = None,
    watermark_xy: Optional[Tuple[int, int]] = None,
    start_seconds: float = 0.0,
    start_index: int = 0,
    ffmpeg_threads: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Builds deterministic per-shot render tasks quantized to frame_schedule(plan)."""
    effective_fps = int(fps_override) if fps_override is not None else plan.fps
    schedule_plan = plan if effective_fps == plan.fps else plan.model_copy(update={"fps": effective_fps})

    panels = {p.panel_id: p for p in manifest.panels}
    verified_paths: Dict[str, Path] = {}
    for shot in plan.shots:
        pid = shot.substitute_panel_id or shot.source_panel_id
        if pid not in panels or shot.source_panel_id not in panels:
            raise ValueError(f"Unknown shot evidence: {shot.shot_id}")
        if pid not in verified_paths:
            verified_paths[pid] = evidence_path(chapter_dir, panels[pid])

    work_dir = Path(work_dir).resolve()
    clips_dir = work_dir / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    resolved_enc = _resolve_encoder_name(encoder)

    tasks: List[Dict[str, Any]] = []
    cum_frames = round(start_seconds * effective_fps)
    for idx, (shot, frame_count) in enumerate(frame_schedule(schedule_plan, start_seconds), start=start_index):
        pid = shot.substitute_panel_id or shot.source_panel_id
        panel = panels[pid]
        panel_path = verified_paths[pid]
        win_start = cum_frames / float(effective_fps)
        cum_frames += frame_count
        win_end = cum_frames / float(effective_fps)

        local_cues: List[Dict[str, Any]] = []
        if burn_subtitles and subtitle_cues:
            local_cues = slice_cues_for_window(subtitle_cues, win_start, win_end)

        canvas_key = _compute_canvas_key(
            panel_id=pid,
            panel_sha256=panel.sha256,
            box=shot.source_box,
            target_width=plan.target_width,
            target_height=plan.target_height,
        )
        tasks.append(
            {
                "shot_index": idx,
                "shot_id": shot.shot_id,
                "segment_id": shot.segment_id,
                "panel_path": panel_path,
                "panel_width": int(panel.width),
                "panel_height": int(panel.height),
                "source_box": shot.source_box,
                "start_box": getattr(shot, "start_box", None),
                "end_box": getattr(shot, "end_box", None),
                "easing": getattr(shot, "easing", MotionEasing.LINEAR),
                "transition_in": getattr(shot, "transition_in", "cut"),
                "transition_duration_sec": float(getattr(shot, "transition_duration_sec", 0.0)),
                "motion_type": shot.motion_type,
                "duration_sec": float(shot.duration_sec),
                "quantized_duration_sec": frame_count / float(effective_fps),
                "frame_count": int(frame_count),
                "scroll_fraction_per_second": float(shot.scroll_fraction_per_second),
                "target_width": int(plan.target_width),
                "target_height": int(plan.target_height),
                "fps": int(effective_fps),
                "encoder": resolved_enc,
                "quality_mode": quality_mode,
                "output_clip_path": clips_dir / f"shot_{idx:05d}.mp4",
                "canvas_key": canvas_key,
                "work_dir": work_dir,
                "burn_subtitles": bool(burn_subtitles),
                "subtitle_font_size": int(subtitle_font_size),
                "local_subtitle_cues": local_cues,
                "watermark_png_path": watermark_png_path,
                "watermark_xy": watermark_xy,
                "ffmpeg_threads": ffmpeg_threads,
            }
        )
    return tasks


def render_shot_clip(
    task: Dict[str, Any],
    *,
    canvas_cache: Optional[Dict[str, Any]] = None,
    gpu_index: int = 0,
) -> Path:
    """Renders one shot clip using static-canvas or FFmpeg crop+scale pan fast paths."""
    panel_path = Path(task["panel_path"]).resolve()
    out_clip = Path(task["output_clip_path"]).resolve()
    out_clip.parent.mkdir(parents=True, exist_ok=True)
    work_dir = Path(task.get("work_dir") or out_clip.parent).resolve()

    target_w = int(task["target_width"])
    target_h = int(task["target_height"])
    fps = int(task["fps"])
    frame_count = int(task["frame_count"])
    duration_sec = float(task["duration_sec"])
    quantized_dur = float(task.get("quantized_duration_sec") or (frame_count / float(fps)))
    box = _region_from_any(task["source_box"])
    start_box_raw = task.get("start_box")
    end_box_raw = task.get("end_box")
    start_box = _region_from_any(start_box_raw) if start_box_raw is not None else None
    end_box = _region_from_any(end_box_raw) if end_box_raw is not None else None
    easing_raw = task.get("easing", MotionEasing.LINEAR)
    easing = easing_raw if isinstance(easing_raw, MotionEasing) else MotionEasing(str(easing_raw))
    transition_in = str(task.get("transition_in", "cut"))
    transition_dur = float(task.get("transition_duration_sec", 0.0))
    motion = _motion_from_any(task["motion_type"])
    scroll_rate = float(task.get("scroll_fraction_per_second", 0.0))
    encoder = _resolve_encoder_name(task.get("encoder", "libx264"))
    quality_mode = task.get("quality_mode")

    if "panel_width" in task and "panel_height" in task:
        img_w, img_h = int(task["panel_width"]), int(task["panel_height"])
    else:
        with Image.open(panel_path) as im:
            img_w, img_h = im.size

    canvas_key = task.get("canvas_key") or _compute_canvas_key(
        panel_id=str(panel_path.stem),
        panel_sha256=hashlib.sha256(panel_path.read_bytes()).hexdigest(),
        box=box,
        target_width=target_w,
        target_height=target_h,
    )

    pan_geom = (
        _compute_pan_geometry(img_w, img_h, box, target_w, target_h, scroll_rate)
        if motion == ProductionMotion.SLOW_PAN_DOWN
        else {"is_animated": False}
    )

    loop_f = f"loop=loop={frame_count - 1}:size=1:start=0" if frame_count > 1 else ""
    canvas_png: Optional[Path] = None
    wm_png = Path(task["watermark_png_path"]).resolve() if task.get("watermark_png_path") else None
    wm_xy = task.get("watermark_xy") or (0, 0)
    if wm_png is not None and not wm_png.is_file():
        wm_png = None

    if pan_geom["is_animated"]:
        strip_png, scaled_max_travel, scaled_rate = _get_or_create_pan_strip_png(
            panel_path=panel_path,
            pan_geom=pan_geom,
            target_width=target_w,
            target_height=target_h,
            canvas_key=canvas_key,
            canvas_dir=work_dir / "canvases",
        )
        input_args = ["-framerate", str(fps), "-i", str(strip_png)]
        est_strip_h = target_h + int(round(scaled_max_travel))
        if est_strip_h * 4 <= 16384:
            subpixel_k = 4
        elif est_strip_h * 2 <= 16384:
            subpixel_k = 2
        else:
            subpixel_k = 1
        total_travel_k = min(scaled_max_travel, scaled_rate * duration_sec) * subpixel_k
        if easing == MotionEasing.EASE_IN_OUT and duration_sec > 0:
            scaled_y_expr = f"{total_travel_k:.6f}*0.5*(1-cos(PI*min(1,max(0,t/{duration_sec:.6f}))))"
        else:
            scaled_y_expr = (
                f"min({scaled_max_travel * subpixel_k:.6f},"
                f"{scaled_rate * subpixel_k:.6f}*min(t,{duration_sec:.6f}))"
            )
        pan_parts = ["setsar=1", "format=rgb24"]
        if subpixel_k > 1:
            pan_parts.append(f"scale=w=iw:h=ih*{subpixel_k}:flags=bilinear")
        if loop_f:
            pan_parts.append(loop_f)
        pan_parts.append(f"setpts=N/({fps}*TB)")
        pan_parts.append(f"crop=w={target_w}:h={target_h * subpixel_k}:x=0:y='{scaled_y_expr}'")
        if subpixel_k > 1:
            pan_parts.append(f"scale=w={target_w}:h={target_h}:flags=bilinear")
        if transition_in == "crossfade" and transition_dur > 0:
            pan_parts.append(f"fade=t=in:st=0:d={transition_dur:.3f}")
        pan_parts.append("format=yuv420p")
        base_vf = ",".join(pan_parts)
    elif (
        motion == ProductionMotion.STATIC_FOCUS
        and start_box is not None
        and end_box is not None
        and start_box != end_box
    ):
        canvas_png = _get_or_create_static_canvas_png(
            panel_path=panel_path,
            box=start_box,
            target_width=target_w,
            target_height=target_h,
            canvas_key=f"{canvas_key}_s_{start_box.x_min:.3f}_{start_box.y_min:.3f}",
            canvas_dir=work_dir / "canvases",
            canvas_cache=canvas_cache,
            watermark_png=wm_png,
            watermark_xy=(int(wm_xy[0]), int(wm_xy[1])),
        )
        input_args = ["-framerate", str(fps), "-i", str(canvas_png)]
        sw = max(0.05, start_box.x_max - start_box.x_min)
        sh = max(0.05, start_box.y_max - start_box.y_min)
        ew = max(0.05, end_box.x_max - end_box.x_min)
        eh = max(0.05, end_box.y_max - end_box.y_min)
        zoom_w_ratio = max(0.5, min(1.0, ew / sw))
        zoom_h_ratio = max(0.5, min(1.0, eh / sh))
        rel_cx = max(0.0, min(1.0, (((end_box.x_min + end_box.x_max) / 2.0) - start_box.x_min) / sw))
        rel_cy = max(0.0, min(1.0, (((end_box.y_min + end_box.y_max) / 2.0) - start_box.y_min) / sh))
        max_on = max(1, frame_count - 1)
        ease_on = (
            f"0.5*(1-cos(PI*min(1,on/{max_on:.6f})))"
            if easing == MotionEasing.EASE_IN_OUT
            else f"min(1,on/{max_on:.6f})"
        )
        zoom_delta = max(0.0, (1.0 / max(0.5, min(zoom_w_ratio, zoom_h_ratio))) - 1.0)
        subpixel_z = 4 if target_w <= 1280 else 2
        focus_parts = [
            "setsar=1",
            "format=rgb24",
            f"scale=iw*{subpixel_z}:ih*{subpixel_z}:flags=bilinear",
            (
                f"zoompan=z='1+{zoom_delta:.6f}*({ease_on})':"
                f"x='iw/2-(iw/zoom/2)':"
                f"y='ih/2-(ih/zoom/2)':"
                f"d={frame_count}:s={target_w}x{target_h}:fps={fps}"
            ),
        ]
        if transition_in == "crossfade" and transition_dur > 0:
            focus_parts.append(f"fade=t=in:st=0:d={transition_dur:.3f}")
        focus_parts.append("format=yuv420p")
        base_vf = ",".join(focus_parts)
    else:
        canvas_png = _get_or_create_static_canvas_png(
            panel_path=panel_path,
            box=box,
            target_width=target_w,
            target_height=target_h,
            canvas_key=canvas_key,
            canvas_dir=work_dir / "canvases",
            canvas_cache=canvas_cache,
            watermark_png=wm_png,
            watermark_xy=(int(wm_xy[0]), int(wm_xy[1])),
        )
        input_args = ["-framerate", str(fps), "-i", str(canvas_png)]
        static_parts = ["setsar=1", "format=yuv420p"]
        if loop_f:
            static_parts.append(loop_f)
        static_parts.append(f"setpts=N/({fps}*TB)")
        if transition_in == "crossfade" and transition_dur > 0:
            static_parts.append(f"fade=t=in:st=0:d={transition_dur:.3f}")
        base_vf = ",".join(static_parts)

    local_cues = list(task.get("local_subtitle_cues") or [])
    burn_subs = bool(task.get("burn_subtitles", False)) and bool(local_cues)
    font_size = int(task.get("subtitle_font_size", 24))

    partial = out_clip.with_name(f".{out_clip.stem}.{os.getpid()}.{threading.get_ident()}.partial.mp4")
    codec_args = get_encoder_codec_args(
        encoder,
        quality_mode=quality_mode,
        gpu_index=gpu_index,
        profile="high",
    )

    timescale = fps * 1000
    shot_sub_dir = work_dir / "shot_subs" / f"shot_{int(task.get('shot_index', 0)):05d}"

    try:
        cmd: List[str] = ["ffmpeg", "-v", "error", "-y", *input_args]
        run_cwd: Optional[Path] = None

        if burn_subs:
            caps = _get_ffmpeg_capabilities()
            shot_sub_dir.mkdir(parents=True, exist_ok=True)
            if caps.get("subtitles"):
                _write_local_srt(local_cues, shot_sub_dir / "shot_captions.srt")
                # libass default PlayResY=288 scales Fontsize by (height/288); convert 720p-based
                # font_size to match Pillow's (font_size * height/720) visual height (~0.4x).
                ass_font_size = max(10, int(round(float(font_size) * 0.4)))
                sub_f = (
                    f"subtitles=shot_captions.srt:"
                    f"force_style='Fontsize={ass_font_size},WrapStyle=2,MarginV=16,Outline=2,Shadow=0'"
                )
                if pan_geom["is_animated"] and wm_png is not None:
                    cmd += ["-i", str(wm_png)]
                    wx, wy = int(wm_xy[0]), int(wm_xy[1])
                    pre = f"[0:v]{base_vf}[base];" if base_vf else ""
                    src_label = "[base]" if base_vf else "[0:v]"
                    fc = f"{pre}{src_label}[1:v]overlay={wx}:{wy}:format=auto,{sub_f},setsar=1,format=yuv420p[v]"
                    cmd += ["-filter_complex", fc, "-map", "[v]"]
                else:
                    vf_chain = ",".join(part for part in (base_vf, sub_f, "setsar=1,format=yuv420p") if part)
                    cmd += ["-vf", vf_chain]
                run_cwd = shot_sub_dir
            else:
                static_intervals = (
                    _build_static_subtitle_intervals(
                        canvas_png,
                        local_cues,
                        frame_count=frame_count,
                        fps=fps,
                        canvas_width=target_w,
                        canvas_height=target_h,
                        font_size=font_size,
                        overlay_dir=shot_sub_dir,
                        canvas_key=canvas_key,
                    )
                    if not pan_geom["is_animated"] and canvas_png is not None
                    else None
                )
                if static_intervals is not None and len(static_intervals) == 1:
                    only_img, only_nf = static_intervals[0]
                    only_loop = f",loop=loop={only_nf - 1}:size=1:start=0" if only_nf > 1 else ""
                    cmd = ["ffmpeg", "-v", "error", "-y", "-framerate", str(fps), "-i", str(only_img), "-vf", f"setsar=1,format=yuv420p{only_loop},setpts=N/({fps}*TB)"]
                elif static_intervals is not None and len(static_intervals) > 1:
                    cmd = ["ffmpeg", "-v", "error", "-y"]
                    fc_parts: List[str] = []
                    concat_labels: List[str] = []
                    for i_idx, (iv_img, iv_nf) in enumerate(static_intervals):
                        cmd += ["-framerate", str(fps), "-i", str(iv_img)]
                        iv_loop = f",loop=loop={iv_nf - 1}:size=1:start=0" if iv_nf > 1 else ""
                        fc_parts.append(f"[{i_idx}:v]setsar=1,format=yuv420p{iv_loop},setpts=N/({fps}*TB)[v{i_idx}]")
                        concat_labels.append(f"[v{i_idx}]")
                    fc = ";".join(fc_parts) + f";{''.join(concat_labels)}concat=n={len(static_intervals)}:v=1:a=0[v]"
                    cmd += ["-filter_complex", fc, "-map", "[v]"]
                else:
                    ov_manifest = _build_overlay_concat_manifest(
                        local_cues,
                        total_duration_sec=quantized_dur,
                        canvas_width=target_w,
                        canvas_height=target_h,
                        font_size=font_size,
                        overlay_dir=shot_sub_dir,
                    )
                    if ov_manifest is not None:
                        cmd += ["-f", "concat", "-safe", "0", "-i", str(ov_manifest)]
                        pre = f"[0:v]{base_vf}[base];" if base_vf else ""
                        src_label = "[base]" if base_vf else "[0:v]"
                        if pan_geom["is_animated"] and wm_png is not None:
                            cmd += ["-i", str(wm_png)]
                            wx, wy = int(wm_xy[0]), int(wm_xy[1])
                            fc = (
                                f"{pre}[1:v]format=rgba,fps={fps}[ov];"
                                f"[2:v]format=rgba[wm];"
                                f"{src_label}[wm]overlay={wx}:{wy}[bw];"
                                f"[bw][ov]overlay=0:0:eof_action=pass,setsar=1,format=yuv420p[v]"
                            )
                        else:
                            fc = f"{pre}[1:v]format=rgba,fps={fps}[ov];{src_label}[ov]overlay=0:0:eof_action=pass,setsar=1,format=yuv420p[v]"
                        cmd += ["-filter_complex", fc, "-map", "[v]"]
                    elif pan_geom["is_animated"] and wm_png is not None:
                        cmd += ["-i", str(wm_png)]
                        wx, wy = int(wm_xy[0]), int(wm_xy[1])
                        pre = f"[0:v]{base_vf}[base];" if base_vf else ""
                        src_label = "[base]" if base_vf else "[0:v]"
                        fc = f"{pre}[1:v]format=rgba[wm];{src_label}[wm]overlay={wx}:{wy},setsar=1,format=yuv420p[v]"
                        cmd += ["-filter_complex", fc, "-map", "[v]"]
                    else:
                        cmd += ["-vf", base_vf]
        elif pan_geom["is_animated"] and wm_png is not None:
            cmd += ["-i", str(wm_png)]
            wx, wy = int(wm_xy[0]), int(wm_xy[1])
            pre = f"[0:v]{base_vf}[base];" if base_vf else ""
            src_label = "[base]" if base_vf else "[0:v]"
            fc = f"{pre}[1:v]format=rgba[wm];{src_label}[wm]overlay={wx}:{wy},setsar=1,format=yuv420p[v]"
            cmd += ["-filter_complex", fc, "-map", "[v]"]
        else:
            cmd += ["-vf", base_vf]

        ffmpeg_threads = task.get("ffmpeg_threads")
        if ffmpeg_threads is not None and int(ffmpeg_threads) > 0:
            cmd += ["-threads", str(int(ffmpeg_threads)), "-filter_threads", "1"]
        cmd += [
            *codec_args,
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(fps),
            "-fps_mode",
            "cfr",
            "-video_track_timescale",
            str(timescale),
            "-frames:v",
            str(frame_count),
            "-an",
            str(partial),
        ]
        _run_ffmpeg_checked(cmd, cwd=run_cwd, encoder=encoder)
        partial.replace(out_clip)
        return out_clip
    finally:
        partial.unlink(missing_ok=True)


def _audio_codec_args(audio_path: Path) -> List[str]:
    if audio_path.suffix.lower() in {".m4a", ".aac", ".mp4"}:
        return ["-c:a", "copy"]
    return ["-c:a", "aac", "-b:a", "192k"]


def concat_shot_clips(shot_clips, output_video, *, work_dir=None, audio_path=None):
    """Assemble encoded shots and mux the master audio without re-encoding video."""
    if not shot_clips:
        raise ValueError("At least one shot clip is required")
    resolved_clips = [Path(clip).resolve() for clip in shot_clips]
    for clip in resolved_clips:
        assert_file_nonempty(clip)
    output = Path(output_video).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="manga-mux-", dir=work_dir) as directory:
        concat_list = Path(directory) / "shots.txt"
        concat_list.write_text(
            "".join(f"file '{_escape_concat_path(clip)}'\n" for clip in resolved_clips), encoding="utf-8",
        )
        command = ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list)]
        if audio_path is not None:
            assert_file_nonempty(audio_path)
            command += ["-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0", *_audio_codec_args(Path(audio_path))]
        else:
            command += ["-map", "0:v:0", "-an"]
        with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".mp4", delete=False) as file:
            partial = Path(file.name)
        try:
            _run_ffmpeg_checked([*command, "-c:v", "copy", "-movflags", "+faststart", str(partial)])
            assert_file_nonempty(partial)
            partial.replace(output)
        finally:
            partial.unlink(missing_ok=True)
    return output


def prepare_shot_watermark(chapter_dir, work_dir, width, height, watermark_path=None):
    from src.render.watermark import compute_watermark_xy, prepare_watermark_rgba, resolve_channel_watermark

    source = watermark_path or resolve_channel_watermark(project_dir=Path(chapter_dir).parent.parent)
    if source is None or not Path(source).is_file():
        return None, None
    overlay = prepare_watermark_rgba(Path(source), target_height=height)
    path = work_dir / "watermark_overlay.png"
    overlay.save(path, format="PNG")
    return path, compute_watermark_xy(width, height, overlay.width, overlay.height)


def render_visual_plan_fast(
    plan: VisualPlan,
    chapter_dir: Path,
    manifest: PanelManifest,
    output_path: Path,
    *,
    encoder: str = "libx264",
    max_workers: int = 4,
    gpu_index: int = 0,
    audio_path: Optional[Path] = None,
    subtitle_path: Optional[Path] = None,
    burn_subtitles: bool = False,
    subtitle_font_size: int = 24,
    quality_mode: Optional[str] = None,
    watermark_path: Optional[Path] = None,
) -> Path:
    """Renders a VisualPlan end-to-end using cached canvases, parallel shot clips, and -c copy concat."""
    output = Path(output_path).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)

    cues: Optional[List[SubtitleCue]] = None
    if burn_subtitles and subtitle_path is not None and Path(subtitle_path).is_file():
        cues = SubtitleGenerator().parse_srt(subtitle_path)

    with tempfile.TemporaryDirectory(prefix="p8_fast_render_") as tmp_dir:
        work_dir = Path(tmp_dir).resolve()
        wm_png, wm_xy = prepare_shot_watermark(
            chapter_dir, work_dir, plan.target_width, plan.target_height, watermark_path)

        auto_threads = 2 if int(max_workers) >= 4 else None
        tasks = build_shot_render_tasks(
            Path(chapter_dir),
            plan,
            manifest,
            work_dir=work_dir,
            encoder=encoder,
            subtitle_cues=cues,
            burn_subtitles=bool(burn_subtitles and cues),
            subtitle_font_size=subtitle_font_size,
            quality_mode=quality_mode,
            watermark_png_path=wm_png,
            watermark_xy=wm_xy,
            ffmpeg_threads=auto_threads,
        )

        # Pre-populate static canvases once per unique canvas_key before parallel encode
        canvas_cache: Dict[str, Any] = {}
        worker_count = max(1, min(int(max_workers), len(tasks)))
        if worker_count > 1:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                shot_clips = list(
                    pool.map(
                        lambda t: render_shot_clip(t, canvas_cache=canvas_cache, gpu_index=gpu_index),
                        tasks,
                    )
                )
        else:
            shot_clips = [render_shot_clip(t, canvas_cache=canvas_cache, gpu_index=gpu_index) for t in tasks]

        # Subtitles (if enabled) were already burned once inside each shot clip above;
        # assemble all shots + optional audio via zero-reencode -c:v copy concat.
        return concat_shot_clips(shot_clips, output, work_dir=work_dir, audio_path=audio_path)
