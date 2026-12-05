"""Marimo (molab.run) High-Throughput Cloud execution service."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
import shutil
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from src.cloud.bootstrap import safe_extract_tar
from src.cloud.payload import package_payload
from src.core.logger import logger
from src.core.project import get_project_dir
from src.core.storage import atomic_write_json, read_json

DEFAULT_MARIMO_EXEC_SCRIPT = ""
DEFAULT_MARIMO_CONFIG_PATH = Path("data/.marimo_config.json")
DEFAULT_HTTP_USER_AGENT = "curl/8.7.1"


def _get_env_or_dotenv(key: str, default: str = "") -> str:
    val = os.environ.get(key)
    if val is not None and val.strip():
        return val.strip()
    env_path = Path(".env")
    if env_path.is_file():
        try:
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == key:
                    return v.strip().strip('"').strip("'")
        except Exception:
            pass
    return default


class MarimoExecutionError(RuntimeError):
    """Raised when a Marimo remote execution or transfer step fails."""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class MarimoCloudService:
    """Orchestrates parallel/HF-relay upload, global-batch GPU+CPU execution, and fast download/export on Marimo."""

    def __init__(
        self,
        *,
        url: Optional[str] = None,
        token: Optional[str] = None,
        exec_script: Optional[str] = None,
        config_path: Optional[Path] = None,
    ) -> None:
        self.config_path = Path(config_path or DEFAULT_MARIMO_CONFIG_PATH)
        saved: Dict[str, Any] = {}
        if self.config_path.is_file():
            try:
                saved = read_json(self.config_path)
            except Exception:
                saved = {}

        self.url = (url or os.environ.get("MARIMO_URL") or saved.get("url") or "").strip()
        self.token = (token or os.environ.get("MARIMO_TOKEN") or saved.get("token") or "").strip()
        self.exec_script = str(exec_script or os.environ.get("MARIMO_EXEC_SCRIPT") or DEFAULT_MARIMO_EXEC_SCRIPT)
        self._session_id: Optional[str] = None

    @classmethod
    def save_config(cls, url: str, token: str, config_path: Optional[Path] = None) -> Path:
        target = Path(config_path or DEFAULT_MARIMO_CONFIG_PATH)
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(target, {"url": url.strip(), "token": token.strip()})
        return target

    def _ensure_configured(self) -> None:
        if not self.url:
            raise MarimoExecutionError(
                "Marimo URL is required. Pass --url, set MARIMO_URL, or save via MarimoCloudService.save_config()."
            )

    def _discover_session_id(self) -> Optional[str]:
        if not self.url:
            return None
        base = self.url.rstrip("/")
        req = urllib.request.Request(f"{base}/api/sessions", method="GET", headers={"User-Agent": DEFAULT_HTTP_USER_AGENT})
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, dict) or not data:
            raise MarimoExecutionError("No active sessions on the Marimo server. Make sure a notebook is open.")
        if len(data) > 1:
            raise MarimoExecutionError(f"Multiple active sessions on Marimo server ({len(data)}); cannot auto-select.")
        sid = str(next(iter(data.keys())))
        self._session_id = sid
        return sid

    @contextmanager
    def _keepalive_context(self, interval_sec: float = 20.0) -> Iterator[None]:
        stop_event = threading.Event()
        base = self.url.rstrip("/")

        def _ping_loop() -> None:
            while not stop_event.wait(interval_sec):
                try:
                    req = urllib.request.Request(f"{base}/api/sessions", method="GET", headers={"User-Agent": DEFAULT_HTTP_USER_AGENT})
                    if self.token:
                        req.add_header("Authorization", f"Bearer {self.token}")
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        resp.read(64)
                except Exception:
                    pass

        t = threading.Thread(target=_ping_loop, name="marimo-keepalive", daemon=True)
        t.start()
        try:
            yield
        finally:
            stop_event.set()
            t.join(timeout=1.0)

    def _run_marimo(self, code: str, *, timeout: int = 120) -> str:
        self._ensure_configured()
        base = self.url.rstrip("/")

        for attempt in range(3):
            if self._session_id is None:
                try:
                    self._discover_session_id()
                except MarimoExecutionError:
                    raise
                except Exception as exc:
                    raise MarimoExecutionError(f"Failed to connect to marimo server at {base}: {exc}") from exc

            body = json.dumps({"code": code}).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "Marimo-Session-Id": str(self._session_id),
                "User-Agent": DEFAULT_HTTP_USER_AGENT,
            }
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            req = urllib.request.Request(f"{base}/api/kernel/execute", data=body, headers=headers, method="POST")

            try:
                stdout_parts: List[str] = []
                stderr_parts: List[str] = []
                current_event = ""
                done_received = False

                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    for raw_line in resp:
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if line.startswith("event:"):
                            current_event = line.split(":", 1)[1].strip()
                        elif line.startswith("data:"):
                            payload_str = line.split(":", 1)[1].strip()
                            if not payload_str:
                                continue
                            try:
                                payload = json.loads(payload_str)
                            except Exception:
                                continue
                            if current_event == "stdout":
                                stdout_parts.append(str(payload.get("data", "")))
                            elif current_event == "stderr":
                                stderr_parts.append(str(payload.get("data", "")))
                            elif current_event == "done":
                                if payload.get("success") is False:
                                    err_msg = (payload.get("error") or {}).get("msg") or "Unknown Marimo execution error"
                                    raise MarimoExecutionError(str(err_msg))
                                out_data = (payload.get("output") or {}).get("data")
                                if out_data:
                                    stdout_parts.append(str(out_data))
                                done_received = True
                                break
                return "".join(stdout_parts)
            except MarimoExecutionError:
                raise
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[-1000:]
                if attempt < 2 and exc.code in {400, 404} and "session" in err_body.lower():
                    self._session_id = None
                    continue
                if attempt < 2 and exc.code in {502, 503, 504}:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise MarimoExecutionError(f"Marimo HTTP {exc.code}: {err_body}") from exc
            except (urllib.error.URLError, ConnectionResetError) as exc:
                if attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise MarimoExecutionError(f"Marimo connection failed: {exc}") from exc
            except TimeoutError as exc:
                raise MarimoExecutionError(f"Marimo execution timed out after {timeout}s") from exc
            except Exception as exc:
                if attempt < 2 and "session" in str(exc).lower():
                    self._session_id = None
                    continue
                raise MarimoExecutionError(f"Marimo execution failed: {exc}") from exc
        return ""

    def probe(self) -> Dict[str, Any]:
        """Probes remote Marimo runtime hardware and dependencies."""
        out = self._run_marimo(
            "import json, os, subprocess, sys\n"
            "info = {'python': sys.version.split()[0], 'cpu_count': os.cpu_count(), 'gpu': None, 'cuda': False}\n"
            "try:\n"
            "    info['gpu'] = subprocess.check_output(['nvidia-smi', '--query-gpu=name,memory.total', '--format=csv,noheader'], text=True).strip()\n"
            "except Exception:\n"
            "    pass\n"
            "try:\n"
            "    import torch\n"
            "    info['cuda'] = bool(torch.cuda.is_available())\n"
            "except Exception:\n"
            "    pass\n"
            "print('MARIMO_PROBE:' + json.dumps(info))\n",
            timeout=60,
        )
        for line in out.splitlines():
            if line.startswith("MARIMO_PROBE:"):
                return json.loads(line.split(":", 1)[1])
        return {"raw": out.strip()}

    def _parallel_upload(
        self,
        payload_tar: Path,
        *,
        job_dir: str = "/tmp/mr_jobs/default",
        workers: int = 8,
    ) -> float:
        t0 = time.monotonic()
        raw = payload_tar.read_bytes()
        local_sha = hashlib.sha256(raw).hexdigest()
        chunk_size = 2 * 1024 * 1024
        num_chunks = max(1, (len(raw) + chunk_size - 1) // chunk_size)
        parts_dir = f"{job_dir}/parts"
        remote_tar = f"{job_dir}/payload.tar.gz"

        logger.info(
            f"MarimoCloudService: Kernel-uploading {len(raw) // 1024} KB "
            f"({num_chunks} chunks, {workers} workers) to {self.url}..."
        )
        self._run_marimo(
            "import shutil; from pathlib import Path\n"
            f"p = Path({parts_dir!r})\n"
            "if p.exists(): shutil.rmtree(p)\n"
            "p.mkdir(parents=True, exist_ok=True)\n",
            timeout=60,
        )

        def _upload_part(idx: int) -> None:
            chunk_b64 = base64.b64encode(raw[idx * chunk_size : (idx + 1) * chunk_size]).decode("ascii")
            self._run_marimo(
                "import base64; from pathlib import Path\n"
                f"Path('{parts_dir}/part_{idx:04d}').write_bytes(base64.b64decode({chunk_b64!r}))\n",
                timeout=120,
            )

        with ThreadPoolExecutor(max_workers=max(1, min(int(workers), num_chunks))) as pool:
            list(pool.map(_upload_part, range(num_chunks)))

        verify_out = self._run_marimo(
            "import hashlib, shutil; from pathlib import Path\n"
            f"parts = [Path(f'{parts_dir}/part_{{i:04d}}') for i in range({num_chunks})]\n"
            f"remote_tar = Path({remote_tar!r})\n"
            "remote_tar.parent.mkdir(parents=True, exist_ok=True)\n"
            "h = hashlib.sha256()\n"
            "with remote_tar.open('wb') as out_f:\n"
            "    for p in parts:\n"
            "        b = p.read_bytes()\n"
            "        out_f.write(b)\n"
            "        h.update(b)\n"
            f"shutil.rmtree({parts_dir!r}, ignore_errors=True)\n"
            "print('REMOTE_SHA=' + h.hexdigest())\n",
            timeout=120,
        )
        if f"REMOTE_SHA={local_sha}" not in verify_out:
            raise MarimoExecutionError(f"Payload SHA-256 mismatch after parallel upload: {verify_out.strip()}")
        return round(time.monotonic() - t0, 2)

    def _upload_payload(
        self,
        payload_tar: Path,
        *,
        job_dir: str,
        project_slug: str,
        job_id: str,
        workers: int,
        transfer_mode: str,
        hf_token: str,
        hf_repo: str,
    ) -> tuple[float, str]:
        if transfer_mode == "hf" and hf_token and hf_repo:
            t0 = time.monotonic()
            try:
                try:
                    import hf_transfer  # noqa: F401
                    os.environ.setdefault("HF_HUB_ENABLE_HF_TRANSFER", "1")
                except Exception:
                    pass
                from huggingface_hub import HfApi

                local_sha = _sha256_file(payload_tar)
                relay_path = f"marimo_relay/{project_slug}/{job_id}/payload.tar.gz"
                api = HfApi(token=hf_token)
                api.create_repo(repo_id=hf_repo, repo_type="dataset", private=True, exist_ok=True)
                api.upload_file(
                    path_or_fileobj=str(payload_tar),
                    path_in_repo=relay_path,
                    repo_id=hf_repo,
                    repo_type="dataset",
                    commit_message=f"marimo payload {project_slug} ({job_id})",
                )
                dl_url = f"https://huggingface.co/datasets/{hf_repo}/resolve/main/{relay_path}"
                remote_tar = f"{job_dir}/payload.tar.gz"
                verify_out = self._run_marimo(
                    "import hashlib, urllib.request; from pathlib import Path\n"
                    f"dest = Path({remote_tar!r})\n"
                    "dest.parent.mkdir(parents=True, exist_ok=True)\n"
                    f"req = urllib.request.Request({dl_url!r}, headers={{'Authorization': 'Bearer ' + {hf_token!r}}})\n"
                    "h = hashlib.sha256()\n"
                    "with urllib.request.urlopen(req, timeout=300) as resp, dest.open('wb') as out_f:\n"
                    "    while True:\n"
                    "        chunk = resp.read(1024 * 1024)\n"
                    "        if not chunk: break\n"
                    "        out_f.write(chunk)\n"
                    "        h.update(chunk)\n"
                    "print('REMOTE_SHA=' + h.hexdigest())\n",
                    timeout=300,
                )
                if f"REMOTE_SHA={local_sha}" not in verify_out:
                    raise MarimoExecutionError(f"HF relay payload SHA-256 mismatch: {verify_out.strip()}")
                return round(time.monotonic() - t0, 2), "hf"
            except Exception as hf_err:
                if transfer_mode == "hf":
                    raise
                logger.warning(f"HF relay upload failed, falling back to kernel upload: {hf_err}")

        sec = self._parallel_upload(payload_tar, job_dir=job_dir, workers=workers)
        return sec, "kernel"

    def _parallel_download(
        self,
        dest_tar: Path,
        *,
        remote_tar_path: str = "/tmp/results.tar.gz",
        workers: int = 8,
    ) -> None:
        meta_out = self._run_marimo(
            "import hashlib; from pathlib import Path\n"
            f"p = Path({remote_tar_path!r})\n"
            "h = hashlib.sha256()\n"
            "sz = p.stat().st_size\n"
            "with p.open('rb') as f:\n"
            "    while True:\n"
            "        c = f.read(1024 * 1024)\n"
            "        if not c: break\n"
            "        h.update(c)\n"
            "print(f'RES_LEN={sz} RES_SHA={h.hexdigest()}')\n",
            timeout=60,
        )
        res_len = int([x.split("=")[1] for x in meta_out.split() if x.startswith("RES_LEN=")][0])
        res_sha = [x.split("=")[1] for x in meta_out.split() if x.startswith("RES_SHA=")][0]
        chunk_size = 2 * 1024 * 1024
        dl_chunks = max(1, (res_len + chunk_size - 1) // chunk_size)

        def _fetch_part(idx: int) -> bytes:
            offset = idx * chunk_size
            c_out = self._run_marimo(
                "import base64; from pathlib import Path\n"
                f"with Path({remote_tar_path!r}).open('rb') as f:\n"
                f"    f.seek({offset})\n"
                f"    b = f.read({chunk_size})\n"
                "print('B64_START')\n"
                "print(base64.b64encode(b).decode('ascii'))\n"
                "print('B64_END')\n",
                timeout=120,
            )
            lines = c_out.splitlines()
            if "B64_START" in lines and "B64_END" in lines:
                s_idx = lines.index("B64_START") + 1
                e_idx = lines.index("B64_END", s_idx)
                return base64.b64decode("".join(lines[s_idx:e_idx]))
            b64_line = [ln[4:] for ln in lines if ln.startswith("B64:")][0]
            return base64.b64decode(b64_line)

        with ThreadPoolExecutor(max_workers=max(1, min(int(workers), dl_chunks))) as pool:
            parts = list(pool.map(_fetch_part, range(dl_chunks)))

        with dest_tar.open("wb") as out_f:
            for part in parts:
                out_f.write(part)
        if _sha256_file(dest_tar) != res_sha:
            raise MarimoExecutionError("Downloaded results archive SHA-256 mismatch")

    def _download_results_archive(
        self,
        dest_tar: Path,
        *,
        job_result: Dict[str, Any],
        job_dir: str,
        workers: int,
        hf_token: str,
    ) -> str:
        relay_hf = job_result.get("relay_hf")
        if isinstance(relay_hf, dict) and hf_token and relay_hf.get("hf_repo") and relay_hf.get("path_in_repo"):
            try:
                dl_url = (
                    f"https://huggingface.co/datasets/{relay_hf['hf_repo']}/resolve/main/"
                    f"{relay_hf['path_in_repo']}"
                )
                req = urllib.request.Request(dl_url, headers={"Authorization": f"Bearer {hf_token}"})
                with urllib.request.urlopen(req, timeout=300) as resp, dest_tar.open("wb") as out_f:
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        out_f.write(chunk)
                expected_sha = relay_hf.get("sha256")
                if expected_sha and _sha256_file(dest_tar) != expected_sha:
                    raise MarimoExecutionError("HF relay results.tar SHA-256 mismatch")
                return "hf"
            except Exception as hf_err:
                logger.warning(f"HF relay download failed, falling back to kernel download: {hf_err}")

        remote_tar = str(job_result.get("results_tar") or f"{job_dir}/results.tar")
        self._parallel_download(dest_tar, remote_tar_path=remote_tar, workers=workers)
        return "kernel"

    def dispatch_chapter_job(
        self,
        project_slug: str,
        chapter_number: str = "1",
        *,
        job_type: str = "produce",
        render_workers: int = 0,
        tts_batch_size: int = 64,
        transfer_workers: int = 8,
        encoder: str = "auto",
        transfer_mode: str = "auto",
        timeout_seconds: int = 3600,
        series_chapters: Optional[List[str]] = None,
        compile_feature: bool = False,
        dest: str = "local",
        hf_token: Optional[str] = None,
        hf_repo: Optional[str] = None,
        gdrive_token: Optional[str] = None,
        gdrive_folder_id: Optional[str] = None,
        force_tts: bool = False,
    ) -> Dict[str, Any]:
        """Packages payload, uploads (HF relay or parallel kernel), runs global-batch GPU+CPU worker, and exports results."""
        self._ensure_configured()
        project = get_project_dir(project_slug)
        series = series_chapters is not None
        chapters = [str(c) for c in series_chapters] if series else [str(chapter_number)]
        t_start = time.monotonic()

        with self._keepalive_context(), tempfile.TemporaryDirectory(prefix="manga-marimo-") as tmp_dir:
            tmp = Path(tmp_dir)
            payload_tar = tmp / "payload.tar.gz"
            _, manifest_hash = package_payload(
                project,
                chapters if series else str(chapter_number),
                payload_tar,
                job_type,
                series=series,
                include_existing_audio=not force_tts,
            )
            payload_bytes = payload_tar.stat().st_size
            job_id = f"{manifest_hash[:10]}_{int(time.time())}_{os.getpid()}"
            job_dir = f"/tmp/mr_jobs/{job_id}"

            resolved_hf_token = (hf_token or _get_env_or_dotenv("HF_TOKEN") or "").strip()
            resolved_hf_repo = (hf_repo or _get_env_or_dotenv("HF_REPO_ID", "Cuong2004/manga-recap-archive")).strip()
            resolved_gd_token = (gdrive_token or os.environ.get("GDRIVE_ACCESS_TOKEN") or "").strip()
            resolved_gd_folder = (gdrive_folder_id or os.environ.get("GDRIVE_FOLDER_ID") or "").strip()

            upload_sec, upload_mode_used = self._upload_payload(
                payload_tar,
                job_dir=job_dir,
                project_slug=project_slug,
                job_id=job_id,
                workers=transfer_workers,
                transfer_mode=transfer_mode,
                hf_token=resolved_hf_token,
                hf_repo=resolved_hf_repo,
            )
            upload_mbps = round((payload_bytes / (1024 * 1024)) / max(upload_sec, 0.01), 2)

            t_exec = time.monotonic()
            logger.info(
                f"MarimoCloudService: Launching global-batch GPU+CPU worker ({job_id}) "
                f"on Marimo for chapters={chapters}..."
            )
            relay_via_hf = bool(transfer_mode in {"auto", "hf"} and resolved_hf_token and resolved_hf_repo)
            remote_compile = bool(compile_feature) and dest != "local"

            runner_code = (
                "import json, shutil, subprocess, sys, tarfile, time, traceback\n"
                "from pathlib import Path\n"
                "sys.dont_write_bytecode = True\n"
                "try:\n"
                f"    job_dir = Path({job_dir!r})\n"
                "    root = job_dir / 'runtime'\n"
                "    if root.exists(): shutil.rmtree(root)\n"
                "    root.mkdir(parents=True, exist_ok=True)\n"
                "    with tarfile.open(job_dir / 'payload.tar.gz', 'r:gz') as tf:\n"
                "        tf.extractall(root)\n"
                "    req = root / 'requirements.txt'\n"
                "    pip_marker = Path('/tmp/.mr_pip_done')\n"
                "    t_pip = time.monotonic()\n"
                "    if req.is_file() and not pip_marker.is_file():\n"
                "        lines = [l for l in req.read_text().splitlines() if not l.strip().lower().startswith(('torch', 'torchvision', 'torchaudio'))]\n"
                "        req_m = job_dir / 'requirements_marimo.txt'\n"
                "        req_m.write_text('\\n'.join(lines) + '\\n')\n"
                "        uv_bin = shutil.which('uv')\n"
                "        if uv_bin:\n"
                "            subprocess.run([uv_bin, 'pip', 'install', '-q', '--python', sys.executable, '-r', str(req_m)], check=True)\n"
                "        else:\n"
                "            subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-r', str(req_m)], check=True)\n"
                "        pip_marker.write_text('ok')\n"
                "    pip_sec = round(time.monotonic() - t_pip, 2)\n"
                "    if str(root) not in sys.path: sys.path.insert(0, str(root))\n"
                "    from src.cloud.marimo_worker import run_marimo_pipeline\n"
                f"    res = run_marimo_pipeline(root, {manifest_hash!r}, job_dir / 'results', "
                f"encoder={encoder!r}, render_workers={int(render_workers or 0)}, tts_batch_size={int(tts_batch_size or 64)}, "
                f"compile_feature={remote_compile!r}, dest={dest!r}, "
                f"hf_token={resolved_hf_token!r}, hf_repo={resolved_hf_repo!r}, "
                f"gdrive_token={resolved_gd_token!r}, gdrive_folder_id={resolved_gd_folder!r}, "
                f"results_tar_path=job_dir / 'results.tar', relay_via_hf={relay_via_hf!r}, job_id={job_id!r}, "
                f"force_tts={bool(force_tts)!r})\n"
                "    if isinstance(res, dict) and isinstance(res.get('timing_breakdown'), dict):\n"
                "        res['timing_breakdown']['pip_sec'] = pip_sec\n"
                "    (job_dir / 'done.json').write_text(json.dumps(res))\n"
                "except Exception:\n"
                f"    (Path({job_dir!r}) / 'error.txt').write_text(traceback.format_exc())\n"
            )
            self._run_marimo(
                "import subprocess, sys; from pathlib import Path\n"
                f"job_dir = Path({job_dir!r})\n"
                "job_dir.mkdir(parents=True, exist_ok=True)\n"
                "(job_dir / 'done.json').unlink(missing_ok=True)\n"
                "(job_dir / 'error.txt').unlink(missing_ok=True)\n"
                f"(job_dir / 'runner.py').write_text({runner_code!r})\n"
                "log_f = open(job_dir / 'job.log', 'w')\n"
                "p = subprocess.Popen([sys.executable, '-B', str(job_dir / 'runner.py')], stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True)\n"
                "print('JOB_PID=' + str(p.pid))\n",
                timeout=60,
            )

            job_result: Optional[Dict[str, Any]] = None
            deadline = time.monotonic() + float(timeout_seconds)
            while time.monotonic() < deadline:
                poll_out = self._run_marimo(
                    "import time; from pathlib import Path\n"
                    f"done = Path({f'{job_dir}/done.json'!r})\n"
                    f"err = Path({f'{job_dir}/error.txt'!r})\n"
                    "end_t = time.monotonic() + 45.0\n"
                    "while time.monotonic() < end_t:\n"
                    "    if done.is_file():\n"
                    "        print('DONE:' + done.read_text())\n"
                    "        break\n"
                    "    if err.is_file():\n"
                    "        print('ERR:' + err.read_text())\n"
                    "        break\n"
                    "    time.sleep(0.5)\n"
                    "else:\n"
                    "    print('RUNNING')\n",
                    timeout=75,
                )
                for ln in poll_out.splitlines():
                    if ln.startswith("DONE:"):
                        job_result = json.loads(ln[5:])
                        break
                    if ln.startswith("ERR:"):
                        raise MarimoExecutionError(f"Marimo worker failed:\n{ln[4:]}")
                if job_result is not None:
                    break

            if job_result is None:
                raise MarimoExecutionError(f"Marimo background job timed out after {timeout_seconds}s")
            exec_sec = round(time.monotonic() - t_exec, 2)

            download_sec = 0.0
            download_mbps = 0.0
            download_mode_used = dest
            synced_files: List[str] = []
            compiled_feature: Optional[Dict[str, Any]] = None
            if dest == "local":
                t_dl = time.monotonic()
                results_tar = tmp / "results.tar"
                download_mode_used = self._download_results_archive(
                    results_tar,
                    job_result=job_result,
                    job_dir=job_dir,
                    workers=transfer_workers,
                    hf_token=resolved_hf_token,
                )
                dl_bytes = results_tar.stat().st_size

                extracted = tmp / "extracted_results"
                extracted.mkdir(parents=True, exist_ok=True)
                with tarfile.open(results_tar, "r:*") as tf:
                    safe_extract_tar(tf, extracted)

                for ch in chapters:
                    src_ch = extracted / "chapters" / str(ch)
                    dst_ch = project / "chapters" / str(ch)
                    if not src_ch.is_dir():
                        continue
                    for sub in ("video", "subtitles", "audio/clips"):
                        s_dir = src_ch / sub
                        if s_dir.is_dir():
                            d_dir = dst_ch / sub
                            d_dir.mkdir(parents=True, exist_ok=True)
                            for f in s_dir.iterdir():
                                if f.is_file():
                                    shutil.copy2(f, d_dir / f.name)
                                    synced_files.append(str((d_dir / f.name).relative_to(project)))
                    for fname in ("visual_plan.json", "script.json"):
                        sf = src_ch / fname
                        if sf.is_file():
                            shutil.copy2(sf, dst_ch / fname)
                            synced_files.append(str((dst_ch / fname).relative_to(project)))
                download_sec = round(time.monotonic() - t_dl, 2)
                download_mbps = round((dl_bytes / (1024 * 1024)) / max(download_sec, 0.01), 2)

                if compile_feature:
                    if "1" in chapters:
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
                    from src.core.workflow import compile_project_chapters

                    compiled_feature = compile_project_chapters(
                        project_slug, chapters=",".join(chapters), output=None
                    )

        return {
            "provider": "marimo",
            "job_id": job_id,
            "url": self.url,
            "dest": dest,
            "chapters": chapters,
            "manifest_hash": manifest_hash,
            "synced_files": synced_files,
            "compiled_feature": compiled_feature,
            "worker_result": job_result,
            "timing": {
                "upload_sec": upload_sec,
                "upload_mbps": upload_mbps,
                "exec_sec": exec_sec,
                "download_sec": download_sec,
                "download_mbps": download_mbps,
                "total_sec": round(time.monotonic() - t_start, 2),
                "transfer_mode_used": f"{upload_mode_used}->{download_mode_used}",
                "worker_timing": job_result.get("timing_breakdown"),
            },
        }
