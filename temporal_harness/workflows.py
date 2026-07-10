"""
workflows.py — the durable orchestration spine (Temporal), COARSE stages only.

Per the problem statement (docs/AI_Harness_ForgeCAD_Magazine.html, lines 2648/2882): Temporal records
durable, recoverable, auditable WORKFLOW STAGES — not every primitive call. So this workflow is
deliberately ~3 coarse activities: Clarify -> Build/Verify/Export -> Ingest-to-trace-store. The
fine-grained evidence lives in the SQLite trace store, not Temporal's event history.

Determinism: the workflow body does NO I/O and reads no clock/random — all side effects are in the
activities. Requires `temporalio` (only imported when you run the worker).

MODULARITY: to add a new pipeline stage to the durable spine, add one Activity in activities.py and
one `execute_activity(...)` line here. Nothing else in the codebase changes.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from temporal_harness import activities


@workflow.defn
class ForgeCADRunWorkflow:
    @workflow.run
    async def run(self, request: dict) -> dict:
        prompt = (request or {}).get("prompt") or ""
        reference_image_path = (request or {}).get("reference_image_path")
        do_clarify = bool((request or {}).get("clarify", True))
        provided_qa = (request or {}).get("clarifications")

        retry = RetryPolicy(maximum_attempts=3)

        # If the caller already gathered clarifications (e.g. the UI), use them and SKIP the clarify
        # activity (no terminal/no signal needed). Otherwise run the clarifier when enabled.
        qa = provided_qa
        if qa is None and do_clarify:
            qa = await workflow.execute_activity(
                activities.clarify_activity, prompt,
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        qa = qa or []

        # The long, heavy stage. maximum_attempts=1: the RLM already iterates in-loop with
        # checkpoint banking; a second full pipeline retry after 45 min of thrash doubles cost
        # without raising capability. Worker process crashes still leave best-effort artifacts.
        build = await workflow.execute_activity(
            activities.run_pipeline_activity,
            args=[prompt, qa, reference_image_path],
            start_to_close_timeout=timedelta(minutes=45),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

        # Always fold the run into the trace store (durable, auditable evidence), even on failure.
        trace = await workflow.execute_activity(
            activities.ingest_activity, workflow.info().workflow_id,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=retry,
        )

        return {"prompt": prompt, "clarifications": qa, "build": build, "trace": trace}
