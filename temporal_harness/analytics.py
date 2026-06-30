"""
analytics.py — the flywheel READOUT (Layer 3, offline).

Pure SQL aggregations over the trace store that answer "how is the harness doing, and is it getting
smarter over time?": success rate, accepted vs best-effort, certified vs needs_review, the most
common FAILING checks (where the system loses), average build iterations, token spend, and an
accepted-rate trend by day and by object type. This is the readable half of the doc's trace
flywheel; the heavier live-replay regression half is intentionally deferred until a curated prompt
set + budget are available.
"""

import json
from collections import Counter, defaultdict

from . import trace_store


def summary(conn) -> dict:
    rows = conn.execute("SELECT outcome, trust_tier, num_build_iterations, prompt_tokens, "
                        "completion_tokens, est_cost FROM runs").fetchall()
    total = len(rows)
    out = Counter(r["outcome"] for r in rows)
    tier = Counter(r["trust_tier"] for r in rows)
    iters = [r["num_build_iterations"] for r in rows if r["num_build_iterations"] is not None]
    toks = sum((r["prompt_tokens"] or 0) + (r["completion_tokens"] or 0) for r in rows)
    cost = sum(r["est_cost"] or 0 for r in rows)
    accepted = out.get("accepted", 0)
    besteffort = out.get("besteffort", 0)
    failed = out.get("failed", 0)
    unknown = out.get("unknown", 0)
    assessed = accepted + besteffort + failed   # runs whose outcome we can actually determine
    return {
        "total_runs": total,
        "accepted": accepted,
        "besteffort": besteffort,
        "failed": failed,
        "unknown": unknown,
        "assessed": assessed,
        "accepted_rate": round(accepted / assessed, 3) if assessed else 0.0,
        "certified": tier.get("certified", 0),
        "needs_review": tier.get("needs_review", 0),
        "avg_build_iterations": round(sum(iters) / len(iters), 1) if iters else 0.0,
        "total_tokens": toks,
        "est_total_cost": round(cost, 2),
    }


def _object_key(title, prompt):
    """A coarse object-type key from the title/prompt (lowercased last 1-2 significant words)."""
    text = (title or prompt or "object").lower()
    for kw in ("impeller", "chair", "bottle", "bracket", "gear", "spoon", "battery", "flange",
               "turbine", "propeller", "fan", "shaft", "nozzle", "valve"):
        if kw in text:
            return kw
    return (text.split() or ["object"])[-1][:20]


def by_object_type(conn) -> dict:
    rows = conn.execute("SELECT title, prompt, outcome, num_build_iterations FROM runs").fetchall()
    agg = defaultdict(lambda: {"runs": 0, "accepted": 0, "besteffort": 0, "failed": 0,
                               "unknown": 0, "iters": []})
    for r in rows:
        k = _object_key(r["title"], r["prompt"])
        a = agg[k]
        a["runs"] += 1
        oc = r["outcome"] if r["outcome"] in ("accepted", "besteffort", "failed") else "unknown"
        a[oc] += 1
        if r["num_build_iterations"] is not None:
            a["iters"].append(r["num_build_iterations"])
    out = {}
    for k, a in agg.items():
        out[k] = {"runs": a["runs"], "accepted": a["accepted"], "besteffort": a["besteffort"],
                  "failed": a["failed"], "unknown": a["unknown"],
                  "avg_iterations": round(sum(a["iters"]) / len(a["iters"]), 1) if a["iters"] else 0.0}
    return out


def top_failing_checks(conn, n=10) -> list:
    rows = conn.execute("SELECT failing_checks FROM events WHERE failing_checks IS NOT NULL").fetchall()
    c = Counter()
    for r in rows:
        try:
            for name in json.loads(r["failing_checks"]):
                c[name] += 1
        except Exception:
            continue
    return c.most_common(n)


def trend(conn) -> list:
    """[(day, runs, accepted, accepted_rate)] ordered by day — the 'getting smarter' view."""
    rows = conn.execute("SELECT substr(started_at,1,10) AS day, outcome FROM runs "
                        "WHERE started_at IS NOT NULL").fetchall()
    by_day = defaultdict(lambda: [0, 0])  # [runs, accepted]
    for r in rows:
        by_day[r["day"]][0] += 1
        if r["outcome"] == "accepted":
            by_day[r["day"]][1] += 1
    return [(day, v[0], v[1], round(v[1] / v[0], 2) if v[0] else 0.0)
            for day, v in sorted(by_day.items())]


def tool_usage(conn, n=12) -> list:
    """[(server.tool, count)] across every traced step — what the RLM calls most."""
    try:
        rows = conn.execute("SELECT tools FROM steps WHERE tools IS NOT NULL").fetchall()
    except Exception:
        return []
    c = Counter()
    for r in rows:
        try:
            for t in json.loads(r["tools"]):
                c[t] += 1
        except Exception:
            continue
    return c.most_common(n)


def latency(conn) -> dict:
    """Average per-step LLM/exec latency and tool-calls-per-run — where time/effort goes."""
    try:
        rows = conn.execute("SELECT run_id, llm_ms, exec_ms, tools FROM steps").fetchall()
    except Exception:
        return {}
    llm = [r["llm_ms"] for r in rows if r["llm_ms"] is not None]
    ex = [r["exec_ms"] for r in rows if r["exec_ms"] is not None]
    runs = defaultdict(int)
    for r in rows:
        try:
            runs[r["run_id"]] += len(json.loads(r["tools"]) or [])
        except Exception:
            continue
    return {
        "steps": len(rows),
        "avg_llm_ms": round(sum(llm) / len(llm), 1) if llm else 0.0,
        "avg_exec_ms": round(sum(ex) / len(ex), 1) if ex else 0.0,
        "avg_tool_calls_per_run": round(sum(runs.values()) / len(runs), 1) if runs else 0.0,
    }


def render_report(conn) -> str:
    s = summary(conn)
    lines = ["=" * 64, "ForgeCAD harness — trace analytics", "=" * 64,
             f"runs={s['total_runs']}  accepted={s['accepted']}  besteffort={s['besteffort']}  "
             f"failed={s['failed']}  unknown(outcome not retained)={s['unknown']}",
             f"accepted_rate={s['accepted_rate']} (of {s['assessed']} assessable runs)",
             f"trust: certified={s['certified']}  needs_review={s['needs_review']}",
             f"avg build iterations={s['avg_build_iterations']}  total_tokens={s['total_tokens']}  "
             f"est_cost=${s['est_total_cost']}", ""]
    lines.append("By object type:")
    for k, a in sorted(by_object_type(conn).items(), key=lambda kv: -kv[1]["runs"]):
        lines.append(f"  {k:<14} runs={a['runs']:<3} accepted={a['accepted']} "
                     f"besteffort={a['besteffort']} failed={a['failed']} unknown={a['unknown']} "
                     f"avg_iters={a['avg_iterations']}")
    lines.append("")
    lines.append("Top failing checks (where the system loses):")
    tf = top_failing_checks(conn)
    if tf:
        for name, cnt in tf:
            lines.append(f"  {name:<24} {cnt}")
    else:
        lines.append("  (none recorded)")
    lines.append("")
    lines.append("Accepted-rate trend by day:")
    for day, runs, acc, rate in trend(conn):
        lines.append(f"  {day}  runs={runs:<3} accepted={acc:<3} rate={rate}")
    lines.append("")
    lines.append("RLM tool usage (what it calls most):")
    tu = tool_usage(conn)
    if tu:
        for name, cnt in tu:
            lines.append(f"  {name:<36} {cnt}")
    else:
        lines.append("  (no per-step trace yet — run ingest)")
    lat = latency(conn)
    if lat:
        lines.append("")
        lines.append(f"Step latency: traced_steps={lat.get('steps', 0)}  "
                     f"avg_llm={lat.get('avg_llm_ms', 0)}ms  avg_exec={lat.get('avg_exec_ms', 0)}ms  "
                     f"avg_tool_calls/run={lat.get('avg_tool_calls_per_run', 0)}")
    lines.append("=" * 64)
    return "\n".join(lines)


if __name__ == "__main__":
    conn = trace_store.connect()
    print(render_report(conn))
