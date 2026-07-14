"""
user_dashboard.py — aggregates + shared run presentation for Dashboard / History.

All metrics come from the local trace store (+ usage_live fill). Nothing is hardcoded.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# Presentation helpers (single source of truth for Dashboard top-3 + History)
# ---------------------------------------------------------------------------

def normalize_verdict(d: dict) -> str:
    """Prefer geometry final_verdict; fall back to outcome mapping."""
    fv = (d.get("final_verdict") or "").strip()
    if fv:
        return fv.upper() if fv.upper() in ("PASS", "FAIL") else fv
    oc = (d.get("outcome") or "").strip().lower()
    if oc in ("accepted", "pass"):
        return "PASS"
    if oc in ("failed", "fail"):
        return "FAIL"
    if oc == "besteffort":
        # Host delivered something; prefer PASS if token path said so else besteffort
        return "PASS" if (d.get("final_verdict") or "").upper() == "PASS" else "besteffort"
    if oc:
        return oc
    return "—"


def normalize_run_row(d: dict) -> dict:
    """Canonical row used by Dashboard recent + full History tables."""
    pin = int(d.get("prompt_tokens") or 0)
    pout = int(d.get("completion_tokens") or 0)
    try:
        cost = float(d.get("est_cost") or 0)
    except Exception:
        cost = 0.0
    try:
        dur = float(d.get("duration_s")) if d.get("duration_s") is not None else None
    except Exception:
        dur = None
    title = (d.get("title") or "").strip()
    prompt = (d.get("prompt") or "").strip()
    rid = d.get("run_id") or ""
    design = title or prompt or rid or "untitled"
    verdict = normalize_verdict(d)
    return {
        "run_id": rid,
        "design": design,
        "title": title or None,
        "prompt": prompt[:120] if prompt else "",
        "verdict": verdict,
        "final_verdict": d.get("final_verdict"),
        "outcome": d.get("outcome"),
        "trust_tier": d.get("trust_tier"),
        "prompt_tokens": pin,
        "completion_tokens": pout,
        "tokens": pin + pout,
        "cached_tokens": int(d.get("cached_tokens") or 0),
        "est_cost": cost,
        "duration_s": dur,
        "started_at": d.get("started_at"),
        "model_name": d.get("model_name"),
    }


def fmt_tokens(n) -> str:
    if n is None:
        return "—"
    try:
        v = float(n)
    except Exception:
        return "—"
    if v <= 0:
        return "0"
    if v >= 1_000_000:
        s = f"{v / 1_000_000:.2f}".rstrip("0").rstrip(".")
        return s + "M"
    if v >= 1000:
        s = f"{v / 1000:.1f}".rstrip("0").rstrip(".")
        return s + "k"
    return f"{int(v):,}"


def fmt_cost(n, *, compact: bool = True) -> str:
    if n is None:
        return "—"
    try:
        v = float(n)
    except Exception:
        return "—"
    if v == 0:
        return "$0"
    if compact:
        if v >= 10:
            return f"${v:.2f}"
        if v >= 1:
            return f"${v:.2f}"
        return f"${v:.2f}"
    return f"${v:.4f}"


def fmt_duration(sec) -> str:
    """Compact duration for KPI tiles (no multi-line wrap)."""
    if sec is None:
        return "—"
    try:
        s = float(sec)
    except Exception:
        return "—"
    if s <= 0:
        return "—"
    if s >= 3600:
        t = f"{s / 3600.0:.1f}".rstrip("0").rstrip(".")
        return t + "h"
    if s >= 60:
        m = int(round(s / 60.0))
        if m >= 60:
            t = f"{s / 3600.0:.1f}".rstrip("0").rstrip(".")
            return t + "h"
        return f"{m}m"
    return f"{int(round(s))}s"


def fmt_when(started_at) -> str:
    if not started_at:
        return "—"
    s = str(started_at).replace("T", " ")
    return s[:16]


def verdict_pill_class(verdict: str) -> str:
    v = (verdict or "").upper()
    if v in ("PASS", "ACCEPTED", "OK"):
        return "ok"
    if v in ("FAIL", "FAILED", "ERROR"):
        return "fail"
    return "warn"


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

def _load_run_dicts(username: str) -> tuple[List[dict], str, str]:
    """Return (rows, scope, cost_note). Portable — empty store → empty list."""
    username = (username or "default").strip()
    note = ""
    scope = "user"
    rows: List[dict] = []
    try:
        from temporal_harness import trace_store
        conn = trace_store.connect()
        user_rows = conn.execute(
            "SELECT * FROM runs WHERE user_id = ? OR user_id LIKE ? "
            "ORDER BY started_at DESC LIMIT 200",
            (username, f"%{username}%"),
        ).fetchall()
        rows = [dict(r) for r in user_rows]
        if not rows:
            plat = conn.execute(
                "SELECT * FROM runs ORDER BY started_at DESC LIMIT 200"
            ).fetchall()
            rows = [dict(r) for r in plat]
            scope = "platform"
            if rows:
                note = "Platform activity (runs not attributed to this login)."
    except Exception as e:
        note = f"trace store: {e}"
    return rows, scope, note


def _fill_usage(rows: List[dict]) -> None:
    try:
        import usage_live
    except Exception:
        return
    for r in rows:
        if int(r.get("prompt_tokens") or 0) or int(r.get("completion_tokens") or 0):
            continue
        u = usage_live.sum_log_usage(run_label=r.get("run_id"))
        if u and (u.get("prompt_tokens") or u.get("completion_tokens")):
            r["prompt_tokens"] = u.get("prompt_tokens")
            r["completion_tokens"] = u.get("completion_tokens")
            r["cached_tokens"] = u.get("cached_tokens")
            if not r.get("est_cost"):
                r["est_cost"] = u.get("est_cost")


def user_summary(username: str) -> dict:
    """Aggregate runs for username; if none, fall back to platform-wide (operator view)."""
    username = (username or "default").strip()
    raw, scope, note = _load_run_dicts(username)
    _fill_usage(raw)

    summary: Dict[str, Any] = {
        "username": username,
        "scope": scope,
        "n_runs": 0,
        "geometry_pass": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cached_tokens": 0,
        "est_cost": 0.0,
        "active": [],
        "recent": [],
        "preview_recent": [],
        "cost_note": note,
        "avg_duration_s": None,
        "avg_tokens_per_run": None,
        "avg_cost_per_run": None,
        "series": [],
    }

    for d in raw:
        row = normalize_run_row(d)
        summary["n_runs"] += 1
        if row["verdict"].upper() in ("PASS", "ACCEPTED"):
            summary["geometry_pass"] += 1
        summary["prompt_tokens"] += row["prompt_tokens"]
        summary["completion_tokens"] += row["completion_tokens"]
        summary["cached_tokens"] += row["cached_tokens"]
        summary["est_cost"] += row["est_cost"]
        summary["recent"].append(row)

    summary["est_cost"] = round(summary["est_cost"], 4)

    try:
        from run_registry import REGISTRY
        seen = set()
        for r in REGISTRY.list_runs(user_id=username, limit=20):
            if r.get("status") in ("running", "queued"):
                entry = _active_entry(r)
                seen.add(entry["run_id"])
                summary["active"].append(entry)
        if summary["scope"] == "platform" or not summary["active"]:
            for r in REGISTRY.list_runs(limit=30):
                if r.get("status") not in ("running", "queued"):
                    continue
                rid = r.get("run_id")
                if rid in seen:
                    continue
                summary["active"].append(_active_entry(r))
    except Exception:
        pass

    if summary["est_cost"] == 0 and summary["prompt_tokens"] > 0:
        summary["cost_note"] = (
            (summary["cost_note"] + " " if summary["cost_note"] else "")
            + "Tokens recorded but est_cost is 0 — set config/pricing.yaml rates"
        ).strip()

    _attach_insights(summary)
    summary["preview_recent"] = list(summary["recent"][:3])
    return summary


def list_history_rows(username: str = "default", limit: int = 200) -> dict:
    """Full history with the same row schema as Dashboard recent (portable)."""
    raw, scope, note = _load_run_dicts(username)
    _fill_usage(raw)
    rows = [normalize_run_row(d) for d in raw[:limit]]
    return {"scope": scope, "cost_note": note, "rows": rows, "n": len(rows)}


def _active_entry(r: dict) -> dict:
    entry = {
        "run_id": r.get("run_id"),
        "status": r.get("status"),
        "prompt": (r.get("prompt") or "")[:100],
        "mode": r.get("mode"),
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cached_tokens": 0,
        "est_cost": 0.0,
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
    return entry


def _attach_insights(summary: dict) -> None:
    summary.setdefault("avg_duration_s", None)
    summary.setdefault("avg_tokens_per_run", None)
    summary.setdefault("avg_cost_per_run", None)
    summary.setdefault("series", [])
    recent = list(summary.get("recent") or [])
    durs, toks, costs = [], [], []
    series = []
    for r in reversed(recent[:24]):
        total_tok = int(r.get("tokens") or 0) or (
            int(r.get("prompt_tokens") or 0) + int(r.get("completion_tokens") or 0)
        )
        dur = r.get("duration_s")
        cost = float(r.get("est_cost") or 0)
        if dur is not None and float(dur) > 0:
            durs.append(float(dur))
        if total_tok > 0:
            toks.append(total_tok)
        if cost > 0:
            costs.append(cost)
        label = (r.get("design") or r.get("run_id") or "run")
        if isinstance(label, str) and len(label) > 28:
            label = label[:27] + "…"
        series.append({
            "run_id": r.get("run_id"),
            "label": label,
            "duration_s": dur,
            "tokens": total_tok,
            "prompt_tokens": r.get("prompt_tokens"),
            "completion_tokens": r.get("completion_tokens"),
            "est_cost": cost,
            "verdict": r.get("verdict"),
        })
    n = summary.get("n_runs") or 0
    if durs:
        summary["avg_duration_s"] = round(sum(durs) / len(durs), 1)
    if toks:
        summary["avg_tokens_per_run"] = round(sum(toks) / len(toks), 1)
    elif n > 0:
        total = int(summary.get("prompt_tokens") or 0) + int(summary.get("completion_tokens") or 0)
        if total > 0:
            summary["avg_tokens_per_run"] = round(total / n, 1)
    if costs:
        summary["avg_cost_per_run"] = round(sum(costs) / len(costs), 4)
    elif n > 0 and float(summary.get("est_cost") or 0) > 0:
        summary["avg_cost_per_run"] = round(float(summary["est_cost"]) / n, 4)
    summary["series"] = series
