"""
handoff.py — the canonical, exact ForgeCAD HANDOFF artifact (`forgecad.handoff.v1`).

A parametric/feature description of a verified design that a downstream CAD (ForgeCAD) can ingest
and rebuild as editable features: every feature's operation, parameters (or custom CadQuery code),
pattern, and EXACT resolved placement, plus the measured bounding box and the verification token as
proof. Placement comes from the kernel's OBSERVATIONAL build trace (`meta["build_trace"]`) — the
exact transforms the kernel computed — so there is NO approximation when a trace is present.

This is the parametric companion to the exact B-rep STEP export. Text-only + fail-open: it never
raises and never affects the engine.
"""

import json

SCHEMA = "forgecad.handoff.v1"


def _features_from_trace(build_trace):
    """Map the kernel build trace into handoff features (exact placement)."""
    feats = []
    for t in build_trace:
        kind = t.get("kind")
        feat = {
            "id": t.get("sequence_id"),
            "name": t.get("name"),
            "part": t.get("part"),
            "kind": kind,
            "primitive_type": t.get("primitive_type"),
            "operation": t.get("operation"),
        }
        if kind == "custom":
            feat["cadquery_code"] = (t.get("parameters") or {}).get("code_sketch", "")
        else:
            feat["parameters"] = t.get("parameters") or {}
        if t.get("pattern"):
            feat["pattern"] = t.get("pattern")
        if t.get("attach"):
            feat["attach"] = t.get("attach")
        if t.get("kind") != "modifier":
            feat["placement"] = t.get("placement") or {"rotation_deg": [0, 0, 0],
                                                        "translation": [0, 0, 0]}
            feat["bbox"] = t.get("bbox")
        feats.append(feat)
    return feats


def _features_from_plan(plan):
    """Fallback when no build trace is available: parametric only, placement NOT exact."""
    feats = []
    for st in sorted((plan.get("primitives_sequence") or []),
                     key=lambda s: s.get("sequence_id", 0)):
        pt = st.get("primitive_type")
        kind = ("modifier" if pt in ("fillet", "chamfer", "shell")
                else "custom" if pt == "custom" else "primitive")
        feat = {"id": st.get("sequence_id"), "name": st.get("name"), "part": st.get("part"),
                "kind": kind, "primitive_type": pt, "operation": st.get("operation", "new")}
        if kind == "custom":
            feat["cadquery_code"] = (st.get("parameters") or {}).get("code_sketch", "")
        else:
            feat["parameters"] = st.get("parameters") or {}
        if st.get("pattern"):
            feat["pattern"] = st.get("pattern")
        if st.get("attach"):
            feat["attach"] = st.get("attach")
        feats.append(feat)
    return feats


def to_handoff(plan: dict, meta: dict = None, token: str = None, measured_bbox=None) -> dict:
    """Build the `forgecad.handoff.v1` dict from a plan + (optionally) the kernel build trace.
    Never raises — returns at least a minimal envelope."""
    try:
        plan = plan or {}
        build_trace = (meta or {}).get("build_trace") if isinstance(meta, dict) else None
        if build_trace:
            features = _features_from_trace(build_trace)
            placement_exact = True
        else:
            features = _features_from_plan(plan)
            placement_exact = False
        return {
            "schema": SCHEMA,
            "title": plan.get("title"),
            "assembly_kind": plan.get("assembly_kind", "single_solid"),
            "units": "mm",
            "placement_exact": placement_exact,
            "measured_bbox": measured_bbox,
            "verification_token": token,
            "feature_count": len(features),
            "features": features,
        }
    except Exception:
        return {"schema": SCHEMA, "title": (plan or {}).get("title"),
                "units": "mm", "placement_exact": False, "features": []}


def to_handoff_json(plan: dict, meta: dict = None, token: str = None, measured_bbox=None) -> str:
    """The handoff as pretty JSON text. Never raises."""
    try:
        return json.dumps(to_handoff(plan, meta, token, measured_bbox), indent=2, default=str)
    except Exception:
        return json.dumps({"schema": SCHEMA, "features": []}, indent=2)
