"""
user_dashboard.py — aggregates for /me (per-user runs, tokens, cost).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent


def user_summary(username: str) -> dict:
    """Aggregate trace_store runs for username + in-memory registry actives."""
    username = (username or "default").strip()
    summary = {
        "username": username,
        "n_runs": 0,
        "geometry_pass": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cached_tokens": 0,
        "est_cost": 0.0,
        "active": [],
        "recent": [],
        "cost_note": "",
    }
    try:
        from temporal_harness import trace_store
        conn = trace_store.connect()
        # user_id column may be null on old rows — match username or user_id
        rows = conn.execute(
            "SELECT * FROM runs WHERE user_id = ? OR user_id LIKE ? ORDER BY started_at DESC LIMIT 100",
            (username, f"%{username}%"),
        ).fetchall()
        # if no attribution, don't leak all runs — only attributed
        for r in rows:
            d = dict(r)
            summary["n_runs"] += 1
            if (d.get("final_verdict") or "").upper() == "PASS":
                summary["geometry_pass"] += 1
            summary["prompt_tokens"] += int(d.get("prompt_tokens") or 0)
            summary["completion_tokens"] += int(d.get("completion_tokens") or 0)
            summary["cached_tokens"] += int(d.get("cached_tokens") or 0)
            summary["est_cost"] += float(d.get("est_cost") or 0)
            summary["recent"].append({
                "run_id": d.get("run_id"),
                "title": d.get("title"),
                "prompt": (d.get("prompt") or "")[:100],
                "final_verdict": d.get("final_verdict"),
                "trust_tier": d.get("trust_tier"),
                "prompt_tokens": d.get("prompt_tokens"),
                "completion_tokens": d.get("completion_tokens"),
                "cached_tokens": d.get("cached_tokens"),
                "est_cost": d.get("est_cost"),
                "duration_s": d.get("duration_s"),
                "started_at": d.get("started_at"),
                "model_name": d.get("model_name"),
            })
        summary["est_cost"] = round(summary["est_cost"], 4)
    except Exception as e:
        summary["cost_note"] = f"trace store: {e}"

    # Fill per-run usage from the JSONL logs when the trace-store columns are empty (fail-open),
    # so the dashboard shows real tokens/cost/cached even before ingest populates the runs table.
    try:
        import usage_live
        for r in summary["recent"]:
            if not (int(r.get("prompt_tokens") or 0) or int(r.get("completion_tokens") or 0)):
                u = usage_live.sum_log_usage(run_label=r.get("run_id"))
                if u and (u.get("prompt_tokens") or u.get("completion_tokens")):
                    r["prompt_tokens"] = u.get("prompt_tokens")
                    r["completion_tokens"] = u.get("completion_tokens")
                    r["cached_tokens"] = u.get("cached_tokens")
                    r["est_cost"] = u.get("est_cost")
        # recompute aggregate totals if they were empty
        if summary["prompt_tokens"] == 0 and summary["completion_tokens"] == 0:
            summary["prompt_tokens"] = sum(int(r.get("prompt_tokens") or 0) for r in summary["recent"])
            summary["completion_tokens"] = sum(int(r.get("completion_tokens") or 0) for r in summary["recent"])
            summary["cached_tokens"] = sum(int(r.get("cached_tokens") or 0) for r in summary["recent"])
            summary["est_cost"] = round(sum(float(r.get("est_cost") or 0) for r in summary["recent"]), 4)
    except Exception:
        pass

    try:
        from run_registry import REGISTRY
        for r in REGISTRY.list_runs(user_id=username, limit=20):
            if r.get("status") in ("running", "queued"):
                entry = {
                    "run_id": r.get("run_id"),
                    "status": r.get("status"),
                    "prompt": (r.get("prompt") or "")[:100],
                    "mode": r.get("mode"),
                    "prompt_tokens": 0, "completion_tokens": 0,
                    "cached_tokens": 0, "est_cost": 0.0,
                }
                try:
                    import usage_live
                    u = usage_live.sum_log_usage(run_label=r.get("run_id"))
                    if u:
                        entry["prompt_tokens"] = u.get("prompt_tokens") or 0
                        entry["completion_tokens"] = u.get("completion_tokens") or 0
                        entry["cached_tokens"] = u.get("cached_tokens") or 0
                        entry["est_cost"] = u.get("est_cost") or 0.0
                except Exception:
                    pass
                summary["active"].append(entry)
    except Exception:
        pass

    if summary["est_cost"] == 0 and summary["prompt_tokens"] > 0:
        summary["cost_note"] = (
            summary["cost_note"]
            or "Tokens recorded but est_cost is 0 — set config/pricing.yaml rates"
        )
    return summary
