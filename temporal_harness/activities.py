"""
activities.py — Temporal Activities: thin wrappers over ForgeCAD + coarse stages.

Fine-grained RLM tool steps are NOT Temporal activities (history explosion). They are
recorded via tracer.emit (SQLite + in-memory) and surface here as activity.heartbeat details
on the long rlm_pipeline stage.

CRITICAL — heartbeats and threads:
  temporalio stores activity context in contextvars. A plain threading.Thread does NOT inherit
  that context, so activity.heartbeat() raises RuntimeError("Not in activity context") and is
  silently swallowed → after heartbeat_timeout the server kills a still-healthy RLM run
  (see forgecad-ui-1783726543994: exact 10m Heartbeat timeout while renders continued).
  Always start the HB thread with contextvars.copy_context().run(...).

On failure/timeout/cancel: promote best-effort checkpoint into exports/<run_id>/ and write a
review package so the run never ends with an empty exports folder + silent "Running" forever.
"""

import contextvars
import os
import sys
import threading
import time
from pathlib import Path

from temporalio import activity

# Names the worker MUST register. UI/tests use this to detect a stale worker process.
REQUIRED_ACTIVITY_NAMES = (
    "create_run_activity",
    "clarify_activity",
    "rlm_design_activity",
    "host_finalize_activity",
    "run_pipeline_activity",  # back-compat full pipeline
    "export_finalize_activity",
    "ingest_activity",
)


def _ensure_path():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    return root


def _write_failure_artifacts(rid: str, prompt: str, error: str, result: dict = None) -> dict:
    """Best-effort: promote checkpoint, collect renders, write review package. Never raises."""
    out = {"review_key": None, "export_files": [], "salvaged": False, "log_file": None}
    root = _ensure_path()
    try:
        import orchestrator
        # Promote any banked checkpoint (geometry kernel wrote FORGECAD_CHECKPOINT_FILE)
        ckpt = os.environ.get("FORGECAD_CHECKPOINT_FILE")
        promoted = None
        if ckpt and os.path.exists(ckpt):
            try:
                promoted = orchestrator._promote_best_candidate(ckpt)
                out["salvaged"] = bool(promoted)
            except Exception as e:
                out["promote_error"] = str(e)
        # List exports for this run
        exp = Path(root) / "exports" / rid
        if exp.is_dir():
            out["export_files"] = sorted(p.name for p in exp.iterdir() if p.is_file())[:40]
        # Log path from result or content match
        if isinstance(result, dict) and result.get("log_file"):
            out["log_file"] = result.get("log_file")
        elif isinstance(result, dict) and result.get("result") and isinstance(result["result"], dict):
            out["log_file"] = result["result"].get("log_file")
        # Review package always (renders from this run folder only)
        try:
            import review_store
            rend = []
            rdir = Path(root) / "renders" / rid
            if rdir.is_dir():
                rend = [str(p) for p in sorted(rdir.glob("*.png"),
                                               key=lambda p: p.stat().st_mtime, reverse=True)[:24]]
            if isinstance(result, dict):
                rr = result.get("render") or (result.get("result") or {}).get("render")
                if rr:
                    rend = [str(rr)] + [x for x in rend if x != str(rr)]
            exports = []
            if exp.is_dir():
                exports = [str(p) for p in exp.iterdir() if p.is_file()]
            bare = rid.replace("forgecad-ui-", "") if rid.startswith("forgecad-ui-") else rid
            pkg = review_store.build_package_from_run(
                run_key=f"ui-{bare}",
                prompt=prompt or rid,
                title=(result or {}).get("title") if isinstance(result, dict) else None,
                geometry_status="FAIL",
                geometry_checks=[],
                fidelity_status=None,
                trust_tier="needs_review",
                render_paths=rend,
                export_paths=exports,
                log_file=out.get("log_file"),
                verdict=None,
                extra={"error": error, "salvaged": out["salvaged"]},
            )
            out["review_key"] = (pkg or {}).get("run_key")
        except Exception as e:
            out["review_error"] = str(e)
    except Exception as e:
        out["artifact_error"] = str(e)
    return out


@activity.defn
def create_run_activity(request: dict) -> dict:
    """Allocate run identity + artifact dirs. Coarse stage 1."""
    root = _ensure_path()
    rid = activity.info().workflow_id
    prompt = (request or {}).get("prompt") or ""
    for sub in ("exports", "renders", "logs"):
        os.makedirs(os.path.join(root, sub, rid) if sub != "logs" else os.path.join(root, sub),
                    exist_ok=True)
    # exports/renders per-run folders used by orchestrator via FORGECAD_RUN_LABEL
    os.makedirs(os.path.join(root, "exports", rid), exist_ok=True)
    os.makedirs(os.path.join(root, "renders", rid), exist_ok=True)
    try:
        from temporal_harness import tracer
        tracer.emit(rid, "pipeline_phase", detail={"phase": "create_run", "prompt": prompt[:200]})
    except Exception:
        pass
    return {"run_id": rid, "prompt": prompt, "ok": True}


@activity.defn
def clarify_activity(prompt: str) -> list:
    """Run the dedicated clarifier pass. Returns [{question, answer}] (possibly empty)."""
    _ensure_path()
    import orchestrator
    config, llm_kwargs, flags = orchestrator.load_run_config()
    try:
        return orchestrator.gather_clarifications(prompt, config, llm_kwargs, flags) or []
    except Exception as e:
        activity.logger.warning(f"clarify failed, proceeding with no clarifications: {e}")
        return []


def _start_heartbeat_thread(rid: str, stop: threading.Event, interval_s: float = 8.0):
    """Background heartbeats that KEEP the Temporal activity context.

    MUST use contextvars.copy_context().run — plain Thread() loses activity context and
    every heartbeat fails with RuntimeError → server Heartbeat timeout after N minutes
    while RLM is still healthy (root cause of recurring WorkflowFailureError).
    """
    hb_ok = {"n": 0}
    hb_errors = []

    def _heartbeat_loop():
        consecutive_fail = 0
        while not stop.is_set():
            try:
                last = {}
                try:
                    from temporal_harness import tracer
                    last = tracer.last_event(rid) or {}
                except Exception:
                    pass
                activity.heartbeat({
                    "run_id": rid,
                    "tool": last.get("tool") or last.get("event_type"),
                    "event_type": last.get("event_type"),
                    "verdict": last.get("verdict"),
                    "failing_checks": last.get("failing_checks"),
                    "ts": last.get("ts") or time.time(),
                    "hb_ok_count": hb_ok["n"] + 1,
                })
                hb_ok["n"] += 1
                consecutive_fail = 0
                if hb_ok["n"] == 1:
                    activity.logger.info(
                        f"[forgecad-hb] first heartbeat OK for {rid} (context-aware thread)")
            except Exception as e:
                name = type(e).__name__
                msg = f"{name}: {e}"
                hb_errors.append(msg)
                consecutive_fail += 1
                # Log first failure and every 5th thereafter — never silent forever
                if consecutive_fail == 1 or consecutive_fail % 5 == 0:
                    try:
                        activity.logger.warning(
                            f"[forgecad-hb] heartbeat failed ({consecutive_fail}x) for {rid}: {msg}")
                    except Exception:
                        print(f"[forgecad-hb] heartbeat failed ({consecutive_fail}x) "
                              f"for {rid}: {msg}", file=sys.stderr, flush=True)
                # Terminal activity errors: stop looping
                if any(x in name for x in ("Cancel", "Complete", "Rejected", "NotFound")):
                    break
                if "Not in activity context" in str(e):
                    # Programming error — will never recover without copy_context
                    print(
                        "[forgecad-hb] FATAL: Not in activity context — heartbeats cannot work. "
                        "Thread must be started with contextvars.copy_context().run(...).",
                        file=sys.stderr, flush=True,
                    )
                    break
            if stop.wait(interval_s):
                break
        return hb_ok["n"], list(hb_errors)

    # Capture activity contextvars from the activity thread BEFORE spawning
    ctx = contextvars.copy_context()
    hb = threading.Thread(
        target=ctx.run,
        args=(_heartbeat_loop,),
        name="forgecad-hb",
        daemon=True,
    )
    hb.start()
    return hb, hb_ok, hb_errors


def _run_long_activity(rid: str, prompt: str, phase: str, fn):
    """Shared wrapper: main-thread + context-aware HB thread around a long callable."""
    from temporal_harness import tracer

    tracer.emit(rid, "pipeline_phase", detail={"phase": f"{phase}_start"})
    try:
        activity.heartbeat({"run_id": rid, "phase": f"{phase}_start", "ts": time.time()})
    except Exception as e:
        msg = str(e)
        print(f"[forgecad-hb] initial main-thread heartbeat failed: {e}",
              file=sys.stderr, flush=True)
        if "Not in activity context" in msg:
            raise RuntimeError(
                "FATAL: activity heartbeat has no context — worker is misconfigured. "
                "Restart worker with current code."
            ) from e

    stop = threading.Event()
    hb, hb_ok, hb_errors = _start_heartbeat_thread(rid, stop, interval_s=8.0)
    try:
        result = fn()
        try:
            activity.heartbeat({
                "run_id": rid, "phase": f"{phase}_done",
                "ok": bool(isinstance(result, dict) and result.get("ok", True)),
                "hb_ok_count": hb_ok.get("n"),
                "ts": time.time(),
            })
        except Exception:
            pass
        tracer.emit(rid, "pipeline_phase",
                    detail={"phase": f"{phase}_ok", "hb_ok_count": hb_ok.get("n")},
                    verdict="PASS" if (isinstance(result, dict) and result.get("ok", True)) else None)
        if isinstance(result, dict):
            result = {**result, "hb_ok_count": hb_ok.get("n")}
        return result
    except Exception:
        raise
    finally:
        stop.set()
        try:
            hb.join(timeout=2.0)
        except Exception:
            pass
        if hb_ok.get("n", 0) == 0:
            print(
                f"[forgecad-hb] WARNING: zero successful heartbeats for {rid} phase={phase}. "
                f"errors={hb_errors[:3]!r}. Temporal will kill long runs.",
                file=sys.stderr, flush=True,
            )


@activity.defn
def rlm_design_activity(prompt: str, qa: list, reference_image_path: str = None) -> dict:
    """Coarse stage: RLM design loop only. Persists pipeline state for host_finalize.

    Heartbeats carry last tracer tool/verdict. Geometry slot may queue this activity
    (FORGECAD_GEOMETRY_PARALLELISM) while still heartbeating (phase=queued_for_geometry).
    """
    root = _ensure_path()
    import orchestrator
    from temporal_harness import tracer

    rid = activity.info().workflow_id
    os.environ["FORGECAD_RUN_LABEL"] = rid
    os.environ["FORGECAD_RUN_ID"] = rid
    if not os.environ.get("FORGECAD_USER_ID"):
        os.environ["FORGECAD_USER_ID"] = os.environ.get("FORGECAD_USER", "default")

    def _hb(detail):
        try:
            activity.heartbeat(detail)
        except Exception:
            pass

    def _work():
        # geometry_slot is inside run_rlm_design; pass heartbeat via env side-channel is hard —
        # slot already heartbeats only when caller wraps. We rely on HB thread during wait
        # because acquire polls 0.5s and run may block before RLM starts. Emit phase first.
        tracer.emit(rid, "pipeline_phase", detail={"phase": "rlm_design"})
        return orchestrator.run_rlm_design(
            prompt, qa or [], reference_image_path=reference_image_path, run_label=rid,
        )

    try:
        result = _run_long_activity(rid, prompt, "rlm_design", _work)
        if isinstance(result, dict) and result.get("ok"):
            return result
        return result if isinstance(result, dict) else {"ok": True, "result": result}
    except orchestrator.PipelineError as e:
        err = f"PipelineError: {e}"
        tracer.emit(rid, "pipeline_phase", detail={"phase": "rlm_design_fail", "error": str(e)})
        arts = _write_failure_artifacts(
            rid, prompt, err, result={"log_file": getattr(e, "log_file", None)})
        return {"ok": False, "error": err, "artifacts": arts,
                "checkpoint_path": os.environ.get("FORGECAD_CHECKPOINT_FILE")}
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        tracer.emit(rid, "pipeline_phase", detail={"phase": "rlm_design_error", "error": err})
        arts = _write_failure_artifacts(rid, prompt, err)
        return {"ok": False, "error": err, "artifacts": arts}


@activity.defn
def host_finalize_activity(run_id: str, rlm_result: dict = None) -> dict:
    """Coarse stage: token gate + authoritative build/verify + render/export.

    Retriable — rebuilds from saved pipeline state (plan + HMAC secret on host disk).
    """
    root = _ensure_path()
    import orchestrator
    from temporal_harness import tracer

    rid = run_id or activity.info().workflow_id
    os.environ["FORGECAD_RUN_LABEL"] = rid
    os.environ["FORGECAD_RUN_ID"] = rid

    def _work():
        tracer.emit(rid, "pipeline_phase", detail={"phase": "host_finalize"})
        try:
            st = orchestrator.load_pipeline_state(rid)
        except Exception as e:
            # Fall back to in-memory fields from rlm_result if state file missing
            if isinstance(rlm_result, dict) and rlm_result.get("state_path"):
                import json
                from pathlib import Path
                p = Path(rlm_result["state_path"])
                if p.exists():
                    st = json.loads(p.read_text(encoding="utf-8"))
                else:
                    raise FileNotFoundError(f"pipeline state missing for {rid}: {e}") from e
            else:
                raise
        return orchestrator.host_finalize(rid, st)

    try:
        result = _run_long_activity(rid, rid, "host_finalize", _work)
        if isinstance(result, dict):
            return {"ok": bool(result.get("ok")), "result": result, **{k: v for k, v in result.items() if k != "ok"}}
        return {"ok": True, "result": result}
    except orchestrator.PipelineError as e:
        err = f"PipelineError: {e}"
        tracer.emit(rid, "pipeline_phase", detail={"phase": "host_finalize_fail", "error": str(e)})
        arts = _write_failure_artifacts(
            rid, "", err, result={"log_file": getattr(e, "log_file", None)})
        return {"ok": False, "error": err, "artifacts": arts}
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        tracer.emit(rid, "pipeline_phase", detail={"phase": "host_finalize_error", "error": err})
        arts = _write_failure_artifacts(rid, "", err)
        return {"ok": False, "error": err, "artifacts": arts}


@activity.defn
def run_pipeline_activity(prompt: str, qa: list, reference_image_path: str = None) -> dict:
    """Full RLM + host pipeline (back-compat). Prefer rlm_design + host_finalize stages.

    On failure: write review + attempt checkpoint salvage so exports/ is not left empty forever.
    """
    root = _ensure_path()
    import orchestrator
    from temporal_harness import tracer

    rid = activity.info().workflow_id
    os.environ["FORGECAD_RUN_LABEL"] = rid
    os.environ["FORGECAD_RUN_ID"] = rid
    if not os.environ.get("FORGECAD_USER_ID"):
        os.environ["FORGECAD_USER_ID"] = os.environ.get("FORGECAD_USER", "default")

    def _work():
        return orchestrator.run_pipeline(
            prompt, qa or [], reference_image_path=reference_image_path, run_label=rid,
        )

    try:
        result = _run_long_activity(rid, prompt, "pipeline", _work)
        return {
            "ok": True,
            "result": result if isinstance(result, dict) else {"ok": True},
            "hb_ok_count": (result or {}).get("hb_ok_count") if isinstance(result, dict) else None,
        }
    except orchestrator.PipelineError as e:
        err = f"PipelineError: {e}"
        tracer.emit(rid, "pipeline_phase", detail={"phase": "rlm_pipeline_fail", "error": str(e)})
        arts = _write_failure_artifacts(
            rid, prompt, err,
            result={"log_file": getattr(e, "log_file", None)})
        return {"ok": False, "error": err, "artifacts": arts}
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        tracer.emit(rid, "pipeline_phase",
                    detail={"phase": "rlm_pipeline_error", "error": err})
        arts = _write_failure_artifacts(rid, prompt, err)
        return {"ok": False, "error": err, "artifacts": arts}


# Alias for newer naming in docs / workflows that prefer rlm_*
rlm_pipeline_activity = run_pipeline_activity


@activity.defn
def export_finalize_activity(build: dict) -> dict:
    """Summarize exports/handoff after pipeline (coarse stage).

    Even on build.ok=False, re-attempt salvage/review so a timed-out pipeline still leaves
    something under exports/ or an explicit review package.
    """
    root = _ensure_path()
    rid = activity.info().workflow_id
    exp = os.path.join(root, "exports", rid)
    files = []
    if os.path.isdir(exp):
        files = sorted(os.listdir(exp))[:40]
    ok = bool((build or {}).get("ok"))
    arts = (build or {}).get("artifacts") or {}
    if not ok and not files:
        # Second chance salvage if pipeline activity returned without artifacts
        try:
            prompt = ""
            arts = _write_failure_artifacts(
                rid, prompt, (build or {}).get("error") or "build failed",
                result=(build or {}).get("result"))
            if os.path.isdir(exp):
                files = sorted(os.listdir(exp))[:40]
        except Exception:
            pass
    try:
        from temporal_harness import tracer
        tracer.emit(rid, "pipeline_phase",
                    detail={"phase": "export_finalize", "files": files, "ok": ok,
                            "artifacts": arts})
    except Exception:
        pass
    return {
        "ok": ok,
        "export_dir": exp,
        "files": files,
        "error": None if ok else (build or {}).get("error"),
        "artifacts": arts,
        "empty_exports": not bool(files),
        "note": (
            None if files else
            "No STL/STEP yet — exports appear only after PASS or successful best-effort salvage. "
            "Live trace is in logs/ + renders/<run_id>/."
        ),
    }


@activity.defn
def ingest_activity(run_id_hint: str = None) -> dict:
    """Fold artifacts into the SQLite trace store. Fail-open."""
    _ensure_path()
    try:
        from temporal_harness import ingest, analytics, trace_store
        n = ingest.ingest_all()
        conn = trace_store.connect()
        return {"ingested_runs": n, "summary": analytics.summary(conn)}
    except Exception as e:
        return {"ingested_runs": 0, "error": f"{type(e).__name__}: {e}"}
