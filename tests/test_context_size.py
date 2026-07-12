"""
Fix C / C5 (deterministic): the agent's role_instructions must stay COMPACT so it reads them in a
couple of cheap steps and spends its call budget BUILDING — not re-reading (the 50-step run burned
~36 steps reading before its first build). This caps the assembled context size while asserting the
load-bearing contract tokens are still present (capability preserved, not gutted).
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "cadquery_kb_pack" / "tools"))
os.environ.setdefault("PRIMITIVES_JSON_DATA", (ROOT / "schemas" / "primitives.json").read_text())
os.environ.setdefault("RLM_MODEL_API_KEY", "dummy")

import orchestrator as orch                      # noqa: E402
from cadquery_kb_tools import build_idioms_skill  # noqa: E402

CAP = 28500  # chars — ratcheted DOWN from 30000 after de-dup (core.md depth moved to load-on-demand
             # skills: patterns/assembly). The role keeps the FULL contract + the primitive catalog
             # (deliberately NOT gutted); the verbose repeated-feature / radial-array / sub-agent
             # depth now lives in skills/{patterns,assembly}.md, pulled only when the object needs it.
TASK_CAP = 3500  # chars — the per-run TASK framing (excluding the variable request/blocks). It used
                 # to RE-EXPLAIN everything already in core.md (~11KB of duplication); it is now a
                 # slim START-HERE + token contract + load_skill pointers (the full contract is the
                 # always-present role). This guards that the duplication never creeps back.


def _assembled_role_instructions():
    core = (ROOT / "skills" / "core.md").read_text(encoding="utf-8").strip()
    summary = orch.generate_primitives_summary() or ""
    idioms = build_idioms_skill() or ""
    return f"{core}\n{summary}\n\n{idioms}"


def test_role_instructions_bounded():
    role = _assembled_role_instructions()
    assert len(role) < CAP, f"role_instructions is {len(role)} chars (> {CAP}); compress to keep the " \
                            "agent from burning its budget reading"
    print(f"PASS assembled role_instructions is {len(role)} chars (< {CAP})")


def test_role_instructions_still_complete():
    role = _assembled_role_instructions()
    for token in ("verification_token", "attach", "build_verify", "assembly", "taper"):
        assert token in role, f"compression dropped a load-bearing token: {token!r}"
    print("PASS compact context still contains the load-bearing contract (token/attach/build_verify/assembly/taper)")


def test_monolithic_fusion_capability_surfaced():
    """The general monolithic-fusion path (the impeller class) must be DISCOVERABLE in the
    front-loaded context — the twisted_loft technique + the radial-pattern-fuse recipe — so the
    agent reaches it fast. This is a FACTUAL capability statement, not behavior scripting."""
    role = _assembled_role_instructions()
    for token in ("twisted_loft", "single_solid", "radial"):
        assert token in role, f"the monolithic-fusion capability must stay surfaced: {token!r}"
    idioms = build_idioms_skill()
    assert "twisted_loft" in idioms and "pattern" in idioms, \
        "the idioms cheat-sheet must surface twisted_loft + the radial pattern fuse"
    print("PASS monolithic-fusion capability (twisted_loft + radial pattern + single_solid) is surfaced")


def test_idioms_skill_is_compact():
    assert len(build_idioms_skill()) < 4000, "idioms skill must be compact (~1KB)"
    print("PASS idioms skill is compact")


def test_task_instructions_are_slim_and_complete():
    """The per-run TASK framing must NOT re-explain the role's contract (that ~11KB duplication is
    what we removed). It must stay slim yet keep the load-bearing essentials: the robust parse idiom,
    the token contract, and the load-on-demand pointers."""
    framing = orch.generate_task_instructions("a test object")  # empty blocks => just the framing
    assert len(framing) < TASK_CAP, f"task framing is {len(framing)} chars (> {TASK_CAP}); the " \
                                    "core.md duplication has crept back into the task"
    for token in ("json.loads(r) if isinstance(r, str) else r", "verification_token",
                  "build_verify_render", "load_skill", "recipe_plan",
                  "compile_recipe_work_order", "repair_from_visual_feedback",
                  "patch_working_plan", "verify_working_plan", "design_iteration"):
        assert token in framing, f"task framing dropped a load-bearing essential: {token!r}"
    print(f"PASS task instructions are slim ({len(framing)} < {TASK_CAP}) and keep the essentials")


def test_host_recipe_plan_is_generated_for_complex_feature_prompt():
    prompt = (
        "Create a compact rounded hatchback vehicle with a tapered smooth body shell, "
        "distinct roof cabin, rectangular side windows, round headlights, recessed front grille, "
        "four circular wheels, and curved wheel arch openings cut into the sides."
    )

    recipe = orch.build_host_recipe_plan(prompt, form_brief="")
    assert recipe is not None
    feature_ids = {f["feature_id"] for f in recipe["features"]}
    assert {"body_shell", "window_openings", "wheel_arches"} <= feature_ids
    summary = orch.format_recipe_contract_for_prompt(recipe)
    assert "HOST GEOMETRY INTENT CONTRACT" in summary
    assert "wheel_arches" in summary


def test_recipe_contract_prompt_lists_every_enforced_feature():
    recipe = {
        "features": [
            {
                "feature_id": f"feature_{i}",
                "recommended_strategy": "primitive",
                "coverage_requirements": {
                    "acceptable_primitives": ["box"],
                    "required_ops": [],
                    "repeat_count": None,
                },
            }
            for i in range(12)
        ]
    }

    summary = orch.format_recipe_contract_for_prompt(recipe)

    for i in range(12):
        assert f"feature_{i}" in summary


def test_task_instructions_surface_visual_hard_gate_contract():
    framing = orch.generate_task_instructions(
        "a test object",
        recipe_block="HOST GEOMETRY INTENT CONTRACT\n- feature: strategy=custom",
    )
    assert "visual" in framing.lower()
    assert "hard gate" in framing.lower()


def test_task_instructions_use_exact_host_tool_calls():
    framing = orch.generate_task_instructions("a test object")
    assert "await call('geometry_kernel','build_iteration'" in framing
    assert "await call('host_tools','design_iteration'" in framing
    assert "await call('host_tools','compile_recipe_work_order'" in framing
    assert "await call('host_tools','cadquery_lookup'" in framing
    assert "await call('host_tools','patch_working_plan'" in framing
    assert "load_skill('freeform') + cadquery_lookup" not in framing


def test_mini_reference_recipe_prompt_stays_compact_and_canonical():
    prompt = (
        "A highly detailed classic 1960s Mini Cooper with body chassis, four wheels, "
        "headlights, front grille, and windows."
    )
    form_brief = (
        "Main Body Shell: GEOMETRY: Free-form surface, created by lofting or sweeping multiple "
        "profile curves. Wheels (x4): Cylinder for the tire; rim is a complex revolved solid "
        "with a patterned cut for the spokes. Front Grille: GEOMETRY: Extruded hexagonal frame "
        "with an inset mesh pattern. Headlights (x2): Extruded ovals with an inset circular "
        "light element. Windscreen: GEOMETRY: A single, curved surface, likely a sweep or loft. "
        "SPATIAL: Mounted at the front of the passenger cabin."
    )
    work = orch.build_host_recipe_work_order(prompt, form_brief)
    block = orch.format_recipe_work_order_for_prompt(work)
    task = orch.generate_task_instructions(prompt, recipe_block=block)

    assert "front_grille" in block
    assert "extruded_hexagonal_frame" not in block
    assert "mounted_passenger_cabin" not in block
    assert len(block) < 1400, block
    assert len(task) < 5000, len(task)


def test_depth_moved_to_loadable_skills():
    """Depth removed from the always-on context must be DISCOVERABLE on demand: the patterns +
    assembly skills exist and carry their depth tokens, and core.md points to them via load_skill."""
    patterns = (ROOT / "skills" / "patterns.md").read_text(encoding="utf-8")
    assembly = (ROOT / "skills" / "assembly.md").read_text(encoding="utf-8")
    for token in ("radial", "pattern", "linear"):
        assert token in patterns, f"patterns skill missing {token!r}"
    for token in ("merge_subplans", "llm_query"):
        assert token in assembly, f"assembly skill missing {token!r}"
    core = (ROOT / "skills" / "core.md").read_text(encoding="utf-8")
    assert 'load_skill("patterns")' in core, "core.md must point to the patterns skill"
    assert 'load_skill("assembly")' in core, "core.md must point to the assembly skill"
    print("PASS depth moved to loadable skills (patterns/assembly) and pointed to from core.md")


if __name__ == "__main__":
    test_role_instructions_bounded()
    test_role_instructions_still_complete()
    test_monolithic_fusion_capability_surfaced()
    test_idioms_skill_is_compact()
    test_task_instructions_are_slim_and_complete()
    test_host_recipe_plan_is_generated_for_complex_feature_prompt()
    test_recipe_contract_prompt_lists_every_enforced_feature()
    test_task_instructions_surface_visual_hard_gate_contract()
    test_task_instructions_use_exact_host_tool_calls()
    test_mini_reference_recipe_prompt_stays_compact_and_canonical()
    test_depth_moved_to_loadable_skills()
    print("\nALL context-size tests passed.")
