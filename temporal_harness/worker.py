"""
worker.py — host the ForgeCAD workflow + activities and pull work from the task queue.

Run (after `temporal server start-dev`):
    pip install -r temporal_harness/requirements.txt
    PYTHONPATH=. RLM_MODEL_API_KEY=... .venv/bin/python -m temporal_harness.worker

The activities are SYNC/blocking (they run the real CAD pipeline), so we give the worker a thread
pool executor. Config via env: TEMPORAL_ADDRESS (default localhost:7233), TEMPORAL_NAMESPACE
(default), TEMPORAL_TASK_QUEUE (default 'forgecad').
"""

import asyncio
import concurrent.futures
import os

from temporalio.client import Client
from temporalio.worker import Worker

from temporal_harness import activities
from temporal_harness.workflows import ForgeCADRunWorkflow

ADDRESS = os.environ.get("TEMPORAL_ADDRESS", "localhost:7233")
NAMESPACE = os.environ.get("TEMPORAL_NAMESPACE", "default")
TASK_QUEUE = os.environ.get("TEMPORAL_TASK_QUEUE", "forgecad")


async def main():
    client = await Client.connect(ADDRESS, namespace=NAMESPACE)
    print(f"[worker] connected to {ADDRESS} (ns={NAMESPACE}); task_queue={TASK_QUEUE}")
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        worker = Worker(
            client,
            task_queue=TASK_QUEUE,
            workflows=[ForgeCADRunWorkflow],
            activities=[activities.clarify_activity,
                        activities.run_pipeline_activity,
                        activities.ingest_activity],
            activity_executor=pool,
        )
        print("[worker] running — submit jobs with `python -m temporal_harness.run \"<prompt>\"`")
        await worker.run()


if __name__ == "__main__":
    asyncio.run(main())
