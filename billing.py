"""
billing.py — estimate LLM cost from token counts + config/pricing.yaml.

Does not call providers. Prefer provider usage.cost when present and
FORGECAD_PREFER_PROVIDER_COST=1. Fail-open: missing pricing → cost 0 + note.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent
_PRICING_CACHE: Optional[dict] = None


def _load_pricing() -> dict:
    global _PRICING_CACHE
    if _PRICING_CACHE is not None:
        return _PRICING_CACHE
    path = Path(os.environ.get("FORGECAD_PRICING_FILE", str(ROOT / "config" / "pricing.yaml")))
    models = {}
    if path.exists():
        try:
            import yaml
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            models = data.get("models") or {}
        except Exception:
            # minimal YAML subset without PyYAML
            models = _parse_minimal_yaml(path.read_text(encoding="utf-8"))
    # env flat override
    try:
        env_in = float(os.environ.get("FORGECAD_COST_IN_PER_MTOK") or 0)
        env_out = float(os.environ.get("FORGECAD_COST_OUT_PER_MTOK") or 0)
    except Exception:
        env_in = env_out = 0.0
    if env_in or env_out:
        models = dict(models)
        models["default"] = {
            "input_per_mtok": env_in or (models.get("default") or {}).get("input_per_mtok", 0),
            "output_per_mtok": env_out or (models.get("default") or {}).get("output_per_mtok", 0),
            "cached_per_mtok": (models.get("default") or {}).get("cached_per_mtok", 0),
        }
    _PRICING_CACHE = models
    return models


def _parse_minimal_yaml(text: str) -> dict:
    """Tiny parser for our pricing file shape if PyYAML missing."""
    models = {}
    cur = None
    for line in text.splitlines():
        if line.strip().startswith("#") or not line.strip():
            continue
        if line.startswith("  ") and not line.startswith("    ") and ":" in line:
            key = line.strip().rstrip(":")
            if key != "models":
                cur = key
                models[cur] = {}
        elif line.startswith("    ") and cur and ":" in line:
            k, _, v = line.strip().partition(":")
            try:
                models[cur][k.strip()] = float(v.strip())
            except Exception:
                pass
    return models


def resolve_model_name(explicit: str = None) -> str:
    if explicit:
        return explicit
    env = os.environ.get("FORGECAD_MODEL_NAME")
    if env:
        return env
    # run.yaml primary_agent
    try:
        import yaml
        cfg = yaml.safe_load((ROOT / "run.yaml").read_text(encoding="utf-8")) or {}
        return str(cfg.get("primary_agent") or "default")
    except Exception:
        return "default"


def rates_for(model: str = None) -> dict:
    models = _load_pricing()
    m = model or resolve_model_name()
    r = models.get(m) or models.get("default") or {}
    return {
        "input_per_mtok": float(r.get("input_per_mtok") or 0),
        "output_per_mtok": float(r.get("output_per_mtok") or 0),
        "cached_per_mtok": float(r.get("cached_per_mtok") or 0),
        "model": m if m in models else "default",
    }


def estimate_cost(
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cached_tokens: int = 0,
    *,
    model: str = None,
    provider_cost: float = None,
) -> dict:
    """Return {est_cost, model, rates, source, note}."""
    prefer = os.environ.get("FORGECAD_PREFER_PROVIDER_COST", "0") in ("1", "true", "True")
    if prefer and provider_cost is not None:
        try:
            return {
                "est_cost": round(float(provider_cost), 6),
                "model": resolve_model_name(model),
                "rates": rates_for(model),
                "source": "provider",
                "note": "",
            }
        except Exception:
            pass
    r = rates_for(model)
    pt, ct, cht = int(prompt_tokens or 0), int(completion_tokens or 0), int(cached_tokens or 0)
    # bill non-cached input + output + cached at cached rate
    non_cached_in = max(0, pt - cht)
    cost = (
        non_cached_in / 1e6 * r["input_per_mtok"]
        + cht / 1e6 * r["cached_per_mtok"]
        + ct / 1e6 * r["output_per_mtok"]
    )
    note = ""
    if r["input_per_mtok"] == 0 and r["output_per_mtok"] == 0:
        note = "pricing rates are 0 — set config/pricing.yaml or FORGECAD_COST_*_PER_MTOK"
    return {
        "est_cost": round(cost, 6),
        "model": r["model"],
        "rates": r,
        "source": "pricing_table",
        "note": note,
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "cached_tokens": cht,
        "total_tokens": pt + ct,
    }


def usage_from_rlm_result(usage: Any, *, model: str = None) -> dict:
    """Normalize fast-rlm result['usage'] dict."""
    u = usage if isinstance(usage, dict) else {}
    return estimate_cost(
        prompt_tokens=int(u.get("prompt_tokens") or 0),
        completion_tokens=int(u.get("completion_tokens") or 0),
        cached_tokens=int(u.get("cached_tokens") or 0),
        model=model,
        provider_cost=u.get("cost"),
    )
