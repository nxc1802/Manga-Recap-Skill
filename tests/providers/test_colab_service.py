"""Unit tests for Google Colab Single-GPU service and CLI integration."""
from __future__ import annotations

import json
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.cli.main import build_parser
from src.cloud.colab_service import ColabCloudService, ColabExecutionError


def test_colab_whoami_parses_email(monkeypatch):
    svc = ColabCloudService()
    monkeypatch.setattr(
        svc,
        "_run_colab",
        lambda args, timeout=15: SimpleNamespace(stdout="Auth provider: oauth2\nEmail: user@example.com\n", stderr="", returncode=0),
    )
    info = svc.whoami()
    assert info == {"authenticated": True, "email": "user@example.com"}


def test_colab_dispatch_runs_lifecycle_and_stops_on_error(tmp_path: Path, monkeypatch):
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir(parents=True)
    monkeypatch.setattr("src.cloud.colab_service.get_project_dir", lambda _: proj_dir)

    def _fake_package(project_dir, chapter_number, output, job_type, *, series=False):
        out = Path(output)
        with tarfile.open(out, "w:gz") as tf:
            mf = tmp_path / "payload_manifest.json"
            mf.write_text(json.dumps({"input_hashes": {"a": "b"}}), encoding="utf-8")
            tf.add(mf, arcname="payload_manifest.json")
        return out, "a" * 64

    monkeypatch.setattr("src.cloud.colab_service.package_payload", _fake_package)
    monkeypatch.setattr("src.cloud.colab_service.safe_extract_tar", lambda src, dst: None)
    monkeypatch.setattr("src.cloud.colab_service.sync_results", lambda *a, **kw: {"status": "success"})

    calls = []

    def _fake_run(args, timeout=300):
        calls.append(args[0])
        if args[0] == "download":
            with tarfile.open(Path(args[-1]), "w:gz"):
                pass
        return SimpleNamespace(stdout="ok", stderr="", returncode=0)

    svc = ColabCloudService()
    monkeypatch.setattr(svc, "_run_colab", _fake_run)
    res = svc.dispatch_chapter_job("proj", "1", gpu="T4")
    assert res["provider"] == "colab"
    assert res["gpu"] == "T4"
    assert calls == ["new", "upload", "exec", "download", "stop"]

    # Error during exec still triggers colab stop
    calls.clear()

    def _failing_run(args, timeout=300):
        calls.append(args[0])
        if args[0] == "exec":
            raise ColabExecutionError("boom")
        return SimpleNamespace(stdout="ok", stderr="", returncode=0)

    monkeypatch.setattr(svc, "_run_colab", _failing_run)
    with pytest.raises(ColabExecutionError, match="boom"):
        svc.dispatch_chapter_job("proj", "1", gpu="T4")
    assert calls == ["new", "upload", "exec", "stop"]


def test_cli_cloud_colab_parser():
    parser = build_parser()
    args = parser.parse_args(["cloud", "colab", "--project", "unit", "--chapter", "1", "--gpu", "T4"])
    assert args.cloud_action == "colab"
    assert args.project == "unit"
    assert args.chapter == "1"
    assert args.gpu == "T4"
