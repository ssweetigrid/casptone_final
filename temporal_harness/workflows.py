"""
workflows.py — durable orchestration spine (Temporal), COARSE stages only.

Fine-grained RLM tools/steps are NOT activities (see docs/temporal.md). They live in:
  - logs/*.jsonl (fast-rlm)
  - tracer.emit → SQLite events + heartbeats on rlm_pipeline_activity

Stages:
  create_run → clarify? → rlm_pipeline (heartbeats) → export_finalize → ingest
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

        created = await workflow.execute_activity(
            activities.create_run_activity,
            request or {},
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=retry,
        )

        qa = provided_qa
        if qa is None and do_clarify:
            qa = await workflow.execute_activity(
                activities.clarify_activity, prompt,
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        qa = qa or []

        # Long stage: RLM loop inside. Heartbeats carry tool/verdict progress.
        # maximum_attempts=1 — in-loop RLM already iterates; full retry doubles thrash cost.
        # Heartbeat timeout generous: worker kill is the real failure mode we fixed;
        # LLM-only gaps are fine while the 8s heartbeat thread runs.
        build = await workflow.execute_activity(
            activities.run_pipeline_activity,
            args=[prompt, qa, reference_image_path],
            start_to_close_timeout=timedelta(minutes=60),
            heartbeat_timeout=timedelta(minutes=10),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

        export = await workflow.execute_activity(
            activities.export_finalize_activity,
            build,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=retry,
        )

        trace = await workflow.execute_activity(
            activities.ingest_activity, workflow.info().workflow_id,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=retry,
        )

        return {
            "prompt": prompt,
            "clarifications": qa,
            "created": created,
            "build": build,
            "export": export,
            "trace": trace,
        }
