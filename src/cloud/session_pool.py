"""FileLock-backed multi-account Kaggle Session Pool (4 accounts x 2 sessions = 8 slots)."""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.cloud.account_manager import KaggleAccountManager
from src.core.storage import FileLock, atomic_write_json, read_json


@dataclass(frozen=True)
class SessionLease:
    account_name: str
    slot_index: int
    job_id: str
    state: str = "RESERVED"


class KaggleSessionPool:
    """Manages up to `max_sessions_per_account` concurrent Kaggle Dual-T4 slots per account."""

    def __init__(
        self,
        *,
        pool_path: Optional[Path] = None,
        max_sessions_per_account: int = 2,
        account_manager: Optional[KaggleAccountManager] = None,
    ) -> None:
        self.pool_path = Path(pool_path or "data/.kaggle_session_pool.json")
        self.max_sessions_per_account = max(1, int(max_sessions_per_account))
        self.account_manager = account_manager or KaggleAccountManager()

    def _accounts(self) -> List[str]:
        rows = self.account_manager.list_accounts()
        names = [r["account_name"] for r in rows if r.get("account_name")]
        return names or ["existing"]

    @property
    def capacity(self) -> int:
        return len(self._accounts()) * self.max_sessions_per_account

    def _load_unlocked(self) -> Dict[str, Any]:
        if self.pool_path.is_file():
            data = read_json(self.pool_path)
            if isinstance(data, dict) and isinstance(data.get("slots"), dict):
                return data
        return {"slots": {}}

    def prune_stale_slots(self, max_age_sec: float = 3600.0) -> int:
        if not self.pool_path.is_file():
            return 0
        now = time.time()
        removed = 0
        with FileLock(self.pool_path):
            data = self._load_unlocked()
            slots = data["slots"]
            stale_keys = [
                k for k, v in slots.items()
                if (now - float(v.get("acquired_at", 0.0))) > max_age_sec
            ]
            for k in stale_keys:
                slots.pop(k, None)
                removed += 1
            if removed:
                atomic_write_json(self.pool_path, data)
        return removed

    def acquire_slot(self, job_id: str, preferred_account: Optional[str] = None) -> Optional[SessionLease]:
        self.pool_path.parent.mkdir(parents=True, exist_ok=True)
        accounts = self._accounts()
        if preferred_account and preferred_account in accounts:
            accounts = [preferred_account] + [a for a in accounts if a != preferred_account]
        now = time.time()
        with FileLock(self.pool_path):
            data = self._load_unlocked()
            slots = data["slots"]
            for acc in accounts:
                for idx in range(self.max_sessions_per_account):
                    key = f"{acc}:{idx}"
                    if key not in slots:
                        slots[key] = {
                            "account_name": acc,
                            "slot_index": idx,
                            "job_id": job_id,
                            "state": "RESERVED",
                            "acquired_at": now,
                        }
                        atomic_write_json(self.pool_path, data)
                        return SessionLease(account_name=acc, slot_index=idx, job_id=job_id, state="RESERVED")
        return None

    def update_slot_state(self, lease: SessionLease, state: str) -> None:
        with FileLock(self.pool_path):
            data = self._load_unlocked()
            key = f"{lease.account_name}:{lease.slot_index}"
            if key in data["slots"]:
                data["slots"][key]["state"] = state
                atomic_write_json(self.pool_path, data)

    def release_slot(self, lease: SessionLease) -> None:
        with FileLock(self.pool_path):
            data = self._load_unlocked()
            key = f"{lease.account_name}:{lease.slot_index}"
            if data["slots"].pop(key, None) is not None:
                atomic_write_json(self.pool_path, data)

    def list_slots(self) -> List[Dict[str, Any]]:
        if not self.pool_path.is_file():
            return []
        with FileLock(self.pool_path):
            return list(self._load_unlocked()["slots"].values())
