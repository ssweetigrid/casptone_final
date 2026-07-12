"""
host_mcp.py — host-side MCP server (real CPython: full OS access).

Exposes to the RLM:
  - ask_user           : clarify with the user (robust across environments)
  - read_workspace_file: read a host file
  - get_primitives_library / cadquery_browse / cadquery_search / cadquery_doc /
    cadquery_example  : the primitive library + the CadQuery knowledge base used
    for the FREEFORM planning path when no primitive fits.

Runs over stdio; never print to stdout (that is the MCP channel) — use stderr.
"""

import os
import sys
import subprocess
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict

mcp = FastMCP("HostTools")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # for clarify_io


class ToolResult(BaseModel):
    """B2 — return this (not a bare ``dict``) so FastMCP emits UNWRAPPED structuredContent and the
    fast-rlm ``mcp_call`` proxy hands the agent a REAL dict (its ``r["valid"]`` / ``r.get(...)`` /
    ``isinstance(r, dict)`` then work). Dict-compatible so host-side callers can still index it."""
    model_config = ConfigDict(extra="allow")

    def __getitem__(self, key):
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key)

    def __contains__(self, key):
        return hasattr(self, key)

    def get(self, key, default=None):
        return getattr(self, key, default)

# Skills loadable on demand via load_skill(topic=...). (v4: this map was MISSING in v3,
# so load_skill raised NameError and the freeform path the prompt advertised was dead.)
_SKILLS = {
    "freeform": ROOT / "skills" / "freeform.md",
    "assembly": ROOT / "skills" / "assembly.md",
    "patterns": ROOT / "skills" / "patterns.md",
    "joints": ROOT / "skills" / "joints.md",
    "verify": ROOT / "meshlib_kb_pack" / "skills" / "meshlib_verify.md",
    "structure_naming": ROOT / "skills" / "structure_naming.md",
}


def _trace_tool(tool: str, ok: bool = None, detail=None, verdict: str = None):
    """Fail-open live tool timeline (never crashes MCP)."""
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from temporal_harness import tracer
        tracer.emit_tool(tool, ok=ok, detail=detail, verdict=verdict)
    except Exception:
        pass


@mcp.tool()
def read_workspace_file(filename: str) -> str:
    """Read a file from the host workspace filesystem.

    Args:
        filename: relative (to repo root) or absolute path.
    Returns:
        The text content of the file.
    """
    path = Path(filename)
    if not path.is_absolute():
        path = ROOT / path
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


@mcp.tool()
def ask_user(question: str) -> str:
    """Ask the user ONE clarifying question and return their answer. Robust across
    environments (GUI dialog / terminal / sentinel); never crashes the run."""
    from clarify_io import ask_user_impl
    ans = ask_user_impl(question)
    # session log (so a human can audit what was asked)
    try:
        import json as _json
        log = ROOT / ".asked_clarifications.json"
        data = _json.loads(log.read_text()) if log.exists() else []
        data.append({"question": question, "answer": ans})
        log.write_text(_json.dumps(data, indent=1))
    except Exception:
        pass
    return ans



@mcp.tool()
def lookup_structure_seed(prompt: str, k: int = 2) -> "ToolResult":
    """Host Proven Structure Memory: retrieve compact topology priors for a design prompt.

    Returns host-extracted structure from past ACCEPTED plans only (not LLM ontology).
    Seed is optional hints — you MUST still validate_plan + build_verify_render + token.
    Never paste freeform code from memory. Provenance (USED_FROM card_ids) is included.

    Returns {ok, hit, seed, metrics, cards_summary}.
    """
    import sys as _sys
    if str(ROOT) not in _sys.path:
        _sys.path.insert(0, str(ROOT))
    try:
        import structure_store as _ss
        r = _ss.retrieve(prompt or "", k=max(1, min(int(k or 2), 3)))
        cards_summary = []
        for t in r.get("cards") or []:
            c = t.get("card") or {}
            cards_summary.append({
                "card_id": c.get("card_id"),
                "title": c.get("title"),
                "object_key": c.get("object_key"),
                "score": t.get("score"),
                "n_parts": len((c.get("topology") or {}).get("parts") or []),
                "n_edges": len((c.get("topology") or {}).get("edges") or []),
                "freeform_roles": c.get("freeform_roles"),
            })
        _trace_tool("lookup_structure_seed", ok=True,
                    detail={"hit": r.get("hit"), "n": len(cards_summary)})
        return ToolResult(**{
            "ok": True,
            "hit": r.get("hit"),
            "seed": r.get("seed") or "",
            "metrics": r.get("metrics") or {},
            "cards_summary": cards_summary,
        })
    except Exception as e:
        _trace_tool("lookup_structure_seed", ok=False, detail={"error": str(e)})
        return ToolResult(**{"ok": False, "hit": "error", "seed": "", "error": str(e),
                             "metrics": {}, "cards_summary": []})


@mcp.tool()
def lookup_fail_rules(failing_checks: list = None) -> "ToolResult":
    """Host-aggregated fail→fix hints from past accepted structure cards (check-name keyed).

    Use when build_verify_render FAILS — pass the failing check names from the report.
    Returns compact proven fix summaries; still re-verify after applying.
    """
    import sys as _sys
    if str(ROOT) not in _sys.path:
        _sys.path.insert(0, str(ROOT))
    try:
        import structure_store as _ss
        r = _ss.lookup_fail_rules(failing_checks or [])
        _trace_tool("lookup_fail_rules", ok=True,
                    detail={"n": len((r.get("rules") or {}))})
        return ToolResult(**r)
    except Exception as e:
        _trace_tool("lookup_fail_rules", ok=False, detail={"error": str(e)})
        return ToolResult(**{"ok": False, "rules": {}, "error": str(e)})


@mcp.tool()
def load_skill(topic: str) -> str:
    """Load a detailed skill on demand (keeps the base prompt small). Topics:
    'joints' (DEFAULT multi-part LAYOUT: nodes + flush/member/coaxial/point/insertion;
              host compile_joints owns poses — prefer this over absolute Euler tubes),
    'patterns' (repeated features: linear/radial patterns + radial arrays of separate parts),
    'freeform' (author a `custom` step from the CadQuery KB when no primitive fits — LOCAL shape only,
               not world layout),
    'assembly' (large assemblies: sub-agents return LOCAL part defs only; root owns joints/merge),
    'verify' (build-stage verification discipline),
    'structure_naming' (stable role names so host structure memory can learn mates across runs).
    Returns the skill text."""
    path = _SKILLS.get(topic)
    if path is None:
        _trace_tool("load_skill", ok=False, detail={"topic": topic})
        return (f"[unknown skill '{topic}'] available topics: {sorted(_SKILLS)}")
    try:
        text = path.read_text(encoding="utf-8")
        _trace_tool("load_skill", ok=True, detail={"topic": topic, "chars": len(text)})
        return text
    except Exception as e:
        _trace_tool("load_skill", ok=False, detail={"topic": topic, "error": str(e)})
        return f"[skill '{topic}' could not be loaded: {e}]"


@mcp.tool()
def validate_plan(plan: dict) -> "ToolResult":
    """Validate a GeometryPlan against the REAL schema (CPython Pydantic) — the
    SAME check that runs after FINAL. Call this BEFORE FINAL; you cannot validate
    in your REPL (the schema needs primitives.json, absent from the sandbox).

    Returns {valid, errors:[{location,message}], valid_primitive_types}. Every
    `primitive_type` must be one of valid_primitive_types (a library key or
    'custom') — never invent a name. Fix every error and re-validate; only FINAL
    a plan that returns valid=True.
    """
    import sys as _sys
    if str(ROOT) not in _sys.path:
        _sys.path.insert(0, str(ROOT))
    try:
        from schemas.geometry_plan import GeometryPlan, PRIMITIVES_REGISTRY, MODIFIER_TYPES
        valid_types = sorted(list(PRIMITIVES_REGISTRY.keys()) + ["custom"] + list(MODIFIER_TYPES))
    except Exception as e:
        return ToolResult(**{"valid": False,
                             "errors": [{"location": "", "message": f"validator load failed: {e}"}],
                             "valid_primitive_types": []})
    try:
        GeometryPlan(**plan)
        _trace_tool("validate_plan", ok=True)
        return ToolResult(**{"valid": True, "errors": [], "valid_primitive_types": valid_types})
    except Exception as e:
        errors = []
        if hasattr(e, "errors"):
            for err in e.errors():
                loc = ".".join(str(x) for x in err.get("loc", []))
                errors.append({"location": loc, "message": err.get("msg", "")})
        else:
            errors = [{"location": "", "message": str(e)}]
        _trace_tool("validate_plan", ok=False, detail={"n_errors": len(errors)})
        return ToolResult(**{"valid": False, "errors": errors, "valid_primitive_types": valid_types})


# --- primitive library tool (host-side copy so the RLM can browse it via MCP) ---
@mcp.tool()
def validate_joints(parts: dict = None, joints: list = None, nodes: dict = None) -> "ToolResult":
    """Validate a joint graph (no CAD). Call before compile_joints.

    Joint types (general, any product — not object-specific):
      flush     — face mate (a onto b); host → attach
      member    — solid between two nodes; host → swept_circle (NO Euler)
      coaxial   — parts share axis through a point; host places them
      point     — part centers meet at a point
      insertion — allow controlled volume overlap between a pair

    Returns {ok, errors, warnings, normalized_joints, part_names, node_names}.
    """
    import sys as _sys
    if str(ROOT) not in _sys.path:
        _sys.path.insert(0, str(ROOT))
    from schemas.joints import validate_joint_graph
    try:
        r = validate_joint_graph(parts or {}, joints or [], nodes or {})
        _trace_tool("validate_joints", ok=bool(r.get("ok")), detail={"n_joints": len(joints or [])})
        return ToolResult(**r)
    except Exception as e:
        _trace_tool("validate_joints", ok=False, detail={"error": str(e)})
        return ToolResult(**{"ok": False, "errors": [str(e)], "warnings": []})


@mcp.tool()
def compile_member(from_pt: list, to_pt: list, radius: float, name: str = "member",
                   part: str = None, operation: str = "new") -> "ToolResult":
    """Deterministically build ONE straight tube/rod between two world points.

    Host owns orientation: emits a cylinder step with host-computed position+rotation
    (do NOT invent atan2/Euler yourself). Prefer this for frame tubes, stays, truss members.
    Returns {ok, step} where step is a GeometryPlan primitives_sequence entry ready to append
    or include via compile_joints member joints. On failure {ok:false, error, step:null}.
    """
    import sys as _sys
    if str(ROOT) not in _sys.path:
        _sys.path.insert(0, str(ROOT))
    from cad_kernel.joint_compile import compile_member as _cm
    try:
        step = _cm(from_pt, to_pt, float(radius), name=name, part=part, operation=operation)
        _trace_tool("compile_member", ok=True, detail={"name": name})
        return ToolResult(**{"ok": True, "step": step})
    except Exception as e:
        _trace_tool("compile_member", ok=False, detail={"error": str(e)})
        return ToolResult(**{"ok": False, "error": str(e), "step": None})


@mcp.tool()
def compile_joints(parts: dict = None, joints: list = None, nodes: dict = None,
                   assembly_kind: str = "assembly", title: str = "Joint-compiled design",
                   assumptions: list = None, overall_dimensions: dict = None) -> "ToolResult":
    """PREFERRED multi-part LAYOUT path: compile a joint graph into a GeometryPlan.

    Use this whenever several rigid pieces must meet in space (furniture, vehicles, frames,
    wheels/axles, peg-in-hole, mug+handle, gearboxes, …). You author topology + sizes; the host
    expands to primitives_sequence with deterministic poses. Prefer this over guessing absolute
    Euler for tubes or baking world coordinates only inside custom code_sketch.

    Args:
      parts: {name: {primitive_type, parameters, local_axis?, part?, rationale?}}
             Local geometry only — no world pose required.
      nodes: {name: [x,y,z]} optional construction points for member/coaxial/point joints
      joints: list of {name, type, ...} — types: flush | member | coaxial | point | insertion
              (see validate_joints / load_skill('joints'))
      assembly_kind: default 'assembly' (each rigid body its own part; avoids fragile booleans)
      title / assumptions / overall_dimensions: optional plan headers

    Returns always-shaped dict:
      {ok, plan, joint_map, insertion_pairs, warnings, errors}
    On ok=True: plan is ready for geometry_kernel.build_verify_render (may include _joints meta
    for joint_reports on FAIL). On ok=False: plan is null; read errors and fix the graph.
    """
    import sys as _sys
    if str(ROOT) not in _sys.path:
        _sys.path.insert(0, str(ROOT))
    from cad_kernel.joint_compile import compile_joints as _cj
    try:
        r = _cj(
            parts=parts or {},
            joints=joints or [],
            nodes=nodes or {},
            assembly_kind=assembly_kind or "assembly",
            title=title or "Joint-compiled design",
            assumptions=assumptions,
            overall_dimensions=overall_dimensions,
        )
        _trace_tool("compile_joints", ok=bool(r.get("ok")),
                    detail={"n_joints": len(joints or []), "n_parts": len(parts or {})})
        return ToolResult(**r)
    except Exception as e:
        _trace_tool("compile_joints", ok=False, detail={"error": str(e)})
        return ToolResult(**{"ok": False, "errors": [str(e)], "warnings": [], "plan": None})


@mcp.tool()
def merge_subplans(parts: list, connections: list = None,
                   assembly_kind: str = "single_solid", title: str = None) -> dict:
    """Deterministically stitch child sub-plans into ONE GeometryPlan (recursive assembly).

    Does the single-right-answer bookkeeping you should not do by hand: namespaces step
    names, rewires intra-part `attach` references, renumbers sequence_ids 1..N, tags each
    step's `part`, and applies the cross-part `connections` you specify. The geometry under
    it still flows through the deterministic mate kernel.

    Args:
      parts: [{"name": str, "plan": <sub-plan dict with primitives_sequence>}, ...]
      connections: optional [{"from": "<part>"|"<part>.<step>", "to": "<part>"|"<part>.<step>",
                   "at": <anchor>, "my_anchor"?: <anchor>, "gap"?: float, "offset"?: [x,y,z]}, ...].
                   A bare "<part>" means that part's seed (first) step.
      assembly_kind: "single_solid" (fuse) or "assembly" (keep parts separate).
      title: optional plan title.
    Returns: a merged GeometryPlan dict (overall_dimensions is provisional — reconcile it
    against the measured bbox after build_verify_render).
    """
    import sys as _sys
    if str(ROOT) not in _sys.path:
        _sys.path.insert(0, str(ROOT))
    from cad_kernel.merge import merge_subplans as _merge
    try:
        return _merge(parts, connections=connections, assembly_kind=assembly_kind, title=title)
    except Exception as e:
        return {"error": f"merge_subplans failed: {e}"}


@mcp.tool()
def get_primitives_library() -> dict:
    """The library of supported 3D primitives (names, parameters, defaults,
    verification). Consult this FIRST: prefer a primitive whenever one fits."""
    import json
    p = ROOT / "schemas" / "primitives.json"
    if not p.exists() and os.environ.get("PRIMITIVES_JSON"):
        p = Path(os.environ["PRIMITIVES_JSON"])
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


# --- register the CadQuery knowledge-base tools onto THIS server -------------
# (cadquery_browse / cadquery_search / cadquery_doc / cadquery_example)
try:
    sys.path.insert(0, str(ROOT / "cadquery_kb_pack" / "tools"))
    from cadquery_kb_tools import register as register_cadkb
    _kb = ROOT / "cadquery_kb_pack" / "knowledge" / "cadquery_kb.json"
    register_cadkb(mcp, kb_path=str(_kb))
    print(f"[host_mcp] CadQuery KB tools registered from {_kb}", file=sys.stderr)
except Exception as e:
    print(f"[host_mcp] WARNING: CadQuery KB tools NOT registered: {e}", file=sys.stderr)


if __name__ == "__main__":
    mcp.run()
