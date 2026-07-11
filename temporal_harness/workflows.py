"""
workflows.py — durable orchestration spine (Temporal), COARSE stages only.

Fine-grained RLM tools/steps are NOT activities (see docs/temporal.md). They live in:
  - logs/*.jsonl (fast-rlm)
  - tracer.emit → SQLite events + heartbeats on rlm_design_activity

Stages (problem-statement aligned):
  create_run → clarify? → rlm_design → host_finalize → export_finalize → ingest

Hardening:
  - Pipeline heartbeats MUST use contextvars (see activities._start_heartbeat_thread).
  - On RLM cancel/timeout, still run export_finalize + ingest (besteffort salvage).
  - host_finalize is retriable (deterministic rebuild from saved plan+token state).
  - Query get_progress() for UI/Board without polling activity history.
  - Optional human approval signal (await_approval).
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from temporal_harness import activities


@workflow.defn
class ForgeCADRunWorkflow:
    def __init__(self):
        self._phase = "created"
        self._progress = {}
        self._approval = None  # None | "approved" | "rejected"
        self._await_approval = False

    @workflow.query
    def get_progress(self) -> dict:
        """Live phase for UI/Board — coarse stage only (detail is on tracer/Board)."""
        return {
            "phase": self._phase,
            "progress": dict(self._progress or {}),
            "approval": self._approval,
            "await_approval": self._await_approval,
        }

    @workflow.signal
    def set_approval(self, decision: str) -> None:
        """Human gate: decision is 'approved' or 'rejected'."""
        d = (decision or "").strip().lower()
        if d in ("approved", "approve", "yes", "pass"):
            self._approval = "approved"
        elif d in ("rejected", "reject", "no", "fail"):
            self._approval = "rejected"
        else:
            self._approval = d or "rejected"

    @workflow.run
    async def run(self, request: dict) -> dict:
        prompt = (request or {}).get("prompt") or ""
        reference_image_path = (request or {}).get("reference_image_path")
        do_clarify = bool((request or {}).get("clarify", True))
        provided_qa = (request or {}).get("clarifications")
        self._await_approval = bool((request or {}).get("await_approval", False))

        retry = RetryPolicy(maximum_attempts=3)
        host_retry = RetryPolicy(maximum_attempts=2)  # deterministic host rebuild

        self._phase = "create_run"
        created = await workflow.execute_activity(
            activities.create_run_activity,
            request or {},
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=retry,
        )

        qa = provided_qa
        if qa is None and do_clarify:
            self._phase = "clarify"
            qa = await workflow.execute_activity(
                activities.clarify_activity, prompt,
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        qa = qa or []

        # --- RLM design (long, max_attempts=1; salvage on failure) ---
        self._phase = "rlm_design"
        rlm = None
        rlm_exc = None
        try:
            rlm = await workflow.execute_activity(
                activities.rlm_design_activity,
                args=[prompt, qa, reference_image_path],
                start_to_close_timeout=timedelta(minutes=90),
                heartbeat_timeout=timedelta(minutes=15),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except ActivityError as e:
            rlm_exc = str(e)
            cause = getattr(e, "cause", None)
            cause_msg = str(cause) if cause else ""
            rlm = {
                "ok": False,
                "error": f"ActivityError: {rlm_exc}",
                "activity_timeout": True,
                "heartbeat_timeout": (
                    "heartbeat" in (rlm_exc + cause_msg).lower()
                    and "timeout" in (rlm_exc + cause_msg).lower()
                ),
                "cause": cause_msg[:500],
            }
        except Exception as e:
            rlm_exc = f"{type(e).__name__}: {e}"
            rlm = {"ok": False, "error": rlm_exc}

        self._progress["rlm"] = {
            "ok": bool(isinstance(rlm, dict) and rlm.get("ok")),
            "title": (rlm or {}).get("title") if isinstance(rlm, dict) else None,
            "error": (rlm or {}).get("error") if isinstance(rlm, dict) else rlm_exc,
        }

        # --- Host finalize (token gate + build + verify + export) when RLM produced state ---
        build = rlm
        if isinstance(rlm, dict) and rlm.get("ok") and rlm.get("phase") == "rlm_done":
            self._phase = "host_finalize"
            try:
                build = await workflow.execute_activity(
                    activities.host_finalize_activity,
                    args=[workflow.info().workflow_id, rlm],
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=timedelta(minutes=10),
                    retry_policy=host_retry,
                )
            except ActivityError as e:
                build = {
                    "ok": False,
                    "error": f"host_finalize ActivityError: {e}",
                    "rlm": rlm,
                    "checkpoint_path": rlm.get("checkpoint_path"),
                }
            except Exception as e:
                build = {
                    "ok": False,
                    "error": f"{type(e).__name__}: {e}",
                    "rlm": rlm,
                }
        elif isinstance(rlm, dict) and rlm.get("ok") and not rlm.get("phase"):
            # Back-compat: full pipeline activity result already finalized
            build = rlm

        self._progress["build"] = {
            "ok": bool(isinstance(build, dict) and build.get("ok")),
            "error": (build or {}).get("error") if isinstance(build, dict) else None,
            "title": (build or {}).get("title") if isinstance(build, dict) else None,
        }

        # Optional durable human approval gate
        if self._await_approval and isinstance(build, dict) and build.get("ok"):
            self._phase = "await_approval"
            await workflow.wait_condition(lambda: self._approval is not None)
            self._progress["approval"] = self._approval
            if self._approval != "approved":
                build = {
                    **build,
                    "ok": False,
                    "error": f"Human rejected design (approval={self._approval})",
                    "human_status": "rejected",
                }

        self._phase = "export_finalize"
        export = await workflow.execute_activity(
            activities.export_finalize_activity,
            build if isinstance(build, dict) else {"ok": False, "error": str(build)},
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=retry,
        )

        self._phase = "ingest"
        trace = await workflow.execute_activity(
            activities.ingest_activity, workflow.info().workflow_id,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=retry,
        )

        self._phase = "done" if (isinstance(build, dict) and build.get("ok")) else "failed"
        result = {
            "prompt": prompt,
            "clarifications": qa,
            "created": created,
            "rlm": rlm,
            "build": build,
            "export": export,
            "trace": trace,
            "approval": self._approval,
        }

        if isinstance(build, dict) and not build.get("ok"):
            result["ok"] = False
            result["error"] = build.get("error") or rlm_exc or "pipeline failed"
            return result

        result["ok"] = True
        return result
