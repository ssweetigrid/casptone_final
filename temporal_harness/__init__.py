"""
temporal_harness — a modular, NON-INVASIVE durability + observability layer for ForgeCAD.

Two layers (per docs/AI_Harness_ForgeCAD_Magazine.html):
  1. Temporal (workflows.py/worker.py/run.py) — DURABLE orchestration across COARSE run stages
     (Clarify -> Build/Verify -> Ingest). Needs `temporalio` + a local dev server. OFF by default.
  2. Trace/evidence store (trace_store.py/ingest.py/analytics.py/tracer.py) — the fine-grained
     learning data: every run + every build/verify event, mined from the existing logs/ + sessions/
     + exports/ (zero engine changes), queried for "is the system getting smarter over time".

IMPORTANT: importing this package must NOT import `temporalio`. The offline layer (trace_store,
ingest, analytics, tracer) works with no temporalio installed and no LLM/Deno. Only the Temporal
modules import temporalio, lazily, and only when you opt in (FORGECAD_TEMPORAL / running the worker).
"""

# Submodules are imported on demand (e.g. `from temporal_harness import trace_store`). We do NOT
# eagerly import them here so that `python -m temporal_harness.<mod>` runs cleanly and so importing
# the package never pulls anything heavy. The offline modules (trace_store/ingest/analytics/tracer)
# are dependency-light; the Temporal modules (workflows/worker/activities/run) import temporalio
# lazily and only when you run the worker.
__all__ = ["trace_store", "ingest", "analytics", "tracer"]
