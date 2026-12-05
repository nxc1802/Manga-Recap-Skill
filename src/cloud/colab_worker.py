"""Single-GPU worker for Google Colab execution (TTS on cuda:0 -> release VRAM -> Render)."""
from __future__ import annotations

import gc
import os
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Any, Dict

from src.cloud.payload import export_results, verify_payload_manifest
from src.core.human_review import require_preview_approval, require_voice_approval
from src.core.logger import logger
from src.core.storage import atomic_write_json, load_manifest, load_recap_script, read_json
from src.media.ffmpeg import get_wav_duration
from src.render.chapter_renderer import prepare_audio
from src.render.fast_renderer import render_visual_plan_fast
from src.render.subtitle import SubtitleGenerator
from src.render.visual_policy import resolve_visual_plan
from src.tts.engine import VieNeuEngine, _prepare_tts_text
from src.tts.catalog import resolve_voice_id


def _probe_nvenc() -> bool:
    """Return True if FFmpeg h264_nvenc is usable on this Colab GPU."""
    try:
        res = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-f", "lavfi", "-i", "nullsrc=s=128x128:d=0.1",
                "-c:v", "h264_nvenc", "-f", "null", "-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=20,
        )
        return res.returncode == 0
    except Exception:
        return False


def _release_cuda_vram() -> None:
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def _run_tts_single_gpu(project: Path, chapters: list[str]) -> None:
    approval = require_voice_approval(project)
    voice = resolve_voice_id(approval.primary_voice)
    config = read_json(project / "project.json")
    speed = float(config.get("audio_settings", {}).get("default_speed", 1.0))

    engine = VieNeuEngine()
    try:
        for ch in chapters:
            chap_dir = project / "chapters" / str(ch)
            script = load_recap_script(chap_dir)
            if script is None:
                raise ValueError(f"Missing script.json for chapter {ch}")
            clips_dir = chap_dir / "audio" / "clips"
            clips_dir.mkdir(parents=True, exist_ok=True)
            changed = False
            for seg in script.segments:
                wav_path = clips_dir / f"{seg.seq_id}.wav"
                if not wav_path.is_file() or wav_path.stat().st_size == 0:
                    text = _prepare_tts_text(seg.narrator_text)
                    engine.synthesize_to_file(text, voice, wav_path, speed=speed)
                    changed = True
                dur = get_wav_duration(wav_path)
                seg.audio_path = f"audio/clips/{seg.seq_id}.wav"
                if seg.duration is None or abs(float(seg.duration) - dur) > 0.001:
                    seg.duration = dur
                    changed = True
            if changed:
                atomic_write_json(chap_dir / "script.json", script)
                (chap_dir / "visual_plan.json").unlink(missing_ok=True)
    finally:
        del engine
        _release_cuda_vram()


def run_single_gpu(
    root: Path,
    manifest_hash: str,
    output_dir: Path,
    *,
    encoder: str = "auto",
    render_workers: int = 2,
    compile_feature: bool = False,
) -> Dict[str, Any]:
    """Colab Single-GPU entry point."""
    root = Path(root).resolve()
    output_dir = Path(output_dir).resolve()
    manifest = verify_payload_manifest(root, manifest_hash)

    runtime_data = root / "data"
    project = runtime_data / "projects" / manifest["project_slug"]
    if project.exists():
        shutil.rmtree(project)
    shutil.copytree(root / "project", project)
    os.environ["MANGA_RECAP_DATA_DIR"] = str(runtime_data)
    os.environ["MANGA_RECAP_OUTPUT_DIR"] = str(root / "exports")

    job_type = manifest["job_type"]
    chapters = [str(c) for c in manifest["chapters"]]
    single_preview = not manifest.get("series")
    if not single_preview or any(c != "1" for c in chapters):
        require_preview_approval(project)

    if job_type in {"tts", "produce"}:
        logger.info(f"Colab Single-GPU: Running VieNeu-TTS on cuda:0 for chapters={chapters}...")
        _run_tts_single_gpu(project, chapters)

    if job_type in {"render", "produce"}:
        resolved_encoder = encoder
        if resolved_encoder == "auto":
            resolved_encoder = "h264_nvenc" if _probe_nvenc() else "libx264"
        logger.info(f"Colab Single-GPU: Rendering chapters={chapters} with encoder={resolved_encoder}...")
        config = read_json(project / "project.json")
        settings = config["render_settings"]
        sub_settings = settings["subtitle"]
        audio_settings = config["audio_settings"]
        subtitle_engine = SubtitleGenerator(
            max_chars_per_line=sub_settings["max_chars_per_line"],
            max_lines=sub_settings["max_lines"],
            chunking_mode=sub_settings["chunking"],
        )
        for ch in chapters:
            quality = "preview" if (single_preview and ch == "1") else "final"
            chap_dir = project / "chapters" / str(ch)
            script = load_recap_script(chap_dir)
            ch_manifest = load_manifest(chap_dir)
            out_mp4 = chap_dir / "video" / f"{quality}.mp4"
            out_srt = chap_dir / "subtitles" / f"{quality}.srt"
            out_mp4.parent.mkdir(parents=True, exist_ok=True)
            out_srt.parent.mkdir(parents=True, exist_ok=True)
            plan = resolve_visual_plan(
                chap_dir,
                ch_manifest,
                script,
                target_width=settings["target_width"],
                target_height=settings["target_height"],
                fps=settings["fps"],
                motion_enabled=settings["render_pan_mode"] == "animation",
            )
            plan.save(chap_dir / "visual_plan.json")
            subtitle_engine.generate_srt_file(script, out_srt)
            mixed = prepare_audio(project, chap_dir, script, audio_settings)
            render_visual_plan_fast(
                plan,
                chap_dir,
                ch_manifest,
                out_mp4,
                encoder=resolved_encoder,
                audio_path=mixed,
                subtitle_path=out_srt if settings["burn_subtitles"] else None,
                burn_subtitles=bool(settings["burn_subtitles"]),
                subtitle_font_size=sub_settings["font_size"],
                max_workers=max(1, int(render_workers)),
                quality_mode=quality,
            )

    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    export_results(project, manifest, manifest_hash, output_dir, compile_feature=compile_feature)

    tar_path = output_dir.parent / "results.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        for item in sorted(output_dir.iterdir()):
            tf.add(item, arcname=item.name)

    return {
        "status": "success",
        "project_slug": manifest["project_slug"],
        "chapters": chapters,
        "job_type": job_type,
        "results_tar": str(tar_path),
    }
