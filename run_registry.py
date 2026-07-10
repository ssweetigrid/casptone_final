"""
run_registry.py — concurrent multi-run / multi-user run state for ForgeCAD.

Replaces the single global `_RUN` dict so:
  - one user can start multiple designs
  - multiple soft-users (X-User / user=) can share one UI process
  - Temporal + direct modes share the same status model

Thread-safe. Fail-open defaults: max concurrent from FORGECAD_MAX_CONCURRENT_RUNS (default 4).
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from typing import Any, Optional


def _max_concurrent() -> int:
    try:
        return max(1, int(os.environ.get("FORGECAD_MAX_CONCURRENT_RUNS", "4")))
    except Exception:
        return 4


class RunRegistry:
    """In-memory registry of pipeline runs for this UI/worker process."""

    TERMINAL = frozenset({"done", "failed", "cancelled"})
    ACTIVE = frozenset({"queued", "running"})

    def __init__(self):
        self._lock = threading.RLock()
        self._runs: dict[str, dict[str, Any]] = {}
        self._by_user: dict[str, list[str]] = {}

    def create(
        self,
        prompt: str,
        *,
        user_id: str = "default",
        mode: str = "direct",
        workflow_id: str = None,
        reference_image: str = None,
    ) -> dict:
        """Allocate a new run. Raises RuntimeError if at concurrent capacity."""
        with self._lock:
            active = sum(1 for r in self._runs.values() if r.get("status") in self.ACTIVE)
            if active >= _max_concurrent():
                raise RuntimeError(
                    f"At concurrent capacity ({_max_concurrent()}). "
                    f"Wait for a run to finish or raise FORGECAD_MAX_CONCURRENT_RUNS."
                )
            rid = f"forgecad-ui-{int(time.time())}-{uuid.uuid4().hex[:6]}"
            if workflow_id:
                rid = workflow_id
            rec = {
                "run_id": rid,
                "status": "queued",
                "prompt": prompt,
                "user_id": user_id or "default",
                "mode": mode,
                "workflow_id": workflow_id or (rid if str(mode).startswith("temporal") else None),
                "reference_image": reference_image,
                "result": None,
                "error": None,
                "log": [],
                "start_ts": time.time(),
                "end_ts": None,
                "review_key": None,
                "timeline": [],
            }
            self._runs[rid] = rec
            self._by_user.setdefault(rec["user_id"], []).append(rid)
            return dict(rec)

    def get(self, run_id: str) -> Optional[dict]:
        with self._lock:
            r = self._runs.get(run_id)
            return dict(r) if r else None

    def update(self, run_id: str, **fields) -> Optional[dict]:
        with self._lock:
            r = self._runs.get(run_id)
            if not r:
                return None
            for k, v in fields.items():
                if k in ("log", "timeline"):
                    continue
                r[k] = v
            if fields.get("status") in self.TERMINAL:
                r["end_ts"] = time.time()
            return dict(r)

    def append_log(self, run_id: str, line: str, limit: int = 600) -> None:
        with self._lock:
            r = self._runs.get(run_id)
            if not r:
                return
            r["log"].append(line)
            if len(r["log"]) > limit:
                del r["log"][: limit // 3]

    def append_timeline(self, run_id: str, event: dict, limit: int = 200) -> None:
        with self._lock:
            r = self._runs.get(run_id)
            if not r:
                return
            ev = dict(event or {})
            ev.setdefault("ts", time.time())
            r["timeline"].append(ev)
            if len(r["timeline"]) > limit:
                del r["timeline"][: limit // 3]

    def list_runs(
        self,
        *,
        user_id: str = None,
        active_only: bool = False,
        limit: int = 50,
    ) -> list:
        with self._lock:
            items = list(self._runs.values())
            if user_id:
                items = [r for r in items if r.get("user_id") == user_id]
            if active_only:
                items = [r for r in items if r.get("status") in self.ACTIVE]
            items.sort(key=lambda r: r.get("start_ts") or 0, reverse=True)
            return [dict(r) for r in items[:limit]]

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for r in self._runs.values() if r.get("status") in self.ACTIVE)

    def can_start(self) -> bool:
        return self.active_count() < _max_concurrent()

    def max_concurrent(self) -> int:
        return _max_concurrent()

    def latest(self, user_id: str = None) -> Optional[dict]:
        runs = self.list_runs(user_id=user_id, limit=1)
        return runs[0] if runs else None


REGISTRY = RunRegistry()
