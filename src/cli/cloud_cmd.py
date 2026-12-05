"""
src/cli/cloud_cmd.py
CLI handler for 'manga-recap cloud' subcommands (Kaggle Cloud execution).
"""

from __future__ import annotations

import argparse
from typing import Any, Dict

from src.cli.exit_codes import ExitCode
from src.cloud.kaggle_service import KaggleCloudService, KaggleQueueTimeoutError
from src.core.logger import logger


def _manual_action_response(
    command: str,
    err: Exception,
    project_slug: str,
    chapter_number: str | None = None,
) -> Dict[str, Any]:
    manual_action: Dict[str, Any] = {}
    try:
        from src.cloud.jobs import load_cloud_job_state
        from src.core.project import get_chapter_dir, get_project_dir

        target_dir = get_chapter_dir(project_slug, chapter_number) if chapter_number else get_project_dir(project_slug)
        state = load_cloud_job_state(target_dir / "cloud_job.json")
        if isinstance(state.manual_action, dict):
            manual_action = dict(state.manual_action)
    except Exception:
        pass
    return {
        "status": "needs_manual_action",
        "command": command,
        "exit_code": ExitCode.GENERAL_ERROR,
        "error": str(err),
        "next_action": manual_action.get("resume_command"),
        "manual_action": manual_action,
    }


def handle_cloud(args: argparse.Namespace) -> Dict[str, Any]:
    """Handles manga-recap cloud commands."""
    from src.core.execution_policy import enforce_execution_policy
    enforce_execution_policy("cloud", args)
    subaction = getattr(args, "cloud_action", "run")

    if subaction == "accounts":
        from pathlib import Path
        from getpass import getpass
        from src.cloud.account_manager import KaggleAccountManager
        from src.cli.exit_codes import CliValidationError
        manager = KaggleAccountManager()
        action = getattr(args, "account_action", "list")
        name = getattr(args, "account", None)
        if action != "list" and not name:
            raise CliValidationError("--account is required")
        if action == "add":
            token_file = getattr(args, "token_file", None)
            token = Path(token_file).read_text().strip() if token_file else getpass("Kaggle token: ")
            manager.add(name, token)
        elif action == "remove":
            manager.remove(name)
        elif action == "default":
            manager.set_default(name)
        return {"accounts": manager.list_accounts()}

    if subaction == "colab":
        from src.cloud.colab_service import ColabCloudService
        from src.core.series_setup import require_series_setup

        project_slug = getattr(args, "project", None)
        chapter_number = str(getattr(args, "chapter", "1") or "1")
        if not project_slug:
            return {
                "status": "error",
                "command": "cloud colab",
                "exit_code": ExitCode.VALIDATION_ERROR,
                "error": "--project is required for 'cloud colab'",
            }
        require_series_setup(project_slug)
        colab_svc = ColabCloudService()
        try:
            res = colab_svc.dispatch_chapter_job(
                project_slug=project_slug,
                chapter_number=chapter_number,
                gpu=str(getattr(args, "gpu", "T4")),
                job_type=str(getattr(args, "job_type", "produce")),
                render_workers=int(getattr(args, "render_workers", 2)),
                timeout_seconds=int(getattr(args, "timeout", 3600)),
                keep_session=bool(getattr(args, "keep", False)),
            )
            return {
                "status": "success",
                "command": "cloud colab",
                "exit_code": ExitCode.SUCCESS,
                "data": res,
            }
        except Exception as e:
            logger.error(f"Colab execution failed: {e}")
            return {
                "status": "error",
                "command": "cloud colab",
                "exit_code": ExitCode.GENERAL_ERROR,
                "error": str(e),
            }

    if subaction == "marimo":
        from src.cloud.marimo_service import MarimoCloudService
        from src.core.series_setup import require_series_setup
        from src.core.workflow import parse_chapter_list

        project_slug = getattr(args, "project", None)
        chapter_number = str(getattr(args, "chapter", "1") or "1")
        chapters_arg = getattr(args, "chapters", None)
        if not project_slug:
            return {
                "status": "error",
                "command": "cloud marimo",
                "exit_code": ExitCode.VALIDATION_ERROR,
                "error": "--project is required for 'cloud marimo'",
            }
        require_series_setup(project_slug)
        series_chapters = parse_chapter_list(str(chapters_arg)) if chapters_arg else None
        marimo_svc = MarimoCloudService(
            url=getattr(args, "url", None),
            token=getattr(args, "token", None),
        )
        try:
            res = marimo_svc.dispatch_chapter_job(
                project_slug=project_slug,
                chapter_number=chapter_number,
                job_type=str(getattr(args, "job_type", "produce")),
                render_workers=int(getattr(args, "render_workers", 0)),
                tts_batch_size=int(getattr(args, "tts_batch_size", 64)),
                transfer_workers=int(getattr(args, "transfer_workers", 8)),
                encoder=str(getattr(args, "encoder", "auto")),
                transfer_mode=str(getattr(args, "transfer_mode", "auto")),
                timeout_seconds=int(getattr(args, "timeout", 3600)),
                series_chapters=series_chapters,
                compile_feature=bool(getattr(args, "compile", False)),
                dest=str(getattr(args, "dest", "local")),
                hf_token=getattr(args, "hf_token", None),
                hf_repo=getattr(args, "hf_repo", None),
                gdrive_token=getattr(args, "gdrive_token", None),
                gdrive_folder_id=getattr(args, "gdrive_folder_id", None),
            )
            return {
                "status": "success",
                "command": "cloud marimo",
                "exit_code": ExitCode.SUCCESS,
                "data": res,
            }
        except Exception as e:
            logger.error(f"Marimo execution failed: {e}")
            return {
                "status": "error",
                "command": "cloud marimo",
                "exit_code": ExitCode.GENERAL_ERROR,
                "error": str(e),
            }

    service = KaggleCloudService()
    if not service.is_authenticated:
        return {
            "status": "error",
            "command": "cloud",
            "exit_code": ExitCode.DEPENDENCY_ERROR,
            "error": "Kaggle API authentication failed. Ensure KAGGLE_API_TOKEN is configured in ~/.kaggle/access_token or environment.",
        }

    if subaction == "info":
        return {
            "status": "success",
            "command": "cloud",
            "exit_code": ExitCode.SUCCESS,
            "data": {
                "provider": "kaggle",
                "authenticated": True,
                "username": service.get_username(),
                "accounts_quota": service.list_accounts_quota(),
            },
        }

    if subaction == "pull":
        return service.pull(args.project, getattr(args, "chapter", None))

    if subaction == "reconcile":
        return service.reconcile_job(args.project, getattr(args, "chapter", None))

    if subaction == "resume":
        ch_arg = getattr(args, "chapter", None)
        try:
            res = service.resume_job(
                args.project,
                ch_arg,
                queue_timeout_seconds=getattr(args, "queue_timeout", None),
                repush=bool(getattr(args, "repush", False)),
            )
            return {
                "status": "success",
                "command": "cloud resume",
                "exit_code": ExitCode.SUCCESS,
                "data": res,
            }
        except KaggleQueueTimeoutError as qe:
            logger.warning(f"Cloud resume stalled in queue: {qe}")
            return _manual_action_response("cloud resume", qe, args.project, ch_arg)
        except KaggleQueueTimeoutError as qe:
            logger.warning(f"Cloud execution stalled in queue: {qe}")
            return _manual_action_response("cloud", qe, project_slug, str(chapter_number))
        except Exception as e:
            logger.error(f"Cloud resume failed: {e}")
            return {
                "status": "error",
                "command": "cloud resume",
                "exit_code": ExitCode.GENERAL_ERROR,
                "error": str(e),
            }

    if subaction == "run" and getattr(args, "chapters", None) and not getattr(args, "chapter", None):
        subaction = "produce-series"

    if subaction == "run":
        project_slug = getattr(args, "project", None)
        chapter_number = getattr(args, "chapter", None)
        if not project_slug or not chapter_number:
            return {
                "status": "error",
                "command": "cloud",
                "exit_code": ExitCode.VALIDATION_ERROR,
                "error": "--project and --chapter are required for 'cloud run'",
            }

        from src.core.series_setup import require_series_setup
        require_series_setup(project_slug)

        logger.info(f"Dispatching cloud production job for {project_slug} ch.{chapter_number} (Dual-T4 Policy B)...")

        try:
            res = service.dispatch_chapter_job(
                project_slug=project_slug,
                chapter_number=str(chapter_number),
                gpu=True,
                wait=True,
            )
            return {
                "status": "success",
                "command": "cloud",
                "exit_code": ExitCode.SUCCESS,
                "data": res,
            }
        except KaggleQueueTimeoutError as qe:
            logger.warning(f"Cloud execution stalled in queue: {qe}")
            return _manual_action_response("cloud", qe, project_slug, str(chapter_number))
        except Exception as e:
            logger.error(f"Cloud execution failed: {e}")
            return {
                "status": "error",
                "command": "cloud",
                "exit_code": ExitCode.GENERAL_ERROR,
                "error": str(e),
            }

    if subaction == "produce-series":
        project_slug = getattr(args, "project", None)
        chapters_arg = getattr(args, "chapters", None) or getattr(args, "chapter", None)
        if not project_slug or not chapters_arg:
            return {
                "status": "error",
                "command": "cloud produce-series",
                "exit_code": ExitCode.VALIDATION_ERROR,
                "error": "--project and --chapters are required for 'cloud produce-series'",
            }

        try:
            from src.core.storage import get_project_dir
            proj_dir = get_project_dir(project_slug)
        except Exception:
            proj_dir = None

        try:
            from src.core.series_setup import require_series_setup
            require_series_setup(project_slug, project_dir=proj_dir)
        except Exception as ve:
            return {
                "status": "error",
                "command": "cloud produce-series",
                "exit_code": ExitCode.VALIDATION_ERROR,
                "error": f"Strict Form Gate: {ve}",
            }

        from src.core.workflow import parse_chapter_list
        if isinstance(chapters_arg, list):
            chapters = [str(c) for c in chapters_arg]
        else:
            chapters = parse_chapter_list(str(chapters_arg))

        if not chapters:
            return {
                "status": "error",
                "command": "cloud produce-series",
                "exit_code": ExitCode.VALIDATION_ERROR,
                "error": "No valid chapters specified for 'cloud produce-series'",
            }

        try:
            ok, preview_err = service.check_chapter_1_preview_approval(project_slug)
        except Exception as pe:
            ok, preview_err = False, f"Could not verify Chapter 1 preview approval: {pe}"
        if not ok:
            return {
                "status": "error",
                "command": "cloud produce-series",
                "exit_code": ExitCode.VALIDATION_ERROR,
                "error": preview_err or "Chapter 1 preview has not been approved.",
            }

        compile_feature = bool(getattr(args, "compile", False) or getattr(args, "compile_feature", False))
        render_workers = int(getattr(args, "render_workers", 2))
        chunked = bool(getattr(args, "chunked", False))

        logger.info(
            f"Dispatching cloud series production for {project_slug} chapters={chapters} "
            f"(Dual-T4 Policy B, chunked={chunked})..."
        )
        try:
            if chunked:
                res = service.dispatch_series_chunks(
                    project_slug=project_slug,
                    chapters=chapters,
                    gpu=True,
                    compile_feature=compile_feature,
                    render_workers=render_workers,
                )
            else:
                res = service.dispatch_series_job(
                    project_slug=project_slug,
                    chapters=chapters,
                    gpu=True,
                    wait=True,
                    compile_feature=compile_feature,
                    render_workers=render_workers,
                )
            return {
                "status": "success",
                "command": "cloud produce-series",
                "exit_code": ExitCode.SUCCESS,
                "data": res,
            }
        except KaggleQueueTimeoutError as qe:
            logger.warning(f"Cloud series execution stalled in queue: {qe}")
            return _manual_action_response("cloud produce-series", qe, project_slug, None)
        except ValueError as ve:
            logger.error(f"Cloud series validation error: {ve}")
            return {
                "status": "error",
                "command": "cloud produce-series",
                "exit_code": ExitCode.VALIDATION_ERROR,
                "error": str(ve),
            }
        except KaggleQueueTimeoutError as qe:
            logger.warning(f"Cloud execution stalled in queue: {qe}")
            return _manual_action_response("cloud", qe, project_slug, str(chapter_number))
        except Exception as e:
            logger.error(f"Cloud series execution failed: {e}")
            return {
                "status": "error",
                "command": "cloud produce-series",
                "exit_code": ExitCode.GENERAL_ERROR,
                "error": str(e),
            }

    return {
        "status": "error",
        "command": "cloud",
        "exit_code": ExitCode.VALIDATION_ERROR,
        "error": f"Unknown cloud action: {subaction}",
    }
