"""
run_registry.py — concurrent multi-run / multi-user run state for ForgeCAD.

Capacity is enforced here (FORGECAD_MAX_CONCURRENT_RUNS). Persistence to
sessions/ui_runs.json survives UI restart for Temporal reattach — but MUST
prune ghost "running"/"queued" rows that are not real jobs (tests, abandoned
creates, finished-on-disk). Otherwise Live can show all jobs "done" while
capacity stays full forever.

Thread-safe.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional


def _max_concurrent() -> int:
    try:
        return max(1, int(os.environ.get("FORGECAD_MAX_CONCURRENT_RUNS", "2")))
    except Exception:
        return 2


def _persist_path() -> Path:
    root = Path(__file__).resolve().parent
    return root / "sessions" / "ui_runs.json"


def _repo_root() -> Path:
    return Path(__file__).resolve().parent


def _is_test_run_id(rid: str) -> bool:
    r = (rid or "").lower()
    return (
        "test" in r
        or r.endswith("-quiet-only")
        or "fixture" in r
        or "dummy" in r
    )


def _disk_looks_finished(rid: str) -> bool:
    """True if exports prove this run already completed (Geometry OK or salvage)."""
    if not rid:
        return False
    exp = _repo_root() / "exports" / rid
    if not exp.is_dir():
        return False
    try:
        st = exp / ".pipeline_state.json"
        if st.is_file():
            data = json.loads(st.read_text(encoding="utf-8"))
            if data.get("phase") == "finalized":
                return True
        if any(exp.glob("output_*.stl")) or any(exp.glob("besteffort_*.stl")):
            return True
    except Exception:
        pass
    return False


def _disk_has_any_artifact(rid: str) -> bool:
    exp = _repo_root() / "exports" / rid
    rend = _repo_root() / "renders" / rid
    try:
        if exp.is_dir() and any(exp.iterdir()):
            return True
        if rend.is_dir() and any(rend.glob("*.png")):
            return True
    except Exception:
        pass
    return False


class RunRegistry:
    """In-memory registry of pipeline runs for this UI/worker process."""

    TERMINAL = frozenset({"done", "failed", "cancelled"})
    ACTIVE = frozenset({"queued", "running", "quiet"})

    def __init__(self, persist: bool = True):
        self._lock = threading.RLock()
        self._runs: dict[str, dict[str, Any]] = {}
        self._by_user: dict[str, list[str]] = {}
        self._persist = persist
        if persist:
            self._load()
            # Drop ghosts immediately so a restart never opens at capacity
            self.prune_stale_active(force_clear_abandoned=True)

    def _load(self) -> None:
        path = _persist_path()
        try:
            if not path.is_file():
                return
            data = json.loads(path.read_text(encoding="utf-8"))
            runs = data.get("runs") if isinstance(data, dict) else None
            if not isinstance(runs, list):
                return
            for rec in runs[-80:]:
                if not isinstance(rec, dict) or not rec.get("run_id"):
                    continue
                rid = rec["run_id"]
                if _is_test_run_id(rid):
                    continue  # never reload test pollution
                status = rec.get("status") or "idle"
                # Finished on disk → never reload as active
                if status in self.ACTIVE and _disk_looks_finished(rid):
                    status = "done"
                clean = {
                    "run_id": rid,
                    "status": status,
                    "prompt": rec.get("prompt"),
                    "user_id": rec.get("user_id") or "default",
                    "mode": rec.get("mode") or "direct",
                    "workflow_id": rec.get("workflow_id"),
                    "reference_image": rec.get("reference_image"),
                    "result": rec.get("result") if isinstance(rec.get("result"), dict) else None,
                    "error": rec.get("error"),
                    "log": list(rec.get("log") or [])[-80:],
                    "start_ts": rec.get("start_ts") or 0.0,
                    "end_ts": rec.get("end_ts"),
                    "review_key": rec.get("review_key"),
                    "timeline": list(rec.get("timeline") or [])[-40:],
                    "log_file": rec.get("log_file"),
                    "phase": rec.get("phase"),
                }
                self._runs[rid] = clean
                self._by_user.setdefault(clean["user_id"], []).append(rid)
        except Exception:
            pass

    def _should_persist_row(self, r: dict) -> bool:
        rid = r.get("run_id") or ""
        if _is_test_run_id(rid):
            return False
        return True

    def _save(self) -> None:
        if not self._persist:
            return
        try:
            path = _persist_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            items = sorted(
                (r for r in self._runs.values() if self._should_persist_row(r)),
                key=lambda r: r.get("start_ts") or 0,
            )[-60:]
            slim = []
            for r in items:
                slim.append({
                    "run_id": r.get("run_id"),
                    "status": r.get("status"),
                    "prompt": (r.get("prompt") or "")[:500],
                    "user_id": r.get("user_id"),
                    "mode": r.get("mode"),
                    "workflow_id": r.get("workflow_id"),
                    "result": self._slim_result(r.get("result")),
                    "error": (r.get("error") or "")[:2000] if r.get("error") else None,
                    "log": list(r.get("log") or [])[-40:],
                    "start_ts": r.get("start_ts"),
                    "end_ts": r.get("end_ts"),
                    "review_key": r.get("review_key"),
                    "log_file": r.get("log_file"),
                    "phase": r.get("phase"),
                })
            path.write_text(
                json.dumps({"runs": slim, "saved_at": time.time()}, default=str),
                encoding="utf-8",
            )
        except Exception:
            pass

    @staticmethod
    def _slim_result(res) -> Optional[dict]:
        if not isinstance(res, dict):
            return None
        keep = ("ok", "title", "verdict", "trust_tier", "geometry_status", "log_file",
                "render", "exports", "form_status", "human_status", "phase")
        return {k: res.get(k) for k in keep if k in res}

    def prune_stale_active(
        self,
        *,
        force_clear_abandoned: bool = False,
        max_queued_age_s: float = 1800.0,
        max_orphaned_age_s: float = 7200.0,
    ) -> list:
        """Cancel/done ghost actives that should not consume capacity.

        Returns list of {run_id, old_status, new_status, reason}.
        """
        changes = []
        now = time.time()
        with self._lock:
            for rid, r in list(self._runs.items()):
                st = r.get("status") or ""
                if st not in self.ACTIVE:
                    continue
                prompt = (r.get("prompt") or "").lower()
                age = now - float(r.get("start_ts") or now)

                # 1) Test fixtures (by run_id only — never match real user prompts)
                if _is_test_run_id(rid):
                    r["status"] = "cancelled"
                    r["end_ts"] = now
                    r["error"] = "pruned: test/fixture run must not hold capacity"
                    changes.append({"run_id": rid, "old_status": st, "new_status": "cancelled",
                                    "reason": "test_fixture"})
                    continue

                # 2) Disk already finished
                if _disk_looks_finished(rid):
                    r["status"] = "done"
                    r["end_ts"] = now
                    r["phase"] = r.get("phase") or "finalized"
                    changes.append({"run_id": rid, "old_status": st, "new_status": "done",
                                    "reason": "disk_finished"})
                    continue

                # 3) Queued forever never started (no artifacts, old)
                if st == "queued" and age > max_queued_age_s and not _disk_has_any_artifact(rid):
                    r["status"] = "cancelled"
                    r["end_ts"] = now
                    r["error"] = "pruned: abandoned queue slot"
                    changes.append({"run_id": rid, "old_status": st, "new_status": "cancelled",
                                    "reason": "abandoned_queue"})
                    continue

                # 4) Orphaned "running" with no disk activity after long time
                #    (UI restarted mid-run without Temporal, or test pollution)
                mode = str(r.get("mode") or "")
                if force_clear_abandoned and age > max_orphaned_age_s and not _disk_has_any_artifact(rid):
                    r["status"] = "cancelled"
                    r["end_ts"] = now
                    r["error"] = "pruned: orphaned active with no artifacts"
                    changes.append({"run_id": rid, "old_status": st, "new_status": "cancelled",
                                    "reason": "orphan_no_artifacts"})
                    continue

                # 5) force_clear on boot: direct-mode running with no artifacts > 10 min
                if (force_clear_abandoned
                        and not mode.startswith("temporal")
                        and age > 600
                        and not _disk_has_any_artifact(rid)):
                    r["status"] = "cancelled"
                    r["end_ts"] = now
                    r["error"] = "pruned: direct run abandoned (no artifacts)"
                    changes.append({"run_id": rid, "old_status": st, "new_status": "cancelled",
                                    "reason": "direct_abandoned"})
                    continue

            if changes:
                self._save()
        return changes

    def clear_all_active(self, reason: str = "cleared by operator") -> list:
        """Force every active slot to cancelled. Demo recovery / forgecad down."""
        cleared = []
        now = time.time()
        with self._lock:
            for rid, r in list(self._runs.items()):
                st = r.get("status") or ""
                if st not in self.ACTIVE:
                    continue
                # Prefer done if disk finished
                if _disk_looks_finished(rid):
                    r["status"] = "done"
                    r["end_ts"] = now
                    cleared.append({"run_id": rid, "new_status": "done"})
                else:
                    r["status"] = "cancelled"
                    r["end_ts"] = now
                    r["error"] = reason
                    cleared.append({"run_id": rid, "new_status": "cancelled"})
            self._save()
        return cleared

    def blocking_runs(self) -> list:
        """Active rows currently consuming capacity (after prune recommended)."""
        with self._lock:
            return [
                {
                    "run_id": r.get("run_id"),
                    "status": r.get("status"),
                    "prompt": (r.get("prompt") or "")[:120],
                    "mode": r.get("mode"),
                    "start_ts": r.get("start_ts"),
                    "age_s": round(time.time() - float(r.get("start_ts") or time.time()), 1),
                }
                for r in self._runs.values()
                if r.get("status") in self.ACTIVE
            ]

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
        self.prune_stale_active(force_clear_abandoned=False)
        with self._lock:
            active = sum(1 for r in self._runs.values() if r.get("status") in self.ACTIVE)
            if active >= _max_concurrent():
                blockers = [
                    r.get("run_id") for r in self._runs.values()
                    if r.get("status") in self.ACTIVE
                ]
                raise RuntimeError(
                    f"At concurrent capacity ({_max_concurrent()}). "
                    f"Blocking: {', '.join(blockers[:6])}. "
                    f"Wait for one to finish, open /board, or run: "
                    f"./scripts/forgecad runs clear"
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
                "phase": None,
            }
            self._runs[rid] = rec
            self._by_user.setdefault(rec["user_id"], []).append(rid)
            self._save()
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
            self._save()
            return dict(r)

    def ensure(self, run_id: str, **defaults) -> dict:
        """Get or create a placeholder row (disk/Temporal reattach). Never capacity-blocks.

        If disk already finalized, creates as done — never as running.
        Never persists test run ids.
        """
        with self._lock:
            if run_id in self._runs:
                # Heal: if marked active but disk done → done
                r = self._runs[run_id]
                if r.get("status") in self.ACTIVE and _disk_looks_finished(run_id):
                    r["status"] = "done"
                    r["end_ts"] = time.time()
                    self._save()
                return dict(r)
            status = defaults.get("status") or "running"
            phase = defaults.get("phase")
            if _disk_looks_finished(run_id) or phase == "finalized":
                status = "done"
                phase = phase or "finalized"
            if _is_test_run_id(run_id):
                status = "cancelled"
            rec = {
                "run_id": run_id,
                "status": status,
                "prompt": defaults.get("prompt") or run_id,
                "user_id": defaults.get("user_id") or "default",
                "mode": defaults.get("mode") or "temporal",
                "workflow_id": defaults.get("workflow_id") or run_id,
                "reference_image": None,
                "result": None,
                "error": None,
                "log": [],
                "start_ts": defaults.get("start_ts") or time.time(),
                "end_ts": time.time() if status in self.TERMINAL else None,
                "review_key": defaults.get("review_key"),
                "timeline": [],
                "phase": phase,
            }
            self._runs[run_id] = rec
            self._by_user.setdefault(rec["user_id"], []).append(run_id)
            self._save()
            return dict(rec)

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
        self.prune_stale_active(force_clear_abandoned=False)
        with self._lock:
            return sum(1 for r in self._runs.values() if r.get("status") in self.ACTIVE)

    def can_start(self) -> bool:
        return self.active_count() < _max_concurrent()

    def max_concurrent(self) -> int:
        return _max_concurrent()

    def latest(self, user_id: str = None) -> Optional[dict]:
        runs = self.list_runs(user_id=user_id, limit=1)
        return runs[0] if runs else None


def clear_persisted_actives(reason: str = "forgecad runs clear") -> list:
    """CLI helper: clear active slots on disk without importing UI."""
    reg = RunRegistry(persist=True)
    return reg.clear_all_active(reason=reason)


REGISTRY = RunRegistry()
