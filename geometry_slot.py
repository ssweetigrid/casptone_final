"""
geometry_slot.py — process-wide limit on concurrent heavy CAD/RLM work.

FORGECAD_MAX_CONCURRENT_RUNS caps how many jobs the UI accepts.
FORGECAD_GEOMETRY_PARALLELISM (default 1) caps how many may *execute*
build/RLM at once. Extra jobs wait on a semaphore instead of thrashing
CPU/API and causing Temporal heartbeat death.

Safe for direct UI threads and Temporal worker activity threads.
"""
from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from typing import Iterator, Optional


def geometry_parallelism() -> int:
    try:
        return max(1, int(os.environ.get("FORGECAD_GEOMETRY_PARALLELISM", "1")))
    except Exception:
        return 1


_LOCK = threading.Lock()
_SEM: Optional[threading.Semaphore] = None
_SEM_N = -1
_HOLDERS: dict[str, float] = {}  # run_id -> acquire time


def _sem() -> threading.Semaphore:
    global _SEM, _SEM_N
    n = geometry_parallelism()
    with _LOCK:
        if _SEM is None or _SEM_N != n:
            _SEM = threading.Semaphore(n)
            _SEM_N = n
        return _SEM


def slot_status() -> dict:
    """Snapshot for Board / health APIs."""
    with _LOCK:
        holders = dict(_HOLDERS)
    return {
        "geometry_parallelism": geometry_parallelism(),
        "active_geometry": len(holders),
        "holders": list(holders.keys()),
        "waiting_possible": True,
    }


@contextmanager
def acquire_geometry_slot(run_id: str = None, heartbeat=None) -> Iterator[dict]:
    """Block until a geometry execution slot is free.

    `heartbeat` optional callable(dict) — used by Temporal activities so long
    waits still count as alive (phase=queued_for_geometry).
    """
    rid = (run_id or os.environ.get("FORGECAD_RUN_LABEL")
           or os.environ.get("FORGECAD_RUN_ID") or f"anon-{int(time.time())}")
    sem = _sem()
    waited = 0.0
    t0 = time.time()
    # Non-blocking poll so we can heartbeat while waiting
    while True:
        got = sem.acquire(blocking=False)
        if got:
            break
        waited = time.time() - t0
        if heartbeat:
            try:
                heartbeat({
                    "run_id": rid,
                    "phase": "queued_for_geometry",
                    "waited_s": round(waited, 1),
                    "geometry_parallelism": geometry_parallelism(),
                    "ts": time.time(),
                })
            except Exception:
                pass
        time.sleep(0.5)
    with _LOCK:
        _HOLDERS[rid] = time.time()
    info = {
        "run_id": rid,
        "phase": "geometry_running",
        "waited_s": round(waited, 1),
        "geometry_parallelism": geometry_parallelism(),
    }
    if heartbeat:
        try:
            heartbeat(info)
        except Exception:
            pass
    try:
        yield info
    finally:
        with _LOCK:
            _HOLDERS.pop(rid, None)
        try:
            sem.release()
        except Exception:
            pass
