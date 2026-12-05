"""Google Colab Cloud execution service using `google-colab-cli` (Direct upload/download)."""
from __future__ import annotations

import json
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.cloud.bootstrap import safe_extract_tar
from src.cloud.payload import package_payload, sync_results
from src.core.logger import logger
from src.core.project import get_project_dir


class ColabExecutionError(RuntimeError):
    """Raised when a Google Colab CLI or remote execution step fails."""


class ColabCloudService:
    """Orchestrates Single-GPU chapter execution on Google Colab via `colab` CLI."""

    def __init__(self, *, colab_bin: str = "colab") -> None:
        self.colab_bin = colab_bin

    def _run_colab(self, args: List[str], *, timeout: int = 300) -> subprocess.CompletedProcess:
        cmd = [self.colab_bin, *args]
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise ColabExecutionError(
                f"'{self.colab_bin}' CLI not found. Install google-colab-cli and run 'colab whoami'."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise ColabExecutionError(f"Colab command timed out after {timeout}s: {' '.join(cmd)}") from exc

        if proc.returncode != 0:
            err_tail = (proc.stderr or proc.stdout or "").strip()[-1500:]
            raise ColabExecutionError(f"Colab command failed ({proc.returncode}): {' '.join(cmd)}\n{err_tail}")
        return proc

    def whoami(self) -> Dict[str, Any]:
        """Returns Colab OAuth2 authentication status and email."""
        try:
            proc = self._run_colab(["whoami"], timeout=15)
        except ColabExecutionError as exc:
            return {"authenticated": False, "email": None, "error": str(exc)}
        email = None
        for line in (proc.stdout or "").splitlines():
            if line.strip().lower().startswith("email:"):
                email = line.split(":", 1)[1].strip()
                break
        return {"authenticated": bool(email), "email": email}

    @staticmethod
    def _render_colab_bootstrap(
        manifest_hash: str,
        *,
        num_chunks: int = 1,
        encoder: str = "auto",
        render_workers: int = 2,
        compile_feature: bool = False,
    ) -> str:
        return (
            "import os, shutil, subprocess, sys, tarfile\n"
            "from pathlib import Path\n"
            f"chunks = [Path(f'/content/payload.part_{{i:03d}}') for i in range({int(num_chunks)})]\n"
            "with open('/content/payload.tar.gz', 'wb') as out_f:\n"
            "    for c in chunks:\n"
            "        out_f.write(c.read_bytes())\n"
            "        c.unlink(missing_ok=True)\n"
            "root = Path('/content/runtime')\n"
            "if root.exists():\n"
            "    shutil.rmtree(root)\n"
            "root.mkdir(parents=True, exist_ok=True)\n"
            "with tarfile.open('/content/payload.tar.gz', 'r:gz') as tf:\n"
            "    tf.extractall(root)\n"
            "req = root / 'requirements.txt'\n"
            "if req.is_file():\n"
            "    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-r', str(req)], check=True)\n"
            "if str(root) not in sys.path:\n"
            "    sys.path.insert(0, str(root))\n"
            "sys.dont_write_bytecode = True\n"
            "from src.cloud.colab_worker import run_single_gpu\n"
            f"res = run_single_gpu(root, {manifest_hash!r}, Path('/content/results'), "
            f"encoder={encoder!r}, render_workers={int(render_workers)}, compile_feature={bool(compile_feature)})\n"
            "print('COLAB_RESULT_TAR=' + str(res.get('results_tar', '')))\n"
        )

    def dispatch_chapter_job(
        self,
        project_slug: str,
        chapter_number: str = "1",
        *,
        gpu: str = "T4",
        job_type: str = "produce",
        render_workers: int = 2,
        encoder: str = "auto",
        timeout_seconds: int = 3600,
        keep_session: bool = False,
        series_chapters: Optional[List[str]] = None,
        compile_feature: bool = False,
    ) -> Dict[str, Any]:
        """Packages payload, provisions Colab GPU VM, runs Single-GPU worker, and syncs results."""
        project = get_project_dir(project_slug)
        series = series_chapters is not None
        chapters = [str(c) for c in series_chapters] if series else [str(chapter_number)]
        session_name = f"mr-{project_slug[:10]}-c{chapter_number}-{int(time.time()) % 10000}".lower().replace("_", "-")
        t_start = time.monotonic()

        with tempfile.TemporaryDirectory(prefix="manga-colab-") as tmp_dir:
            tmp = Path(tmp_dir)
            payload_tar = tmp / "payload.tar.gz"
            _, manifest_hash = package_payload(
                project,
                chapters if series else str(chapter_number),
                payload_tar,
                job_type,
                series=series,
            )
            with tarfile.open(payload_tar, "r:gz") as tf:
                mf = tf.extractfile("payload_manifest.json")
                expected_inputs = json.loads(mf.read().decode("utf-8")).get("input_hashes", {}) if mf else {}

            chunk_size = 15 * 1024 * 1024
            raw_bytes = payload_tar.read_bytes()
            chunk_paths: List[Path] = []
            for idx in range(0, max(1, len(raw_bytes)), chunk_size):
                c_path = tmp / f"payload.part_{len(chunk_paths):03d}"
                c_path.write_bytes(raw_bytes[idx : idx + chunk_size])
                chunk_paths.append(c_path)

            bootstrap_py = tmp / "colab_bootstrap.py"
            bootstrap_py.write_text(
                self._render_colab_bootstrap(
                    manifest_hash,
                    num_chunks=len(chunk_paths),
                    encoder=encoder,
                    render_workers=render_workers,
                    compile_feature=compile_feature,
                ),
                encoding="utf-8",
            )

            t0 = time.monotonic()
            logger.info(f"ColabCloudService: Creating {gpu} session '{session_name}'...")
            self._run_colab(["new", "--gpu", gpu, "--session", session_name], timeout=180)
            boot_sec = round(time.monotonic() - t0, 2)

            try:
                t1 = time.monotonic()
                logger.info(
                    f"ColabCloudService: Uploading payload ({payload_tar.stat().st_size // 1024} KB in {len(chunk_paths)} chunks)..."
                )
                for c_path in chunk_paths:
                    self._run_colab(["upload", "-s", session_name, str(c_path), c_path.name], timeout=300)
                upload_sec = round(time.monotonic() - t1, 2)

                t2 = time.monotonic()
                logger.info(f"ColabCloudService: Executing Single-GPU worker on '{session_name}'...")
                self._run_colab(
                    ["exec", "-s", session_name, "--file", str(bootstrap_py), "--timeout", str(int(timeout_seconds))],
                    timeout=int(timeout_seconds) + 60,
                )
                exec_sec = round(time.monotonic() - t2, 2)

                t3 = time.monotonic()
                results_tar = tmp / "results.tar.gz"
                logger.info(f"ColabCloudService: Downloading results from '{session_name}'...")
                self._run_colab(["download", "-s", session_name, "results.tar.gz", str(results_tar)], timeout=300)
                download_sec = round(time.monotonic() - t3, 2)

                extracted = tmp / "extracted_results"
                extracted.mkdir(parents=True, exist_ok=True)
                with tarfile.open(results_tar, "r:gz") as tf:
                    safe_extract_tar(tf, extracted)

                sync_job = {
                    "project_slug": project_slug,
                    "chapter_number": str(chapter_number),
                    "job_type": job_type,
                    "provider": "colab",
                    "gpu": gpu,
                    "session_name": session_name,
                }
                result = sync_results(
                    project,
                    chapters,
                    extracted,
                    sync_job,
                    manifest_hash,
                    expected_inputs,
                    series=series,
                )
            finally:
                if not keep_session:
                    try:
                        self._run_colab(["stop", "-s", session_name], timeout=60)
                    except Exception as stop_err:
                        logger.warning(f"ColabCloudService: Failed to stop session '{session_name}': {stop_err}")

        return {
            "provider": "colab",
            "gpu": gpu,
            "session_name": session_name,
            "manifest_hash": manifest_hash,
            "timing": {
                "boot_sec": boot_sec,
                "upload_sec": upload_sec,
                "exec_sec": exec_sec,
                "download_sec": download_sec,
                "total_sec": round(time.monotonic() - t_start, 2),
            },
            "result": result,
        }
