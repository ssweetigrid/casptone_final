"""
geometry_server.py — host-side MCP server for the BUILD -> VERIFY -> RENDER stage.

Runs the native stack (CadQuery/OCP + MeshLib + matplotlib) that the WASM REPL
cannot. Solids live here in a host registry; only ids + JSON reports cross back.

Tools:
  build_plan(plan)                      -> {solid_id, ok, steps, failed_step?}
  verify_solid(solid_id, ...)           -> FIXED battery report (the verdict)
  render_solid(solid_id)                -> {png_path}  (only after a build)
  build_verify_render(plan, ...)        -> one-shot convenience
  run_advisory(solid_id, fn_name, ...)  -> ADVISORY MeshLib measurement (never the verdict)
  meshlib_browse / meshlib_search / meshlib_doc  -> KB grounding for the battery/advisory

Never print to stdout (MCP channel) — use stderr.
"""
import os
import sys
import uuid
from pathlib import Path

from mcp.server.fastmcp import FastMCP

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "meshlib_kb_pack" / "tools"))

import kernel
import verify as verify_mod
import fidelity as fidelity_mod
from attestation import canonical_plan_hash, make_token, SECRET_ENV_VAR, TOKEN_FIELD

from pydantic import BaseModel, ConfigDict


class ToolResult(BaseModel):
    """B2 — deterministic read-path. A tool that returns this (instead of a bare ``dict``) makes
    FastMCP emit UNWRAPPED ``structuredContent``, so the fast-rlm ``mcp_call`` proxy returns a REAL
    dict to the agent — its natural ``result["verdict"]`` / ``result.get(...)`` /
    ``isinstance(result, dict)`` then just work (a bare ``-> dict`` returns a STRING, which the
    agent kept mis-reading — the failure that discarded a passing, tokened chair).

    Also dict-compatible so host-side callers/tests that index it like a dict keep working."""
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


def _bbox_from_plan(plan: dict):
    ov = (plan or {}).get("overall_dimensions") or {}
    if not ov:
        return None
    return [ov.get("width", 0), ov.get("length", 0), ov.get("height", 0)]

RENDER_DIR = Path(os.environ.get("RENDER_DIR", ROOT / "renders"))
RENDER_DIR.mkdir(exist_ok=True)

mcp = FastMCP("GeometryKernel")
_SOLIDS = {}  # solid_id -> cq solid

# ---- Attempt ledger (in-process, per-run) ----------------------------------
# The server is spawned ONCE per run and persists across every build_verify_render
# call, so a plain in-memory ledger spans the whole agent loop. It turns blind
# retries into deterministic, escalating guidance: if the SAME geometric check keeps
# failing across attempts (or the agent re-submits an identical failing plan), the
# tool says so explicitly instead of letting the agent spin.
_LEDGER = {
    "total_attempts": 0,
    "plan_attempts": {},   # plan_hash -> count of times this exact plan was submitted
    "check_streak": {},    # failing-check name -> consecutive attempts it has failed
}


# ---- Best-candidate checkpoint (Task 1) -------------------------------------
# Across the WHOLE run (root + every parallel child share THIS one server process), bank the
# best geometrically sound + coherent candidate, ranked fidelity-pass(2) > sound+coherent(1).
# Persisted to FORGECAD_CHECKPOINT_FILE so the orchestrator can ALWAYS deliver the best REAL
# artifact at run end — even when the agent never FINALs (budget exhaustion), which is exactly
# how the latest office-chair run lost a perfectly sound chair. Deterministic: the stored plan
# rebuilds the identical solid host-side, so we persist the plan (the source of truth), not the
# heavy solid.
_CHECKPOINT_FILE = os.environ.get("FORGECAD_CHECKPOINT_FILE")
_BEST = {"rank": -1}


def _update_best(plan: dict, measured_bbox, png_path, trust_tier: str,
                 fidelity: dict, fidelity_pass: bool, rank_override: float = None):
    """Record this candidate iff it is at least as good as the current best.
    Rank: fidelity-pass(2) > sound+coherent(1) > sound-but-interpenetrating last-resort(0.5).
    `rank_override` banks a last-resort candidate (sound + coherent but failing ONLY the mating
    gate) so the orchestrator can still deliver SOMETHING — it is never token-minted and stays
    needs_review. On a tie the LATEST (more refined) candidate wins. Writes the file atomically."""
    rank = rank_override if rank_override is not None else (2 if fidelity_pass else 1)
    if rank < _BEST.get("rank", -1):
        return
    _BEST.update({"rank": rank, "plan": plan, "measured_bbox": measured_bbox,
                  "png_path": png_path, "trust_tier": trust_tier, "fidelity": fidelity})
    # Re-read the path at CALL time too (defensive: the env should be present at import, but this
    # guards against any late/edge env delivery). If there is genuinely no path, say so loudly —
    # that is the signal that a future run's "delivered nothing" was a checkpoint-channel problem.
    ckpt = _CHECKPOINT_FILE or os.environ.get("FORGECAD_CHECKPOINT_FILE")
    if not ckpt:
        print("[geometry_server] WARNING: geom PASS but NO FORGECAD_CHECKPOINT_FILE set — "
              "candidate banked in-memory only; the orchestrator cannot promote it.", file=sys.stderr)
        return
    try:
        import json as _json
        record = {"rank": rank, "trust_tier": trust_tier, "measured_bbox": measured_bbox,
                  "png_path": png_path, "fidelity": fidelity, "plan": plan}
        tmp = ckpt + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump(record, f)
        os.replace(tmp, ckpt)
        print(f"[geometry_server] checkpoint BANKED (rank={rank}, trust_tier={trust_tier}) -> {ckpt}",
              file=sys.stderr)
    except Exception as e:
        print(f"[geometry_server] checkpoint write FAILED: {e}", file=sys.stderr)


def _new_id():
    return "solid-" + uuid.uuid4().hex[:8]


def _trace_bvr(event_type, **kw):
    """Fail-open live trace for build_verify_render (never affects geometry)."""
    try:
        from temporal_harness import tracer
        tracer.emit(tracer.current_run_id(), event_type, **kw)
    except Exception:
        pass




def _form_final_policy() -> str:
    """How form critic interacts with auto-FINAL.

    refine_first (default): geom PASS still mints a token (salvage), but auto_final_ok=false
      when form rejects — agent must refine; budget-end FINAL only with form_needs_review.
    advisory: legacy MAY FINAL on form reject (debug / A-B).
    hard: no token unless form passes (escape hatch; not default).
    """
    p = (os.environ.get("FORGECAD_FORM_FINAL_POLICY") or "refine_first").strip().lower()
    if p in ("refine_first", "advisory", "hard"):
        return p
    return "refine_first"


def _attach_agent_card(out: dict, *, geom_pass: bool, fidelity: dict = None,
                       token_present: bool = False) -> dict:
    """Put a truncation-proof summary LAST so RLM 'last 1500 chars' still shows form gate.

    Also sets top-level geometry_verdict / form_status / auto_final_ok for easy res.get().
    """
    fidelity = fidelity or {}
    form_status = fidelity.get("status") if fidelity else None
    if not geom_pass:
        form_status = form_status or "n/a"
    elif not form_status:
        form_status = "unavailable"

    fidelity_pass = form_status == "pass"
    fidelity_reject = form_status == "reject"
    policy = _form_final_policy()

    if not geom_pass:
        auto_final_ok = False
        delivery_tier = "geom_fail"
        must_do = "FIX_GEOMETRY: read next_action + report.checks; re-verify. No token yet."
    elif fidelity_pass:
        auto_final_ok = True
        delivery_tier = "certified"
        must_do = "FINAL_OK: form accepted. Embed verification_token on THIS exact plan and FINAL."
    elif fidelity_reject:
        if policy == "advisory":
            auto_final_ok = True
            delivery_tier = "needs_review"
            must_do = (
                "FORM_REJECT_ADVISORY: form critic rejected; you MAY FINAL with needs_review "
                "or refine toward certified."
            )
        else:
            auto_final_ok = False
            delivery_tier = "needs_review"
            must_do = (
                "FORM_GATE: geometry is sound but form critic REJECTED (blocky/floating/"
                "not recognizable). MUST refine using fidelity.missing_features_structured "
                "and notes — prefer single_solid contoured shell for hand-held freeform; "
                "do NOT only nudge attach offsets. Do NOT FINAL yet unless budget is nearly "
                "exhausted AND assumptions include form_needs_review. "
                "SUCCESS requires form_status=pass (auto_final_ok=true)."
            )
    else:
        auto_final_ok = True if policy != "hard" else False
        delivery_tier = "geom_only"
        must_do = (
            "FORM_UNAVAILABLE: geometry PASS but visual form check unavailable. "
            "You may FINAL with needs_review, or re-verify if vision recovers."
        )

    if policy == "hard" and geom_pass and fidelity_reject:
        out.pop("verification_token", None)
        out.pop("token", None)
        token_present = False
        auto_final_ok = False

    na = (out.get("next_action") or "")
    na_short = na if len(na) <= 400 else (na[:397] + "...")

    out["geometry_verdict"] = "PASS" if geom_pass else "FAIL"
    out["form_status"] = form_status
    out["auto_final_ok"] = bool(auto_final_ok)
    out["delivery_tier"] = delivery_tier
    out["agent_card"] = {
        "geometry_verdict": out["geometry_verdict"],
        "form_status": form_status,
        "auto_final_ok": bool(auto_final_ok),
        "delivery_tier": delivery_tier,
        "token_present": bool(token_present and out.get("verification_token")),
        "must_do": must_do,
        "next_action_short": na_short,
        "policy": policy,
    }
    return out


def _record_and_advise(plan_hash: str, failing_checks: list, verdict_pass: bool) -> str:
    """Update the ledger with this attempt's outcome and return a structured next_action
    string. `failing_checks` is the list of failing check names (empty on PASS)."""
    led = _LEDGER
    led["total_attempts"] += 1
    led["plan_attempts"][plan_hash] = led["plan_attempts"].get(plan_hash, 0) + 1
    same_plan_count = led["plan_attempts"][plan_hash]

    failing_set = set(failing_checks or [])
    # bump streaks for currently-failing checks; reset the rest.
    for name in list(led["check_streak"].keys()):
        if name not in failing_set:
            led["check_streak"][name] = 0
    for name in failing_set:
        led["check_streak"][name] = led["check_streak"].get(name, 0) + 1

    # General layout affordance (not product-specific): when connectivity/structure fails,
    # steer toward host mates/joints instead of more absolute Euler thrash.
    _LAYOUT_FAILS = {
        "component_count", "assembly_structure", "assembly_coherent", "parts_sound",
        "no_interpenetration",
    }
    layout_hint = ""
    if failing_set & _LAYOUT_FAILS:
        layout_hint = (
            " LAYOUT: for multi-body designs prefer host layout tools — "
            "`attach` between named `part`s, or host_tools.compile_joints / compile_member "
            "(load_skill('joints')). Do not invent tube Euler; do not dump all features under "
            "one part= name. Each rigid body = its own part (or one fused single_solid)."
        )

    if verdict_pass:
        return ("verdict PASS — this plan is sound + coherent. Embed the returned "
                f"'{TOKEN_FIELD}' into THIS exact plan dict and FINAL it. Do not modify the "
                "plan after verifying, or the token will no longer match.")

    # Build/fuse thrash is the #1 multi-part time sink (thin join wires, grille bars, etc.).
    # Host steers strategy change after 2+ similar build failures — not product-specific recipes.
    build_fails = [n for n in failing_set if str(n).startswith("build_failure")]
    fuse_streak = max((led["check_streak"].get(n, 0) for n in build_fails), default=0)
    fuse_hint = ""
    if fuse_streak >= 2 or any("build_failure" in str(n) for n in failing_set):
        if fuse_streak >= 2:
            fuse_hint = (
                " FUSE/BUILD THRASH: stop re-trying the same join/fuse of thin features. "
                "Pivot: (1) assembly_kind='assembly' + attach between named parts (no boolean for "
                "contact-only mates), (2) host_tools.compile_joints / compile_member for frames/"
                "axles, (3) replace thin multi-wire grilles/cages with a few thicker solid rings/"
                "disks or fewer spokes, (4) pattern only with operation join/cut into ONE body — "
                "never pattern separate free bodies. If you already have a sound simpler candidate, "
                "embed its token and FINAL; record detail gaps in assumptions."
            )
        elif fuse_streak == 1:
            fuse_hint = (
                " BUILD tip: GeometryCombineError / dropped-body usually means join/fuse of "
                "near-tangent or paper-thin solids. Prefer assembly+attach or thicker primitives."
            )

    if same_plan_count >= 2:
        return ("FORBIDDEN MOVE: you re-submitted an IDENTICAL plan that already failed "
                f"(attempt #{same_plan_count} for the same plan). Re-running an unchanged plan "
                "cannot change the verdict — you MUST change the geometry (dimensions, "
                "placement/attach/joints, primitive vs custom) before verifying again."
                + layout_hint + fuse_hint)

    repeated = sorted(n for n in failing_set if led["check_streak"].get(n, 0) >= 2)
    if repeated:
        return (f"NO-PROGRESS on {repeated}: this/these check(s) have now failed across "
                f"{max(led['check_streak'][n] for n in repeated)} attempts. Stop repeating the "
                "same kind of fix — pivot strategy (attach/compile_joints, primitive<->custom, a "
                "different decomposition, reconcile declared dims to the measured bbox), or FINAL "
                "your best sound candidate and record the residual issue in 'assumptions'."
                + layout_hint + fuse_hint)

    return ("first/new failure for these checks — read report['checks'], fix the cited "
            "GEOMETRIC cause, and re-verify." + layout_hint + fuse_hint)


def _validate_plan_schema(plan: dict):
    """A1 (host-enforced): validate a plan against the REAL GeometryPlan model — the SAME contract
    the FINAL gate and host_tools.validate_plan use. Returns a list of {location, message} on
    failure, [] if valid, or None if the validator itself could not be loaded (fail-open: do NOT
    block the build on our own import problem)."""
    import sys as _sys
    if str(ROOT) not in _sys.path:
        _sys.path.insert(0, str(ROOT))
    try:
        from schemas.geometry_plan import GeometryPlan
    except Exception as e:
        print(f"[geometry_server] schema validator load failed ({e}); skipping in-loop validation",
              file=sys.stderr)
        return None
    try:
        GeometryPlan(**plan)
        return []
    except Exception as e:
        errs = []
        if hasattr(e, "errors"):
            for err in e.errors():
                loc = ".".join(str(x) for x in err.get("loc", []))
                errs.append({"location": loc, "message": err.get("msg", "")})
        else:
            errs = [{"location": "", "message": str(e)}]
        return errs


@mcp.tool()
def build_plan(plan: dict) -> dict:
    """Execute a GeometryPlan deterministically into a solid (stored host-side).
    Returns {ok, solid_id, steps, failed_step?}. On failure, steps[].error tells
    you exactly which step broke."""
    res = kernel.build_plan(plan)
    if not res["ok"]:
        return {"ok": False, "steps": res["steps"], "failed_step": res.get("failed_step"),
                "error": res.get("error")}
    sid = _new_id()
    _SOLIDS[sid] = res["solid"]
    return {"ok": True, "solid_id": sid, "steps": res["steps"]}


@mcp.tool()
def verify_solid(solid_id: str, declared_bbox: list = None, expected_components: int = 1) -> dict:
    """Run the FIXED MeshLib battery (the VERDICT). declared_bbox = [x,y,z] from the
    plan's overall_dimensions; expected_components > 1 for intentional assemblies."""
    solid = _SOLIDS.get(solid_id)
    if solid is None:
        raise ValueError(f"unknown solid_id {solid_id!r} (build first)")
    return verify_mod.verify_solid(solid, declared_bbox=declared_bbox,
                                   expected_components=expected_components)


@mcp.tool()
def render_solid(solid_id: str) -> dict:
    """Render a built solid to a multi-view PNG (after verify). Returns {png_path}."""
    from render import render_solid as _render
    solid = _SOLIDS.get(solid_id)
    if solid is None:
        raise ValueError(f"unknown solid_id {solid_id!r} (build first)")
    out = str(RENDER_DIR / f"{solid_id}.png")
    return {"png_path": _render(solid, out)}


def _build_verify_render_impl(plan: dict, declared_bbox: list = None,
                              expected_components: int = None, render: bool = True,
                              render_format: str = None) -> dict:
    """Implementation shared by build_verify_render and its alias. (render_format is accepted and
    IGNORED — deterministic tolerance for an observed model mistake; the format is fixed host-side.)"""
    plan_hash = canonical_plan_hash(plan)
    _trace_bvr("bvr_start", tool="build_verify_render",
               detail={"title": (plan or {}).get("title"), "assembly_kind": (plan or {}).get("assembly_kind")})

    # A1 (host-enforced): validate against the SAME GeometryPlan contract the FINAL gate uses,
    # IN-LOOP. Otherwise the loop builds a raw dict that may "pass geometry" yet be un-FINAL-able
    # (e.g. pattern+operation:"new", which the validator forbids) — the trap that made a chair run
    # loop 9x then fake a token. Reject early with the concrete cause + the working construction.
    _schema_errors = _validate_plan_schema(plan)
    if _schema_errors:
        na = _record_and_advise(plan_hash, ["schema_invalid"], verdict_pass=False)
        detail = "; ".join(f"{e['location']}: {e['message']}" for e in _schema_errors)
        hint = ""
        if any("pattern" in (e.get("message") or "").lower() for e in _schema_errors):
            hint = (" A pattern fuses/cuts into ONE body (operation join/cut/intersect); for "
                    "SEPARATE repeated parts (e.g. casters), use explicit per-instance steps each "
                    "`attach`-ed to its target — do NOT pattern separate bodies.")
        out_inv = {"stage": "validate", "ok": False, "errors": _schema_errors,
                "next_action": f"SCHEMA INVALID — fix before building: {detail}.{hint} {na}"}
        _trace_bvr("bvr_result", tool="build_verify_render", verdict="FAIL",
                   failing_checks=["schema_invalid"], detail={"stage": "validate"})
        return out_inv

    res = kernel.build_plan(plan)
    if not res["ok"]:
        fs = res.get("failed_step")
        failing = [f"build_failure:step_{fs}" if fs is not None else "build_failure"]
        na = _record_and_advise(plan_hash, failing, verdict_pass=False)
        err = res.get("error")
        # C2: lead next_action with the concrete, design-level build error (e.g. a
        # GeometryCombineError) so the actionable FIX reaches the agent, not just the generic ledger.
        na = f"BUILD FAILED: {err}\n{na}" if err else na
        out_b = {"stage": "build", "ok": False, "steps": res["steps"],
                "failed_step": fs, "error": err, "next_action": na}
        _trace_bvr("bvr_result", tool="build_verify_render", verdict="FAIL",
                   failing_checks=failing, detail={"stage": "build", "error": str(err)[:400] if err else None})
        return out_b

    solid = res["solid"]
    meta = res.get("meta", {})
    sid = _new_id()
    _SOLIDS[sid] = solid

    # Harness-derive expectations (do NOT trust model-omitted defaults).
    if declared_bbox is None:
        declared_bbox = _bbox_from_plan(plan)
    kind = plan.get("assembly_kind", "single_solid")
    if expected_components is None:
        expected_components = 1 if kind == "single_solid" else meta.get("part_count", 1)

    # P5: explicit user-stated max-envelope (a non-negotiable). Read from env; FAIL-OPEN on any error.
    _size_constraint = None
    try:
        _sc = os.environ.get("FORGECAD_SIZE_CONSTRAINT")
        if _sc:
            import json as _json_sc
            _size_constraint = _json_sc.loads(_sc)
    except Exception:
        _size_constraint = None

    v = verify_mod.verify_solid(solid, declared_bbox=declared_bbox,
                                expected_components=expected_components,
                                plan=plan, part_solids=meta.get("part_solids"),
                                fusion_audit=meta.get("fusion_audit"),
                                size_constraint=_size_constraint)
    geom_pass = v["verdict"] == "PASS"
    failing = [c["name"] for c in v.get("checks", []) if not c.get("passed")]
    # live timeline (fail-open)
    _trace_bvr("bvr_verify", tool="build_verify_render",
               verdict=v.get("verdict"), failing_checks=failing,
               detail={"stage": "verify"})

    measured_bbox = v.get("measured_bbox")
    out = {"stage": "verify", "solid_id": sid, "verdict": v["verdict"],
           "report": v, "build_steps": res["steps"], "measured_bbox": measured_bbox}

    # Render + fidelity ONLY on a geometrically sound + coherent candidate (cost control).
    fidelity = None
    if geom_pass:
        png = None
        try:
            from render import render_solid as _render
            png = _render(solid, str(RENDER_DIR / f"{sid}.png"))
            out["png_path"] = png
        except Exception as e:
            print(f"[geometry_server] render failed: {e}", file=sys.stderr)
        fidelity = fidelity_mod.critique([png], measured_bbox=measured_bbox,
                                         part_names=meta.get("parts")) if png else \
            {"status": "unavailable", "missing_major_features": [], "notes": "render unavailable"}
        out["fidelity"] = fidelity

    # --- Task 2: fidelity is ADVISORY. It grades quality + sets the TRUST TIER; it NEVER blocks
    #     the token or flips the geometry verdict. The token mints on geometry+coherence PASS.
    #     A sound-but-blocky candidate is DELIVERED as `needs_review`, not discarded — the old
    #     hard gate (final_pass = geom_pass AND not fidelity_reject) is exactly what made the
    #     sound chair at step 7 of the failing run yield nothing. Fidelity feedback is still
    #     surfaced so the agent can choose to refine toward `certified`.
    fidelity_status = (fidelity or {}).get("status")
    fidelity_pass = fidelity_status == "pass"
    fidelity_reject = fidelity_status == "reject"
    contains_custom = any((s or {}).get("primitive_type") == "custom"
                          for s in (plan.get("primitives_sequence") or []))
    # L3 (1783682960): never brand "certified" when fidelity rejected the form, or when the
    # battery flagged multi-component islands / vacuous assembly structure (even if we still mint
    # a delivery token on pure geom for needs_review). Token remains geom-gated; tier is honest.
    structure_flags = {c.get("name") for c in (v.get("checks") or [])
                       if not c.get("passed") and c.get("name") in
                       ("component_count", "assembly_structure", "parts_sound", "assembly_coherent")}
    # If geom_pass, structure checks all passed; still block certified on fidelity_reject.
    trust_tier = ("certified"
                  if (fidelity_pass and not contains_custom and geom_pass and not fidelity_reject)
                  else "needs_review")
    final_pass = geom_pass  # fidelity no longer gates the verdict/token (delivery preserved)
    if geom_pass:
        out["trust_tier"] = trust_tier
        if fidelity_reject:
            out["trust_tier"] = "needs_review"  # explicit: form reject => never certified

    # Ledger uses geometry verdict; form gate is separate (agent_card / auto_final_ok).
    policy = _form_final_policy()
    base_advice = _record_and_advise(plan_hash, failing, verdict_pass=final_pass)
    if geom_pass and fidelity_reject:
        miss_list = (fidelity or {}).get("missing_major_features") or []
        structured = (fidelity or {}).get("missing_features_structured") or []
        if structured and isinstance(structured, list):
            bits = []
            for s in structured[:6]:
                if isinstance(s, dict):
                    bits.append(f"{s.get('part')}: {s.get('issue')} -> {s.get('fix')}")
                else:
                    bits.append(str(s))
            miss = "; ".join(bits) if bits else ", ".join(str(x) for x in miss_list) or "(unspecified)"
        else:
            miss = ", ".join(str(x) for x in miss_list) if miss_list else "(unspecified)"
        notes = (fidelity or {}).get("notes") or ""
        if policy == "advisory":
            out["next_action"] = (
                "verdict PASS (sound + coherent) — TOKEN ISSUED; trust_tier='needs_review'. "
                f"FIDELITY (advisory) form issues: {miss}. {notes} You MAY embed the token and "
                "FINAL now, OR refine form and re-verify for certified. " + base_advice)
        else:
            out["next_action"] = (
                "FORM GATE (not optional): geometry PASS but form critic REJECTED — "
                f"blocky/floating/not recognizable. Issues: {miss}. {notes} "
                "You MUST refine (contour/integrate parts; prefer single_solid shell for "
                "hand-held freeform; do NOT only nudge attach offsets) and re-verify. "
                "Do NOT FINAL yet unless budget nearly exhausted AND assumptions include "
                "form_needs_review. SUCCESS FINAL requires form_status=pass / auto_final_ok=true. "
                "A verification_token may still be present for that budget-end path only. "
                + base_advice)
    elif geom_pass and fidelity_status == "unavailable":
        out["next_action"] = (
            "verdict PASS (geometry + coherence) — TOKEN ISSUED (trust_tier="
            f"'{trust_tier}'). NOTE: visual fidelity check was UNAVAILABLE, so "
            "'looks-like-the-request' is unverified. Print agent_card; you may FINAL with "
            "needs_review or re-verify. " + base_advice)
    elif geom_pass and fidelity_pass:
        out["next_action"] = (
            "verdict PASS + form PASS — TOKEN ISSUED, auto_final_ok=true. "
            "Embed verification_token on THIS exact plan and FINAL. " + base_advice)
    else:
        out["next_action"] = base_advice

    # Mating gate (Task 4/5): when parts interpenetrate, lead next_action with the exact offending
    # pair(s) + fix so the agent can pull them apart to a flush mate. `only_interpenetration` means
    # the geometry is otherwise sound + coherent (the ONLY failing check is the mating gate).
    coh = v.get("coherence") or {}
    inter = coh.get("interpenetrations") or []
    only_interpenetration = (not geom_pass) and kind == "assembly" and set(failing) == {"no_interpenetration"}
    if inter and not geom_pass:
        pairs = "; ".join(f"{x['partB']}<->{x['partA']} ({x['overlap_mm3']}mm^3, "
                          f"{round(x['overlap_fraction'] * 100)}% buried)" for x in inter)
        fixes = " | ".join(x["hint"] for x in inter)
        out["interpenetrations"] = inter
        out["next_action"] = (
            "MATING GATE FAILED — parts interpenetrate ('dug inside'), so NO token was issued. "
            f"Interpenetrating pair(s): {pairs}. {fixes}\n" + out.get("next_action", ""))

    # --- Task 1: bank the best sound+coherent candidate seen this run (ranked fidelity-pass >
    #     sound+coherent). Persisted so the orchestrator can ALWAYS deliver the best real artifact.
    if geom_pass:
        _update_best(plan, measured_bbox, out.get("png_path"), trust_tier, fidelity, fidelity_pass)

    # EYES IN THE LOOP: a verify failure is the hardest thing for a blind agent to debug. On ANY
    # geometry/coherence failure (B3: broadened from connectivity-only), render the (failing)
    # geometry and attach a vision spatial description so the agent can SEE what is disconnected/
    # floating/misplaced/mis-oriented. Fail-open: if vision is unavailable, simply omit the note
    # (verdict unchanged). Not run when geometry passed (the fidelity critic covers form there).
    geometry_failed = not geom_pass
    if geometry_failed:
        try:
            png = out.get("png_path")
            if not png:
                from render import render_solid as _render
                png = _render(solid, str(RENDER_DIR / f"{sid}.png"))
                out["png_path"] = png
            desc = fidelity_mod.spatial_critique([png], issue=v.get("localized_fix"),
                                                 part_names=meta.get("parts"))
            if desc:
                out["visual_inspection"] = desc
                out["next_action"] = f"{out['next_action']}\nVISUAL INSPECTION (look at your model): {desc}"
        except Exception as e:
            print(f"[geometry_server] spatial critique skipped: {e}", file=sys.stderr)

    # Last-resort banking (Task 4): a sound + coherent candidate that fails ONLY the mating gate is
    # banked at the lowest rank (0.5) so the orchestrator can still deliver a clearly-tagged
    # best-effort artifact if the agent never reaches a flush version. Never token-minted; always
    # needs_review. Preserves the "never deliver nothing" invariant while the token stays hard-gated.
    if only_interpenetration:
        _update_best(plan, measured_bbox, out.get("png_path"), "needs_review",
                     fidelity=None, fidelity_pass=False, rank_override=0.5)

    # A3: transparency — if the kernel auto-snapped any declared-attach part into contact (Fix A),
    # surface it so the agent/user knows a part was moved to honor its attach (fail-open).
    try:
        _snap = meta.get("snapped") or []
        if _snap:
            out["snapped"] = _snap
            _mv = ", ".join(f"{s['part']}->{s['to']} ({s['moved_mm']}mm)" for s in _snap)
            out["next_action"] = (out.get("next_action", "") +
                                  f"\nNOTE: {len(_snap)} part(s) were auto-snapped to their declared "
                                  f"attach target(s) to enforce contact: {_mv}. Verify they landed "
                                  f"where intended (tighten your offsets if not).")
    except Exception as e:
        print(f"[geometry_server] snap surfacing skipped: {e}", file=sys.stderr)

    # Joint-centric feedback (general layout capability): when the plan was compiled from a joint
    # graph (or carries _joints metadata), surface per-joint status + part frames + pair gaps so
    # the agent repairs NAMED joints instead of guessing absolute coordinates from prose alone.
    try:
        from joint_compile import (
            JOINTS_META_KEY, diagnose_joints, compute_part_frames, pair_gaps_from_coherence,
        )
    except Exception:
        try:
            from cad_kernel.joint_compile import (
                JOINTS_META_KEY, diagnose_joints, compute_part_frames, pair_gaps_from_coherence,
            )
        except Exception:
            JOINTS_META_KEY = "_joints"
            diagnose_joints = None
            compute_part_frames = None
            pair_gaps_from_coherence = None
    try:
        if diagnose_joints is not None and (plan.get(JOINTS_META_KEY) or plan.get("joints_meta")):
            _frames = compute_part_frames(meta.get("part_solids")) if compute_part_frames else {}
            if _frames:
                out["part_frames"] = _frames
            _coh = v.get("coherence") or {}
            if pair_gaps_from_coherence is not None:
                _gaps = pair_gaps_from_coherence(_coh)
                if _gaps:
                    out["pair_gaps"] = _gaps
            _jrep = diagnose_joints(plan, part_frames=_frames, coherence=_coh)
            if _jrep:
                out["joint_reports"] = _jrep
                _fails = [r for r in _jrep if r.get("status") == "fail"]
                if _fails and not geom_pass:
                    _lines = []
                    for r in _fails[:6]:
                        _lines.append(
                            f"JOINT {r.get('joint')!r} ({r.get('type')}): "
                            f"{r.get('fix') or r.get('metrics')}")
                    out["next_action"] = (
                        "JOINT REPORTS (fix these named joints, then recompile_joints / rebuild):\n"
                        + "\n".join(_lines) + "\n" + out.get("next_action", ""))
    except Exception as e:
        print(f"[geometry_server] joint_reports skipped: {e}", file=sys.stderr)

    token_present = False
    if final_pass:
        secret = os.environ.get(SECRET_ENV_VAR)
        # hard policy: withhold token when form rejects (optional escape hatch)
        mint = True
        if _form_final_policy() == "hard" and fidelity_reject:
            mint = False
        if secret and mint:
            out[TOKEN_FIELD] = make_token(secret, plan)
            out["token"] = out[TOKEN_FIELD]  # A3: alias key — the agent sometimes reads ["token"]
            token_present = True
            _trace_bvr("bvr_result", tool="build_verify_render", verdict="PASS",
                       token_minted=True, failing_checks=[],
                       detail={"trust_tier": out.get("trust_tier"),
                               "form_status": fidelity_status})
        else:
            _trace_bvr("bvr_result", tool="build_verify_render", verdict="PASS",
                       token_minted=False,
                       detail={"note": "no SECRET or hard form gate withheld token",
                               "form_status": fidelity_status})
    else:
        _trace_bvr("bvr_result", tool="build_verify_render", verdict="FAIL",
                   failing_checks=failing, detail={"stage": "verify"})

    # Truncation-proof card LAST (after token) so agent transcript always sees form gate
    _attach_agent_card(out, geom_pass=geom_pass, fidelity=fidelity or {},
                       token_present=token_present)
    return out


@mcp.tool()
def build_verify_render(plan: dict, declared_bbox: list = None,
                        expected_components: int = None, render: bool = True,
                        render_format: str = None) -> "ToolResult":
    """Build → verify (geometry + COHERENCE) → render → form (fidelity) critic.

    Token is minted when geometrically sound AND coherent (salvage preserved).
    Form critic sets form_status + auto_final_ok (see agent_card, always last in the response):
      • auto_final_ok=true  → SUCCESS path: embed verification_token and FINAL
      • auto_final_ok=false → FORM_GATE: refine (default FORGECAD_FORM_FINAL_POLICY=refine_first);
        do not FINAL yet except budget-end with form_needs_review assumption
    Always print agent_card after build_verify (never print only verdict). On geom FAIL, read
    next_action + report.checks. Multi-part: prefer attach / compile_joints over absolute Euler.
    """
    return ToolResult(**_build_verify_render_impl(plan, declared_bbox, expected_components, render, render_format))


@mcp.tool()
def build__verify_render(plan: dict, declared_bbox: list = None,
                         expected_components: int = None, render: bool = True,
                         render_format: str = None) -> "ToolResult":
    """ALIAS (A3): deterministic tolerance for the observed double-underscore misspelling of
    build_verify_render. Identical behavior. (This only neutralizes the observed mistake; novel
    typos still fail, because tool-name resolution lives in fast-rlm, which we do not modify.)"""
    return ToolResult(**_build_verify_render_impl(plan, declared_bbox, expected_components, render, render_format))


@mcp.tool()
def critique_render(solid_id: str, intent: str = None) -> dict:
    """Render a built solid and run the visual fidelity critique against the ORIGINAL request
    (advisory standalone view of what build_verify_render does internally). Returns the
    structured critique. Does NOT mint a token."""
    solid = _SOLIDS.get(solid_id)
    if solid is None:
        raise ValueError(f"unknown solid_id {solid_id!r} (build first)")
    from render import render_solid as _render
    png = _render(solid, str(RENDER_DIR / f"{solid_id}.png"))
    return {"png_path": png, "fidelity": fidelity_mod.critique([png], intent=intent)}


@mcp.tool()
def run_advisory(solid_id: str, fn_name: str, kwargs: dict = None) -> dict:
    """Run an RLM-PROPOSED MeshLib measurement as ADVISORY ONLY (never the verdict)."""
    solid = _SOLIDS.get(solid_id)
    if solid is None:
        raise ValueError(f"unknown solid_id {solid_id!r}")
    return verify_mod.run_advisory(solid, fn_name, **(kwargs or {}))


# ground the battery/advisory with the curated MeshLib KB
try:
    from meshlib_kb_tools import register as register_meshkb
    register_meshkb(mcp, kb_path=str(ROOT / "meshlib_kb_pack" / "knowledge" / "meshlib_kb.json"))
    print("[geometry_server] MeshLib KB tools registered", file=sys.stderr)
except Exception as e:
    print(f"[geometry_server] WARNING: MeshLib KB tools not registered: {e}", file=sys.stderr)


if __name__ == "__main__":
    mcp.run()
