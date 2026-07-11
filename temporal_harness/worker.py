"""
worker.py — host ForgeCAD workflow + activities; pull from task queue.

    PYTHONPATH=. .venv/bin/python -m temporal_harness.worker

Env:
  TEMPORAL_ADDRESS (default 127.0.0.1:7234 via ports.py — same as UI/CLI)
  TEMPORAL_NAMESPACE (default)
  TEMPORAL_TASK_QUEUE (default forgecad)
  FORGECAD_WORKER_THREADS (default 4) — concurrent activities per process
"""

import asyncio
import concurrent.futures
import os

from temporalio.client import Client
from temporalio.worker import Worker

from temporal_harness import activities
from temporal_harness.workflows import ForgeCADRunWorkflow

# Single source of truth with UI + forgecad CLI (default 127.0.0.1:7234)
try:
    from temporal_harness.ports import apply_env, grpc_addr
    apply_env(os.environ)
    ADDRESS = grpc_addr()
except Exception:
    ADDRESS = os.environ.get("TEMPORAL_ADDRESS", "127.0.0.1:7234")
NAMESPACE = os.environ.get("TEMPORAL_NAMESPACE", "default")
TASK_QUEUE = os.environ.get("TEMPORAL_TASK_QUEUE", "forgecad")


def _threads() -> int:
    """Activity thread pool size.

    Prefer FORGECAD_WORKER_THREADS; default 2 for laptop demos (was 4 — too aggressive
    when each activity runs full CadQuery+Deno). Geometry execution is further limited
    by FORGECAD_GEOMETRY_PARALLELISM (default 1).
    """
    try:
        return max(2, int(os.environ.get("FORGECAD_WORKER_THREADS", "2")))
    except Exception:
        return 2


async def main():
    client = await Client.connect(ADDRESS, namespace=NAMESPACE)
    n = _threads()
    act_list = [
        activities.create_run_activity,
        activities.clarify_activity,
        activities.rlm_design_activity,
        activities.host_finalize_activity,
        activities.run_pipeline_activity,
        activities.export_finalize_activity,
        activities.ingest_activity,
    ]
    names = list(getattr(activities, "REQUIRED_ACTIVITY_NAMES", ()) or ())
    import sys as _sys
    def _log(msg: str) -> None:
        print(msg, flush=True)
        try:
            _sys.stderr.write(msg + "\n")
            _sys.stderr.flush()
        except Exception:
            pass
    _log(f"[worker] connected to {ADDRESS} (ns={NAMESPACE}); task_queue={TASK_QUEUE}; threads={n}")
    _log(f"[worker] registered activities: {', '.join(names) or '(see act_list)'}")
    _log("[worker] FORGECAD_WORKER_BUILD=v2-create_run")
    with concurrent.futures.ThreadPoolExecutor(max_workers=n) as pool:
        worker = Worker(
            client,
            task_queue=TASK_QUEUE,
            workflows=[ForgeCADRunWorkflow],
            activities=act_list,
            activity_executor=pool,
        )
        _log("[worker] running — durable runs OK with create_run + export_finalize")
        await worker.run()


if __name__ == "__main__":
    asyncio.run(main())
