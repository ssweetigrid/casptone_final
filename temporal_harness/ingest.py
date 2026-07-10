"""
ingest.py — fold ForgeCAD's existing artifacts (logs/ + sessions/ + exports/) into the trace store.

ZERO engine changes: ForgeCAD already writes everything we need — the agent's JSONL log (every
build/verify verdict, the checks, fidelity, the token, per-step token usage) plus the saved
session (the FINAL plan) and the exports. This reconstructs a structured per-run record + the
fine-grained build/verify events from those, so the analytics/flywheel layer has data to learn from
without touching the pipeline.

Tolerant by design: agent log outputs are frequently truncated ("[TRUNCATED: Last 1500 chars
shown]"), so we json.loads each LINE (always valid) and regex the string fields for what survives.
"""

import datetime as _dt
import json
import os
import re
from pathlib import Path

from . import trace_store

_ROOT = Path(__file__).resolve().parent.parent

# Cost via billing.pricing table (config/pricing.yaml) or FORGECAD_COST_*_PER_MTOK env.

_PROMPT_RE = re.compile(r"(?:user wants to design|[Dd]esign request)\s*:\s*'([^']+)'")
_VERDICT_RE = re.compile(r'"verdict"\s*:\s*"(PASS|FAIL)"')
_FAILCHECK_RE = re.compile(r'"name"\s*:\s*"([a-z_]+)"\s*,\s*"passed"\s*:\s*false')
_FIDELITY_RE = re.compile(r'"status"\s*:\s*"(pass|reject|unavailable)"')
_TOKEN_RE = re.compile(r'"verification_token"\s*:\s*"([0-9a-f]{16,})"')
_PNG_RE = re.compile(r'"png_path"\s*:\s*"([^"]+\.png)"')

# Extract MCP tool calls the agent makes from the code it ran.
_CALL_RE = re.compile(r"(?:mcp_call|call)\(\s*['\"](\w+)['\"]\s*,\s*['\"](\w+)['\"]")
_BUILDVERIFY_RE = re.compile(r"\bbuild_verify\s*\(")
_VALIDATE_RE = re.compile(r"\bvalidate\s*\(")


def _parse_tool_calls(code: str) -> list:
    """Return an ordered list of 'server.tool' strings the agent invoked in this step's code."""
    tools = []
    if not code:
        return tools
    for srv, tool in _CALL_RE.findall(code):
        if (srv, tool) == ("server", "tool"):
            continue  # the literal placeholder in the agent's `call(server, tool, ...)` helper/examples
        tools.append(f"{srv}.{tool}")
    for _ in _BUILDVERIFY_RE.findall(code):
        tools.append("geometry_kernel.build_verify_render")
    for _ in _VALIDATE_RE.findall(code):
        tools.append("host_tools.validate_plan")
    return tools


def _ts_ms(timestamps: dict, a: str, b: str):
    """Milliseconds between two timestamp fields (numeric epoch or ISO). None if unavailable."""
    if not isinstance(timestamps, dict):
        return None
    va, vb = timestamps.get(a), timestamps.get(b)

    def _num(v):
        if isinstance(v, (int, float)):
            return float(v)
        return _iso_to_epoch(v) if isinstance(v, str) else None

    na, nb = _num(va), _num(vb)
    if na is None or nb is None:
        return None
    try:
        return round((nb - na) * 1000.0, 1)
    except Exception:
        return None


def _safe_label(label: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in (label or "plan"))[:60]


def _iso_to_epoch(s: str):
    try:
        return _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _load_sessions(sessions_dir):
    """Return [{label, saved_at, title, plan, besteffort}] for time-correlation of outcomes."""
    out = []
    d = Path(sessions_dir)
    if not d.exists():
        return out
    for p in d.glob("*.json"):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        label = rec.get("label") or p.stem
        out.append({"label": label, "saved_at": rec.get("saved_at"),
                    "title": (rec.get("plan") or {}).get("title"),
                    "plan": rec.get("plan") or {},
                    "besteffort": str(label).startswith("besteffort_")})
    return out


def _match_outcome(start_ep, end_ep, sessions, exports_dir):
    """A run's outcome from the session saved closest after it (besteffort_ prefix => best-effort)."""
    if start_ep is None or end_ep is None:
        return "unknown", None
    lo, hi = start_ep - 120, end_ep + 600
    cand = [s for s in sessions if isinstance(s.get("saved_at"), (int, float))
            and lo <= s["saved_at"] <= hi]
    if not cand:
        # No surviving session artifact in this run's time window -> outcome not retained.
        # (Old runs' session files get overwritten/cleaned, so we genuinely cannot assess them;
        # 'unknown' is honest, whereas calling them 'failed' would undersell the system.)
        return "unknown", None
    # closest to run end
    best = min(cand, key=lambda s: abs(s["saved_at"] - end_ep))
    return ("besteffort" if best["besteffort"] else "accepted"), best


def ingest_log_file(conn, jsonl_path, sessions_dir="sessions", exports_dir="exports") -> str:
    """Parse one geometry_planning_*.jsonl into a run row + events. Returns the run_id (or None)."""
    p = Path(jsonl_path)
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except Exception:
        return None

    run_id = None
    prompt = None
    title = None
    assembly_kind = None
    primitives_used = []
    had_reference = 0
    times = []
    prompt_tokens = completion_tokens = cached_tokens = reasoning_tokens = 0
    build_events = []  # (step, verdict, failing_checks, fidelity_status, token_minted)
    step_records = []  # per-step RLM trace (code/output/tools/tokens/latency)
    token_str = None   # the verification token string (proof), captured from a PASS build event
    final_plan = None
    provider_cost = 0.0

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        run_id = run_id or o.get("run_id")
        if o.get("time"):
            ep = _iso_to_epoch(o["time"])
            if ep is not None:
                times.append(ep)
        u = o.get("usage") or {}
        prompt_tokens += int(u.get("prompt_tokens") or 0)
        completion_tokens += int(u.get("completion_tokens") or 0)
        cached_tokens += int(u.get("cached_tokens") or 0)
        reasoning_tokens += int(u.get("reasoning_tokens") or 0)
        if u.get("cost") is not None:
            try:
                provider_cost += float(u.get("cost") or 0)
            except Exception:
                pass

        code = o.get("code") or ""
        output = o.get("output") or ""
        blob = f"{code}\n{output}"

        if prompt is None:
            m = _PROMPT_RE.search(blob)
            if m:
                prompt = m.group(1).strip()
        if not had_reference and ("REFERENCE FORM BRIEF" in blob or "FORGECAD_REFERENCE_IMAGE" in blob
                                  or "design-reviewed against this reference" in blob):
            had_reference = 1

        # A build/verify event surfaces a verdict in its output.
        if o.get("event_type") == "execution_result" and _VERDICT_RE.search(output):
            verdict = _VERDICT_RE.search(output).group(1)
            failing = sorted(set(_FAILCHECK_RE.findall(output)))
            fm = _FIDELITY_RE.search(output)
            fidelity_status = fm.group(1) if fm else None
            tok = bool(_TOKEN_RE.search(output)) or ("TOKEN ISSUED" in output)
            _tm = _TOKEN_RE.search(output)
            if _tm:
                token_str = _tm.group(1)
            pm = _PNG_RE.search(output)
            build_events.append({
                "run_id": run_id, "step": o.get("step"), "event_type": "build_verify",
                "verdict": verdict, "failing_checks": failing,
                "fidelity_status": fidelity_status, "token_minted": int(tok),
                "png": pm.group(1) if pm else None,
                "detail": (output[-300:] if output else None),
            })

        if o.get("event_type") == "final_result":
            res = o.get("result")
            if isinstance(res, dict):
                final_plan = res

        # Per-step RLM trace: the agent's full code + output + tool calls + tokens + latency.
        ev_type = o.get("event_type")
        if ev_type in ("execution_result", "code_generated") and o.get("step") is not None:
            vmatch = _VERDICT_RE.search(output)
            step_records.append({
                "run_id": run_id, "step": o.get("step"), "ts": o.get("time"),
                "event_type": ev_type, "code": code, "output": output,
                "tools": _parse_tool_calls(code),
                "prompt_tokens": int(u.get("prompt_tokens") or 0),
                "completion_tokens": int(u.get("completion_tokens") or 0),
                "llm_ms": _ts_ms(o.get("timestamps"), "llm_call_start", "llm_call_end"),
                "exec_ms": _ts_ms(o.get("timestamps"), "execution_start", "execution_end"),
                "has_error": int(bool(o.get("hasError"))),
                "verdict": vmatch.group(1) if vmatch else None,
            })

    if run_id is None:
        run_id = p.stem

    if final_plan:
        title = final_plan.get("title")
        assembly_kind = final_plan.get("assembly_kind")
        primitives_used = sorted({s.get("primitive_type") for s in
                                  (final_plan.get("primitives_sequence") or [])
                                  if s.get("primitive_type")})

    start_ep = min(times) if times else None
    end_ep = max(times) if times else None
    duration_s = (end_ep - start_ep) if (start_ep and end_ep) else None

    sessions = _load_sessions(sessions_dir)
    outcome, matched = _match_outcome(start_ep, end_ep, sessions, exports_dir)
    if matched and not title:
        title = matched.get("title")
    if matched and not primitives_used:
        primitives_used = sorted({s.get("primitive_type") for s in
                                  ((matched.get("plan") or {}).get("primitives_sequence") or [])
                                  if s.get("primitive_type")})
        assembly_kind = assembly_kind or (matched.get("plan") or {}).get("assembly_kind")

    # The best available full plan (FINAL'd plan preferred; else the matched session's plan) and the
    # WHOLE-design CadQuery script (primitives + contours + custom), via the text-only exporter so
    # the trace store holds runnable code, not just verdicts. Fail-open to custom-only snippets.
    best_plan = final_plan or (matched.get("plan") if matched else None)
    cadquery_code = ""
    if isinstance(best_plan, dict):
        try:
            from cad_kernel import cq_export
            cadquery_code = cq_export.plan_to_script(best_plan)
        except Exception:
            cadquery_code = ""
        if not cadquery_code:
            snippets = [s.get("parameters", {}).get("code_sketch", "")
                        for s in (best_plan.get("primitives_sequence") or [])
                        if s.get("primitive_type") == "custom"
                        and s.get("parameters", {}).get("code_sketch")]
            cadquery_code = "\n\n# ---- next custom step ----\n".join(snippets)

    # final verdict from last build event; trust_tier must NOT map "accepted session" → certified
    # (that made blocky Mini Cooper look certified). Prefer plan freeform / token path / besteffort.
    final_verdict = build_events[-1]["verdict"] if build_events else None
    contains_ff = bool(isinstance(best_plan, dict) and best_plan.get("contains_freeform"))
    if outcome == "besteffort":
        trust_tier = "needs_review"
    elif final_verdict and final_verdict != "PASS":
        trust_tier = "needs_review"
    elif contains_ff:
        trust_tier = "needs_review"
    elif outcome == "accepted" and final_verdict == "PASS":
        # Geometry-accepted only — form is not proven by session save. Default needs_review
        # unless we later store an explicit fidelity pass (not available in all logs).
        trust_tier = "needs_review"
    else:
        trust_tier = None

    started_at = (_dt.datetime.utcfromtimestamp(start_ep).isoformat() + "Z") if start_ep else None
    export_paths = []
    handoff_json = None
    if title:
        safe = _safe_label(title)
        
        def _find_best_match(name_pattern):
            cands = list(Path(exports_dir).rglob(name_pattern))
            if not cands:
                return None
            if end_ep is None:
                return sorted(cands, key=lambda p: p.stat().st_mtime, reverse=True)[0]
            return min(cands, key=lambda p: abs(p.stat().st_mtime - end_ep))

        for stem in (f"output_{safe}", f"besteffort_{safe}"):
            for ext in (".stl", ".step"):
                best_fp = _find_best_match(f"{stem}{ext}")
                if best_fp:
                    export_paths.append(str(best_fp))
            
            # the exact ForgeCAD handoff JSON written at run time (if present)
            best_hf = _find_best_match(f"{stem}.handoff.json")
            if handoff_json is None and best_hf:
                try:
                    handoff_json = best_hf.read_text(encoding="utf-8")
                except Exception:
                    handoff_json = None

    try:
        import sys as _sys
        _root = str(Path(__file__).resolve().parent.parent)
        if _root not in _sys.path:
            _sys.path.insert(0, _root)
        import billing as _billing
        _bill = _billing.estimate_cost(
            prompt_tokens, completion_tokens, cached_tokens,
            provider_cost=provider_cost if provider_cost else None,
        )
        est_cost = _bill.get("est_cost") or 0.0
        model_name = _bill.get("model")
    except Exception:
        est_cost = 0.0
        model_name = None
    user_id = os.environ.get("FORGECAD_USER_ID") or None

    run_record = {
        "run_id": run_id, "started_at": started_at, "prompt": prompt, "title": title,
        "had_reference": had_reference, "num_clarifications": None, "assembly_kind": assembly_kind,
        "outcome": outcome, "final_verdict": final_verdict, "trust_tier": trust_tier,
        "num_build_iterations": len(build_events),
        "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens, "reasoning_tokens": reasoning_tokens,
        "est_cost": est_cost,
        "duration_s": round(duration_s, 1) if duration_s else None,
        "primitives_used": primitives_used, "measured_bbox": None,
        "log_file": str(p), "export_paths": export_paths, "source": "ingest",
        "plan_json": best_plan, "cadquery_code": cadquery_code,
        "handoff_json": handoff_json, "verification_token": token_str,
        "user_id": user_id, "model_name": model_name,
    }
    trace_store.upsert_run(conn, run_record)
    # replace events for idempotency
    try:
        conn.execute("DELETE FROM events WHERE run_id=?", (run_id,))
        conn.commit()
    except Exception:
        pass
    for ev in build_events:
        trace_store.insert_event(conn, ev)
    # replace per-step RLM trace for idempotency
    trace_store.delete_steps(conn, run_id)
    for sr in step_records:
        trace_store.insert_step(conn, sr)
    return run_id


def ingest_all(db_path=None, logs_dir="logs", sessions_dir="sessions", exports_dir="exports") -> int:
    """Ingest every geometry_planning_*.jsonl into the trace store (idempotent). Returns count."""
    logs_dir = Path(logs_dir if Path(logs_dir).is_absolute() else _ROOT / logs_dir)
    sessions_dir = sessions_dir if Path(sessions_dir).is_absolute() else _ROOT / sessions_dir
    exports_dir = exports_dir if Path(exports_dir).is_absolute() else _ROOT / exports_dir
    conn = trace_store.connect(db_path)
    n = 0
    for jl in sorted(Path(logs_dir).glob("geometry_planning_*.jsonl")):
        if ingest_log_file(conn, jl, sessions_dir, exports_dir):
            n += 1
    return n


if __name__ == "__main__":
    count = ingest_all()
    print(f"[ingest] folded {count} run(s) into the trace store at {trace_store.db_path()}")
