"""High-throughput Global Batch GPU TTS + Global Shot Render Queue worker for Marimo (RTX PRO 6000 + 20 CPUs)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import gc
import hashlib
import json
import os
import shutil
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.cloud.payload import export_results, verify_payload_manifest
from src.core.human_review import require_preview_approval, require_voice_approval
from src.core.logger import logger
from src.core.storage import atomic_write_json, load_manifest, load_recap_script, read_json
from src.media.ffmpeg import get_wav_duration
from src.production.hardware import resolve_video_encoder
from src.render.chapter_renderer import prepare_audio
from src.render.fast_renderer import (
    build_shot_render_tasks,
    concat_shot_clips,
    prepare_shot_watermark,
    render_shot_clip,
)
from src.render.subtitle import SubtitleGenerator
from src.render.visual_policy import resolve_visual_plan
from src.tts.catalog import resolve_voice_id
from src.tts.engine import VieNeuEngine, _prepare_tts_text


def _release_cuda_vram() -> None:
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _prepare_chapter_render_context(
    project: Path,
    ch: str,
    *,
    quality: str,
    encoder: str,
    ffmpeg_threads: Optional[int],
    settings: Dict[str, Any],
    sub_settings: Dict[str, Any],
    audio_settings: Dict[str, Any],
    shared_work_root: Path,
) -> Dict[str, Any]:
    t0 = time.monotonic()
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

    sub_eng = SubtitleGenerator(
        max_chars_per_line=sub_settings["max_chars_per_line"],
        max_lines=sub_settings["max_lines"],
        chunking_mode=sub_settings["chunking"],
    )
    sub_eng.generate_srt_file(script, out_srt)
    mixed = prepare_audio(project, chap_dir, script, audio_settings)

    cues = None
    burn_subtitles = bool(settings["burn_subtitles"])
    if burn_subtitles and out_srt.is_file():
        cues = sub_eng.parse_srt(out_srt)

    ch_work_dir = shared_work_root / f"ch_{ch}"
    ch_work_dir.mkdir(parents=True, exist_ok=True)
    wm_png, wm_xy = prepare_shot_watermark(
        chap_dir, ch_work_dir, plan.target_width, plan.target_height, None
    )
    tasks = build_shot_render_tasks(
        chap_dir,
        plan,
        ch_manifest,
        work_dir=ch_work_dir,
        encoder=encoder,
        subtitle_cues=cues,
        burn_subtitles=bool(burn_subtitles and cues),
        subtitle_font_size=sub_settings["font_size"],
        quality_mode=quality,
        watermark_png_path=wm_png,
        watermark_xy=wm_xy,
        ffmpeg_threads=ffmpeg_threads,
    )
    return {
        "chapter": str(ch),
        "work_dir": ch_work_dir,
        "out_mp4": out_mp4,
        "mixed_audio": mixed,
        "tasks": tasks,
        "canvas_cache": {},
        "prep_sec": time.monotonic() - t0,
    }


def _enable_hf_online() -> None:
    os.environ.pop("HF_HUB_OFFLINE", None)
    os.environ.pop("TRANSFORMERS_OFFLINE", None)
    try:
        import huggingface_hub.constants as hf_consts

        hf_consts.HF_HUB_OFFLINE = False
    except Exception:
        pass


def _upload_to_hf(output_dir: Path, slug: str, manifest_hash: str, hf_token: str, hf_repo: str) -> Dict[str, Any]:
    _enable_hf_online()
    from huggingface_hub import HfApi

    api = HfApi(token=hf_token)
    api.create_repo(repo_id=hf_repo, repo_type="dataset", private=True, exist_ok=True)
    path_in_repo = f"marimo/{slug}/{manifest_hash[:12]}"
    commit = api.upload_folder(
        folder_path=str(output_dir),
        path_in_repo=path_in_repo,
        repo_id=hf_repo,
        repo_type="dataset",
        commit_message=f"marimo render {slug} ({manifest_hash[:12]})",
    )
    return {"hf_repo": hf_repo, "path_in_repo": path_in_repo, "hf_commit_sha": getattr(commit, "oid", None)}


def _upload_to_gdrive(output_dir: Path, gdrive_token: str, gdrive_folder_id: str) -> List[Dict[str, Any]]:
    uploaded: List[Dict[str, Any]] = []
    boundary = "----MangaRecapBoundary7d9f2a"
    for f_path in sorted(output_dir.rglob("*")):
        if not f_path.is_file() or f_path.suffix.lower() not in {".mp4", ".srt"}:
            continue
        meta = json.dumps({"name": f_path.name, "parents": [gdrive_folder_id] if gdrive_folder_id else []}).encode("utf-8")
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode("utf-8")
            + meta
            + f"\r\n--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n".encode("utf-8")
            + f_path.read_bytes()
            + f"\r\n--{boundary}--\r\n".encode("utf-8")
        )
        req = urllib.request.Request(
            "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {gdrive_token}",
                "Content-Type": f"multipart/related; boundary={boundary}",
            },
        )
        with urllib.request.urlopen(req, timeout=300) as resp:
            info = json.loads(resp.read().decode("utf-8"))
            uploaded.append({"name": f_path.name, "id": info.get("id")})
    return uploaded


def run_marimo_pipeline(
    root: Path,
    manifest_hash: str,
    output_dir: Path,
    *,
    encoder: str = "auto",
    render_workers: int = 0,
    tts_batch_size: int = 64,
    compile_feature: bool = False,
    dest: str = "local",
    hf_token: str = "",
    hf_repo: str = "",
    gdrive_token: str = "",
    gdrive_folder_id: str = "",
    results_tar_path: Optional[Path] = None,
    relay_via_hf: bool = False,
    job_id: str = "",
    force_tts: bool = False,
) -> Dict[str, Any]:
    """Global batch GPU TTS + global shot render queue pipeline for Marimo."""
    t_start = time.monotonic()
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

    active_chapters = list(chapters)
    if manifest.get("series") and "1" in active_chapters:
        ch1_dir = project / "chapters" / "1"
        prev_mp4 = ch1_dir / "video" / "preview.mp4"
        final_mp4 = ch1_dir / "video" / "final.mp4"
        if prev_mp4.is_file() and not final_mp4.is_file():
            final_mp4.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(prev_mp4, final_mp4)
        prev_srt = ch1_dir / "subtitles" / "preview.srt"
        final_srt = ch1_dir / "subtitles" / "final.srt"
        if prev_srt.is_file() and not final_srt.is_file():
            final_srt.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(prev_srt, final_srt)
        active_chapters = [c for c in active_chapters if c != "1"]

    config = read_json(project / "project.json")
    settings = config["render_settings"]
    sub_settings = settings["subtitle"]
    audio_settings = config["audio_settings"]

    do_tts = job_type in {"tts", "produce"}
    do_render = job_type in {"render", "produce"}

    effective_render_workers = (
        int(render_workers)
        if int(render_workers or 0) > 0
        else max(2, min(24, (os.cpu_count() or 8) - 2))
    )
    resolved_encoder = encoder or "auto"
    if do_render:
        try:
            resolved_encoder, _, _ = resolve_video_encoder(resolved_encoder)
        except Exception as enc_err:
            logger.warning(f"Encoder resolution failed for {resolved_encoder}, falling back to libx264: {enc_err}")
            resolved_encoder = "libx264"

    model_load_sec = 0.0
    t_tts_total = 0.0
    total_utterances = 0

    if do_tts:
        approval = require_voice_approval(project)
        voice = resolve_voice_id(approval.primary_voice)
        speed = float(audio_settings.get("default_speed", 1.0))

        t_load = time.monotonic()
        engine: Optional[VieNeuEngine] = VieNeuEngine()
        model_load_sec = round(time.monotonic() - t_load, 2)
        try:
            t_tts = time.monotonic()
            all_tasks: List[Dict[str, Any]] = []
            chapter_scripts: Dict[str, Any] = {}
            for ch in active_chapters:
                chap_dir = project / "chapters" / str(ch)
                script = load_recap_script(chap_dir)
                chapter_scripts[str(ch)] = (chap_dir, script)
                clips_dir = chap_dir / "audio" / "clips"
                clips_dir.mkdir(parents=True, exist_ok=True)
                for seg in script.segments:
                    wav_path = clips_dir / f"{seg.seq_id}.wav"
                    if force_tts or not wav_path.is_file() or wav_path.stat().st_size == 0:
                        all_tasks.append(
                            {
                                "seq_id": seg.seq_id,
                                "text": seg.narrator_text,
                                "voice": voice,
                                "output_path": str(wav_path),
                                "speed": speed,
                                "chapter_number": str(ch),
                            }
                        )
            total_utterances = len(all_tasks)
            if all_tasks:
                try:
                    engine.synthesize_batch_native(
                        all_tasks,
                        batch_size=max(1, int(tts_batch_size)),
                        cpu_workers=min(8, os.cpu_count() or 6),
                    )
                except Exception as batch_err:
                    logger.warning(f"Global batch TTS fallback to sequential: {batch_err}")
                    for t in all_tasks:
                        engine.synthesize_to_file(
                            _prepare_tts_text(t["text"]), voice, Path(t["output_path"]), speed=speed
                        )

            for ch, (chap_dir, script) in chapter_scripts.items():
                clips_dir = chap_dir / "audio" / "clips"
                for seg in script.segments:
                    wav_path = clips_dir / f"{seg.seq_id}.wav"
                    seg.audio_path = f"audio/clips/{seg.seq_id}.wav"
                    seg.duration = get_wav_duration(wav_path)
                atomic_write_json(chap_dir / "script.json", script)
                (chap_dir / "visual_plan.json").unlink(missing_ok=True)
            t_tts_total = time.monotonic() - t_tts
        finally:
            if engine is not None:
                del engine
                engine = None
                _release_cuda_vram()

    render_results: List[Dict[str, Any]] = []
    t_render_total = 0.0
    total_shots = 0
    if do_render and active_chapters:
        t_ren = time.monotonic()
        ffmpeg_threads = 2 if effective_render_workers >= 4 else None
        with tempfile.TemporaryDirectory(prefix="mr_render_") as shared_tmp:
            shared_work_root = Path(shared_tmp).resolve()
            prep_workers = max(1, min(len(active_chapters), 4))
            with ThreadPoolExecutor(max_workers=prep_workers) as prep_pool:
                contexts = list(
                    prep_pool.map(
                        lambda ch: _prepare_chapter_render_context(
                            project,
                            ch,
                            quality="preview" if (single_preview and ch == "1") else "final",
                            encoder=resolved_encoder,
                            ffmpeg_threads=ffmpeg_threads,
                            settings=settings,
                            sub_settings=sub_settings,
                            audio_settings=audio_settings,
                            shared_work_root=shared_work_root,
                        ),
                        active_chapters,
                    )
                )

            flat_jobs: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = []
            ctx_by_ch: Dict[str, Dict[str, Any]] = {}
            for ctx in contexts:
                ch_id = ctx["chapter"]
                ctx_by_ch[ch_id] = ctx
                for t in ctx["tasks"]:
                    flat_jobs.append((ch_id, t, ctx["canvas_cache"]))
            total_shots = len(flat_jobs)

            clips_by_ch: Dict[str, List[Path]] = {ch_id: [] for ch_id in ctx_by_ch}
            if flat_jobs:
                pool_size = max(1, min(effective_render_workers, len(flat_jobs)))
                with ThreadPoolExecutor(max_workers=pool_size) as shot_pool:
                    rendered_paths = list(
                        shot_pool.map(
                            lambda item: render_shot_clip(item[1], canvas_cache=item[2]),
                            flat_jobs,
                        )
                    )
                for (ch_id, _, _), clip_path in zip(flat_jobs, rendered_paths):
                    clips_by_ch[ch_id].append(clip_path)

            def _concat_ch(ctx: Dict[str, Any]) -> Dict[str, Any]:
                t_c = time.monotonic()
                ch_id = ctx["chapter"]
                concat_shot_clips(
                    clips_by_ch[ch_id],
                    ctx["out_mp4"],
                    work_dir=ctx["work_dir"],
                    audio_path=ctx["mixed_audio"],
                )
                return {
                    "chapter": ch_id,
                    "render_sec": round(ctx["prep_sec"] + (time.monotonic() - t_c), 2),
                    "shots": len(clips_by_ch[ch_id]),
                    "video": str(ctx["out_mp4"]),
                }

            with ThreadPoolExecutor(max_workers=prep_workers) as concat_pool:
                render_results = list(concat_pool.map(_concat_ch, contexts))
        t_render_total = time.monotonic() - t_ren

    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    export_results(
        project,
        manifest,
        manifest_hash,
        output_dir,
        compile_feature=compile_feature,
        include_audio_clips=(job_type == "tts"),
    )

    t_tar = time.monotonic()
    tar_sec = 0.0
    result: Dict[str, Any] = {
        "status": "success",
        "project_slug": manifest["project_slug"],
        "chapters": chapters,
        "job_type": job_type,
        "dest": dest,
        "tts_sec": round(t_tts_total, 2),
        "render_results": render_results,
    }
    if dest == "hf":
        result["hf"] = _upload_to_hf(output_dir, manifest["project_slug"], manifest_hash, hf_token, hf_repo)
    elif dest == "gdrive":
        result["gdrive_files"] = _upload_to_gdrive(output_dir, gdrive_token, gdrive_folder_id)
    else:
        tar_path = Path(results_tar_path) if results_tar_path is not None else (output_dir.parent / "results.tar")
        tar_path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tar_path, "w") as tf:
            for item in sorted(output_dir.iterdir()):
                tf.add(item, arcname=item.name)
        res_sha = _sha256_file(tar_path)
        res_size = tar_path.stat().st_size
        tar_sec = round(time.monotonic() - t_tar, 2)
        result["results_tar"] = str(tar_path)
        result["results_sha256"] = res_sha
        result["results_bytes"] = res_size

        if relay_via_hf and hf_token and hf_repo:
            try:
                _enable_hf_online()
                try:
                    import hf_transfer  # noqa: F401
                    os.environ.setdefault("HF_HUB_ENABLE_HF_TRANSFER", "1")
                except Exception:
                    pass
                from huggingface_hub import HfApi

                api = HfApi(token=hf_token)
                api.create_repo(repo_id=hf_repo, repo_type="dataset", private=True, exist_ok=True)
                relay_path = f"marimo_relay/{manifest['project_slug']}/{job_id or manifest_hash[:12]}/results.tar"
                api.upload_file(
                    path_or_fileobj=str(tar_path),
                    path_in_repo=relay_path,
                    repo_id=hf_repo,
                    repo_type="dataset",
                    commit_message=f"marimo relay {manifest['project_slug']} ({job_id or manifest_hash[:12]})",
                )
                result["relay_hf"] = {
                    "hf_repo": hf_repo,
                    "path_in_repo": relay_path,
                    "sha256": res_sha,
                    "size_bytes": res_size,
                }
            except Exception as relay_err:
                logger.warning(f"HF relay upload failed, falling back to kernel download: {relay_err}")

    compute_sec = round(time.monotonic() - t_start, 2)
    result["compute_sec"] = compute_sec
    result["timing_breakdown"] = {
        "model_load_sec": model_load_sec,
        "tts_sec": round(t_tts_total, 2),
        "render_sec": round(t_render_total, 2),
        "tar_sec": tar_sec,
        "compute_sec": compute_sec,
        "resolved_encoder": resolved_encoder,
        "effective_render_workers": effective_render_workers,
        "tts_batch_size": int(tts_batch_size),
        "total_shots": total_shots,
        "total_utterances": total_utterances,
    }
    return result
