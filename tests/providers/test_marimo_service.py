"""Unit tests for MarimoCloudService (parallel/HF relay transfer, namespacing, polling, dest=hf) and CLI."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import tarfile
import threading
from pathlib import Path

from src.cli.main import build_parser
from src.cloud.marimo_service import MarimoCloudService
from src.cloud.payload import export_results
from src.core.series_setup import _valid_answer


def test_q02_accepts_three_cloud_backends_and_rejects_local():
    assert _valid_answer("Q02", "kaggle") is True
    assert _valid_answer("Q02", "colab") is True
    assert _valid_answer("Q02", "marimo") is True
    assert _valid_answer("Q02", "local") is False


def test_marimo_probe_and_config(tmp_path: Path, monkeypatch):
    cfg = MarimoCloudService.save_config("https://sb.molab.run/", "tok123", config_path=tmp_path / "m.json")
    svc = MarimoCloudService(config_path=cfg)
    assert svc.url == "https://sb.molab.run/"
    assert svc.token == "tok123"

    monkeypatch.setattr(
        svc,
        "_run_marimo",
        lambda code, timeout=60: 'MARIMO_PROBE:{"python":"3.13.11","cpu_count":20,"gpu":"RTX PRO 6000","cuda":true}\n',
    )
    info = svc.probe()
    assert info["gpu"] == "RTX PRO 6000"
    assert info["cuda"] is True


def test_marimo_dispatch_parallel_transfer_and_dest_hf(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    proj_dir = tmp_path / "proj"
    (proj_dir / "chapters" / "1").mkdir(parents=True)
    monkeypatch.setattr("src.cloud.marimo_service.get_project_dir", lambda _: proj_dir)

    def _fake_package(project_dir, chapter_number, output, job_type, *, series=False, include_existing_audio=True):
        out = Path(output)
        out.write_bytes(b"payload-bytes-123456")
        return out, "a" * 64

    monkeypatch.setattr("src.cloud.marimo_service.package_payload", _fake_package)

    res_buf = io.BytesIO()
    with tarfile.open(fileobj=res_buf, mode="w") as tf:
        mp4 = b"fake-mp4"
        ti = tarfile.TarInfo("chapters/1/video/preview.mp4")
        ti.size = len(mp4)
        tf.addfile(ti, io.BytesIO(mp4))
    res_bytes = res_buf.getvalue()
    res_sha = hashlib.sha256(res_bytes).hexdigest()

    lock = threading.Lock()
    parts: dict[int, bytes] = {}
    seen_job_dirs: list[str] = []

    def _fake_run(code: str, *, timeout: int = 120) -> str:
        if "/tmp/mr_jobs/" in code:
            for seg in code.split("/tmp/mr_jobs/")[1:]:
                jid = seg.split("/")[0].split("'")[0]
                if jid and jid not in seen_job_dirs:
                    seen_job_dirs.append(jid)
        if "part_" in code and "write_bytes" in code:
            idx = int(code.split("part_", 1)[1].split("')", 1)[0])
            b64_str = code.split("b64decode('", 1)[1].split("')", 1)[0]
            with lock:
                parts[idx] = base64.b64decode(b64_str)
            return ""
        if "REMOTE_SHA=" in code:
            joined = b"".join(parts[k] for k in sorted(parts))
            return f"REMOTE_SHA={hashlib.sha256(joined).hexdigest()}\n"
        if "JOB_PID=" in code:
            return "JOB_PID=1234\n"
        if "done.json" in code:
            return 'DONE:{"status":"success","chapters":["1"],"hf":{"hf_repo":"u/repo"},"timing_breakdown":{"tts_sec":1.2}}\n'
        if "RES_LEN=" in code:
            return f"RES_LEN={len(res_bytes)} RES_SHA={res_sha}\n"
        if "B64_START" in code or "B64:" in code:
            return "B64:" + base64.b64encode(res_bytes).decode("ascii") + "\n"
        return ""

    svc = MarimoCloudService(url="https://sb.molab.run/", token="tok")
    monkeypatch.setattr(svc, "_run_marimo", _fake_run)

    res_local = svc.dispatch_chapter_job("proj", "1", dest="local", transfer_mode="kernel")
    assert res_local["provider"] == "marimo"
    assert res_local["job_id"]
    assert res_local["timing"]["transfer_mode_used"] == "kernel->kernel"
    assert res_local["timing"]["worker_timing"]["tts_sec"] == 1.2
    assert (proj_dir / "chapters" / "1" / "video" / "preview.mp4").read_bytes() == b"fake-mp4"

    res_hf = svc.dispatch_chapter_job("proj", "1", dest="hf", hf_repo="u/repo", hf_token="hf_tok", transfer_mode="kernel")
    assert res_hf["dest"] == "hf"
    assert res_hf["synced_files"] == []
    assert res_hf["worker_result"]["hf"]["hf_repo"] == "u/repo"
    assert len(seen_job_dirs) >= 1


def test_marimo_hf_relay_fallback_to_kernel(tmp_path: Path, monkeypatch):
    proj_dir = tmp_path / "proj"
    (proj_dir / "chapters" / "1").mkdir(parents=True)
    monkeypatch.setattr("src.cloud.marimo_service.get_project_dir", lambda _: proj_dir)
    monkeypatch.setattr(
        "src.cloud.marimo_service.package_payload",
        lambda project_dir, chapter_number, output, job_type, *, series=False: (
            Path(output).write_bytes(b"abc") or Path(output),
            "b" * 64,
        ),
    )

    svc = MarimoCloudService(url="https://sb.molab.run/", token="tok")
    monkeypatch.setattr(
        svc,
        "_parallel_upload",
        lambda payload_tar, *, job_dir="/tmp/mr_jobs/default", workers=8: 0.25,
    )
    monkeypatch.setattr("huggingface_hub.HfApi", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("hf down")))

    sec, mode = svc._upload_payload(
        tmp_path / "p.tar.gz",
        job_dir="/tmp/mr_jobs/j1",
        project_slug="proj",
        job_id="j1",
        workers=8,
        transfer_mode="auto",
        hf_token="hf_tok",
        hf_repo="u/repo",
    )
    assert sec == 0.25
    assert mode == "kernel"


def test_export_results_excludes_audio_clips_when_disabled(tmp_path: Path):
    proj = tmp_path / "proj"
    ch_dir = proj / "chapters" / "1"
    (ch_dir / "audio" / "clips").mkdir(parents=True)
    (ch_dir / "video").mkdir(parents=True)
    (ch_dir / "subtitles").mkdir(parents=True)

    wav = ch_dir / "audio" / "clips" / "001.wav"
    wav.write_bytes(b"RIFFfakewav")
    (ch_dir / "video" / "preview.mp4").write_bytes(b"fakemp4")
    (ch_dir / "subtitles" / "preview.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
    (ch_dir / "visual_plan.json").write_text("{}", encoding="utf-8")
    (ch_dir / "script.json").write_text(
        json.dumps(
            {
                "project_slug": "proj",
                "chapter_number": "1",
                "segments": [
                    {
                        "seq_id": "001",
                        "panel_id": "p1",
                        "narrator_text": "hi",
                        "audio_path": "audio/clips/001.wav",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    manifest = {"project_slug": "proj", "chapters": ["1"], "job_type": "produce", "series": False}
    out_dir = tmp_path / "out"
    export_results(proj, manifest, "c" * 64, out_dir, include_audio_clips=False)
    assert (out_dir / "chapters" / "1" / "video" / "preview.mp4").is_file()
    assert (out_dir / "chapters" / "1" / "subtitles" / "preview.srt").is_file()
    assert not (out_dir / "chapters" / "1" / "audio" / "clips" / "001.wav").exists()


def test_cli_cloud_marimo_parser_defaults_and_options():
    parser = build_parser()
    defaults = parser.parse_args(["cloud", "marimo", "--project", "unit"])
    assert defaults.encoder == "auto"
    assert defaults.render_workers == 0
    assert defaults.tts_batch_size == 64
    assert defaults.transfer_mode == "auto"

    args = parser.parse_args([
        "cloud", "marimo",
        "--project", "unit",
        "--chapters", "1-5",
        "--url", "https://sb.molab.run/",
        "--token", "tok",
        "--tts-batch-size", "24",
        "--transfer-workers", "12",
        "--transfer-mode", "hf",
        "--dest", "hf",
        "--hf-repo", "u/repo",
    ])
    assert args.cloud_action == "marimo"
    assert args.tts_batch_size == 24
    assert args.transfer_workers == 12
    assert args.transfer_mode == "hf"
    assert args.dest == "hf"
    assert args.hf_repo == "u/repo"


def test_marimo_pure_python_sse_and_keepalive(monkeypatch):
    class _FakeResp:
        def __init__(self, lines):
            self._lines = lines

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            return iter(self._lines)

        def read(self, n=-1):
            return b'{"sess_1": {"filename": "nb.py"}}'

    ping_count = 0

    def _fake_urlopen(req, timeout=15):
        nonlocal ping_count
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.endswith("/api/sessions"):
            ping_count += 1
            return _FakeResp([])
        return _FakeResp(
            [
                b"event: stdout\n",
                b'data: {"data": "hello "}\n',
                b"event: done\n",
                b'data: {"success": true, "output": {"data": "world"}}\n',
            ]
        )

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    svc = MarimoCloudService(url="https://sb.molab.run/", token="tok")
    out = svc._run_marimo("print('hello ')")
    assert out == "hello world"
    assert svc._session_id == "sess_1"

    with svc._keepalive_context(interval_sec=0.05):
        import time

        time.sleep(0.12)
    assert ping_count >= 2


def test_marimo_http_502_retry_q11_storage_and_libx264_final(monkeypatch):
    import io as _io
    import urllib.error
    from src.production.hardware import get_encoder_codec_args

    args = get_encoder_codec_args("libx264", quality_mode="final")
    assert "veryfast" in args
    assert "21" in args

    assert _valid_answer("Q11", "hf") is True
    assert _valid_answer("Q11", "Hugging Face Archive") is True
    assert _valid_answer("Q11", "local") is True
    assert _valid_answer("Q11", "gdrive") is True
    assert _valid_answer("Q11", "s3") is False

    class _OkResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            return iter([b"event: stdout\n", b'data: {"data": "ok"}\n', b"event: done\n", b'data: {"success": true}\n'])

    calls = {"n": 0}

    def _flaky_urlopen(req, timeout=15):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, _io.BytesIO(b"tunnel 502"))
        return _OkResp()

    monkeypatch.setattr("urllib.request.urlopen", _flaky_urlopen)
    monkeypatch.setattr("time.sleep", lambda *_: None)
    svc = MarimoCloudService(url="https://sb.molab.run/", token="tok")
    svc._session_id = "sess_1"
    assert svc._run_marimo("print('ok')") == "ok"
    assert calls["n"] == 2


def test_marimo_local_compile_runs_locally_and_disables_remote_compile(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    proj_dir = tmp_path / "proj"
    (proj_dir / "chapters" / "1").mkdir(parents=True)
    monkeypatch.setattr("src.cloud.marimo_service.get_project_dir", lambda _: proj_dir)
    monkeypatch.setattr(
        "src.cloud.marimo_service.package_payload",
        lambda project_dir, chapter_number, output, job_type, *, series=False, include_existing_audio=True: (
            Path(output).write_bytes(b"abc") or Path(output),
            "d" * 64,
        ),
    )

    res_buf = io.BytesIO()
    with tarfile.open(fileobj=res_buf, mode="w") as tf:
        mp4 = b"fake-mp4"
        ti = tarfile.TarInfo("chapters/1/video/preview.mp4")
        ti.size = len(mp4)
        tf.addfile(ti, io.BytesIO(mp4))
    res_bytes = res_buf.getvalue()
    res_sha = hashlib.sha256(res_bytes).hexdigest()

    seen_runner = {"compile_false": False}

    def _fake_run(code: str, *, timeout: int = 120) -> str:
        if "compile_feature=False" in code:
            seen_runner["compile_false"] = True
        if "REMOTE_SHA=" in code:
            return f"REMOTE_SHA={hashlib.sha256(b'abc').hexdigest()}\n"
        if "JOB_PID=" in code:
            return "JOB_PID=1\n"
        if "done.json" in code:
            return 'DONE:{"status":"success","chapters":["1"]}\n'
        if "RES_LEN=" in code:
            return f"RES_LEN={len(res_bytes)} RES_SHA={res_sha}\n"
        if "B64_START" in code:
            return "B64_START\n" + base64.b64encode(res_bytes).decode("ascii") + "\nB64_END\n"
        return ""

    compiled_calls = []
    monkeypatch.setattr(
        "src.core.workflow.compile_project_chapters",
        lambda slug, chapters, output=None: compiled_calls.append((slug, chapters)) or {"export_video_path": "out.mp4"},
    )

    svc = MarimoCloudService(url="https://sb.molab.run/", token="tok")
    monkeypatch.setattr(svc, "_run_marimo", _fake_run)
    res = svc.dispatch_chapter_job("proj", "1", dest="local", compile_feature=True, transfer_mode="kernel")
    assert seen_runner["compile_false"] is True
    assert compiled_calls == [("proj", "1")]
    assert res["compiled_feature"] == {"export_video_path": "out.mp4"}
    assert (proj_dir / "chapters" / "1" / "video" / "final.mp4").read_bytes() == b"fake-mp4"



