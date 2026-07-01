"""
activities.py — Temporal Activities: THIN wrappers over ForgeCAD's EXISTING functions.

The heavy work stays in the unchanged orchestrator. These activities only adapt its functions to
Temporal's side-effect boundary and report a structured summary so the workflow (and the trace
store) can record the outcome. Requires `temporalio` (only imported when you run the worker).
"""

import os
import sys

from temporalio import activity


def _ensure_path():
    """Put the repo root on sys.path so `import orchestrator` works. Called INSIDE activities (which
    run on the host executor, not the Temporal workflow sandbox), so filesystem access is allowed.
    Deliberately NOT done at module import time — the sandbox re-imports this module and forbids
    `Path.resolve()`/filesystem calls (RestrictedWorkflowAccessError)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)


@activity.defn
def clarify_activity(prompt: str) -> list:
    """Run the dedicated clarifier pass. Returns the [{question, answer}] facts (possibly empty).
    NOTE: in a non-interactive worker, set GEOMETRY_CLARIFY_AUTO or accept the UNANSWERED fallback;
    the orchestrator already degrades to sensible defaults when answers are unavailable."""
    _ensure_path()
    import orchestrator
    config, llm_kwargs, flags = orchestrator.load_run_config()
    try:
        return orchestrator.gather_clarifications(prompt, config, llm_kwargs, flags) or []
    except Exception as e:
        activity.logger.warning(f"clarify failed, proceeding with no clarifications: {e}")
        return []


@activity.defn
def run_pipeline_activity(prompt: str, qa: list, reference_image_path: str = None) -> dict:
    """Run the full ForgeCAD pipeline (build -> verify -> token gate -> export -> checkpoint).
    Catches PipelineError so the workflow records a clean outcome instead of crashing."""
    _ensure_path()
    import orchestrator
    try:
        os.environ["FORGECAD_RUN_LABEL"] = activity.info().workflow_id
        result = orchestrator.run_pipeline(prompt, qa or [], reference_image_path=reference_image_path)
        return {"ok": True, "result": result if isinstance(result, dict) else {"ok": True}}
    except orchestrator.PipelineError as e:
        return {"ok": False, "error": f"PipelineError: {e}"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


@activity.defn
def ingest_activity(run_id_hint: str = None) -> dict:
    """Fold the just-finished run's artifacts (logs/sessions/exports) into the SQLite trace store,
    so the analytics/flywheel layer has the evidence. Returns a small summary. Fail-open."""
    _ensure_path()
    try:
        from temporal_harness import ingest, analytics, trace_store
        n = ingest.ingest_all()
        conn = trace_store.connect()
        return {"ingested_runs": n, "summary": analytics.summary(conn)}
    except Exception as e:
        return {"ingested_runs": 0, "error": f"{type(e).__name__}: {e}"}
