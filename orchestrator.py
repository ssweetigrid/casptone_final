"""
orchestrator.py — ForgeCAD v4 entrypoint (stateful, single-loop).

v4 philosophy
-------------
The RLM is the reasoner, not a form-filler. It drafts a GeometryPlan AND drives
its OWN build -> verify loop in one stateful REPL session, against the host
geometry kernel (real CadQuery/OCP + MeshLib) exposed over MCP. Heavy solids
live host-side; only ids + JSON reports cross back into the agent's context.

What the host still owns (NON-NEGOTIABLE, not bandages):
  - the deterministic kernel (primitives from fixed templates, mate resolution),
  - the FIXED verification battery (the generator never grades itself),
  - the data-contract schema (GeometryPlan / validate_plan).

What the host NO LONGER does (the bandages, removed in v4):
  - stateless re-run repair loops (build / validate / verify repair),
  - normalize_aliases / confusable auto-remap (the agent fixes invented names
    itself from validate_plan's error + valid list),
  - bbox auto-sync (the agent reconciles declared vs measured dims in-loop),
  - the "do not call llm_query" prohibition (scoped recursion is allowed).

Stopping: there is NO host-side retry count. Termination is governed by fast-rlm's
native budgets (max_calls_per_subagent / max_global_calls / money+token caps) plus
the in-agent termination contract documented in skills/core.md.
"""

import os
import sys
import json
import secrets
import tempfile
import importlib.util
from pathlib import Path

import yaml
from dotenv import load_dotenv

import fast_rlm
from tools import get_tools
from trace_view import render_trace
from cad_kernel import kernel, verify as verify_mod, render as render_mod, attestation
import plan_store
import structure_store

load_dotenv()

# ==========================================
# 1. Credentials & Endpoint Setup
# ==========================================
if not os.environ.get("RLM_MODEL_API_KEY"):
    raise RuntimeError("RLM_MODEL_API_KEY is missing. Please set it in your .env file.")

api_key = os.environ.get("RLM_MODEL_API_KEY", "")
DEFAULT_CONFIG_PATH = Path(__file__).parent / "run.yaml"

_cfg_preview = yaml.safe_load(open(DEFAULT_CONFIG_PATH)) or {} if DEFAULT_CONFIG_PATH.exists() else {}
_model_base_url = os.environ.get("RLM_MODEL_BASE_URL") or _cfg_preview.get("model_base_url")
if not _model_base_url:
    _GEMINI_KEY_PREFIXES = ("AIzaSy", "AQ.")
    if any(api_key.startswith(p) for p in _GEMINI_KEY_PREFIXES):
        _model_base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
if _model_base_url:
    os.environ["RLM_MODEL_BASE_URL"] = _model_base_url
    print(f"[INFO] Using model base URL: {_model_base_url}")


CONFIG_KEYS = {
    "primary_agent", "sub_agent", "max_depth", "max_calls_per_subagent",
    "truncate_len", "max_money_spent", "max_completion_tokens",
    "max_prompt_tokens", "max_global_calls", "api_max_retries", "api_timeout_ms",
    "enable_tools", "enable_structured_io", "enable_compression_guard",
    "compression_min_chars", "compression_ratio",
}
LLM_KEYS = {"temperature", "top_p", "seed", "top_k",
            "presence_penalty", "frequency_penalty"}


def load_run_config(path=DEFAULT_CONFIG_PATH):
    cfg = yaml.safe_load(open(path)) or {}
    config = {k: v for k, v in cfg.items() if k in CONFIG_KEYS and v is not None}
    config["max_calls_per_subagent"] = max(int(config.get("max_calls_per_subagent") or 0), 100)
    config["max_global_calls"] = max(int(config.get("max_global_calls") or 0), 250)
    llm_kwargs = {k: v for k, v in cfg.items() if k in LLM_KEYS and v is not None}
    flags = {k: v for k, v in cfg.items()
             if k not in CONFIG_KEYS and k not in LLM_KEYS and v is not None}
    return config, llm_kwargs, flags


def load_pydantic_schema(path: Path):
    """Dynamically load the root Pydantic model from a Python file path."""
    module_name = path.stem
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load module from spec at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)

    from pydantic import BaseModel
    models = {}
    for attr_name in dir(module):
        if attr_name.startswith("_"):
            continue
        attr = getattr(module, attr_name)
        if isinstance(attr, type) and issubclass(attr, BaseModel) and attr is not BaseModel:
            models[attr_name] = attr
    if not models:
        raise ValueError(f"No Pydantic BaseModel subclass found in {path}")

    normalized_module = module_name.replace("_", "").lower()
    for name, model in models.items():
        if name.lower() == normalized_module:
            return model
    referenced = set()
    for name, model in models.items():
        for _fn, field in model.model_fields.items():
            ann = field.annotation
            if ann:
                ann_str = str(ann)
                for other in models:
                    if other != name and other in ann_str:
                        referenced.add(other)
    roots = [n for n in models if n not in referenced]
    if roots:
        return models[roots[0]]
    return models[sorted(models.keys())[0]]


def generate_primitives_summary():
    """Compact primitive reference (names + param keys + the confusable-name hints).
    Kept short on purpose; the agent calls get_primitives_library() for full schemas.
    The confusable hints are a PROMPT HINT only (no host auto-remap) — the agent is
    expected to read them and never invent a name."""
    primitives_path = Path(__file__).parent / "schemas" / "primitives.json"
    if not primitives_path.exists():
        return ""
    with open(primitives_path, "r", encoding="utf-8") as f:
        primitives = json.load(f)

    confusables = {
        "rounded_box": "filleted_box", "tube": "hollow_cylinder",
        "plate": "box", "polygon": "prism", "polygon_extrusion": "prism",
        "beveled_box": "chamfered_box", "donut": "torus", "flat_ring": "ring",
    }
    real_to_aliases = {}
    for alias, real in confusables.items():
        real_to_aliases.setdefault(real, []).append(alias)

    lines = [
        "\n### Geometric vocabulary (EXACT keys — use nothing else)",
        "Call get_primitives_library() for full parameter schemas and defaults. Build like a real "
        "manufactured part: choose the operation that matches the FORM, and ROUND / CONTOUR / "
        "HOLLOW instead of leaving sharp blocky boxes. Compose certified BUILDER primitives (below) "
        "with the MODIFIER verbs (fillet/chamfer/shell) and the contour builders "
        "(lofted_box / revolved_profile / swept_circle). HYBRID: use primitives where EXACT "
        "dimensions/interfaces matter (holes, mating faces, structural sections); use 'custom' "
        "(KB-guided loft/revolve/sweep) for free-form aesthetic surfaces. If a REFERENCE FORM BRIEF "
        "is in your task, build to MATCH its structure, proportions, and ORIENTATION.",
        "",
        "  MODIFIER verbs (refine the running solid built so far — supply numbers only):",
        "    **fillet** [radius, edges] — round edges (edges: all|vertical|top|bottom)",
        "    **chamfer** [distance, edges] — bevel edges",
        "    **shell** [thickness, face] — hollow to a wall, opening one face (top|bottom|left|right|front|back)",
        "  CONTOUR builders (curved/organic forms — supply numbers/points only, NO custom code):",
        "    **lofted_box** — a slab/seat-pan/tapered form lofted between a bottom and top rectangle",
        "    **lofted_sections** — GENERAL loft through arbitrary cross-sections [[z,x1,y1,...],...]",
        "      (dished seat pan, bottle body, wing/duct section, organic taper — not just box->box)",
        "    **revolved_profile** — a turned form (vase/knob/bottle) from a [[r,z],...] profile (+ optional end_fillet)",
        "    **swept_circle** — a round tube/handle/rod swept along a [[x,y,z],...] path",
        "    **swept_profile** — GENERAL sweep of an arbitrary [x,y] cross-section along a [[x,y,z],...] path",
        "      (rectangular/elliptical rail, contoured handle). Prefer these over 'custom' for curves.",
        "",
        "  Builder primitives:",
    ]
    for name, data in sorted(primitives.items()):
        desc = data.get("description", "").split(".")[0]
        params = ", ".join(data.get("parameters", {}).keys())
        base = f"  **{name}** [{params}] — {desc}"
        aliases = real_to_aliases.get(name, [])
        if aliases:
            base += "  ← use this, NOT " + ", ".join(f'"{a}"' for a in aliases)
        lines.append(base)
    lines.append("")
    lines.append("  These names do NOT exist (validate_plan will reject them):")
    for alias, real in sorted(confusables.items()):
        lines.append(f'    "{alias}" -> use **{real}**')
    return "\n".join(lines)


def generate_task_instructions(user_prompt, established_block="", reference_block="",
                               edit_block="", structure_seed_block=""):
    """Assemble the per-run TASK instructions (the variable half of the prompt). DELIBERATELY SLIM:
    the FULL contract (the loop, placement/attach, single_solid-vs-assembly, termination, the hard
    rules) lives ONCE in skills/core.md (the always-present role), so this must NOT re-explain it.
    It carries only the START-HERE fast path, the token contract, the load-on-demand pointers, and
    the per-run request. Static framing comes FIRST and the per-run VARIABLE blocks come LAST, so the
    static prefix stays byte-identical across runs (prompt-cache friendly — see generate_task_..._static).

    structure_seed_block (optional): host-proven topology prior from structure_store — ONLY in the
    variable section so it never breaks the prompt-cache static prefix. Never a finished design.
    """
    static = [
        "START HERE — build early, then iterate. Your ROLE INSTRUCTIONS (above) hold the FULL",
        "contract. Do not re-print them; define helpers ONCE and reuse.",
        "  1. Helpers (mcp_call returns a STRING or dict — always parse):",
        "       import json",
        "       async def call(s,t,**k):",
        "           r = await mcp_call(s,t,**k); return json.loads(r) if isinstance(r, str) else r",
        "       async def build_verify(P):",
        "           r = await call('geometry_kernel','build_verify_render', plan=P)",
        "           # REQUIRED: never print only verdict — form gate lives in agent_card",
        "           print(r.get('agent_card') or {",
        "               'geometry_verdict': r.get('verdict'),",
        "               'form_status': (r.get('fidelity') or {}).get('status'),",
        "               'auto_final_ok': r.get('auto_final_ok'),",
        "               'must_do': (r.get('next_action') or '')[:400],",
        "           })",
        "           return r",
        "       async def validate(P): return await call('host_tools','validate_plan', plan=P)",
        "       async def compile_joints(parts=None, joints=None, nodes=None, **kw):",
        "           return await call('host_tools','compile_joints', parts=parts or {}, joints=joints or [],",
        "                             nodes=nodes or {}, **kw)",
        "       async def compile_member(a,b,r,name='member',**kw):",
        "           return await call('host_tools','compile_member', from_pt=a, to_pt=b, radius=r, name=name, **kw)",
        "  2. PATH: multi-rigid-body (furniture/vehicle/frame/wheel+axle/handle) -> LAYOUT FIRST:",
        "       load_skill('joints') if needed; compile_joints or multi-part attach; then build_verify.",
        "       Do NOT invent tube Euler; do NOT dump all features under one part= name.",
        "       single solid with N blades/teeth -> hub + ONE feature + radial pattern (load_skill patterns).",
        "       hand-held freeform (mouse/phone/mug/shell) -> prefer assembly_kind=single_solid + loft/revolve",
        "       contoured shell FIRST; do not ship a bag-of-boxes assembly as success.",
        "  3. validate then build_verify EARLY. Iterate on agent_card + checks (+ joint_reports if present).",
        "  4. On geometry PASS:",
        "       - if auto_final_ok / form_status==pass: P['verification_token']=v['verification_token']; FINAL(P)",
        "       - if form_status==reject / auto_final_ok==false: FORM_GATE — MUST refine from",
        "         missing_features_structured (not only attach offsets). FINAL only when form passes,",
        "         OR budget nearly exhausted with assumptions including form_needs_review.",
        "  5. Lazy skills only when needed: joints | patterns | freeform | assembly | verify | structure_naming.",
        "  6. If a STRUCTURE SEED block is present below: treat it as optional host topology prior only.",
        "       Prefer stable role names (seat, leg, hub…). Copy USED_FROM card_ids into P['assumptions'].",
        "       Still validate+build_verify; never paste freeform code from memory.",
        "",
        "THE TOKEN CONTRACT: geometry PASS + verbatim verification_token on the EXACT plan.",
        "SUCCESS FINAL also requires form acceptance (auto_final_ok) unless budget-end form_needs_review.",
        "Never treat interpenetration-clean alone as 'looks like the request'. Print agent_card every BVR.",
        "",
        "--- THIS RUN (the only part that changes per request) ---",
    ]
    freeform_hint = _freeform_prior_hint(user_prompt)
    variable = [f"The user wants to design: '{user_prompt}'.",
                freeform_hint,
                established_block, reference_block, edit_block, structure_seed_block]
    return chr(10).join(static + variable)


def _freeform_prior_hint(user_prompt: str) -> str:
    """Capability prior: consumer freeform objects should start as single_solid shells."""
    p = (user_prompt or "").lower()
    keys = (
        "mouse", "phone", "mug", "cup", "bottle", "helmet", "controller", "gamepad",
        "remote", "case", "enclosure", "shell", "knob", "vase", "bowl", "headset",
    )
    if not any(k in p for k in keys):
        return ""
    return (
        "FREEFORM PRIOR for this request: prefer assembly_kind='single_solid' with a contoured "
        "main body (lofted_sections / revolved_profile / freeform skill) first. Buttons/wheels "
        "should integrate into the shell (cuts/joins), not float as separate slabs. If form critic "
        "rejects blocky/floating parts, change decomposition — do not only nudge attach offsets."
    )


CLARIFIER_ROLE = (
    "You help ANY user — technical or not — pin down only the few NON-NEGOTIABLE facts needed to "
    "model their object, where a wrong guess would force a redesign. Ask AT MOST 3 short questions, "
    "ONLY about: (1) overall SIZE or the space it must fit in; (2) the COUNT of the main repeated "
    "feature if it matters (e.g. number of blades/legs/shelves); (3) any critical ORIENTATION or "
    "how/where it MOUNTS or connects; (4) MATERIAL only if it changes the shape. Skip anything with "
    "a safe standard default. RULES for each question: use PLAIN, everyday language (NO jargon like "
    "'IP rating', 'load path', 'bolt PCD' — if such a concept matters, explain it in simple words); "
    "give 2-4 concrete EXAMPLE answers in parentheses so a non-expert can just pick one; and always "
    "end with an escape like \"(or say 'use standard defaults' / 'not sure')\". Example size "
    "question: \"About how big should it be? (fits in your hand ~10 cm / desktop ~30-50 cm / "
    "furniture-sized ~1 m, or give a number in mm; or say 'use standard defaults')\". Output STRICT "
    'JSON: {"questions": ["...", "..."]} with at most 3 questions, or {"questions": []} if the '
    "request already specifies everything important. Ask nothing else."
)


def generate_clarification_questions(user_prompt, config, llm_kwargs, flags):
    """Generate up to 3 critical clarifying questions for a request (the question-generation half
    of clarification, with no asking). Reused by the CLI clarifier AND the test UI. Fail-safe -> []."""
    if not flags.get("clarify", True):
        return []
    questions = []
    try:
        q_schema = {"type": "object",
                    "properties": {"questions": {"type": "array", "items": {"type": "string"}}},
                    "required": ["questions"]}
        clar_cfg = dict(config or {})
        clar_cfg["max_depth"] = 0
        res = fast_rlm.run(
            query={"role_instructions": CLARIFIER_ROLE,
                   "task_instructions": f"Design request: '{user_prompt}'."},
            prefix="clarifier", config=clar_cfg, llm_kwargs=llm_kwargs or None,
            output_schema=q_schema, verbose=False)
        questions = ((res.get("results") or {}).get("questions") or [])[:3]
    except Exception as e:
        print(f"[clarify] question pass skipped ({e}); planning will proceed without it.")
        questions = []

    import re as _re
    if not questions:
        # Always offer at least standard questions so Temporal/UI never skip clarify by accident
        questions = [
            "About how big should it be overall? (e.g. fits in hand ~10 cm / desktop ~30 cm / give mm; or 'use standard defaults')",
            "Any must-have features or constraints? (mounting, moving parts, material; or 'use standard defaults')",
            "How refined should the form be? (blocky concept / medium detail / high detail; or 'use standard defaults')",
        ]
        if _re.search(r"\d", user_prompt or ""):
            questions = questions[:2]  # size already hinted in prompt
        print("[clarify] using standard fallback questions (LLM returned none).")
    return [q.strip() for q in questions if (q or "").strip()]


# P4: normalize a clarifier answer so downstream intent/critique is DETERMINISTIC regardless of how
# a user phrases "I don't care". Blank -> None (drop, agent uses defaults); a vague answer -> a
# canonical default string.
import re as _re_clar
_VAGUE_ANSWER_RE = _re_clar.compile(
    r"^(?:idk|i\s*don'?t\s*know|not\s*sure|dunno|no\s*idea|any(?:thing)?|whatever|"
    r"standard|sensible|defaults?|use\s+(?:standard|sensible|your)\s+\w+|you\s+(?:decide|choose)|n/?a|-)$",
    _re_clar.IGNORECASE)


def _normalize_clarification_answer(ans):
    """Blank -> None (drop). A vague answer ('idk', 'standard', 'use defaults', 'not sure', ...) ->
    'use sensible standard defaults'. Anything concrete -> unchanged."""
    a = (ans or "").strip()
    if not a:
        return None
    if _VAGUE_ANSWER_RE.match(a):
        return "use sensible standard defaults"
    return a


# P5: extract an EXPLICIT user-stated size into a conservative MAX-ENVELOPE cap (mm).
_DIM_RE = _re_clar.compile(
    r"(\d+(?:\.\d+)?)\s*(mm|millimet(?:er|re)s?|cm|centimet(?:er|re)s?|m|met(?:er|re)s?|in|inch|inches|\")\b",
    _re_clar.IGNORECASE)


def _extract_size_constraint(user_prompt, established_qa):
    """Find EXPLICIT numeric size statements (number + length unit) in the prompt + clarifier answers
    and turn them into a conservative MAX-ENVELOPE cap (mm). Returns {'max_extent_mm', 'source'} or
    None. CONSERVATIVE + FAIL-OPEN: fires ONLY on a clear number+unit; caps at 1.15x the largest
    stated dimension (a gross-oversize guard, not precision); min-size/proportion stay advisory."""
    try:
        text = str(user_prompt or "")
        for c in (established_qa or []):
            if isinstance(c, dict):
                text += " " + str(c.get("answer") or "")
        best_mm = 0.0
        best_src = None
        for m in _DIM_RE.finditer(text):
            val = float(m.group(1))
            unit = m.group(2).lower()
            if unit.startswith("milli") or unit == "mm":
                f = 1.0
            elif unit.startswith("centi") or unit == "cm":
                f = 10.0
            elif unit in ('"',) or unit.startswith("inch") or unit == "in":
                f = 25.4
            elif unit == "m" or unit.startswith("met"):
                f = 1000.0
            else:
                f = 1.0
            mm = val * f
            if mm > best_mm:
                best_mm, best_src = mm, m.group(0)
        if best_mm <= 0:
            return None
        return {"max_extent_mm": round(best_mm * 1.15, 3), "source": best_src}
    except Exception:
        return None


def gather_clarifications(user_prompt, config, llm_kwargs, flags):
    """Dedicated pre-planning pass: surface up to 3 critical questions, ASK the user (terminal/GUI),
    return real Q&A. Single-purpose model call (depth 0). Fail-safe: any problem -> []."""
    if not flags.get("clarify", True):
        return []
    try:
        from tools.clarify_io import ask_user_impl
    except Exception as e:
        print(f"[clarify] disabled (io import failed: {e})")
        return []
    questions = generate_clarification_questions(user_prompt, config, llm_kwargs, flags)

    qa = []
    for q in questions:
        q = (q or "").strip()
        if not q:
            continue
        print(f"[clarify] asking: {q}")
        ans = ask_user_impl(q)
        if ans and not ans.startswith("[UNANSWERED"):
            norm = _normalize_clarification_answer(ans)
            if norm:
                qa.append({"question": q, "answer": norm})
    if qa:
        print(f"[clarify] gathered {len(qa)} answer(s) from the user.")
    return qa


def _resolve_mcp_python():
    """Pick an interpreter that can run the host MCP servers. Both servers need `mcp`;
    geometry_server additionally needs cadquery + meshlib. The orchestrator is expected
    to run inside the project venv that already has the full stack, so sys.executable is
    correct in the normal case. We validate it imports `mcp` and fall back to PATH."""
    import shutil as _shutil
    import subprocess as _sp
    candidates = [sys.executable]
    for name in ("python3", "python"):
        found = _shutil.which(name)
        if found and found not in candidates:
            candidates.append(found)
    for cand in candidates:
        try:
            r = _sp.run([cand, "-c", "import mcp"], capture_output=True)
            if r.returncode == 0:
                return cand
        except Exception:
            continue
    return sys.executable


def _declared_bbox(plan_dict):
    ov = plan_dict.get("overall_dimensions") or {}
    if not ov:
        return None
    return [ov.get("width", 0), ov.get("length", 0), ov.get("height", 0)]


def main():
    """CLI entry: clarify in the terminal, then run the pipeline."""
    config, llm_kwargs, flags = load_run_config()
    print("\n--- ForgeCAD: Stateful Geometry Agent ---")
    user_prompt = input("Enter your CAD design request (or press enter for default: "
                        "'Design a mounting bracket for a camera enclosure to be mounted "
                        "outdoors on a brick wall'): ")
    if not user_prompt.strip():
        user_prompt = ("Design a mounting bracket for a camera enclosure to be mounted "
                       "outdoors on a brick wall")
    established_qa = gather_clarifications(user_prompt, config, llm_kwargs, flags)
    ref = os.environ.get("FORGECAD_REFERENCE_IMAGE")  # optional, e.g. set by a wrapper
    try:
        result = run_pipeline(user_prompt, established_qa, reference_image_path=ref)
    except PipelineError:
        sys.exit(1)
    sys.exit(0 if result.get("ok") else 1)


def _run_state_path(run_label: str) -> Path:
    """Host-only intermediate state for durable Temporal stage handoff."""
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in str(run_label))[:80]
    d = Path(__file__).parent / "exports" / safe
    d.mkdir(parents=True, exist_ok=True)
    return d / ".pipeline_state.json"


def save_pipeline_state(run_label: str, state: dict) -> str:
    path = _run_state_path(run_label)
    payload = dict(state or {})
    payload["run_label"] = run_label
    payload["saved_at"] = __import__("time").time()
    path.write_text(json.dumps(payload, default=str), encoding="utf-8")
    return str(path)


def load_pipeline_state(run_label: str) -> dict:
    path = _run_state_path(run_label)
    if not path.exists():
        raise FileNotFoundError(f"no pipeline state at {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def run_pipeline(user_prompt, established_qa, reference_image_path=None, run_label=None):
    """Run the full stateful pipeline for a prompt + already-gathered clarifier answers (+ an
    OPTIONAL user reference image). Used by the CLI and the test UI. Returns a result dict on
    success; raises PipelineError on an honest failure (the caller decides exit/display).

    If a reference image is given, we extract a text FORM BRIEF from it (host-side vision) and feed
    it to the planner, and pass the image path to the kernel server so the design-review critic can
    judge the render AGAINST the reference. With no reference, behaviour is exactly as before.

    `run_label` (preferred over FORGECAD_RUN_LABEL env) scopes renders/exports to
    renders/<run_label>/ and exports/<run_label>/. Passing it explicitly is required for
    concurrent multi-run safety — process-global env can race between threads.

    Geometry execution is gated by FORGECAD_GEOMETRY_PARALLELISM (see geometry_slot.py).
    """
    from geometry_slot import acquire_geometry_slot
    _rl = (
        run_label
        or os.environ.get("FORGECAD_RUN_LABEL")
        or os.environ.get("FORGECAD_RUN_ID")
        or None
    )
    with acquire_geometry_slot(_rl or "pipeline"):
        return _run_pipeline_impl(
            user_prompt, established_qa,
            reference_image_path=reference_image_path,
            run_label=run_label,
        )


def run_rlm_design(user_prompt, established_qa, reference_image_path=None, run_label=None):
    """Temporal stage: RLM design loop only. Persists host state for host_finalize.

    Returns dict with ok, state_path, log_file, checkpoint_path, title (if any).
    Raises PipelineError on hard failure after salvage attempt.
    """
    from geometry_slot import acquire_geometry_slot
    _rl = (
        run_label
        or os.environ.get("FORGECAD_RUN_LABEL")
        or os.environ.get("FORGECAD_RUN_ID")
        or None
    )
    with acquire_geometry_slot(_rl or "rlm"):
        return _run_rlm_design_impl(
            user_prompt, established_qa,
            reference_image_path=reference_image_path,
            run_label=run_label,
        )


def host_finalize(run_label: str, state: dict = None):
    """Temporal stage: token gate + authoritative build/verify + render/export.

    Idempotent given the same state. Re-acquires geometry slot (heavy OCP work).
    """
    from geometry_slot import acquire_geometry_slot
    st = state or load_pipeline_state(run_label)
    with acquire_geometry_slot(run_label or "finalize"):
        return _host_finalize_impl(st)


def _run_pipeline_impl(user_prompt, established_qa, reference_image_path=None, run_label=None):
    """Full pipeline body (caller holds geometry slot)."""
    asked_file = Path(__file__).parent / ".asked_clarifications.json"
    if asked_file.exists():
        try:
            asked_file.unlink()
        except Exception:
            pass

    config, llm_kwargs, flags = load_run_config()

    established_block = ""
    if established_qa:
        facts = chr(10).join(f"  - {c['question']} -> {c['answer']}" for c in established_qa)
        established_block = ("These requirements were ALREADY clarified with the user; "
                             "treat them as given facts:" + chr(10) + facts)

    # Reference image -> text form brief (host-side; the agent reads it as text). Fail-open.
    reference_block = ""
    _text_form_brief = None          # set ONLY in the NO-IMAGE case (used to strengthen the bar, P2)
    if reference_image_path and os.path.exists(reference_image_path):
        try:
            from cad_kernel import fidelity as _fid
            brief = _fid.extract_design_brief(reference_image_path, user_prompt)
            if brief:
                reference_block = (
                    "REFERENCE FORM BRIEF — a reference image of the target was provided. BUILD TO "
                    "MATCH its structure, proportions, and especially PART ORIENTATION. You will be "
                    "design-reviewed against this reference: a crude/blocky or mis-oriented result "
                    "will be REJECTED. Use the contour builders (lofted_box/revolved_profile/swept_circle) "
                    "and fillet/chamfer/shell to match its refinement:" + chr(10) + brief)
                print("[reference] design brief extracted from the reference image.")
            else:
                print("[reference] no brief produced (vision unavailable) — proceeding without it.")
        except Exception as e:
            print(f"[reference] brief extraction skipped ({e}); proceeding without it.")
    else:
        # NO reference image: reason a FORM BRIEF from the text description (multimodal model in
        # text mode), so a no-image run gets the SAME upfront structural/orientation guidance as a
        # with-image run. Fail-open: any error -> no brief -> behaviour exactly as before.
        try:
            from cad_kernel import fidelity as _fid
            _text_form_brief = _fid.extract_design_brief_from_text(user_prompt, established_qa)
            if _text_form_brief:
                reference_block = (
                    "FORM BRIEF (reasoned from your description — no reference image was given). BUILD "
                    "TO MATCH this structure, proportions, and especially PART ORIENTATION; the design "
                    "critic will check the result looks like this. Use the contour builders "
                    "(lofted_box / revolved_profile / swept_circle / swept_profile / lofted_sections / "
                    "twisted_loft) and fillet/chamfer/shell so it is refined, not blocky:" + chr(10) + _text_form_brief)
                print("[brief] form brief reasoned from the text description.")
        except Exception as e:
            print(f"[brief] text brief skipped ({e}); proceeding without it.")

    # ---- Opt-in EDIT MODE (inter-run statefulness): FORGECAD_EDIT=<id|label|latest> loads a
    #      previously accepted plan; the agent modifies it minimally instead of starting over.
    edit_block = ""
    edit_ref = os.environ.get("FORGECAD_EDIT")
    if edit_ref:
        try:
            prior = plan_store.load_plan(edit_ref)
            edit_block = ("EDIT MODE — start from this previously ACCEPTED, verified plan and change "
                          "ONLY what the user now asks for, keeping everything else identical; then "
                          "re-build and re-verify:" + chr(10) + json.dumps(prior, indent=2))
            print(f"[edit] loaded prior plan '{edit_ref}' ({len(prior.get('primitives_sequence', []))} steps)")
        except Exception as e:
            print(f"[edit] could not load '{edit_ref}' ({e}); proceeding as a fresh design.")

    # ---- Proven Structure Memory: host-only retrieve of topology priors (anti-hallucination).
    #      Seed lives ONLY in the variable task section (prompt-cache static prefix untouched).
    structure_seed_block = ""
    structure_metrics = structure_store._empty_metrics("none")
    n_cards_before = 0
    try:
        n_cards_before = len(structure_store.list_cards())
    except Exception:
        n_cards_before = 0
    try:
        _ret = structure_store.retrieve(user_prompt)
        structure_metrics = _ret.get("metrics") or structure_metrics
        if _ret.get("seed"):
            structure_seed_block = _ret["seed"]
            print(f"[structure_memory] hit={structure_metrics.get('structure_hit')} "
                  f"cards={structure_metrics.get('seed_card_ids')} "
                  f"chars={structure_metrics.get('chars_injected')} bank={n_cards_before}")
            for _p in (structure_metrics.get("priors") or []):
                print(f"[structure_memory]   USED_FROM {_p.get('card_id')} "
                      f"{_p.get('title')!r} score={_p.get('score')}")
        else:
            print(f"[structure_memory] hit={structure_metrics.get('structure_hit')} "
                  f"(no seed) bank={n_cards_before}")
    except Exception as e:
        print(f"[structure_memory] retrieve skipped ({e})")
        structure_metrics = structure_store._empty_metrics("error")

    # ---- The stateful task: draft -> validate -> build+verify -> reason -> repeat -> FINAL.
    payload = {"role_instructions": "",
               "task_instructions": generate_task_instructions(
                   user_prompt, established_block, reference_block, edit_block,
                   structure_seed_block=structure_seed_block)}

    # ==========================================
    # Schema (structural for fast-rlm; full Pydantic post-FINAL) — UNCHANGED contract.
    # ==========================================
    pydantic_schema_class = None
    schema_path_str = flags.get("schema")
    schema = {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}
    if schema_path_str:
        schema_path = Path(__file__).parent / schema_path_str
        print(f"[INFO] Loading verification schema from: {schema_path_str}")
        if schema_path.suffix == ".py":
            pydantic_schema_class = load_pydantic_schema(schema_path)
            schema = _structural_schema()
        else:
            with open(schema_path) as f:
                schema = json.load(f)

    # ==========================================
    # Tools + skill + primitives guide
    # ==========================================
    tools = get_tools(flags.get("tools"))
    query = payload
    skill_content = ""
    skill_path_str = flags.get("skill")
    if skill_path_str:
        skill_path = Path(__file__).parent / skill_path_str
        if skill_path.exists():
            print(f"[INFO] Loading skill rules from: {skill_path_str}")
            with open(skill_path, "r", encoding="utf-8") as f:
                skill_content = f.read().strip()
    primitives_guide = generate_primitives_summary()
    if primitives_guide:
        skill_content = f"{skill_content}\n{primitives_guide}"
    # Task 4: ground EVERY agent (root + parallel children) on the REAL CadQuery API by injecting a
    # compact, KB-generated "verified idioms" cheat-sheet (signatures + selector grammar + a
    # live-verified "does NOT exist" list). This is what stops the hallucinated custom code
    # (Workplane.taper, wrong spline signature) that wrecked the failing run.
    try:
        import sys as _sys
        _kbtools_dir = str(Path(__file__).parent / "cadquery_kb_pack" / "tools")
        if _kbtools_dir not in _sys.path:
            _sys.path.insert(0, _kbtools_dir)
        from cadquery_kb_tools import build_idioms_skill
        _idioms = build_idioms_skill()
        if _idioms:
            skill_content = f"{skill_content}\n\n{_idioms}"
            print(f"[INFO] Injected verified CadQuery idioms skill ({len(_idioms)} chars).")
    except Exception as e:
        print(f"[INFO] CadQuery idioms skill not injected ({e}); proceeding without it.")
    query["role_instructions"] = skill_content.strip()

    # Single source of truth: the primitive library is injected into the REPL env so the
    # native get_primitives_library() reads it there (the WASM REPL cannot read host files).
    # The host MCP tool and the Pydantic schema read the SAME schemas/primitives.json.
    primitives_file = Path(__file__).parent / "schemas" / "primitives.json"
    primitives_json_text = ""
    if primitives_file.exists():
        with open(primitives_file, "r", encoding="utf-8") as f:
            primitives_json_text = f.read()
        os.environ["PRIMITIVES_JSON_DATA"] = primitives_json_text

    # Per-run signing secret for the unforgeable verification token. It lives ONLY in the
    # geometry_kernel server's env (below) and in THIS process (the gate) — it is NEVER put
    # in env_variables, so it never reaches the model's REPL and cannot be forged.
    run_secret = secrets.token_hex(32)

    # Injected into EVERY REPL (root + sub-agents) so the native primitive tool works.
    # NOTE: deliberately does NOT include run_secret.
    repl_env_variables = {"PRIMITIVES_JSON_DATA": primitives_json_text} if primitives_json_text else None

    # ==========================================
    # MCP servers — v4 wires BOTH: planning tools AND the stateful geometry kernel.
    # ==========================================
    mcp_python = _resolve_mcp_python()

    # The fidelity critic runs HOST-SIDE in the geometry_kernel server. It judges the render
    # against the IMMUTABLE original intent (the user's prompt + the clarifier answers the
    # orchestrator owns) — NOT the agent's self-authored, mutable requirements (which the agent
    # degraded to game the geometric battery). The agent's REPL never receives any of this.
    # Task 1: per-run best-candidate checkpoint file. The geometry kernel server writes the best
    # sound+coherent candidate here; the orchestrator promotes it at run end (even on no-FINAL).
    checkpoint_path = tempfile.mktemp(suffix=".forgecad_ckpt.json")
    import datetime as _dt
    import threading as _threading
    # Concurrent-safe paths: each run uses LOCAL dirs + child env copies.
    # Never wipe global renders/ (that destroyed sibling concurrent runs).
    # Prefer explicit run_label arg over process env (env races under concurrent UI threads).
    _rl = (
        run_label
        or os.environ.get("FORGECAD_RUN_LABEL")
        or os.environ.get("FORGECAD_RUN_ID")
        or f"run-{_dt.datetime.now():%Y%m%d-%H%M%S}"
    )
    _safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in str(_rl))[:80]
    _rdir = Path(__file__).parent / "renders" / _safe
    _rdir.mkdir(parents=True, exist_ok=True)
    _edir = Path(__file__).parent / "exports" / _safe
    _edir.mkdir(parents=True, exist_ok=True)
    # Thread-local so concurrent direct/Temporal activities in one process don't clobber paths
    if not hasattr(run_pipeline, "_tls"):
        run_pipeline._tls = _threading.local()
    run_pipeline._tls.render_dir = _rdir
    run_pipeline._tls.export_dir = _edir
    run_pipeline._tls.run_label = _safe
    if os.path.exists(checkpoint_path):
        try:
            os.unlink(checkpoint_path)
        except Exception:
            pass

    geom_env = {attestation.SECRET_ENV_VAR: run_secret,
                "FORGECAD_CHECKPOINT_FILE": checkpoint_path,
                "FORGECAD_INTENT": json.dumps({"prompt": user_prompt, "clarifications": established_qa}),
                "FORGECAD_RUN_LABEL": _safe,
                "FORGECAD_RUN_ID": _safe,
                "FORGECAD_RENDER_DIR": str(_rdir),
                "RENDER_DIR": str(_rdir),
                "FORGECAD_EXPORT_DIR": str(_edir),
                }
    if os.environ.get("RLM_MODEL_API_KEY"):
        geom_env["RLM_MODEL_API_KEY"] = os.environ["RLM_MODEL_API_KEY"]
    if os.environ.get("RLM_MODEL_BASE_URL"):
        geom_env["RLM_MODEL_BASE_URL"] = os.environ["RLM_MODEL_BASE_URL"]
    geom_env["FORGECAD_VISION_MODEL"] = config.get("primary_agent") or "gemini-2.5-pro"
    if reference_image_path and os.path.exists(reference_image_path):
        geom_env["FORGECAD_REFERENCE_IMAGE"] = str(reference_image_path)
    # P2: in the NO-IMAGE case, pass the reasoned form brief so the (otherwise weak "recognizable?")
    # critic judges structure/proportion/refinement against it. NOT set when an image is present —
    # the with-image grounded review is untouched. Advisory only (never blocks the token).
    if _text_form_brief:
        geom_env["FORGECAD_FORM_BRIEF"] = _text_form_brief
    # P5: a deterministic max-envelope guard for an EXPLICIT user-stated size (a non-negotiable).
    _size_constraint = _extract_size_constraint(user_prompt, established_qa)
    if _size_constraint:
        geom_env["FORGECAD_SIZE_CONSTRAINT"] = json.dumps(_size_constraint)
        print(f"[size] enforcing max-envelope {_size_constraint['max_extent_mm']} mm "
              f"(from user-stated '{_size_constraint['source']}').")

    host_env = {
        "FORGECAD_RUN_LABEL": _safe,
        "FORGECAD_RUN_ID": _safe,
        "FORGECAD_LIVE_TRACE": os.environ.get("FORGECAD_LIVE_TRACE", "1"),
    }
    if os.environ.get("RLM_MODEL_API_KEY"):
        host_env["RLM_MODEL_API_KEY"] = os.environ["RLM_MODEL_API_KEY"]

    mcp_servers = {
        "host_tools": {
            "command": mcp_python,
            "args": [str(Path(__file__).parent / "tools" / "host_mcp.py")],
            "env": host_env,
        },
        "geometry_kernel": {
            "command": mcp_python,
            "args": [str(Path(__file__).parent / "cad_kernel" / "geometry_server.py")],
            # secret (token signing) + immutable intent + per-run paths (concurrent-safe)
            "env": geom_env,
        },
    }

    print("Starting fast-rlm run (stateful build/verify loop)...")
    prefix = flags.get("prefix", "geometry_planning")
    try:
        result = fast_rlm.run(
            query=query, prefix=prefix, config=config, llm_kwargs=llm_kwargs or None,
            output_schema=schema, tools=tools, mcp_servers=mcp_servers,
            env_variables=repl_env_variables,
            verbose=flags.get("verbose", True),
        )
    except PipelineError:
        raise
    except Exception as e:
        # C4: the engine RAISES when the agent exhausts its call budget WITHOUT a FINAL (and on other
        # fatal engine errors). All post-run code below — including checkpoint promotion — would be
        # skipped. But a sound + coherent candidate may already be BANKED in the checkpoint by the
        # kernel during the run. Deliver it (agent-independent), then fail honestly. This is what
        # makes "never deliver nothing when a PASS existed" hold even on budget exhaustion.
        _fail(f"fast-rlm run ended without a FINAL ({type(e).__name__}: {e}).",
              None, checkpoint_path=checkpoint_path)
    log_file = result.get("log_file")
    plan_dict = result.get("results")

    if not isinstance(plan_dict, dict):
        _fail("The agent did not FINAL a plan dict.", log_file, checkpoint_path=checkpoint_path)

    # Persist stage state so Temporal can split RLM vs host finalize (and retry host stages).
    state = {
        "phase": "rlm_done",
        "plan_dict": plan_dict,
        "run_secret": run_secret,
        "log_file": log_file,
        "checkpoint_path": checkpoint_path,
        "established_qa": established_qa,
        "size_constraint": _size_constraint,
        "pydantic_schema_path": flags.get("schema"),
        "usage": result.get("usage"),
        "render_dir": str(_rdir),
        "export_dir": str(_edir),
        "run_label": _safe,
        "user_prompt": user_prompt,
        "structure_metrics": structure_metrics,
        "n_cards_before": n_cards_before,
    }
    try:
        save_pipeline_state(_safe, state)
    except Exception as e:
        print(f"[state] save warning (non-fatal): {e}")

    return _maybe_stop_after_rlm(state)


def _run_rlm_design_impl(user_prompt, established_qa, reference_image_path=None, run_label=None):
    """RLM-only stage: same prep + fast_rlm as full pipeline, then persist state and return."""
    if not hasattr(run_pipeline, "_tls"):
        import threading as _threading
        run_pipeline._tls = _threading.local()
    run_pipeline._tls.rlm_only = True
    try:
        return _run_pipeline_impl(
            user_prompt, established_qa,
            reference_image_path=reference_image_path,
            run_label=run_label,
        )
    finally:
        try:
            run_pipeline._tls.rlm_only = False
        except Exception:
            pass


def _maybe_stop_after_rlm(state):
    """After RLM, either hand off to Temporal host_finalize or continue in-process."""
    tls = getattr(run_pipeline, "_tls", None)
    rlm_only = bool(getattr(tls, "rlm_only", False))
    if rlm_only:
        plan = state.get("plan_dict") or {}
        return {
            "ok": True,
            "phase": "rlm_done",
            "state_path": str(_run_state_path(state.get("run_label") or "unknown")),
            "log_file": state.get("log_file"),
            "checkpoint_path": state.get("checkpoint_path"),
            "title": plan.get("title"),
            "run_label": state.get("run_label"),
            "usage": state.get("usage"),
        }
    return _host_finalize_impl(state)


def _host_finalize_impl(state: dict):
    """Token gate + authoritative build/verify + render/export. Deterministic / retriable."""
    plan_dict = dict(state.get("plan_dict") or {})
    run_secret = state.get("run_secret")
    log_file = state.get("log_file")
    checkpoint_path = state.get("checkpoint_path")
    established_qa = state.get("established_qa") or []
    _size_constraint = state.get("size_constraint")
    usage = state.get("usage")
    _safe = state.get("run_label") or "unknown"
    _learning_rec = None
    render_dir = Path(state.get("render_dir") or (Path(__file__).parent / "renders" / _safe))
    export_dir = Path(state.get("export_dir") or (Path(__file__).parent / "exports" / _safe))
    render_dir.mkdir(parents=True, exist_ok=True)
    export_dir.mkdir(parents=True, exist_ok=True)

    # Restore thread-local paths for salvage helpers
    import threading as _threading
    if not hasattr(run_pipeline, "_tls"):
        run_pipeline._tls = _threading.local()
    run_pipeline._tls.render_dir = render_dir
    run_pipeline._tls.export_dir = export_dir
    run_pipeline._tls.run_label = _safe

    # Load pydantic schema if configured
    pydantic_schema_class = None
    schema_path_str = state.get("pydantic_schema_path")
    if schema_path_str:
        schema_path = Path(__file__).parent / schema_path_str
        if schema_path.suffix == ".py" and schema_path.exists():
            try:
                pydantic_schema_class = load_pydantic_schema(schema_path)
            except Exception as e:
                print(f"[gate] schema load warning: {e}")

    # TOKEN GATE
    token = plan_dict.pop(attestation.TOKEN_FIELD, None)
    if not attestation.verify_token(run_secret, plan_dict, token):
        _fail(
            "FINAL plan carries no valid verification_token: it was not proven via a "
            "build_verify_render PASS, or it was altered after verifying. The run is discarded. "
            "The agent must build+verify the plan and embed the returned token unchanged.",
            log_file, plan_dict=plan_dict, checkpoint_path=checkpoint_path)
    print("[INFO] Verification token authenticated — the plan was genuinely built + verified in-loop.")

    if established_qa:
        plan_dict["clarifications"] = established_qa

    if pydantic_schema_class is not None:
        try:
            pydantic_schema_class(**plan_dict)
            print("[INFO] Schema post-validation passed.")
        except Exception as ve:
            msg = "; ".join(
                f"{'.'.join(str(x) for x in e.get('loc', []))}: {e.get('msg','')}"
                for e in (ve.errors() if hasattr(ve, "errors") else [{"loc": [], "msg": str(ve)}])
            )
            _fail(f"FINAL plan failed schema validation (agent should have caught this in-loop): {msg}",
                  log_file, plan_dict=plan_dict, checkpoint_path=checkpoint_path)

    print("\n" + "=" * 40 + "\nPLAN ACCEPTED — AUTHORITATIVE BUILD GATE\n" + "=" * 40)
    declared_bbox = _declared_bbox(plan_dict)
    if declared_bbox:
        print(f"Declared bounding box: {declared_bbox}")

    try:
        build_result = kernel.build_plan(plan_dict)
    except Exception as e:
        _fail(f"Authoritative build raised an unexpected error: {type(e).__name__}: {e}",
              log_file, checkpoint_path=checkpoint_path)
    if not build_result["ok"]:
        fs = build_result.get("failed_step")
        si = next((s for s in build_result["steps"] if s.get("sequence_id") == fs), {})
        _fail(f"Authoritative build failed at step {fs}: {si.get('error', build_result.get('error'))}",
              log_file, checkpoint_path=checkpoint_path)

    solid = build_result["solid"]
    print(f"Build OK — {len(build_result['steps'])} step(s).")
    _meta = build_result.get("meta", {})
    try:
        verify_report = verify_mod.verify_solid(
            solid, declared_bbox=declared_bbox,
            expected_components=_meta.get("part_count", 1),
            plan=plan_dict, part_solids=_meta.get("part_solids"),
            fusion_audit=_meta.get("fusion_audit"),
            size_constraint=_size_constraint)
    except Exception as e:
        _fail(f"Authoritative verify raised an unexpected error: {type(e).__name__}: {e}",
              log_file, checkpoint_path=checkpoint_path)
    print(f"Verdict: {verify_report['verdict']}")
    for c in verify_report["checks"]:
        print(f"  {'PASS' if c['passed'] else 'FAIL'} {c['name']}: {c['detail']}")
    if verify_report["verdict"] != "PASS":
        _fail("Authoritative verify FAILED: " + (verify_report.get("localized_fix") or "see checks"),
              log_file, checkpoint_path=checkpoint_path)

    _mb = verify_report.get("measured_bbox") or verify_report.get("measurements", {}).get("bbox")
    if _mb and len(_mb) == 3:
        plan_dict["overall_dimensions"] = {"width": round(_mb[0], 3),
                                           "length": round(_mb[1], 3),
                                           "height": round(_mb[2], 3)}
        print(f"Measured bounding box (recorded): {plan_dict['overall_dimensions']}")

    base = f"output_{plan_dict.get('title', 'untitled').replace(' ', '_')[:60]}"
    rendered = None
    try:
        rendered = render_mod.render_solid(solid, str(render_dir / f"{base}.png"))
        print(f"Render: {rendered}")
    except Exception as e:
        print(f"Render warning (non-fatal): {e}")

    import cadquery as cq
    try:
        cq.exporters.export(solid, str(export_dir / f"{base}.stl"))
        cq.exporters.export(solid, str(export_dir / f"{base}.step"))
        print(f"Exported: {export_dir / (base + '.stl')} , {export_dir / (base + '.step')}")
    except Exception as e:
        print(f"Export warning: {e}")

    try:
        from cad_kernel import handoff as _handoff, cq_export as _cqx
        _trace = (_meta or {}).get("build_trace")
        (export_dir / f"{base}.handoff.json").write_text(
            _handoff.to_handoff_json(plan_dict, meta=_meta, token=token,
                                     measured_bbox=plan_dict.get("overall_dimensions")),
            encoding="utf-8")
        (export_dir / f"{base}.cq.py").write_text(
            _cqx.plan_to_script(plan_dict, build_trace=_trace), encoding="utf-8")
        print(f"Handoff: {export_dir / (base + '.handoff.json')} , {export_dir / (base + '.cq.py')}")
    except Exception as e:
        print(f"Handoff warning (non-fatal): {e}")

    # Stamp structure-memory provenance so the saved plan/graph shows USED_FROM priors.
    _sm = state.get("structure_metrics") if isinstance(state, dict) else None
    try:
        plan_dict = structure_store.stamp_plan_provenance(plan_dict, _sm)
        if (plan_dict.get("_structure_memory") or {}).get("seed_card_ids"):
            print(f"[structure_memory] stamped provenance on plan: "
                  f"{plan_dict['_structure_memory'].get('seed_card_ids')}")
    except Exception as e:
        print(f"[structure_memory] stamp warning (non-fatal): {e}")

    try:
        saved = plan_store.save_plan(plan_dict, plan_dict.get("title"))
        print(f"Saved plan to store: id={saved['id']} (reuse with FORGECAD_EDIT={saved['id']} or =latest)")
    except Exception as e:
        print(f"Plan-store save warning (non-fatal): {e}")
        saved = None

    form_status = None
    form_notes = None
    form_missing = []
    auto_final_ok = None
    trust_tier = "needs_review"
    try:
        from cad_kernel import fidelity as _fid
        if rendered and Path(rendered).exists():
            _fc = _fid.critique([rendered], measured_bbox=verify_report.get("measured_bbox"))
            form_status = (_fc or {}).get("status")
            form_notes = (_fc or {}).get("notes")
            form_missing = (_fc or {}).get("missing_major_features") or []
            trust_tier = "certified" if form_status == "pass" else "needs_review"
            auto_final_ok = form_status == "pass"
            print(f"Form critic: status={form_status} trust_tier={trust_tier}")
            if form_notes:
                print(f"  notes: {form_notes}")
    except Exception as e:
        print(f"Form critic post-pass skipped: {e}")
        form_status = "unavailable"
        auto_final_ok = True

    # Index proven structure for future runs (host extract only — no LLM ontology).
    # Freeform OK: topology enters graph; code_sketch never enters seed. Confidence from trust_tier.
    _has_ff = any(
        (s.get("primitive_type") or "") == "custom"
        for s in (plan_dict.get("primitives_sequence") or []) if isinstance(s, dict)
    )
    try:
        _plan_ref = None
        if saved and saved.get("path"):
            _plan_ref = saved.get("path")
        _sr = structure_store.extract_and_save(
            plan_dict,
            outcome="accepted",
            source_run=str((state.get("run_label") if isinstance(state, dict) else None) or _safe),
            prompt=str((state.get("user_prompt") if isinstance(state, dict) else None) or ""),
            plan_ref=_plan_ref,
            metrics=_sm,
            retrieved_priors=(_sm or {}).get("priors") if isinstance(_sm, dict) else None,
            trust_tier=trust_tier,
            human_approved=False,
        )
        if _sr.get("ok"):
            print(f"[structure_memory] indexed card_id={_sr.get('card_id')} "
                  f"parts={len((_sr.get('card') or {}).get('topology', {}).get('parts') or [])} "
                  f"edges={len((_sr.get('card') or {}).get('topology', {}).get('edges') or [])} "
                  f"freeform={_has_ff} conf={(_sr.get('card') or {}).get('confidence')}")
            try:
                print(structure_store.tree_text(_sr["card"]))
            except Exception:
                pass
        elif _sr.get("skipped"):
            print(f"[structure_memory] index skipped: {_sr.get('reason')}")
    except Exception as e:
        print(f"[structure_memory] index warning (non-fatal): {e}")

    # Learning ledger: proves intelligence over runs (hit vs baseline tokens/iters).
    _learning_rec = None
    try:
        _n_bvr = None
        try:
            # best-effort: count from usage or ledger in geometry if present
            _n_bvr = (state.get("num_build_iterations") if isinstance(state, dict) else None)
        except Exception:
            _n_bvr = None
        _learning_rec = structure_store.record_finalize_learning(
            run_label=_safe,
            prompt=str((state.get("user_prompt") if isinstance(state, dict) else None) or ""),
            structure_metrics=_sm if isinstance(_sm, dict) else {},
            usage=usage if isinstance(usage, dict) else {},
            num_build_iterations=_n_bvr,
            n_bvr=_n_bvr,
            geometry_status="PASS" if (verify_report or {}).get("verdict") == "PASS" else "FAIL",
            trust_tier=trust_tier,
            contains_freeform=_has_ff,
            outcome="accepted",
            n_cards_before=int((state.get("n_cards_before") if isinstance(state, dict) else 0) or 0),
            n_cards_after=len(structure_store.list_cards()),
            plan_title=plan_dict.get("title"),
        )
        print(
            f"[learning] hit={_learning_rec.get('structure_hit')} "
            f"object={_learning_rec.get('object_key')} "
            f"tokens={_learning_rec.get('total_tokens')} "
            f"baseline_tok={_learning_rec.get('baseline_avg_tokens')} "
            f"saved_tok≈{_learning_rec.get('tokens_saved_est')} "
            f"bank={_learning_rec.get('n_cards_before')}→{_learning_rec.get('n_cards_after')}"
        )
    except Exception as e:
        print(f"[learning] ledger warning (non-fatal): {e}")

    try:
        if checkpoint_path and os.path.exists(checkpoint_path):
            os.unlink(checkpoint_path)
    except Exception:
        pass

    print("\n" + "=" * 40 + "\nPIPELINE COMPLETED SUCCESSFULLY\n" + "=" * 40)
    print(f"Title: {plan_dict.get('title', 'Untitled')}")
    print(f"Steps: {len(build_result['steps'])}  Geometry: {verify_report['verdict']}  "
          f"Form: {form_status}  Trust: {trust_tier}")
    print("Product PASS requires human review (STL + render + report) in the UI.")
    print(f"Usage: {usage}")
    usage_summary = None
    try:
        import billing as _billing
        usage_summary = _billing.usage_from_rlm_result(usage)
        _note = usage_summary.get("note") or ""
        _extra = (" — " + _note) if _note else ""
        print(
            f"Est. cost: ${usage_summary.get('est_cost')} "
            f"(model={usage_summary.get('model')}{_extra})"
        )
        try:
            from temporal_harness import tracer
            rid = _safe
            tracer.emit(rid, "usage_summary", detail=usage_summary, tool="rlm_usage")
        except Exception:
            pass
    except Exception as e:
        print(f"billing estimate skipped: {e}")
    if log_file and os.path.exists(log_file):
        print("\n" + "=" * 40 + "\nEXECUTION TRACE\n" + "=" * 40)
        try:
            render_trace(log_file)
        except Exception as e:
            print(f"trace render failed: {e}")

    # Mark state finalized
    try:
        st2 = dict(state)
        st2["phase"] = "finalized"
        st2["plan_dict"] = plan_dict  # without token (already popped)
        st2["token"] = token
        save_pipeline_state(_safe, st2)
    except Exception:
        pass

    geom_checks = list(verify_report.get("checks") or [])
    return {
        "ok": True,
        "phase": "finalized",
        "title": plan_dict.get("title", "Untitled"),
        "verdict": verify_report["verdict"],
        "geometry_status": "PASS" if verify_report.get("verdict") == "PASS" else "FAIL",
        "geometry_checks": geom_checks,
        "form_status": form_status,
        "fidelity_status": form_status,
        "fidelity_notes": form_notes,
        "fidelity_missing": form_missing,
        "auto_final_ok": auto_final_ok,
        "trust_tier": trust_tier,
        "human_status": "pending",
        "render": rendered,
        "exports": [
            str(export_dir / f"{base}.stl"),
            str(export_dir / f"{base}.step"),
            str(export_dir / f"{base}.handoff.json"),
            str(export_dir / f"{base}.cq.py")
        ],
        "log_file": log_file,
        "usage": usage,
        "usage_summary": usage_summary,
        "user_id": os.environ.get("FORGECAD_USER_ID"),
        "run_label": _safe,
        "structure_metrics": _sm if isinstance(_sm, dict) else state.get("structure_metrics"),
        "learning": _learning_rec,
    }


class PipelineError(Exception):
    """Raised on an honest, unrecoverable pipeline failure (no silent repair). Carries the log file
    so callers (CLI / UI) can show the trace."""
    def __init__(self, msg, log_file=None):
        super().__init__(msg)
        self.log_file = log_file


def _best_effort_salvage(plan_dict, trust_tier=None):
    """Task 1 (host-side, deterministic): re-build + re-verify a plan and, ONLY if it is
    geometrically SOUND + COHERENT (verdict PASS), export + render + plan-store it, CLEARLY TAGGED
    'best-effort'. A broken/non-coherent plan salvages nothing. Fully guarded — never raises.
    Returns export/render paths, or None. `trust_tier` (from the checkpoint) is recorded so the
    user knows whether the form was fidelity-'certified' or only 'needs_review'."""
    if not isinstance(plan_dict, dict) or not plan_dict.get("primitives_sequence"):
        return None
    try:
        bres = kernel.build_plan(plan_dict)
        if not bres.get("ok"):
            return None
        solid = bres["solid"]
        meta = bres.get("meta", {})
        vrep = verify_mod.verify_solid(
            solid, declared_bbox=_declared_bbox(plan_dict),
            expected_components=meta.get("part_count", 1),
            plan=plan_dict, part_solids=meta.get("part_solids"))
        if vrep.get("verdict") != "PASS":
            return None  # only salvage sound + coherent geometry — never a broken artifact
        base = "besteffort_" + str(plan_dict.get("title", "untitled")).replace(" ", "_")[:50]
        _tls = getattr(run_pipeline, "_tls", None)
        export_dir = Path(getattr(_tls, "export_dir", None)
                          or os.environ.get("FORGECAD_EXPORT_DIR")
                          or (Path(__file__).parent / "exports"))
        render_dir = Path(getattr(_tls, "render_dir", None)
                          or os.environ.get("FORGECAD_RENDER_DIR")
                          or (Path(__file__).parent / "renders"))
        export_dir.mkdir(parents=True, exist_ok=True)
        render_dir.mkdir(parents=True, exist_ok=True)
        outs = []
        try:
            import cadquery as cq
            stl = str(export_dir / f"{base}.stl"); step = str(export_dir / f"{base}.step")
            cq.exporters.export(solid, stl)
            cq.exporters.export(solid, step)
            outs += [stl, step]
        except Exception as e:
            print(f"[best-effort] export warning: {e}")
        try:
            outs.append(render_mod.render_solid(solid, str(render_dir / f"{base}.png")))
        except Exception as e:
            print(f"[best-effort] render warning: {e}")
        # Record the measured bbox + persist as a (clearly-labelled) best-effort plan so it is
        # reviewable / reusable via FORGECAD_EDIT, without ever being treated as agent-certified.
        _mb = vrep.get("measured_bbox")
        if _mb and len(_mb) == 3:
            plan_dict = dict(plan_dict)
            plan_dict["overall_dimensions"] = {"width": round(_mb[0], 3),
                                               "length": round(_mb[1], 3),
                                               "height": round(_mb[2], 3)}
        try:
            saved = plan_store.save_plan(plan_dict, "besteffort_" + str(plan_dict.get("title", "untitled")))
            print(f"[best-effort] saved plan to store: id={saved['id']}")
        except Exception as e:
            print(f"[best-effort] plan-store save warning: {e}")
        print("\n" + "=" * 40)
        print(f"BEST-EFFORT ARTIFACT (NOT agent-confirmed; trust_tier={trust_tier or 'needs_review'})")
        print("=" * 40)
        print("The run did not produce a clean agent-confirmed FINAL, but the BEST candidate built")
        print("during the run is geometrically SOUND + COHERENT. Saving it for your review — it is")
        print("a real, buildable model. If trust_tier='needs_review', the form was not fidelity-")
        print("certified (it may be blocky/approximate). Treat as a strong starting point.")
        for o in outs:
            print(f"  best-effort: {o}")
        return outs or None
    except Exception as e:
        print(f"[best-effort] salvage skipped ({e})")
        return None


def _promote_best_candidate(checkpoint_path):
    """Task 1: deliver the BEST sound+coherent candidate the kernel banked during this run (the
    checkpoint), independent of whether the agent FINAL'd. Reads the per-run checkpoint file the
    geometry server wrote, then salvages that plan. Returns paths or None. Never raises."""
    try:
        if not checkpoint_path:
            print("[best-effort] no checkpoint path configured for this run — nothing to promote.")
            return None
        if not os.path.exists(checkpoint_path):
            print(f"[best-effort] no checkpoint file at {checkpoint_path} — no sound+coherent "
                  "candidate was banked during this run (nothing to deliver).")
            return None
        ckpt = json.loads(Path(checkpoint_path).read_text(encoding="utf-8"))
        plan = ckpt.get("plan")
        if not isinstance(plan, dict):
            print("[best-effort] checkpoint present but malformed — nothing to promote.")
            return None
        print(f"[best-effort] promoting run checkpoint (rank={ckpt.get('rank')}, "
              f"trust_tier={ckpt.get('trust_tier')})")
        return _best_effort_salvage(plan, trust_tier=ckpt.get("trust_tier"))
    except Exception as e:
        print(f"[best-effort] checkpoint promotion skipped ({e})")
        return None


def _fail(msg, log_file, plan_dict=None, checkpoint_path=None):
    """Honest, loud failure — no silent repair. Print the trace, then RAISE (callers decide what to
    do: the CLI exits non-zero; the UI shows the error). Never sys.exit here, so it is safe to call
    from a long-lived server process.

    Task 1: FIRST try to promote the best sound+coherent candidate banked this run (the checkpoint),
    so a rejected/never-FINAL'd run STILL yields the best reviewable artifact instead of nothing.
    Falls back to salvaging the rejected FINAL plan if no checkpoint exists. The failure is still
    raised — this does not turn a failure into a success."""
    print(f"\n[FAILED] {msg}")
    promoted = _promote_best_candidate(checkpoint_path) if checkpoint_path else None
    if not promoted and plan_dict is not None:
        _best_effort_salvage(plan_dict)
    if log_file and os.path.exists(log_file):
        print("\n" + "=" * 40 + "\nEXECUTION TRACE (BEFORE FAILURE)\n" + "=" * 40)
        try:
            render_trace(log_file)
        except Exception as e:
            print(f"trace render failed: {e}")
    raise PipelineError(msg, log_file)


def _structural_schema():
    """Minimal structural JSON schema handed to fast-rlm (full Pydantic runs post-FINAL).
    Identical contract to v3 — kept verbatim so validate_plan and the post check never diverge."""
    return {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Short descriptive title"},
            "assembly_kind": {"type": "string", "enum": ["single_solid", "assembly"],
                "description": "single_solid = ONE fused connected body; assembly = several separate parts."},
            "overall_dimensions": {"type": "object", "properties": {
                "width": {"type": "number"}, "length": {"type": "number"}, "height": {"type": "number"}},
                "required": ["width", "length", "height"]},
            "engineering_requirements": {"type": "object", "properties": {
                "functional": {"type": "array", "items": {"type": "string"}},
                "environmental_thermal": {"type": "array", "items": {"type": "string"}},
                "structural": {"type": "array", "items": {"type": "string"}},
                "manufacturing_cost": {"type": "array", "items": {"type": "string"}}},
                "required": ["functional", "environmental_thermal", "structural", "manufacturing_cost"]},
            "assumptions": {"type": "array", "items": {"type": "string"}},
            "clarifications": {"type": "array", "items": {"type": "object", "properties": {
                "question": {"type": "string"}, "answer": {"type": "string"}},
                "required": ["question", "answer"]}},
            "primitives_sequence": {"type": "array", "items": {"type": "object", "properties": {
                "sequence_id": {"type": "integer"},
                "name": {"type": "string"},
                "primitive_type": {"type": "string",
                    "description": "An EXACT key from get_primitives_library(), or 'custom'."},
                "parameters": {"type": "object",
                    "description": ("Primitive: that primitive's exact dim keys. custom: "
                        "{shape_description, cadquery_operations[KB ids], code_sketch (binds `result`), "
                        "declared_dimensions{}}.")},
                "operation": {"type": "string", "enum": ["join", "cut", "intersect", "new"]},
                "position": {"type": "array", "items": {"type": "number"},
                    "description": "Absolute [x,y,z] mm — ONLY for un-connected bodies. Connected parts MUST use 'attach'."},
                "rotation": {"type": "array", "items": {"type": "number"}},
                "attach": {"type": "object", "description": "Relational mate (kernel derives coords so parts touch).",
                    "properties": {
                        "to": {"type": ["string", "integer"]},
                        "at": {"type": "string", "description": "anchor on TARGET: a face (top/bottom/left/right/front/back), an edge (e.g. 'top|front'), a corner (e.g. 'top|front|right'), or 'center'"},
                        "my_anchor": {"type": "string", "description": "anchor on THIS part (same grammar; default = opposite of `at`)"},
                        "gap": {"type": "number"},
                        "offset": {"type": "array", "items": {"type": "number"}, "description": "[dx,dy,dz] relative slide AFTER the mate (off-centre placement on the face)"}}},
                "pattern": {"type": "object", "description": "Repeat this feature N times (kernel computes the transforms). Operation must be join/cut/intersect.",
                    "properties": {
                        "kind": {"type": "string", "enum": ["linear", "radial"]},
                        "count": {"type": "integer"},
                        "step": {"type": "array", "items": {"type": "number"}, "description": "linear: [dx,dy,dz] per instance"},
                        "axis": {"type": "string", "enum": ["x", "y", "z"], "description": "radial axis"},
                        "center": {"type": "array", "items": {"type": "number"}, "description": "radial: [x,y,z] axis point"},
                        "sweep_deg": {"type": "number", "description": "radial: total sweep (default 360)"}}},
                "part": {"type": "string"},
                "rationale": {"type": "string", "description": "How this step addresses requirements (>15 chars)"}},
                "required": ["sequence_id", "name", "primitive_type", "parameters", "operation", "rationale"]}},
            "contains_freeform": {"type": "boolean"},
            "verification_token": {"type": "string",
                "description": ("MANDATORY. The exact token build_verify_render returns on "
                    "verdict=='PASS' for THIS plan, copied verbatim. Absent/fabricated/altered -> "
                    "the host gate discards the run.")},
        },
        "required": ["title", "overall_dimensions", "engineering_requirements",
                     "assumptions", "clarifications", "primitives_sequence", "verification_token"],
    }


if __name__ == "__main__":
    main()
