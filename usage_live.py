"""
usage_live.py — sum RLM JSONL usage for a live/recent run (fail-open).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent


def sum_log_usage(log_path: str = None, run_label: str = None) -> dict:
    """Aggregate usage from a geometry_planning JSONL file."""
    p = None
    if log_path and Path(log_path).is_file():
        p = Path(log_path)
    else:
        logs = ROOT / "logs"
        cands = sorted(logs.glob("geometry_planning_*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True)
        if run_label:
            for c in cands[:30]:
                try:
                    head = c.read_text(errors="ignore")[:8000]
                    if run_label in head or run_label.replace("forgecad-ui-", "") in head:
                        p = c
                        break
                except Exception:
                    pass
        if p is None and cands:
            p = cands[0]
    out = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cached_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
        "est_cost": 0.0,
        "log_file": str(p) if p else None,
        "model": None,
        "note": "",
    }
    if not p:
        out["note"] = "no log file"
        return out
    try:
        for line in p.open(errors="ignore"):
            try:
                o = json.loads(line)
            except Exception:
                continue
            u = o.get("usage") or {}
            out["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
            out["completion_tokens"] += int(u.get("completion_tokens") or 0)
            out["cached_tokens"] += int(u.get("cached_tokens") or 0)
            out["reasoning_tokens"] += int(u.get("reasoning_tokens") or 0)
        out["total_tokens"] = out["prompt_tokens"] + out["completion_tokens"]
        try:
            import billing
            bill = billing.estimate_cost(
                out["prompt_tokens"], out["completion_tokens"], out["cached_tokens"]
            )
            out["est_cost"] = bill.get("est_cost") or 0
            out["model"] = bill.get("model")
            out["note"] = bill.get("note") or ""
        except Exception:
            pass
    except Exception as e:
        out["note"] = str(e)
    return out
