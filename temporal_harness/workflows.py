"""
workflows.py — durable orchestration spine (Temporal), COARSE stages only.

Fine-grained RLM tools/steps are NOT activities (see docs/temporal.md). They live in:
  - logs/*.jsonl (fast-rlm)
  - tracer.emit → SQLite events + heartbeats on rlm_pipeline_activity

Stages:
  create_run → clarify? → rlm_pipeline (heartbeats) → export_finalize → ingest

Hardening:
  - Pipeline activity heartbeats MUST use contextvars (see activities._start_heartbeat_thread).
  - On pipeline activity failure/timeout, still run export_finalize + ingest so besteffort
    artifacts are summarized (do not strand a FAILED workflow with no finalize stage).
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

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
        # heartbeat_timeout: must be > HB interval (8s) with margin for LLM stalls.
        # With working context-aware HBs, 10–15m is safe; was killing healthy runs when HBs
        # never arrived (thread without contextvars).
        build = None
        build_exc = None
        try:
            build = await workflow.execute_activity(
                activities.run_pipeline_activity,
                args=[prompt, qa, reference_image_path],
                start_to_close_timeout=timedelta(minutes=90),
                heartbeat_timeout=timedelta(minutes=15),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except ActivityError as e:
            # Heartbeat timeout / cancel / worker death: still finalize artifacts
            build_exc = str(e)
            cause = getattr(e, "cause", None)
            cause_msg = str(cause) if cause else ""
            build = {
                "ok": False,
                "error": f"ActivityError: {build_exc}",
                "activity_timeout": True,
                "heartbeat_timeout": (
                    "heartbeat" in (build_exc + cause_msg).lower()
                    and "timeout" in (build_exc + cause_msg).lower()
                ),
                "cause": cause_msg[:500],
            }
        except Exception as e:
            build_exc = f"{type(e).__name__}: {e}"
            build = {"ok": False, "error": build_exc}

        # Always attempt export_finalize + ingest so besteffort STL and review packages surface
        export = await workflow.execute_activity(
            activities.export_finalize_activity,
            build if isinstance(build, dict) else {"ok": False, "error": str(build)},
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=retry,
        )

        trace = await workflow.execute_activity(
            activities.ingest_activity, workflow.info().workflow_id,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=retry,
        )

        result = {
            "prompt": prompt,
            "clarifications": qa,
            "created": created,
            "build": build,
            "export": export,
            "trace": trace,
        }

        # If pipeline timed out / failed hard, raise AFTER finalize so UI still gets export info
        # via the failed activity path when possible; otherwise return structured failure.
        if isinstance(build, dict) and not build.get("ok"):
            # Non-raising return: UI watcher maps build.ok False without WorkflowFailureError
            # for heartbeat cases when we recovered finalize. Prefer soft fail payload.
            result["ok"] = False
            result["error"] = build.get("error") or build_exc or "pipeline failed"
            return result

        result["ok"] = True
        return result
