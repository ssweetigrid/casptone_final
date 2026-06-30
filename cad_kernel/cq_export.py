"""
cq_export.py — reconstruct a runnable CadQuery SCRIPT for a whole GeometryPlan.

This is host-side and TEXT-ONLY: it reads the plan + the primitive TEMPLATES from primitives.json
and emits Python source. It does NOT import cadquery/kernel to generate the text (so it is light and
fail-open), though the emitted script's header imports the kernel's contour helpers so a user can RUN
it. It does NOT touch the kernel/build logic.

Honesty: the per-part GEOMETRY is exact — primitives/contours use the kernel's own templates filled
with the same params, and `custom` steps are emitted verbatim. The relational `attach` placement is
APPROXIMATED for readability (the kernel derives bounding-box anchors and snaps to contact at build
time, which can't be reproduced byte-exact in static text). The authoritative build is always the
kernel executing the plan; this script is for inspection/export.
"""

import json
import os
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
MODIFIERS = {"fillet", "chamfer", "shell"}
_EDGE_SEL = {"all": "", "vertical": "|Z", "top": ">Z", "bottom": "<Z"}
_FACE_SEL = {"top": ">Z", "bottom": "<Z", "left": "<X", "right": ">X", "front": "<Y", "back": ">Y"}

_HEADER = (
    "# ============================================================================\n"
    "# ForgeCAD — reconstructed CadQuery for the WHOLE design.\n"
    "# Per-part geometry (primitives/contours/custom) is EXACT (kernel templates + your custom\n"
    "# code). Relational `attach` placement is APPROXIMATED for readability — the authoritative\n"
    "# build is the kernel executing the plan. Run with cadquery installed.\n"
    "# ============================================================================\n"
    "import cadquery as cq\n"
    "import math\n"
    "from cad_kernel.kernel import (swept_circle,\n"
    "    _contour_revolve_profile as revolve_profile,\n"
    "    _contour_loft_sections as loft_sections,\n"
    "    _contour_sweep_profile as sweep_profile,\n"
    "    _contour_twisted_loft as twisted_loft)\n"
)


def _load_prims():
    raw = os.environ.get("PRIMITIVES_JSON_DATA")
    if not raw:
        try:
            raw = (_ROOT / "schemas" / "primitives.json").read_text(encoding="utf-8")
        except Exception:
            return {}
    try:
        return json.loads(raw)
    except Exception:
        return {}


def _safe_var(sid, name):
    base = "".join(c if c.isalnum() else "_" for c in str(name or "step")) or "step"
    return f"s{sid}_{base}"[:48]


def _placement(var, st):
    """Emit chained .rotate/.translate for a step's rotation/position (approximate)."""
    out = ""
    rot = st.get("rotation") or [0, 0, 0]
    axes = [((1, 0, 0), rot[0]), ((0, 1, 0), rot[1] if len(rot) > 1 else 0),
            ((0, 0, 1), rot[2] if len(rot) > 2 else 0)]
    for ax, deg in axes:
        if deg:
            out += f".rotate((0,0,0),{ax},{deg})"
    pos = st.get("position")
    if pos and any(pos):
        out += f".translate(tuple({list(pos)}))"
    return out


def _exact_placement_str(feat):
    """Emit the EXACT rotate-then-translate chain from a build-trace feature's resolved placement."""
    pl = (feat or {}).get("placement") or {}
    rot = (list(pl.get("rotation_deg") or [0, 0, 0]) + [0, 0, 0])[:3]
    T = (list(pl.get("translation") or [0, 0, 0]) + [0, 0, 0])[:3]
    out = ""
    for ax, deg in (((1, 0, 0), rot[0]), ((0, 1, 0), rot[1]), ((0, 0, 1), rot[2])):
        if deg:
            out += f".rotate((0,0,0),{ax},{deg})"
    if any(abs(float(t)) > 1e-9 for t in T):
        out += f".translate(({T[0]}, {T[1]}, {T[2]}))"
    return out


def _custom_block(var, code):
    fn = f"_build_{var}"
    lines = [f"def {fn}():"]
    body = (code or "").rstrip("\n").splitlines() or ["    result = cq.Workplane('XY')"]
    for ln in body:
        lines.append("    " + ln)
    if not any(l.strip().startswith("return ") for l in lines):
        lines.append("    return result")
    lines.append(f"{var} = {fn}()")
    return "\n".join(lines)


def _modifier_line(st):
    mt = st.get("primitive_type")
    p = st.get("parameters", {}) or {}
    try:
        if mt == "fillet":
            sel = _EDGE_SEL.get(p.get("edges", "all"), "")
            edges = f".edges('{sel}')" if sel else ".edges()"
            return f"result = result{edges}.fillet({float(p.get('radius', 1))})"
        if mt == "chamfer":
            sel = _EDGE_SEL.get(p.get("edges", "all"), "")
            edges = f".edges('{sel}')" if sel else ".edges()"
            return f"result = result{edges}.chamfer({float(p.get('distance', 1))})"
        if mt == "shell":
            face = _FACE_SEL.get(p.get("face", "top"), ">Z")
            return f"result = result.faces('{face}').shell(-abs({float(p.get('thickness', 1))}))"
    except Exception:
        pass
    return f"# modifier {mt}: {json.dumps(p)} (applied by the kernel)"


def _fallback(plan):
    parts = [_HEADER, "\n# (Could not fully reconstruct; the verified plan is below as reference.)\n"]
    try:
        parts.append("PLAN = " + json.dumps(plan, indent=2) + "\n")
    except Exception:
        pass
    for s in (plan.get("primitives_sequence") or []):
        if s.get("primitive_type") == "custom":
            cs = (s.get("parameters", {}) or {}).get("code_sketch")
            if cs:
                parts.append(f"\n# --- custom step '{s.get('name')}' ---\n{cs}\n")
    return "\n".join(parts)


def plan_to_script(plan: dict, build_trace=None) -> str:
    """Return a runnable-ish CadQuery script that rebuilds the whole design. Never raises.

    If `build_trace` (the kernel's OBSERVATIONAL meta["build_trace"]) is supplied, each part is
    placed with its EXACT resolved transform (rotate-then-translate from the trace) — no attach
    approximation. Without it, placement falls back to the plan (attach approximated, labelled)."""
    try:
        trace_by_id = {}
        if build_trace:
            try:
                trace_by_id = {t.get("sequence_id"): t for t in build_trace}
            except Exception:
                trace_by_id = {}
        prims = _load_prims()
        steps = sorted((plan.get("primitives_sequence") or []), key=lambda s: s.get("sequence_id", 0))
        kind = plan.get("assembly_kind", "single_solid")
        exact = " (EXACT placement from build trace)" if trace_by_id else ""
        lines = [_HEADER, f"# title: {plan.get('title')}    assembly_kind: {kind}{exact}", ""]
        result_started = False
        for st in steps:
            pt = st.get("primitive_type")
            sid = st.get("sequence_id")
            name = st.get("name")
            op = st.get("operation", "new")
            var = _safe_var(sid, name)
            if pt in MODIFIERS:
                lines.append(f"# step {sid}: {name} (modifier {pt})")
                lines.append(_modifier_line(st))
                lines.append("")
                continue
            # build the step's solid
            feat = trace_by_id.get(sid)
            if pt == "custom":
                code = (st.get("parameters", {}) or {}).get("code_sketch", "")
                lines.append(f"# step {sid}: {name} (custom CadQuery)")
                lines.append(_custom_block(var, code))
                if feat:
                    pls = _exact_placement_str(feat)
                    if pls:
                        lines.append(f"{var} = {var}{pls}")
            else:
                spec = prims.get(pt) or {}
                tmpl = spec.get("template")
                merged = {k: v.get("default") for k, v in (spec.get("parameters") or {}).items()}
                merged.update(st.get("parameters", {}) or {})
                try:
                    expr = tmpl.format(**merged) if tmpl else f"cq.Workplane('XY')  # unknown primitive {pt}"
                except Exception:
                    expr = f"cq.Workplane('XY')  # could not format template for {pt}"
                lines.append(f"# step {sid}: {name} ({pt})  op={op}")
                placement = _exact_placement_str(feat) if feat else _placement(var, st)
                lines.append(f"{var} = {expr}{placement}")
            # combine into `result`
            pat = st.get("pattern")
            attached = bool(st.get("attach"))
            bool_op = {"join": "union", "cut": "cut", "intersect": "intersect"}.get(op)
            if pat:
                count = int(pat.get("count", 1))
                kindp = (pat.get("kind") or "radial").lower()
                if not result_started:
                    lines.append(f"result = {var}")   # the i=0 copy
                    result_started = True
                    start = 1
                else:
                    start = 0                          # base already in result; union all copies
                lines.append(f"for _i in range({start}, {count}):")
                if kindp == "linear":
                    step_v = (list(pat.get("step") or [0, 0, 0]) + [0, 0, 0])[:3]
                    lines.append(f"    result = result.union({var}.translate(("
                                 f"{step_v[0]}*_i, {step_v[1]}*_i, {step_v[2]}*_i)))")
                else:
                    axis = {"x": (1, 0, 0), "y": (0, 1, 0), "z": (0, 0, 1)}.get(
                        (pat.get("axis") or "z").lower(), (0, 0, 1))
                    sweep = float(pat.get("sweep_deg", 360.0))
                    lines.append(f"    result = result.union({var}.rotate((0,0,0),{axis}, "
                                 f"_i*({sweep}/{count})))")
            elif not result_started:
                lines.append(f"result = {var}")
                result_started = True
            elif attached and kind == "assembly":
                note = ("exact resolved placement (from build trace)" if sid in trace_by_id
                        else "touches via attach (kernel snaps to contact at build)")
                lines.append(f"result = result.union({var})  # part '{name}': {note}")
            elif attached:
                note = ("exact resolved placement (from build trace)" if sid in trace_by_id
                        else f"attach to '{(st.get('attach') or {}).get('to')}' (kernel snaps to contact)")
                lines.append(f"result = result.union({var})  # {note}")
            elif bool_op:
                lines.append(f"result = result.{bool_op}({var})")
            else:
                lines.append(f"result = result.add({var})  # operation 'new'")
            lines.append("")
        lines.append("# the final solid is `result`")
        lines.append("try:\n    show_object(result)\nexcept NameError:\n    pass\n")
        return "\n".join(lines)
    except Exception:
        return _fallback(plan or {})
