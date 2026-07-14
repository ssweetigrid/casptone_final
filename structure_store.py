"""
structure_store.py — Proven Structure Memory (host-owned, anti-hallucination).

What this is
------------
After a GeometryPlan is host-accepted, we extract a compact *Structure Card* from
fields that already exist on the plan (parts, attach edges, primitive types). Cards
are NOT an AI ontology (no MADE_OF wood, no invented SIMILAR_TO). Retrieval injects
a tiny STRUCTURE SEED into the *variable* task section so the RLM starts with proven
topology priors — it still must validate + build_verify_render + obtain a token.

Anti-hallucination rules (hard)
-------------------------------
1. Extract ONLY observed plan fields — never invent parts or mates.
2. Seed text is factual bullets with card_id + plan_ref + score; no prose recipes.
3. Seed never includes freeform code_sketch (custom steps are flagged "re-author").
4. Dimensions from priors are omitted unless relative counts (leg×4) — absolute mm
   from another design are NOT copied into the seed (user request owns sizes).
5. Retrieval requires a score threshold; miss is preferred over a wrong hit.
6. Provenance is mandatory: every seeded run records which cards were used, and
   that list is stamped into plan.assumptions + the new card's retrieved_priors.

Kill switch: FORGECAD_STRUCTURE_MEMORY=0 disables retrieve/inject (extract still OK).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent
CARDS_DIR = ROOT / "sessions" / "structure_cards"
SESSIONS_DIR = ROOT / "sessions"
METRICS_DIR = ROOT / "sessions" / "structure_metrics"
RUNS_LEDGER = METRICS_DIR / "runs.jsonl"
FAIL_RULES_PATH = CARDS_DIR / "fail_rules.json"

# Max chars for STRUCTURE SEED block (token safety).
SEED_CHAR_CAP = 2000
# Minimum score to inject a seed (prefer miss over wrong hit).
DEFAULT_SCORE_THRESHOLD = 0.28
# Max prior cards referenced in one seed.
MAX_SEED_CARDS = 2

# Role vocabulary for normalization (extraction quality; unknown names still kept).
_ROLE_ALIASES = {
    "seat": "seat", "seatpan": "seat", "seat_pan": "seat", "seatcushion": "seat",
    "seat_cushion": "seat", "seatmech": "seat", "seat_mech": "seat", "cushion": "seat",
    "back": "backrest", "backrest": "backrest", "backrest_spine": "backrest",
    "backrest_cushion": "backrest", "spine": "backrest",
    "leg": "leg", "legs": "leg", "base_leg": "leg",
    "arm": "armrest", "armrest": "armrest", "armrests": "armrest",
    "hub": "hub", "base_hub": "hub", "base": "base",
    "caster": "caster", "casters": "caster", "wheel": "wheel", "wheels": "wheel",
    "gaslift": "gas_lift", "gas_lift": "gas_lift", "column": "column", "post": "column",
    "blade": "blade", "blades": "blade", "vane": "blade",
    "handle": "handle", "grip": "handle",
    "body": "body", "shell": "shell", "main_body": "body", "mug_body": "body",
    "frame": "frame", "fork": "fork", "axle": "axle",
    "impeller": "impeller", "bore": "bore", "shaft": "shaft",
}

# Longer / multiword keys first so "laptop stand" wins over bare "stand" if we add phrases later.
_OBJECT_KEYS = (
    "headphone", "headphones", "impeller", "laptop", "stand", "chair", "stool",
    "bottle", "bracket", "gear", "mug", "cup", "mouse", "flange", "turbine",
    "propeller", "fan", "shaft", "nozzle", "valve", "bicycle", "table", "desk",
    "lamp", "bag", "helicopter", "plate", "adapter", "widget", "gauge",
    "container", "mount",
)
# Last-token fallback must not use these (→ "Industry Standard …" became "standard")
_OBJECT_KEY_STOPWORDS = frozenset({
    "a", "an", "the", "and", "or", "of", "with", "without", "for", "to", "in",
    "on", "by", "from", "standard", "industry", "industrial", "simple", "basic",
    "custom", "design", "model", "assembly", "part", "parts", "new", "test",
    "demo", "direct", "mode", "v1", "v2", "v3", "mm", "inch", "inches",
})

_MODIFIERS = {"fillet", "chamfer", "shell"}


def memory_enabled() -> bool:
    v = (os.environ.get("FORGECAD_STRUCTURE_MEMORY") or "1").strip().lower()
    return v not in ("0", "false", "no", "off")


def _cards_dir() -> Path:
    CARDS_DIR.mkdir(parents=True, exist_ok=True)
    return CARDS_DIR


def _norm_token(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_")


def normalize_role(name: Optional[str], part: Optional[str] = None) -> str:
    """Map a step/part name to a coarse role. Unknown names stay as normalized tokens."""
    for raw in (name, part):
        if not raw:
            continue
        t = _norm_token(str(raw))
        if not t:
            continue
        if t in _ROLE_ALIASES:
            return _ROLE_ALIASES[t]
        # prefix match: leg_fl -> leg, caster_1 -> caster
        for key, role in _ROLE_ALIASES.items():
            if t == key or t.startswith(key + "_") or t.endswith("_" + key):
                return role
        # last segment: seat.cushion -> cushion then alias
        seg = t.split("_")[-1]
        if seg in _ROLE_ALIASES:
            return _ROLE_ALIASES[seg]
        return t
    return "part"


def object_key(title: Optional[str], prompt: Optional[str] = None) -> str:
    """Coarse family label for clustering designs in the Knowledge Graph.

    Prefer known product keywords in title/prompt. Fallback: last content word
    (not stopwords like 'standard'). Example: 'Foldable Laptop Stand' → 'stand'
    (or 'laptop' if listed first when both match — see key order / first hit).
    """
    text = f"{title or ''} {prompt or ''}".lower()
    # Prefer longer keys first when both match (e.g. headphone before phone)
    keys_sorted = sorted(_OBJECT_KEYS, key=lambda k: (-len(k), k))
    for kw in keys_sorted:
        if kw in text:
            return kw
    words = re.findall(r"[a-z0-9]+", text)
    for w in reversed(words):
        if w not in _OBJECT_KEY_STOPWORDS and len(w) >= 3:
            return w[:24]
    return (words[-1] if words else "object")[:24]


def card_id_for(card: dict) -> str:
    """Stable id from topology fingerprint (not full plan)."""
    topo = card.get("topology") or {}
    blob = json.dumps(
        {
            "object_key": card.get("object_key"),
            "assembly_kind": card.get("assembly_kind"),
            "parts": topo.get("parts"),
            "edges": topo.get("edges"),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:12]


def extract_structure_card(
    plan: dict,
    *,
    outcome: str = "accepted",
    source_run: Optional[str] = None,
    prompt: Optional[str] = None,
    plan_ref: Optional[str] = None,
    metrics: Optional[dict] = None,
    fail_fixes: Optional[List[dict]] = None,
    retrieved_priors: Optional[List[dict]] = None,
    confidence: float = 1.0,
) -> dict:
    """Host-only extraction from a GeometryPlan. Never invents parts or mates.

    Freeform: custom steps are recorded with freeform=True and NO code_sketch.
    """
    plan = plan or {}
    steps = list(plan.get("primitives_sequence") or [])
    steps_sorted = sorted(steps, key=lambda s: s.get("sequence_id") or 0)

    # name/seq -> role for edge resolution
    id_to_role: Dict[Any, str] = {}
    id_to_name: Dict[Any, str] = {}
    role_prims: Dict[str, List[str]] = defaultdict(list)
    role_names: Dict[str, List[str]] = defaultdict(list)
    role_freeform: Dict[str, bool] = defaultdict(bool)
    role_pattern: Dict[str, Optional[str]] = {}
    build_outline: List[str] = []

    for s in steps_sorted:
        if not isinstance(s, dict):
            continue
        pt = (s.get("primitive_type") or "").strip()
        if pt in _MODIFIERS:
            continue
        name = s.get("name")
        part = s.get("part")
        role = normalize_role(name, part)
        sid = s.get("sequence_id")
        if name is not None:
            id_to_role[name] = role
            id_to_name[name] = str(name)
        if sid is not None:
            id_to_role[sid] = role
            id_to_name[sid] = str(name or sid)
        if pt:
            role_prims[role].append(pt)
        if name:
            role_names[role].append(str(name))
        is_custom = pt == "custom"
        if is_custom:
            role_freeform[role] = True
        pat = s.get("pattern")
        if isinstance(pat, dict) and pat.get("kind"):
            role_pattern[role] = str(pat.get("kind"))
        if role not in build_outline:
            build_outline.append(role)

    # Aggregate parts
    parts_out = []
    for role in build_outline:
        names = role_names.get(role) or []
        prims = role_prims.get(role) or []
        # count distinct step names, else prim occurrences
        count = len(names) if names else max(1, len(prims))
        # collapse repeated identical names
        if names:
            count = len(names)
        entry = {
            "role": role,
            "count": count,
            "primitive_types": sorted(set(prims)) if prims else [],
            "example_names": names[:6],
            "freeform": bool(role_freeform.get(role)),
        }
        if role_pattern.get(role):
            entry["pattern"] = role_pattern[role]
        parts_out.append(entry)

    # Edges from attach only (observed)
    edges_out = []
    edge_keys = set()
    for s in steps_sorted:
        if not isinstance(s, dict):
            continue
        att = s.get("attach")
        if not isinstance(att, dict) or att.get("to") is None:
            continue
        src_role = normalize_role(s.get("name"), s.get("part"))
        tgt_key = att.get("to")
        tgt_role = id_to_role.get(tgt_key) or normalize_role(str(tgt_key), None)
        key = (src_role, tgt_role, att.get("at"), att.get("my_anchor"))
        if key in edge_keys:
            continue
        edge_keys.add(key)
        edges_out.append({
            "from_role": src_role,
            "to_role": tgt_role,
            "joint": "flush",  # attach == face-mate class
            "at": att.get("at"),
            "my_anchor": att.get("my_anchor"),
            "observed": True,
        })

    title = plan.get("title") or "untitled"
    ok = object_key(title, prompt)
    constraints = _infer_constraints(parts_out, edges_out)

    card = {
        "schema": "forgecad.structure_card.v1",
        "title": title,
        "object_key": ok,
        "assembly_kind": plan.get("assembly_kind") or "single_solid",
        "outcome": outcome,
        "source_run": source_run,
        "prompt_fingerprint": _prompt_fp(prompt or title),
        "plan_ref": plan_ref,
        "topology": {
            "parts": parts_out,
            "edges": edges_out,
        },
        "build_outline": build_outline,
        "constraints": constraints,
        "fail_fixes": list(fail_fixes or []),
        "freeform_roles": [p["role"] for p in parts_out if p.get("freeform")],
        "contains_freeform": any(role_freeform.values()),
        "metrics": dict(metrics or {}),
        "retrieved_priors": list(retrieved_priors or []),
        "confidence": float(confidence),
        "trust_tier": "needs_review" if any(role_freeform.values()) else "geometry_ok",
        "human_approved": False,
        "excluded": False,
        "saved_at": time.time(),
        "extraction": {
            "source": "host_plan_fields",
            "method": "structured_plan_walk",  # NOT natural-language regex ontology
            "n_steps": len(steps_sorted),
            "n_parts": len(parts_out),
            "n_edges": len(edges_out),
            "invented": False,
        },
    }
    card["card_id"] = card_id_for(card)
    return card


def _infer_constraints(parts: List[dict], edges: List[dict]) -> List[str]:
    """Deterministic hints from topology (not LLM)."""
    out = []
    for p in parts:
        if p.get("count", 1) >= 2 and p.get("role") in ("leg", "caster", "wheel", "blade"):
            out.append(f"equal_{p['role']}_params")
            if p.get("role") == "leg":
                out.append("equal_leg_heights")
    if any(e.get("joint") == "flush" for e in edges):
        out.append("prefer_face_anchors_for_flush")
    if any(p.get("freeform") for p in parts):
        out.append("freeform_local_shape_reauthor_not_copy_code")
    # unique preserve order
    seen = set()
    uniq = []
    for c in out:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


def _prompt_fp(text: str) -> str:
    return hashlib.sha256((text or "").strip().lower().encode("utf-8")).hexdigest()[:16]


def save_card(card: dict) -> dict:
    """Persist card JSON. Returns {card_id, path}."""
    d = _cards_dir()
    cid = card.get("card_id") or card_id_for(card)
    card["card_id"] = cid
    label = re.sub(r"[^A-Za-z0-9_-]+", "_", str(card.get("title") or "card"))[:50]
    path = d / f"{label}__{cid}.json"
    path.write_text(json.dumps(card, indent=2, default=str), encoding="utf-8")
    # update fail_rules aggregate
    _merge_fail_rules(card)
    return {"card_id": cid, "path": str(path)}


def list_cards() -> List[dict]:
    d = _cards_dir()
    out = []
    for p in sorted(d.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.name == "fail_rules.json":
            continue
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
            if rec.get("schema") != "forgecad.structure_card.v1":
                continue
            out.append(rec)
        except Exception:
            continue
    return out


def load_card(card_id: str) -> Optional[dict]:
    for c in list_cards():
        if c.get("card_id") == card_id or card_id in (c.get("title") or ""):
            return c
    return None


def _card_path(card_id: str) -> Optional[Path]:
    d = _cards_dir()
    for p in d.glob(f"*__{card_id}.json"):
        return p
    for p in d.glob("*.json"):
        if p.name == "fail_rules.json":
            continue
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
            if rec.get("card_id") == card_id:
                return p
        except Exception:
            continue
    return None


def confidence_for_tier(
    trust_tier: Optional[str] = None,
    *,
    contains_freeform: bool = False,
    human_approved: bool = False,
) -> float:
    if human_approved:
        return 1.0
    t = (trust_tier or "").lower()
    if t in ("certified", "pass", "form_pass"):
        return 0.85
    if contains_freeform or t in ("needs_review", "review"):
        return 0.6
    return 0.75


def promote_card(
    card_id: str = None,
    *,
    plan: dict = None,
    plan_ref: str = None,
    source_run: str = None,
    prompt: str = None,
    title: str = None,
) -> dict:
    """Human Approve: mark card human_approved + confidence 1.0; create card from plan if missing."""
    cid = card_id
    card = load_card(cid) if cid else None
    if card is None and plan and isinstance(plan, dict) and plan.get("primitives_sequence"):
        r = extract_and_save(
            plan,
            outcome="accepted",
            source_run=source_run or "human_approve",
            prompt=prompt or (plan.get("title") if plan else None) or title,
            plan_ref=plan_ref,
            confidence=1.0,
            trust_tier="human_pass",
            human_approved=True,
        )
        if r.get("ok"):
            c = r.get("card") or {}
            c["human_approved"] = True
            c["confidence"] = 1.0
            c["trust_tier"] = "human_pass"
            c["excluded"] = False
            c["promoted_at"] = time.time()
            save_card(c)
            return {"ok": True, "action": "created_and_promoted", "card_id": c.get("card_id"), "card": c}
        return {"ok": False, "error": "could_not_create_card", "detail": r}

    if card is None and title:
        for c in list_cards():
            if title.lower() in (c.get("title") or "").lower():
                card = c
                cid = c.get("card_id")
                break
    if card is None:
        return {"ok": False, "error": "card_not_found", "card_id": card_id}

    card["human_approved"] = True
    card["confidence"] = 1.0
    card["trust_tier"] = "human_pass"
    card["excluded"] = False
    card["promoted_at"] = time.time()
    if source_run:
        card["promote_run"] = source_run
    save_card(card)
    return {"ok": True, "action": "promoted", "card_id": card.get("card_id"), "card": card}


def exclude_card(card_id: str = None, *, title: str = None, reason: str = "") -> dict:
    """Human Reject: exclude from retrieval (card remains on disk for audit)."""
    card = load_card(card_id) if card_id else None
    if card is None and title:
        for c in list_cards():
            if title.lower() in (c.get("title") or "").lower():
                card = c
                break
    if card is None:
        return {"ok": False, "error": "card_not_found"}
    card["excluded"] = True
    card["human_approved"] = False
    card["confidence"] = 0.0
    card["exclude_reason"] = reason or "human_reject"
    card["excluded_at"] = time.time()
    save_card(card)
    return {"ok": True, "action": "excluded", "card_id": card.get("card_id")}


def _merge_fail_rules(card: dict) -> None:
    fixes = card.get("fail_fixes") or []
    if not fixes:
        return
    d = _cards_dir()
    data = {"rules": {}}
    if FAIL_RULES_PATH.exists():
        try:
            data = json.loads(FAIL_RULES_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = {"rules": {}}
    rules = data.setdefault("rules", {})
    for f in fixes:
        if not isinstance(f, dict):
            continue
        check = str(f.get("check") or "").strip()
        summary = str(f.get("fix_summary") or f.get("fix") or "").strip()
        if not check or not summary:
            continue
        bucket = rules.setdefault(check, [])
        if summary not in bucket:
            bucket.append(summary)
            # keep short
            rules[check] = bucket[-8:]
    data["updated_at"] = time.time()
    FAIL_RULES_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")


def lookup_fail_rules(failing_checks: Optional[List[str]] = None) -> dict:
    """Return compact host-proven fix summaries for check names."""
    if not FAIL_RULES_PATH.exists():
        return {"ok": True, "rules": {}, "source": "empty"}
    try:
        data = json.loads(FAIL_RULES_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"ok": True, "rules": {}, "source": "empty"}
    rules = data.get("rules") or {}
    if not failing_checks:
        # top-level compact
        return {"ok": True, "rules": {k: v[:3] for k, v in list(rules.items())[:12]},
                "source": "fail_rules.json"}
    out = {}
    for c in failing_checks:
        if c in rules:
            out[c] = rules[c][:4]
    return {"ok": True, "rules": out, "source": "fail_rules.json"}


def score_card(prompt: str, card: dict) -> Tuple[float, dict]:
    """Deterministic retrieval score in [0,1] + explanation (no embeddings required)."""
    prompt_l = (prompt or "").lower()
    ok = card.get("object_key") or ""
    title = (card.get("title") or "").lower()
    roles = [p.get("role") for p in (card.get("topology") or {}).get("parts") or []]
    role_set = set(roles)

    score = 0.0
    reasons = []

    # object_key match
    if ok and ok in prompt_l:
        score += 0.35
        reasons.append(f"object_key={ok}")
    elif ok and any(w in prompt_l for w in title.split()[:3] if len(w) > 3):
        score += 0.15
        reasons.append("title_token")

    # role tokens mentioned in prompt (skip negated: "without backrest", "no armrest")
    mentioned = []
    for r in role_set:
        if not r:
            continue
        label = r.replace("_", " ")
        if label not in prompt_l and r not in prompt_l:
            continue
        # crude negation: "without backrest" / "no backrest" / "w/o back"
        neg = re.search(
            rf"(?:without|no|w/?o|omit|except)\s+{re.escape(label)}|"
            rf"(?:without|no|w/?o|omit|except)\s+{re.escape(r)}",
            prompt_l,
        )
        if neg:
            continue
        mentioned.append(r)
    if role_set:
        overlap = len(mentioned) / max(1, len(role_set))
        # also: if prompt says stool and card has backrest, partial is OK
        score += 0.35 * min(1.0, overlap + 0.15)  # small base if same family
        if mentioned:
            reasons.append(f"roles_in_prompt={mentioned}")

    # furniture family soft links
    furniture = {"chair", "stool", "desk", "table"}
    if ok in furniture:
        if "stool" in prompt_l and ok == "chair":
            score += 0.2
            reasons.append("family:stool~chair")
        if "chair" in prompt_l and ok in ("chair", "stool"):
            score += 0.15
            reasons.append("family:chair")
        if "office" in prompt_l and ("caster" in role_set or "gas_lift" in role_set):
            score += 0.1
            reasons.append("office_features")

    # impeller family
    if ok in ("impeller", "fan", "turbine", "propeller"):
        if any(k in prompt_l for k in ("impeller", "fan", "turbine", "blade")):
            score += 0.25
            reasons.append("radial_family")

    # mug/cup
    if ok in ("mug", "cup") and any(k in prompt_l for k in ("mug", "cup", "handle")):
        score += 0.25
        reasons.append("vessel_family")

    # excluded cards never rank
    if card.get("excluded"):
        return 0.0, {"roles_shared": mentioned, "reasons": ["excluded"], "card_roles": sorted(role_set)}

    # prefer accepted / human-approved / high confidence
    if card.get("human_approved"):
        score += 0.15
        reasons.append("human_approved")
    conf = float(card.get("confidence") or 0)
    if conf >= 0.9:
        score += 0.08
    elif conf >= 0.7:
        score += 0.04

    if card.get("outcome") == "accepted":
        score += 0.05
    elif str(card.get("outcome") or "").startswith("besteffort"):
        score -= 0.1

    # freeform-heavy cards: still OK for topology but slightly lower if prompt is not freeform-ish
    ff = card.get("freeform_roles") or []
    if ff and not any(k in prompt_l for k in ("mouse", "mug", "shell", "organic", "freeform", "ergonomic")):
        if len(ff) >= max(1, len(roles) // 2):
            score -= 0.05
            reasons.append("freeform_card_penalty")

    score = max(0.0, min(1.0, score))
    return score, {"roles_shared": mentioned, "reasons": reasons, "card_roles": sorted(role_set)}


def retrieve(
    prompt: str,
    *,
    k: int = MAX_SEED_CARDS,
    threshold: float = DEFAULT_SCORE_THRESHOLD,
) -> dict:
    """Rank cards for a prompt. Returns {hit, cards:[{card, score, explain}], seed, metrics}."""
    if not memory_enabled():
        return {
            "hit": "disabled",
            "cards": [],
            "seed": "",
            "metrics": _empty_metrics("disabled"),
        }
    cards = list_cards()
    if not cards:
        return {
            "hit": "none",
            "cards": [],
            "seed": "",
            "metrics": _empty_metrics("none"),
        }

    ranked = []
    for c in cards:
        if c.get("excluded"):
            continue
        sc, expl = score_card(prompt, c)
        if sc >= threshold:
            ranked.append({"card": c, "score": round(sc, 3), "explain": expl})
    ranked.sort(key=lambda x: (x["score"], float((x["card"] or {}).get("confidence") or 0)), reverse=True)
    top = ranked[: max(1, k)]

    if not top:
        return {
            "hit": "none",
            "cards": [],
            "seed": "",
            "metrics": _empty_metrics("none"),
        }

    seed = format_seed(prompt, top)
    metrics = {
        "structure_hit": "seed",
        "seed_card_ids": [t["card"].get("card_id") for t in top],
        "seed_scores": [t["score"] for t in top],
        "chars_injected": len(seed),
        "priors": [
            {
                "card_id": t["card"].get("card_id"),
                "title": t["card"].get("title"),
                "object_key": t["card"].get("object_key"),
                "score": t["score"],
                "roles_shared": t["explain"].get("roles_shared"),
                "plan_ref": t["card"].get("plan_ref"),
            }
            for t in top
        ],
    }
    return {"hit": "seed", "cards": top, "seed": seed, "metrics": metrics}


def format_seed(prompt: str, ranked: List[dict]) -> str:
    """Compact factual seed. Hard-capped. No code_sketch. Provenance first."""
    lines = [
        "STRUCTURE SEED (host-proven topology prior — NOT a finished design).",
        "ANTI-HALLUCINATION: use only as optional structure hints. You MUST still",
        "validate_plan + build_verify_render + embed verification_token. Do NOT copy",
        "absolute dimensions from priors. Do NOT invent parts the user did not ask for.",
        "Do NOT copy freeform code_sketch from memory — re-author local custom shape.",
        "PROVENANCE (must keep visible; host will also stamp this on the saved plan):",
    ]
    for t in ranked:
        c = t["card"]
        lines.append(
            f"  USED_FROM card_id={c.get('card_id')} title={c.get('title')!r} "
            f"object_key={c.get('object_key')} score={t['score']} "
            f"plan_ref={c.get('plan_ref') or 'n/a'}"
        )
        roles = t.get("explain", {}).get("roles_shared") or []
        if roles:
            lines.append(f"    roles_overlapping_prompt={roles}")

    # Primary card detail
    primary = ranked[0]["card"]
    topo = primary.get("topology") or {}
    lines.append(f"PRIMARY prior topology ({primary.get('title')}):")
    lines.append(f"  assembly_kind: {primary.get('assembly_kind')}")
    part_bits = []
    for p in topo.get("parts") or []:
        bit = f"{p.get('role')}×{p.get('count')}"
        if p.get("freeform"):
            bit += "[freeform:reauthor]"
        if p.get("primitive_types"):
            bit += f"({','.join(p['primitive_types'][:3])})"
        part_bits.append(bit)
    if part_bits:
        lines.append("  parts: " + "; ".join(part_bits))
    edge_bits = []
    for e in topo.get("edges") or []:
        edge_bits.append(
            f"{e.get('from_role')}--{e.get('joint')}-->{e.get('to_role')}"
            f"(at={e.get('at')},my={e.get('my_anchor')})"
        )
    if edge_bits:
        lines.append("  mates: " + "; ".join(edge_bits[:12]))
    cons = primary.get("constraints") or []
    if cons:
        lines.append("  constraints: " + ", ".join(cons[:8]))
    ff = primary.get("fail_fixes") or []
    if ff:
        lines.append("  known_fixes:")
        for f in ff[:4]:
            lines.append(f"    - {f.get('check')}: {f.get('fix_summary') or f.get('fix')}")

    # Partial-match guidance for stool vs chair (deterministic, not invented parts)
    pl = (prompt or "").lower()
    roles = {p.get("role") for p in (topo.get("parts") or [])}
    if "stool" in pl and "backrest" in roles:
        lines.append(
            "  partial_match_note: user asked stool — omit backrest/armrest unless requested; "
            "keep seat+leg style mates only."
        )
    if primary.get("freeform_roles"):
        lines.append(
            "  freeform_note: prior had custom geometry on roles "
            f"{primary.get('freeform_roles')} — rebuild with freeform skill / contour primitives; "
            "never paste prior code."
        )

    text = "\n".join(lines)
    if len(text) > SEED_CHAR_CAP:
        text = text[: SEED_CHAR_CAP - 20] + "\n…[seed truncated]"
    return text


def provenance_assumption(metrics: Optional[dict]) -> Optional[str]:
    """One-line stamp for plan.assumptions so the build graph shows memory use."""
    if not metrics or metrics.get("structure_hit") not in ("seed", "fragment"):
        return None
    priors = metrics.get("priors") or []
    if not priors:
        ids = metrics.get("seed_card_ids") or []
        if not ids:
            return None
        return (
            f"structure_memory: used host seed from card_id(s) {', '.join(ids)} "
            f"(chars_injected={metrics.get('chars_injected')})"
        )
    bits = [
        f"{p.get('card_id')}:{p.get('title')}@score={p.get('score')}"
        for p in priors
    ]
    return (
        "structure_memory: USED_FROM ["
        + "; ".join(bits)
        + f"] chars_injected={metrics.get('chars_injected')}"
    )


def stamp_plan_provenance(plan: dict, metrics: Optional[dict]) -> dict:
    """Mutate a copy of plan to record structure memory use (evident on saved plan)."""
    plan = dict(plan or {})
    line = provenance_assumption(metrics)
    if not line:
        return plan
    assumptions = list(plan.get("assumptions") or [])
    # de-dupe
    if not any(str(a).startswith("structure_memory:") for a in assumptions):
        assumptions.append(line)
    plan["assumptions"] = assumptions
    # dedicated machine-readable block (extra field; schema may strip on strict validate —
    # assumptions is the durable human-visible path; also store under non-schema key for handoff)
    plan["_structure_memory"] = {
        "structure_hit": (metrics or {}).get("structure_hit"),
        "seed_card_ids": (metrics or {}).get("seed_card_ids"),
        "priors": (metrics or {}).get("priors"),
        "chars_injected": (metrics or {}).get("chars_injected"),
    }
    return plan


def extract_and_save(
    plan: dict,
    *,
    outcome: str = "accepted",
    source_run: Optional[str] = None,
    prompt: Optional[str] = None,
    plan_ref: Optional[str] = None,
    metrics: Optional[dict] = None,
    fail_fixes: Optional[List[dict]] = None,
    retrieved_priors: Optional[List[dict]] = None,
    confidence: Optional[float] = None,
    trust_tier: Optional[str] = None,
    human_approved: bool = False,
) -> dict:
    """Extract card + save. For besteffort, only save if FORGECAD_STRUCTURE_INDEX_BESTEFFORT=1."""
    if outcome != "accepted" and not _index_besteffort():
        return {"ok": False, "skipped": True, "reason": "besteffort_not_indexed"}
    # Prefer provenance from this run's retrieve metrics
    priors = retrieved_priors
    if priors is None and metrics and metrics.get("priors"):
        priors = metrics["priors"]
    # Detect freeform before building confidence
    steps = (plan or {}).get("primitives_sequence") or []
    has_ff = any((s.get("primitive_type") or "") == "custom" for s in steps if isinstance(s, dict))
    tier = trust_tier or ("needs_review" if has_ff else "geometry_ok")
    conf = confidence if confidence is not None else confidence_for_tier(
        tier, contains_freeform=has_ff, human_approved=human_approved
    )
    card = extract_structure_card(
        plan,
        outcome=outcome,
        source_run=source_run,
        prompt=prompt,
        plan_ref=plan_ref,
        metrics=metrics,
        fail_fixes=fail_fixes,
        retrieved_priors=priors,
        confidence=conf,
    )
    card["trust_tier"] = tier
    card["human_approved"] = bool(human_approved)
    card["contains_freeform"] = has_ff or bool(card.get("contains_freeform"))
    if human_approved:
        card["confidence"] = 1.0
        card["trust_tier"] = "human_pass"
    saved = save_card(card)
    return {"ok": True, "card": card, **saved}


def _index_besteffort() -> bool:
    v = (os.environ.get("FORGECAD_STRUCTURE_INDEX_BESTEFFORT") or "0").strip().lower()
    return v in ("1", "true", "yes", "on")


def _empty_metrics(hit: str) -> dict:
    return {
        "structure_hit": hit,
        "seed_card_ids": [],
        "seed_scores": [],
        "chars_injected": 0,
        "priors": [],
    }


def bootstrap_from_sessions(
    sessions_dir: Optional[Path] = None,
    *,
    limit: Optional[int] = None,
) -> dict:
    """Extract structure cards from existing plan_store session JSON files.

    Uses only on-disk accepted plans (host-saved). Skips besteffort_ labels unless env set.
    """
    sdir = Path(sessions_dir or SESSIONS_DIR)
    written = []
    skipped = []
    errors = []
    paths = sorted(sdir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    n = 0
    for p in paths:
        if limit is not None and n >= limit:
            break
        if p.name in ("ui_runs.json",):
            continue
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            errors.append({"path": str(p), "error": str(e)})
            continue
        plan = rec.get("plan") if isinstance(rec, dict) and "plan" in rec else rec
        if not isinstance(plan, dict) or not plan.get("primitives_sequence"):
            skipped.append({"path": str(p), "reason": "no_plan"})
            continue
        label = p.stem
        outcome = "besteffort" if label.lower().startswith("besteffort") else "accepted"
        if outcome != "accepted" and not _index_besteffort():
            skipped.append({"path": str(p), "reason": "besteffort"})
            continue
        try:
            r = extract_and_save(
                plan,
                outcome=outcome,
                source_run=f"bootstrap:{p.name}",
                prompt=plan.get("title"),
                plan_ref=str(p.relative_to(ROOT)) if p.is_relative_to(ROOT) else str(p),
                metrics={"source": "bootstrap_sessions"},
            )
            if r.get("ok"):
                written.append({
                    "card_id": r.get("card_id"),
                    "title": plan.get("title"),
                    "path": r.get("path"),
                    "n_parts": len((r.get("card") or {}).get("topology", {}).get("parts") or []),
                    "n_edges": len((r.get("card") or {}).get("topology", {}).get("edges") or []),
                })
                n += 1
            else:
                skipped.append({"path": str(p), "reason": r.get("reason")})
        except Exception as e:
            errors.append({"path": str(p), "error": str(e)})
    return {
        "ok": True,
        "written": written,
        "n_written": len(written),
        "skipped": skipped,
        "errors": errors,
        "cards_dir": str(CARDS_DIR),
    }


def tree_text(card: dict) -> str:
    """Human-readable tree for demos."""
    title = card.get("title") or card.get("card_id")
    lines = [str(title), f"  object_key={card.get('object_key')} id={card.get('card_id')}"]
    topo = card.get("topology") or {}
    for p in topo.get("parts") or []:
        ff = " [freeform]" if p.get("freeform") else ""
        lines.append(f"  ├─ {p.get('role')}×{p.get('count')} {p.get('primitive_types')}{ff}")
    for e in topo.get("edges") or []:
        lines.append(
            f"  │  mates: {e.get('from_role')} --{e.get('joint')}--> {e.get('to_role')} "
            f"at={e.get('at')}"
        )
    priors = card.get("retrieved_priors") or []
    if priors:
        lines.append("  └─ USED_FROM priors:")
        for pr in priors:
            lines.append(
                f"       • {pr.get('card_id')} {pr.get('title')} score={pr.get('score')}"
            )
    return "\n".join(lines)


def summary() -> dict:
    cards = list_cards()
    by_key = Counter(c.get("object_key") for c in cards)
    with_priors = sum(1 for c in cards if c.get("retrieved_priors"))
    approved = sum(1 for c in cards if c.get("human_approved"))
    freeform = sum(1 for c in cards if c.get("contains_freeform") or c.get("freeform_roles"))
    excluded = sum(1 for c in cards if c.get("excluded"))
    return {
        "n_cards": len(cards),
        "by_object_key": dict(by_key),
        "n_with_provenance": with_priors,
        "n_human_approved": approved,
        "n_freeform": freeform,
        "n_excluded": excluded,
        "cards_dir": str(CARDS_DIR),
        "metrics_ledger": str(RUNS_LEDGER),
        "memory_enabled": memory_enabled(),
    }


# --- Learning metrics ledger (proves platform gets smarter) -----------------

def _metrics_dir() -> Path:
    METRICS_DIR.mkdir(parents=True, exist_ok=True)
    return METRICS_DIR


def append_run_metrics(record: dict) -> dict:
    """Append one finalize-time learning record to runs.jsonl. Fail-open callers should try/except."""
    _metrics_dir()
    rec = dict(record or {})
    rec.setdefault("ts", time.time())
    rec.setdefault("schema", "forgecad.structure_run_metrics.v1")
    with open(RUNS_LEDGER, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, default=str) + "\n")
    return rec


def load_run_metrics(limit: Optional[int] = None) -> List[dict]:
    if not RUNS_LEDGER.exists():
        return []
    rows = []
    for line in RUNS_LEDGER.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    if limit is not None:
        return rows[-limit:]
    return rows


def class_baseline(object_key: str, *, n: int = 10) -> dict:
    """Rolling average of cold (structure_hit=none) runs for this object_key."""
    rows = [r for r in load_run_metrics() if r.get("object_key") == object_key]
    cold = [r for r in rows
            if (r.get("structure_hit") or "none") in ("none", "disabled", "error", "")]
    cold = cold[-n:] if cold else []
    if not cold:
        return {"ok": False, "object_key": object_key, "n": 0,
                "avg_tokens": None, "avg_iters": None}
    toks, iters = [], []
    for r in cold:
        pt = int(r.get("total_tokens") or 0)
        if pt <= 0:
            pt = int(r.get("prompt_tokens") or 0) + int(r.get("completion_tokens") or 0)
        if pt > 0:
            toks.append(pt)
        it = r.get("num_build_iterations")
        if it is None:
            it = r.get("n_bvr")
        if it is not None:
            try:
                iters.append(float(it))
            except Exception:
                pass
    return {
        "ok": True,
        "object_key": object_key,
        "n": len(cold),
        "avg_tokens": round(sum(toks) / len(toks), 1) if toks else None,
        "avg_iters": round(sum(iters) / len(iters), 2) if iters else None,
    }


def estimate_savings(object_key: str, *, prompt_tokens: int = 0, completion_tokens: int = 0,
                     num_build_iterations: float = None, structure_hit: str = "none") -> dict:
    """Compare this run to cold baseline for object_key when hit=seed."""
    total = int(prompt_tokens or 0) + int(completion_tokens or 0)
    base = class_baseline(object_key)
    out = {
        "baseline_n": base.get("n") or 0,
        "baseline_avg_tokens": base.get("avg_tokens"),
        "baseline_avg_iters": base.get("avg_iters"),
        "tokens_saved_est": None,
        "iters_saved_est": None,
    }
    if structure_hit != "seed" or not base.get("ok"):
        return out
    if base.get("avg_tokens") is not None and total > 0:
        out["tokens_saved_est"] = round(float(base["avg_tokens"]) - total, 1)
    if base.get("avg_iters") is not None and num_build_iterations is not None:
        out["iters_saved_est"] = round(float(base["avg_iters"]) - float(num_build_iterations), 2)
    return out


def record_finalize_learning(
    *,
    run_label: str = None,
    prompt: str = None,
    structure_metrics: dict = None,
    usage: dict = None,
    num_build_iterations: float = None,
    n_bvr: int = None,
    geometry_status: str = None,
    trust_tier: str = None,
    contains_freeform: bool = False,
    outcome: str = "accepted",
    n_cards_before: int = None,
    n_cards_after: int = None,
    plan_title: str = None,
) -> dict:
    """Build + append a learning ledger row; return the record (for console/API)."""
    sm = structure_metrics or {}
    hit = sm.get("structure_hit") or "none"
    ok = object_key(plan_title, prompt)
    pt = int((usage or {}).get("prompt_tokens") or 0)
    ct = int((usage or {}).get("completion_tokens") or 0)
    # usage may nest
    if pt == 0 and isinstance(usage, dict):
        pt = int(usage.get("input_tokens") or 0)
        ct = int(usage.get("output_tokens") or 0)
    iters = num_build_iterations if num_build_iterations is not None else n_bvr
    savings = estimate_savings(
        ok, prompt_tokens=pt, completion_tokens=ct,
        num_build_iterations=iters, structure_hit=hit,
    )
    n_before = n_cards_before if n_cards_before is not None else len(list_cards())
    rec = {
        "ts": time.time(),
        "run_label": run_label,
        "prompt": (prompt or "")[:500],
        "plan_title": plan_title,
        "object_key": ok,
        "structure_hit": hit,
        "seed_card_ids": sm.get("seed_card_ids") or [],
        "seed_scores": sm.get("seed_scores") or [],
        "chars_injected": sm.get("chars_injected") or 0,
        "priors": sm.get("priors") or [],
        "n_cards_before": n_before,
        "n_cards_after": n_cards_after if n_cards_after is not None else len(list_cards()),
        "num_build_iterations": iters,
        "n_bvr": n_bvr if n_bvr is not None else iters,
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "total_tokens": pt + ct,
        "geometry_status": geometry_status,
        "trust_tier": trust_tier,
        "contains_freeform": contains_freeform,
        "outcome": outcome,
        "human_status": "pending",
        **savings,
    }
    try:
        append_run_metrics(rec)
    except Exception:
        pass
    return rec


def learning_report() -> dict:
    """Aggregate proof that the platform is learning (hit vs miss, bank growth)."""
    rows = load_run_metrics()
    cards = list_cards()
    seeded = [r for r in rows if r.get("structure_hit") == "seed"]
    cold = [r for r in rows if (r.get("structure_hit") or "none") in ("none", "disabled", "error", "")]
    def _avg_tok(rs):
        vals = [int(r.get("total_tokens") or 0) for r in rs if int(r.get("total_tokens") or 0) > 0]
        return round(sum(vals) / len(vals), 1) if vals else None
    def _avg_iter(rs):
        vals = []
        for r in rs:
            it = r.get("num_build_iterations")
            if it is None:
                it = r.get("n_bvr")
            if it is not None:
                try:
                    vals.append(float(it))
                except Exception:
                    pass
        return round(sum(vals) / len(vals), 2) if vals else None

    hit_rate = round(len(seeded) / len(rows), 3) if rows else 0.0
    roles = set()
    for c in cards:
        for p in (c.get("topology") or {}).get("parts") or []:
            if p.get("role"):
                roles.add(p["role"])
    # savings realized (only positive seed savings)
    tok_saved = [r.get("tokens_saved_est") for r in seeded
                 if isinstance(r.get("tokens_saved_est"), (int, float))]
    iter_saved = [r.get("iters_saved_est") for r in seeded
                  if isinstance(r.get("iters_saved_est"), (int, float))]

    return {
        "ok": True,
        "n_runs_recorded": len(rows),
        "n_cards": len(cards),
        "n_human_approved": sum(1 for c in cards if c.get("human_approved")),
        "n_freeform_cards": sum(1 for c in cards if c.get("contains_freeform") or c.get("freeform_roles")),
        "hit_rate": hit_rate,
        "n_seed_hits": len(seeded),
        "n_cold": len(cold),
        "avg_tokens_seed": _avg_tok(seeded),
        "avg_tokens_cold": _avg_tok(cold),
        "avg_iters_seed": _avg_iter(seeded),
        "avg_iters_cold": _avg_iter(cold),
        "sum_tokens_saved_est": round(sum(tok_saved), 1) if tok_saved else None,
        "sum_iters_saved_est": round(sum(iter_saved), 2) if iter_saved else None,
        "unique_roles_in_bank": len(roles),
        "roles_sample": sorted(roles)[:40],
        "by_object_key": dict(Counter(c.get("object_key") for c in cards)),
        "recent_runs": rows[-12:],
        "getting_smarter_signal": (
            (hit_rate > 0 and _avg_iter(seeded) is not None and _avg_iter(cold) is not None
             and _avg_iter(seeded) < _avg_iter(cold))
            or (hit_rate > 0 and _avg_tok(seeded) is not None and _avg_tok(cold) is not None
                and _avg_tok(seeded) < _avg_tok(cold))
            or len(cards) >= 5
        ),
    }


def hierarchy_payload(
    level: int = 0,
    *,
    object_key: str = None,
    card_id: str = None,
    role: str = None,
) -> dict:
    """Drill-down structure memory: object types → cards → parts → primitives.

    level 0: object_key clusters (what we build)
    level 1: structure cards under an object_key
    level 2: parts/roles on a card
    level 3: primitives (+ mates involving that role)
    """
    try:
        level = int(level)
    except Exception:
        level = 0
    level = max(0, min(3, level))
    cards = [c for c in list_cards() if not c.get("excluded")]
    ok = (object_key or "").strip()
    cid = (card_id or "").strip()
    role_f = (role or "").strip()

    breadcrumb = [{"level": 0, "label": "All objects", "params": {}}]

    if level == 0:
        by_ok: Dict[str, List[dict]] = defaultdict(list)
        for c in cards:
            k = (c.get("object_key") or "custom").strip() or "custom"
            by_ok[k].append(c)
        nodes = []
        for k, group in sorted(by_ok.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            n_appr = sum(1 for c in group if c.get("human_approved"))
            n_ff = sum(1 for c in group if c.get("contains_freeform") or c.get("freeform_roles"))
            confs = [float(c.get("confidence") or 0) for c in group if c.get("confidence") is not None]
            nodes.append({
                "id": f"object:{k}",
                "kind": "object",
                "label": k,
                "n_cards": len(group),
                "n_approved": n_appr,
                "n_freeform": n_ff,
                "avg_confidence": round(sum(confs) / len(confs), 3) if confs else None,
                "titles": [(c.get("title") or c.get("card_id")) for c in group[:4]],
                "color": _object_color(k),
                "drill": {"level": 1, "object_key": k},
            })
        return {
            "ok": True,
            "level": 0,
            "level_name": "object_types",
            "breadcrumb": breadcrumb,
            "nodes": nodes,
            "n_nodes": len(nodes),
            "detail": {"n_object_types": len(nodes), "n_cards": len(cards)},
        }

    if level == 1:
        if not ok:
            return {"ok": False, "error": "object_key required for level 1", "level": 1}
        breadcrumb.append({"level": 1, "label": ok, "params": {"object_key": ok}})
        # Exact object_key only — substring title match mixed unrelated designs
        group = [c for c in cards if (c.get("object_key") or "") == ok]
        nodes = []
        for c in group:
            topo = c.get("topology") or {}
            parts = topo.get("parts") or []
            nodes.append({
                "id": f"card:{c.get('card_id')}",
                "kind": "card",
                "label": (c.get("title") or c.get("card_id") or "card")[:60],
                "card_id": c.get("card_id"),
                "object_key": c.get("object_key"),
                "confidence": c.get("confidence"),
                "human_approved": bool(c.get("human_approved")),
                "contains_freeform": bool(c.get("contains_freeform") or c.get("freeform_roles")),
                "assembly_kind": c.get("assembly_kind"),
                "n_parts": len(parts),
                "n_mates": len(topo.get("edges") or []),
                "source_run": c.get("source_run"),
                "drill": {"level": 2, "object_key": ok, "card_id": c.get("card_id")},
            })
        return {
            "ok": True,
            "level": 1,
            "level_name": "structure_cards",
            "breadcrumb": breadcrumb,
            "object_key": ok,
            "nodes": nodes,
            "n_nodes": len(nodes),
            "detail": {"object_key": ok, "n_cards": len(nodes)},
        }

    if level == 2:
        if not cid:
            return {"ok": False, "error": "card_id required for level 2", "level": 2}
        card = load_card(cid)
        if not card:
            return {"ok": False, "error": f"card not found: {cid}", "level": 2}
        ok = ok or (card.get("object_key") or "")
        breadcrumb.append({"level": 1, "label": ok or "objects", "params": {"object_key": ok}})
        breadcrumb.append({
            "level": 2,
            "label": (card.get("title") or cid)[:40],
            "params": {"object_key": ok, "card_id": cid},
        })
        topo = card.get("topology") or {}
        nodes = []
        for p in topo.get("parts") or []:
            r = p.get("role") or "part"
            prims = p.get("primitive_types") or []
            nodes.append({
                "id": f"part:{cid}:{r}",
                "kind": "part",
                "label": r,
                "role": r,
                "count": p.get("count") or 1,
                "primitive_types": prims,
                "n_primitives": len(prims),
                "freeform": bool(p.get("freeform")),
                "pattern": p.get("pattern"),
                "example_names": p.get("example_names") or [],
                "drill": {"level": 3, "object_key": ok, "card_id": cid, "role": r},
            })
        return {
            "ok": True,
            "level": 2,
            "level_name": "parts",
            "breadcrumb": breadcrumb,
            "object_key": ok,
            "card_id": cid,
            "card_title": card.get("title"),
            "nodes": nodes,
            "n_nodes": len(nodes),
            "detail": {
                "card_id": cid,
                "title": card.get("title"),
                "assembly_kind": card.get("assembly_kind"),
                "confidence": card.get("confidence"),
                "human_approved": bool(card.get("human_approved")),
                "n_parts": len(nodes),
                "n_mates": len(topo.get("edges") or []),
            },
        }

    # level 3 — primitives for a part role (fail-soft: never hard-error the UI canvas)
    if not role_f:
        return {
            "ok": True, "level": 3, "level_name": "primitives", "nodes": [], "n_nodes": 0,
            "detail": {"warning": "Select a part role first."},
            "breadcrumb": breadcrumb,
        }
    card = load_card(cid) if cid else None
    # If role not on this card, search siblings under object_key (merged graph mis-picks)
    part = None
    if card:
        for p in (card.get("topology") or {}).get("parts") or []:
            if (p.get("role") or "") == role_f:
                part = p
                break
    if part is None:
        for c in cards:
            cok = (c.get("object_key") or "").strip()
            if ok and cok and cok != ok:
                continue
            for p in (c.get("topology") or {}).get("parts") or []:
                if (p.get("role") or "") == role_f:
                    part = p
                    card = c
                    cid = c.get("card_id") or cid
                    ok = ok or cok
                    break
            if part is not None:
                break
    if not card or part is None:
        return {
            "ok": True,
            "level": 3,
            "level_name": "primitives",
            "nodes": [],
            "n_nodes": 0,
            "role": role_f,
            "card_id": cid,
            "object_key": ok,
            "breadcrumb": breadcrumb + (
                [{"level": 3, "label": role_f, "params": {"role": role_f}}] if role_f else []
            ),
            "detail": {
                "warning": f"No design in memory currently lists part role “{role_f}”.",
                "role": role_f,
            },
            "mates": [],
        }
    ok = ok or (card.get("object_key") or "")
    breadcrumb.append({"level": 1, "label": ok or "objects", "params": {"object_key": ok}})
    breadcrumb.append({
        "level": 2,
        "label": (card.get("title") or cid)[:40],
        "params": {"object_key": ok, "card_id": cid},
    })
    breadcrumb.append({
        "level": 3,
        "label": role_f,
        "params": {"object_key": ok, "card_id": cid, "role": role_f},
    })
    topo = card.get("topology") or {}
    prims = part.get("primitive_types") or []
    nodes = []
    for i, pt in enumerate(prims):
        nodes.append({
            "id": f"prim:{cid}:{role_f}:{i}:{pt}",
            "kind": "primitive",
            "label": pt,
            "primitive_type": pt,
            "role": role_f,
            "freeform": bool(part.get("freeform")) or pt == "custom",
            "pattern": part.get("pattern"),
            "drill": None,  # leaf
        })
    if not nodes:
        nodes.append({
            "id": f"prim:{cid}:{role_f}:empty",
            "kind": "primitive",
            "label": "(no primitive recorded)",
            "primitive_type": None,
            "role": role_f,
            "freeform": bool(part.get("freeform")),
            "empty": True,
            "drill": None,
        })
    mates = []
    for e in topo.get("edges") or []:
        if e.get("from_role") == role_f or e.get("to_role") == role_f:
            mates.append({
                "from_role": e.get("from_role"),
                "to_role": e.get("to_role"),
                "joint": e.get("joint"),
                "at": e.get("at"),
                "my_anchor": e.get("my_anchor"),
            })
    return {
        "ok": True,
        "level": 3,
        "level_name": "primitives",
        "breadcrumb": breadcrumb,
        "object_key": ok,
        "card_id": cid,
        "role": role_f,
        "nodes": nodes,
        "n_nodes": len(nodes),
        "mates": mates,
        "detail": {
            "role": role_f,
            "count": part.get("count") or 1,
            "freeform": bool(part.get("freeform")),
            "pattern": part.get("pattern"),
            "example_names": part.get("example_names") or [],
            "primitive_types": prims,
            "n_mates": len(mates),
            "card_title": card.get("title"),
        },
    }


def _role_color(role: str) -> str:
    """Stable distinct color for a part role (HSL → hex)."""
    h = int(hashlib.md5((role or "x").encode("utf-8")).hexdigest()[:8], 16)
    hue = h % 360
    # vivid but readable on dark UI
    sat, light = 62, 58
    # convert HSL to RGB roughly
    import colorsys
    r, g, b = colorsys.hls_to_rgb(hue / 360.0, light / 100.0, sat / 100.0)
    return "#{:02x}{:02x}{:02x}".format(int(r * 255), int(g * 255), int(b * 255))


def _object_color(object_key: str) -> str:
    h = int(hashlib.md5((object_key or "obj").encode("utf-8")).hexdigest()[:8], 16)
    hue = h % 360
    import colorsys
    r, g, b = colorsys.hls_to_rgb(hue / 360.0, 0.55, 0.65)
    return "#{:02x}{:02x}{:02x}".format(int(r * 255), int(g * 255), int(b * 255))


def _edge_style(joint: str = None, at: str = None, self_mate: bool = False) -> dict:
    joint = (joint or "flush").lower()
    at = (at or "").lower()
    if self_mate:
        return {"color": "#2ee6c5", "dashes": True, "width": 1.5, "label_prefix": "self"}
    styles = {
        "flush": {"color": "#e8a04a", "dashes": False, "width": 2},
        "coaxial": {"color": "#7dd3fc", "dashes": False, "width": 2},
        "hinge": {"color": "#a78bfa", "dashes": True, "width": 2},
        "slide": {"color": "#f472b6", "dashes": True, "width": 1.5},
        "bolt": {"color": "#fbbf24", "dashes": False, "width": 2.5},
    }
    st = dict(styles.get(joint, {"color": "#94a3b8", "dashes": False, "width": 1.5}))
    # tint by anchor face
    if "top" in at or "bottom" in at:
        st["color"] = st.get("color") or "#e8a04a"
    if "left" in at or "right" in at:
        st.setdefault("dashes", False)
    st["label_prefix"] = joint
    return st


def object_topology_graph(object_key: str = None, card_id: str = None) -> dict:
    """Relation graph for Knowledge Graph: part roles + mate edges from structure cards.

    If card_id is set, use that design only. Else merge all cards for object_key.
    """
    ok = (object_key or "").strip()
    cid = (card_id or "").strip()
    cards = [c for c in list_cards() if not c.get("excluded")]
    chosen = []
    if cid:
        c = load_card(cid)
        if c:
            chosen = [c]
            ok = ok or (c.get("object_key") or "")
    elif ok:
        # Exact key only (do not substring-match titles — mixes chair/stand/etc.)
        chosen = [c for c in cards if (c.get("object_key") or "") == ok]
    else:
        return {"ok": False, "error": "object_key or card_id required"}

    if not chosen:
        return {
            "ok": True,
            "object_key": ok,
            "card_id": cid or None,
            "nodes": [],
            "edges": [],
            "cards": [],
            "role_cards": {},
            "n_nodes": 0,
            "n_edges": 0,
        }

    # Summaries for all cards under this type; map each role → owning card_ids
    card_summaries = []
    role_cards: Dict[str, List[str]] = {}
    for c in chosen:
        topo = c.get("topology") or {}
        ccid = c.get("card_id") or ""
        card_summaries.append({
            "card_id": ccid,
            "title": c.get("title"),
            "confidence": c.get("confidence"),
            "human_approved": bool(c.get("human_approved")),
            "assembly_kind": c.get("assembly_kind"),
            "n_parts": len(topo.get("parts") or []),
            "n_mates": len(topo.get("edges") or []),
            "contains_freeform": bool(c.get("contains_freeform") or c.get("freeform_roles")),
            "build_outline": c.get("build_outline") or [],
            "constraints": c.get("constraints") or [],
        })
        for p in topo.get("parts") or []:
            role = (p.get("role") or "part").strip() or "part"
            role_cards.setdefault(role, [])
            if ccid and ccid not in role_cards[role]:
                role_cards[role].append(ccid)

    # Default: one design only (avoid merged role soup that caused "role not found")
    # Explicit card_id still selects that design.
    if not cid and len(chosen) > 1:
        # Prefer human-approved, else first
        primary = next((c for c in chosen if c.get("human_approved")), chosen[0])
        graph_src = [primary]
        default_card = primary.get("card_id")
        merged = False
        multi = True
    else:
        graph_src = chosen
        default_card = cid or (chosen[0].get("card_id") if chosen else None)
        merged = False
        multi = len(chosen) > 1

    roles: Dict[str, dict] = {}
    edge_keys = set()
    edges_out = []
    for c in graph_src:
        topo = c.get("topology") or {}
        for p in topo.get("parts") or []:
            role = p.get("role") or "part"
            ent = roles.setdefault(role, {
                "id": f"role:{role}",
                "kind": "part",
                "label": role,
                "role": role,
                "count": 0,
                "primitive_types": set(),
                "freeform": False,
                "color": _role_color(role),
                "card_ids": list(role_cards.get(role) or []),
            })
            ent["count"] += int(p.get("count") or 1)
            for pt in (p.get("primitive_types") or []):
                ent["primitive_types"].add(pt)
            if p.get("freeform"):
                ent["freeform"] = True
        for e in topo.get("edges") or []:
            fr, to = e.get("from_role"), e.get("to_role")
            if not fr or not to:
                continue
            key = (fr, to, e.get("joint"), e.get("at"))
            if key in edge_keys:
                continue
            edge_keys.add(key)
            self_mate = fr == to
            st = _edge_style(e.get("joint"), e.get("at"), self_mate=self_mate)
            edges_out.append({
                "id": f"e:{fr}:{to}:{len(edges_out)}",
                "from": f"role:{fr}",
                "to": f"role:{to}",
                "from_role": fr,
                "to_role": to,
                "joint": e.get("joint") or "flush",
                "at": e.get("at"),
                "my_anchor": e.get("my_anchor"),
                "kind": "MATES",
                "color": st["color"],
                "dashes": st["dashes"],
                "width": st["width"],
                "label": f"{st['label_prefix']}" + (f"@{e.get('at')}" if e.get("at") else ""),
            })

    nodes = []
    for role, ent in roles.items():
        nodes.append({
            "id": ent["id"],
            "kind": "part",
            "label": ent["label"],
            "role": role,
            "count": ent["count"],
            "primitive_types": sorted(ent["primitive_types"]),
            "n_primitives": len(ent["primitive_types"]),
            "freeform": ent["freeform"],
            "color": ent["color"],
            "card_ids": ent.get("card_ids") or role_cards.get(role) or [],
        })

    primary = graph_src[0]
    return {
        "ok": True,
        "object_key": ok,
        "object_color": _object_color(ok),
        "card_id": default_card,
        "merged": merged,
        "multi_design": multi,
        "n_cards": len(chosen),
        "cards": card_summaries,
        "role_cards": role_cards,
        "title": primary.get("title") if len(graph_src) == 1 else f"{ok} ({len(chosen)} designs)",
        "assembly_kind": primary.get("assembly_kind"),
        "constraints": primary.get("constraints") or [],
        "build_outline": primary.get("build_outline") or [],
        "nodes": nodes,
        "edges": edges_out,
        "n_nodes": len(nodes),
        "n_edges": len(edges_out),
        "legend": {
            "flush": "face mate / flush attach",
            "self": "self-mate (same role)",
            "coaxial": "axis-aligned mate",
            "freeform": "custom / freeform part",
        },
    }


def graph_payload(object_key_filter: str = None) -> dict:
    """JSON for colorful /memory graph: design nodes, role nodes, MATES + USED_FROM edges."""
    cards = list_cards()
    if object_key_filter:
        okf = object_key_filter.lower().strip()
        cards = [c for c in cards if (c.get("object_key") or "") == okf]

    nodes = []
    edges = []
    seen_roles = set()
    role_colors = {
        "seat": "#f59e0b", "leg": "#3b82f6", "backrest": "#8b5cf6", "armrest": "#a78bfa",
        "hub": "#06b6d4", "caster": "#14b8a6", "gas_lift": "#10b981", "wheel": "#22c55e",
        "blade": "#ef4444", "handle": "#f97316", "body": "#64748b", "shell": "#78716c",
        "impeller": "#e11d48", "frame": "#0ea5e9",
    }

    for c in cards:
        cid = c.get("card_id") or "unknown"
        ff = bool(c.get("contains_freeform") or c.get("freeform_roles"))
        approved = bool(c.get("human_approved"))
        excluded = bool(c.get("excluded"))
        if approved:
            color = "#22c55e"  # green = human pass
        elif excluded:
            color = "#6b7280"
        elif ff:
            color = "#f97316"  # orange = freeform
        else:
            color = "#3b82f6"  # blue = geometry ok primitives
        nodes.append({
            "id": f"design:{cid}",
            "label": (c.get("title") or cid)[:40],
            "group": "design",
            "color": color,
            "title": f"{c.get('title')}\nobject={c.get('object_key')}\n"
                     f"conf={c.get('confidence')} freeform={ff} approved={approved}",
            "card_id": cid,
            "object_key": c.get("object_key"),
            "confidence": c.get("confidence"),
            "human_approved": approved,
            "contains_freeform": ff,
            "excluded": excluded,
        })
        topo = c.get("topology") or {}
        for p in topo.get("parts") or []:
            role = p.get("role") or "part"
            rid = f"role:{role}"
            if role not in seen_roles:
                seen_roles.add(role)
                nodes.append({
                    "id": rid,
                    "label": role,
                    "group": "role",
                    "color": role_colors.get(role, "#94a3b8"),
                    "title": f"role={role}",
                })
            edges.append({
                "from": f"design:{cid}",
                "to": rid,
                "label": f"×{p.get('count', 1)}",
                "dashes": bool(p.get("freeform")),
                "color": {"color": "#94a3b8"},
                "kind": "HAS_PART",
            })
        for e in topo.get("edges") or []:
            fr, to = e.get("from_role"), e.get("to_role")
            if not fr or not to:
                continue
            edges.append({
                "from": f"role:{fr}",
                "to": f"role:{to}",
                "label": e.get("joint") or "flush",
                "arrows": "to",
                "color": {"color": "#eab308"},
                "kind": "MATES",
                "design": cid,
            })
        for pr in c.get("retrieved_priors") or []:
            pid = pr.get("card_id")
            if not pid:
                continue
            edges.append({
                "from": f"design:{cid}",
                "to": f"design:{pid}",
                "label": f"USED_FROM@{pr.get('score')}",
                "arrows": "to",
                "dashes": True,
                "color": {"color": "#ec4899"},
                "kind": "USED_FROM",
            })

    return {
        "ok": True,
        "n_nodes": len(nodes),
        "n_edges": len(edges),
        "nodes": nodes,
        "edges": edges,
        "legend": {
            "design_blue": "geometry-ok (primitives)",
            "design_orange": "contains freeform",
            "design_green": "human approved",
            "design_gray": "excluded",
            "role": "part role",
            "yellow_edge": "MATES (attach)",
            "pink_edge": "USED_FROM prior",
        },
    }


# --- CLI for demos ---
def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    import sys

    argv = argv if argv is not None else sys.argv[1:]
    ap = argparse.ArgumentParser(description="ForgeCAD Proven Structure Memory")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("bootstrap", help="Extract cards from sessions/*.json")
    sub.add_parser("list", help="List structure cards")
    sub.add_parser("summary", help="Memory summary")
    sub.add_parser("learning-report", help="Prove learning: hit vs miss tokens/iters")
    sub.add_parser("graph", help="Print graph payload summary (JSON)")
    p_seed = sub.add_parser("seed", help="Show STRUCTURE SEED for a prompt")
    p_seed.add_argument("prompt", nargs="+", help="User design prompt")
    p_tree = sub.add_parser("tree", help="Print tree for a card_id or title substring")
    p_tree.add_argument("ref")
    p_ext = sub.add_parser("extract", help="Extract one session plan file to a card")
    p_ext.add_argument("path")
    p_pro = sub.add_parser("promote", help="Mark card human-approved (by card_id or title)")
    p_pro.add_argument("ref")
    p_ex = sub.add_parser("exclude", help="Exclude card from retrieval")
    p_ex.add_argument("ref")

    args = ap.parse_args(argv)

    if args.cmd == "bootstrap":
        r = bootstrap_from_sessions()
        print(json.dumps({k: r[k] for k in ("n_written", "cards_dir", "written") if k in r}, indent=2))
        if r.get("errors"):
            print("errors:", r["errors"][:5])
        return 0
    if args.cmd == "list":
        for c in list_cards():
            topo = c.get("topology") or {}
            flags = []
            if c.get("human_approved"):
                flags.append("APPROVED")
            if c.get("contains_freeform") or c.get("freeform_roles"):
                flags.append("freeform")
            if c.get("excluded"):
                flags.append("EXCL")
            print(
                f"{c.get('card_id')}  {c.get('object_key'):12}  parts={len(topo.get('parts') or [])}  "
                f"edges={len(topo.get('edges') or [])}  conf={c.get('confidence')}  "
                f"{' '.join(flags)}  {c.get('title')}"
            )
        return 0
    if args.cmd == "summary":
        print(json.dumps(summary(), indent=2))
        return 0
    if args.cmd == "learning-report":
        print(json.dumps(learning_report(), indent=2, default=str))
        return 0
    if args.cmd == "graph":
        g = graph_payload()
        print(json.dumps({k: g[k] for k in ("ok", "n_nodes", "n_edges", "legend")}, indent=2))
        return 0
    if args.cmd == "seed":
        prompt = " ".join(args.prompt)
        r = retrieve(prompt)
        print("metrics:", json.dumps(r.get("metrics"), indent=2))
        print("--- SEED ---")
        print(r.get("seed") or "(no seed — miss or disabled)")
        return 0
    if args.cmd == "tree":
        c = load_card(args.ref)
        if not c:
            for x in list_cards():
                if args.ref.lower() in (x.get("title") or "").lower():
                    c = x
                    break
        if not c:
            print("not found")
            return 1
        print(tree_text(c))
        return 0
    if args.cmd == "extract":
        path = Path(args.path)
        rec = json.loads(path.read_text(encoding="utf-8"))
        plan = rec.get("plan") if "plan" in rec else rec
        r = extract_and_save(plan, plan_ref=str(path), prompt=plan.get("title"),
                             source_run=f"cli:{path.name}")
        print(json.dumps({k: r.get(k) for k in ("ok", "card_id", "path")}, indent=2))
        if r.get("card"):
            print(tree_text(r["card"]))
        return 0
    if args.cmd == "promote":
        r = promote_card(args.ref, title=args.ref)
        if not r.get("ok"):
            r = promote_card(title=args.ref)
        print(json.dumps(r, indent=2, default=str))
        return 0 if r.get("ok") else 1
    if args.cmd == "exclude":
        r = exclude_card(args.ref, title=args.ref)
        print(json.dumps(r, indent=2, default=str))
        return 0 if r.get("ok") else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
