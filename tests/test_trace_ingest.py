"""
Offline, self-contained test for the ingester. Builds a tiny synthetic logs/ + sessions/ + exports/
tree in a temp dir (mirroring ForgeCAD's real artifact formats) and asserts the ingester
reconstructs correct per-run records: an ACCEPTED impeller (with twisted_loft extracted), a
BEST-EFFORT run, captured build/verify events with verdicts, and a run with NO surviving session
bucketed as UNKNOWN (not failed). Deterministic — no temporalio/LLM, no dependence on shared state.
"""
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from temporal_harness import trace_store as ts, ingest, analytics  # noqa: E402


def _epoch(iso):
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _prim(p):
    d = {"primitive_type": p}
    if p == "custom":
        d["parameters"] = {"code_sketch": "import cadquery as cq\nresult = cq.Workplane('XY').box(8,8,8)"}
    return d


def _log_lines(run_id, base_iso, prompt, title, prims, verdicts):
    """Build JSONL lines mirroring the real geometry_planning log shape."""
    t0 = dt.datetime.fromisoformat(base_iso.replace("Z", "+00:00"))
    lines = []
    # step 0: task instructions carry the prompt + (optionally) a reference brief marker
    lines.append(json.dumps({
        "time": base_iso, "run_id": run_id, "step": 0, "event_type": "execution_result",
        "code": "print(context['task_instructions'])",
        "output": f"The user wants to design: '{prompt}'. ... REFERENCE FORM BRIEF ...",
        "usage": {"prompt_tokens": 2000, "completion_tokens": 50}}))
    # build/verify events
    for i, v in enumerate(verdicts, 1):
        tok = '"verification_token": "abcdef0123456789abcdef"' if v == "PASS" else '"verification_token": ""'
        checks = ('"name": "no_self_intersections", "passed": false'
                  if v == "FAIL" else '"name": "no_self_intersections", "passed": true')
        out = ('{ "stage": "verify", "verdict": "%s", "report": {"checks": [{%s}]}, %s, '
               '"trust_tier": "needs_review" }' % (v, checks, tok))
        evt = t0 + dt.timedelta(seconds=30 * i)
        ti = evt.isoformat().replace("+00:00", "Z")
        ep = evt.timestamp()
        lines.append(json.dumps({
            "time": ti, "run_id": run_id, "step": i, "event_type": "execution_result",
            "code": "build_res = await build_verify(P)", "output": out,
            "timestamps": {"llm_call_start": ep, "llm_call_end": ep + 1.2,
                           "execution_start": ep + 1.2, "execution_end": ep + 3.4},
            "usage": {"prompt_tokens": 5000, "completion_tokens": 200}}))
    # final_result with the plan (title + primitives)
    tf = (t0 + dt.timedelta(seconds=30 * (len(verdicts) + 1))).isoformat().replace("+00:00", "Z")
    plan = {"title": title, "assembly_kind": "single_solid",
            "primitives_sequence": [_prim(p) for p in prims]}
    lines.append(json.dumps({"time": tf, "run_id": run_id, "event_type": "final_result",
                             "result": plan}))
    return "\n".join(lines), _epoch(tf)


def _write_session(sessions_dir, label, saved_at, title, prims):
    rec = {"id": "h" + label[:6], "label": label, "saved_at": saved_at,
           "plan": {"title": title, "assembly_kind": "single_solid",
                    "primitives_sequence": [_prim(p) for p in prims]}}
    (sessions_dir / f"{label}__{rec['id']}.json").write_text(json.dumps(rec), encoding="utf-8")


def test_ingest_synthetic():
    ws = Path(tempfile.mkdtemp())
    logs, sess, exp = ws / "logs", ws / "sessions", ws / "exports"
    for d in (logs, sess, exp):
        d.mkdir(parents=True)
    db = str(ws / "traces.db")

    # Run A: accepted impeller (FAIL then PASS) -> a non-besteffort session saved in-window.
    # Give it a CUSTOM step with a code_sketch so we can assert cadquery_code capture.
    a_text, a_end = _log_lines("runA", "2026-06-27T21:51:00Z", "a centrifugal impeller",
                               "Centrifugal Compressor Impeller",
                               ["revolved_profile", "twisted_loft", "custom"], ["FAIL", "PASS"])
    (logs / "geometry_planning_2026-06-27T21-51-00-000Z.jsonl").write_text(a_text, encoding="utf-8")
    _write_session(sess, "Centrifugal_Compressor_Impeller", a_end + 10,
                   "Centrifugal Compressor Impeller", ["revolved_profile", "twisted_loft", "custom"])

    # Run B: best-effort -> a besteffort_ session saved in-window
    b_text, b_end = _log_lines("runB", "2026-06-27T12:34:00Z", "a soup spoon",
                               "Elegant Soup Spoon", ["lofted_sections"], ["FAIL", "PASS"])
    (logs / "geometry_planning_2026-06-27T12-34-00-000Z.jsonl").write_text(b_text, encoding="utf-8")
    _write_session(sess, "besteffort_Elegant_Soup_Spoon", b_end + 10, "Elegant Soup Spoon",
                   ["lofted_sections"])

    # Write synthetic exports to verify subfolder and flat resolution
    safeA = "Centrifugal_Compressor_Impeller"
    expA = exp / safeA
    expA.mkdir(parents=True, exist_ok=True)
    (expA / f"output_{safeA}.stl").write_text("subfolder stl")

    safeB = "Elegant_Soup_Spoon"
    (exp / f"besteffort_{safeB}.stl").write_text("flat stl")

    # Run C: no surviving session -> UNKNOWN (honest, not failed)
    c_text, _ = _log_lines("runC", "2026-06-25T05:10:00Z", "an old chair", "Old Chair",
                           ["box"], ["FAIL"])
    (logs / "geometry_planning_2026-06-25T05-10-00-000Z.jsonl").write_text(c_text, encoding="utf-8")

    n = ingest.ingest_all(db_path=db, logs_dir=str(logs), sessions_dir=str(sess), exports_dir=str(exp))
    assert n == 3, n
    conn = ts.connect(db)
    runs = {r["run_id"]: r for r in ts.all_runs(conn)}
    assert runs["runA"]["outcome"] == "accepted", runs["runA"]
    assert "twisted_loft" in runs["runA"]["primitives_used"], runs["runA"]
    assert runs["runA"]["num_build_iterations"] == 2, runs["runA"]
    # plan + cadquery code captured in detail
    assert isinstance(runs["runA"]["plan_json"], dict) and \
        runs["runA"]["plan_json"].get("primitives_sequence"), runs["runA"]["plan_json"]
    # cadquery_code is now the WHOLE-design script (header import present)
    assert "import cadquery as cq" in (runs["runA"]["cadquery_code"] or ""), runs["runA"]["cadquery_code"]
    # per-step RLM trace captured: steps populated, tools parsed, latency computed
    stepsA = ts.steps_for(conn, "runA")
    assert stepsA, "no steps captured for runA"
    all_tools = [t for s in stepsA for t in (s.get("tools") or [])]
    assert "geometry_kernel.build_verify_render" in all_tools, all_tools
    build_steps = [s for s in stepsA if "geometry_kernel.build_verify_render" in (s.get("tools") or [])]
    assert build_steps and build_steps[0]["llm_ms"] is not None \
        and build_steps[0]["exec_ms"] is not None, build_steps
    assert any(s.get("verdict") == "PASS" for s in stepsA), stepsA
    # token string captured (proof) + handoff_json column exists (null OK without an exports file)
    assert runs["runA"].get("verification_token") == "abcdef0123456789abcdef", runs["runA"]
    assert "handoff_json" in runs["runA"], "handoff_json column missing"
    
    assert any("Centrifugal_Compressor_Impeller" in p and "output_Centrifugal_Compressor_Impeller.stl" in p for p in runs["runA"]["export_paths"]), runs["runA"]["export_paths"]
    assert any("besteffort_Elegant_Soup_Spoon.stl" in p for p in runs["runB"]["export_paths"]), runs["runB"]["export_paths"]

    assert runs["runB"]["outcome"] == "besteffort", runs["runB"]
    assert runs["runC"]["outcome"] == "unknown", runs["runC"]
    assert runs["runA"]["prompt"] == "a centrifugal impeller", runs["runA"]
    assert runs["runA"]["had_reference"] == 1, runs["runA"]
    # build/verify events captured with verdicts + failing checks
    evs = ts.events_for(conn, "runA")
    assert [e["verdict"] for e in evs] == ["FAIL", "PASS"], evs
    assert evs[0]["failing_checks"] == ["no_self_intersections"], evs[0]
    assert evs[1]["token_minted"] == 1, evs[1]
    s = analytics.summary(conn)
    assert s["accepted"] == 1 and s["besteffort"] == 1 and s["unknown"] == 1, s
    assert s["accepted_rate"] == round(1 / 2, 3), s        # 1 accepted of 2 assessable
    assert isinstance(analytics.render_report(conn), str)
    print("PASS ingest (synthetic): accepted+besteffort+unknown, twisted_loft extracted, events captured")

    import shutil
    shutil.rmtree(ws, ignore_errors=True)


def test_ingest_real_logs_informational():
    """Best-effort pass over the REAL logs if present — informational only (other tests may have
    cleaned sessions/, so we don't assert outcomes here)."""
    logs = ROOT / "logs"
    if not logs.exists() or not list(logs.glob("geometry_planning_*.jsonl")):
        print("SKIP real-log ingest: no logs present")
        return
    db = tempfile.mktemp(suffix=".db")
    try:
        n = ingest.ingest_all(db_path=db, logs_dir=str(logs),
                              sessions_dir=str(ROOT / "sessions"), exports_dir=str(ROOT / "exports"))
        conn = ts.connect(db)
        assert n >= 1 and isinstance(analytics.render_report(conn), str)
        print(f"PASS real-log ingest (informational): {n} runs; summary={analytics.summary(conn)}")
    finally:
        try:
            os.path.exists(db) and os.remove(db)
        except Exception:
            pass


if __name__ == "__main__":
    test_ingest_synthetic()
    test_ingest_real_logs_informational()
    print("\nALL ingest tests passed.")
