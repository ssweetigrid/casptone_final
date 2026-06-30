# temporal_harness — durable orchestration + a learning trace store for ForgeCAD

A **self-contained, non-invasive** layer that wraps ForgeCAD. It changes **no** existing file: the
plain `python orchestrator.py` path is untouched, and the offline test suite needs **no** Temporal
dependency. Turn it on only when you want it.

## The two layers (and why they're separate)

The problem statement (`docs/AI_Harness_ForgeCAD_Magazine.html`) is explicit that Temporal should
record **coarse workflow stages, not every primitive call** — otherwise the event history explodes
and orchestration gets confused with geometry execution. So we split responsibilities:

1. **Temporal (durable orchestration spine)** — `workflows.py` / `activities.py` / `worker.py` /
   `run.py`. Records ~3 **coarse stages** per run: `Clarify → Build/Verify/Export → Ingest`. Gives
   you durable recovery (a worker crash mid-run resumes), automatic retries, and a complete audit
   trail of every run in the Temporal Web UI. Needs `temporalio` + a local dev server. **OFF by default.**

2. **Trace / evidence store (the learning data)** — `trace_store.py` (SQLite) + `ingest.py` +
   `analytics.py` + `tracer.py`. The fine-grained record: every run + every build/verify event
   (verdict, failing checks, fidelity, token, primitives used, token spend). It is mined from
   ForgeCAD's existing `logs/` + `sessions/` + `exports/` with **zero engine changes**, and is the
   substrate for the "trace flywheel" — seeing where the system loses and whether it improves over
   time. Pure stdlib `sqlite3`; works with **no temporalio installed**.

## Quick start — the offline trace/analytics layer (no Temporal needed)

```bash
PYTHONPATH=. .venv/bin/python -m temporal_harness.ingest      # mine logs/sessions/exports -> SQLite
PYTHONPATH=. .venv/bin/python -m temporal_harness.analytics   # print the harness dashboard
```

You'll see accepted vs best-effort, certified vs needs_review, the **top failing checks** (where the
system loses), avg build iterations, token spend, and the accepted-rate **trend by day and object
type**. (Runs whose `sessions/` artifact was cleaned over time are honestly bucketed `unknown`, not
counted as failures.)

## Quick start — the durable Temporal layer (opt-in)

```bash
# 1. install the extra dependency (kept out of the core requirements)
pip install -r temporal_harness/requirements.txt

# 2. start a local Temporal dev server (Web UI: http://localhost:8233)
temporal server start-dev

# 3. run a worker (hosts the workflow + activities; needs your model creds + venv)
PYTHONPATH=. RLM_MODEL_API_KEY=... .venv/bin/python -m temporal_harness.worker

# 4. submit a durable run (watch it live in the Web UI)
PYTHONPATH=. .venv/bin/python -m temporal_harness.run "design a centrifugal compressor impeller"
# optional reference image:
FORGECAD_REFERENCE_IMAGE=/path/ref.png PYTHONPATH=. .venv/bin/python -m temporal_harness.run "design a chair"
```

Env knobs: `TEMPORAL_ADDRESS` (default `localhost:7233`), `TEMPORAL_NAMESPACE` (`default`),
`TEMPORAL_TASK_QUEUE` (`forgecad`), `FORGECAD_TRACE_DB` (trace SQLite path),
`FORGECAD_COST_IN_PER_MTOK` / `FORGECAD_COST_OUT_PER_MTOK` (optional cost rates).

## How to extend it (the modular seams)

- **Add a new durable stage:** write one `@activity.defn` in `activities.py` and add one
  `workflow.execute_activity(...)` line in `workflows.py`. Nothing else changes.
- **Track new data from anywhere:** either it's already in the logs (the ingester will pick it up),
  or call the fail-open emitter — `from temporal_harness import tracer; tracer.emit(run_id, "my_event", ...)`.
  No edits to the orchestrator/kernel required.

## Not included yet (deliberately)
- **Human-approval gate** — there's no human handoff yet, so no durable approval wait.
- **Live-replay regression** (re-running a curated prompt set on new models) — deferred until a
  prompt set + budget exist; the analytics layer here is its prerequisite.
