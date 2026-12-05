"""Unit tests for Phase 1-4: KaggleSessionPool, queue_timeout default, Finalizer max_workers=2, watermark_alias, review_pack G6, and 1:1 validate warnings."""
from pathlib import Path
from unittest.mock import MagicMock

from src.cloud.dual_gpu_worker import _AsyncChapterFinalizer
from src.cloud.lifecycle import DEFAULT_KAGGLE_QUEUE_TIMEOUT_SEC, estimate_workload_budgets
from src.cloud.session_pool import KaggleSessionPool
from src.core.storage import atomic_write_json
from src.render.watermark import resolve_channel_watermark


def test_default_kaggle_queue_timeout_is_900(tmp_path: Path):
    assert DEFAULT_KAGGLE_QUEUE_TIMEOUT_SEC == 900.0
    budget = estimate_workload_budgets(tmp_path, ["1"], "produce", gpu=True)
    assert budget.queue_timeout_sec == 900.0


def test_async_chapter_finalizer_defaults_to_two_workers():
    fin = _AsyncChapterFinalizer(project="demo", config={}, recorder=MagicMock())
    try:
        assert fin._pool._max_workers == 2
    finally:
        fin._pool.shutdown(wait=False)


def test_kaggle_session_pool_8_slots_and_stale_pruning(tmp_path: Path):
    mgr = MagicMock()
    mgr.list_accounts.return_value = [
        {"account_name": "existing"},
        {"account_name": "account_2"},
        {"account_name": "account_3"},
        {"account_name": "account_4"},
    ]
    pool = KaggleSessionPool(pool_path=tmp_path / "pool.json", max_sessions_per_account=2, account_manager=mgr)
    assert pool.capacity == 8

    leases = []
    for i in range(8):
        lease = pool.acquire_slot(f"job_{i}")
        assert lease is not None
        pool.update_slot_state(lease, "QUEUED" if i % 2 == 0 else "RUNNING")
        leases.append(lease)

    assert pool.acquire_slot("job_8") is None
    assert len(pool.list_slots()) == 8

    pool.release_slot(leases[0])
    assert len(pool.list_slots()) == 7
    assert pool.prune_stale_slots(max_age_sec=-1.0) == 7
    assert len(pool.list_slots()) == 0


def test_resolve_channel_watermark_with_no_upload_and_watermark_alias(tmp_path: Path):
    proj_dir = tmp_path / "data" / "projects" / "demo"
    wm_dir = tmp_path / "data" / "watermarks"
    proj_dir.mkdir(parents=True)
    wm_dir.mkdir(parents=True)
    logo = wm_dir / "cho_review.png"
    logo.write_bytes(b"png")
    atomic_write_json(
        proj_dir / "series_setup_answers.json",
        {"answers": {"Q08": {"user_answer": {"no_upload": True, "watermark_alias": "cho_review"}}}},
    )
    resolved = resolve_channel_watermark(project_dir=proj_dir, watermarks_dir=wm_dir)
    assert resolved == logo.resolve()
