"""
run.py — submit a ForgeCAD run as a durable Temporal workflow and wait for the result.

Usage (with the worker running and `temporal server start-dev` up):
    PYTHONPATH=. .venv/bin/python -m temporal_harness.run "design a centrifugal compressor impeller"
    FORGECAD_REFERENCE_IMAGE=/path/ref.png .venv/bin/python -m temporal_harness.run "design a chair"

Watch it live in the Temporal Web UI (http://localhost:8233). Because the run is a durable workflow,
a worker crash mid-run is resumed automatically; the outcome is folded into the trace store.
"""

import asyncio
import os
import sys
import time

from temporalio.client import Client

ADDRESS = os.environ.get("TEMPORAL_ADDRESS", "localhost:7233")
NAMESPACE = os.environ.get("TEMPORAL_NAMESPACE", "default")
TASK_QUEUE = os.environ.get("TEMPORAL_TASK_QUEUE", "forgecad")


async def main():
    prompt = " ".join(sys.argv[1:]).strip() or os.environ.get("FORGECAD_PROMPT", "")
    if not prompt:
        print('usage: python -m temporal_harness.run "<design request>"')
        sys.exit(2)
    ref = os.environ.get("FORGECAD_REFERENCE_IMAGE")
    client = await Client.connect(ADDRESS, namespace=NAMESPACE)
    workflow_id = f"forgecad-{int(time.time())}"
    print(f"[run] starting workflow {workflow_id} on {ADDRESS} (task_queue={TASK_QUEUE})")
    handle = await client.start_workflow(
        "ForgeCADRunWorkflow",
        {"prompt": prompt, "reference_image_path": ref, "clarify": True},
        id=workflow_id,
        task_queue=TASK_QUEUE,
    )
    print(f"[run] workflow started; watch it at http://localhost:8233 (id={workflow_id})")
    result = await handle.result()
    print("[run] result:", result)


if __name__ == "__main__":
    asyncio.run(main())
