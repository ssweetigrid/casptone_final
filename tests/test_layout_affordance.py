"""
Layout-first affordance: tool discovery surfaces and docstrings stay truthful.
No CAD required.
"""
import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ok = 0
total = 0


def check(label, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(f"  [{'OK ' if cond else '!! '}] {label}" + (f" — {detail}" if detail and not cond else ""))


# --- skills ---
core = (ROOT / "skills" / "core.md").read_text(encoding="utf-8")
check("core defines compile_joints helper", "compile_joints" in core)
check("core defines compile_member helper", "compile_member" in core)
check("core layout-first multi-body path", "Path M" in core or "LAYOUT FIRST" in core or "compile_joints" in core)
check("core lists load_skill joints", "joints" in core)

joints = (ROOT / "skills" / "joints.md").read_text(encoding="utf-8")
check("joints skill is default multi-part", "DEFAULT" in joints or "prefer" in joints.lower())
check("joints skill not claiming swept_circle only for member",
      "host-computed" in joints.lower() or "cylinder" in joints.lower())

assembly = (ROOT / "skills" / "assembly.md").read_text(encoding="utf-8")
check("assembly skill: root owns layout", "LAYOUT" in assembly or "layout" in assembly)
check("assembly skill: children local only", "LOCAL" in assembly or "local" in assembly)

# --- host_mcp docstrings ---
sys.path.insert(0, str(ROOT / "tools"))
# Import without starting MCP server loop: read source
host_src = (ROOT / "tools" / "host_mcp.py").read_text(encoding="utf-8")
check("load_skill documents joints", "'joints'" in host_src or '"joints"' in host_src)
check("compile_member docstring not swept_circle-only lie",
      "swept_circle" not in host_src.split("def compile_member")[1].split("def compile_joints")[0]
      or "cylinder" in host_src.split("def compile_member")[1].split("def compile_joints")[0])
check("compile_joints docstring prefers multi-part layout",
      "PREFERRED" in host_src or "prefer this over" in host_src.lower())

# --- geometry_server next_action layout hint ---
gs = (ROOT / "cad_kernel" / "geometry_server.py").read_text(encoding="utf-8")
check("build_verify docstring mentions islands/vacuous",
      "island" in gs.lower() or "vacuous" in gs.lower())
check("ledger layout_hint present", "compile_joints" in gs and "LAYOUT" in gs)

# --- orchestrator task path ---
orch = (ROOT / "orchestrator.py").read_text(encoding="utf-8")
check("task instructions include compile_joints helper", "compile_joints" in orch)
check("task instructions multi-rigid-body path", "LAYOUT FIRST" in orch or "multi-rigid" in orch)

# --- live next_action function ---
sys.path.insert(0, str(ROOT / "cad_kernel"))
import geometry_server as gserv  # noqa: E402
gserv._LEDGER = {"total_attempts": 0, "plan_attempts": {}, "check_streak": {}}
na = gserv._record_and_advise("hash_test_layout", ["component_count"], verdict_pass=False)
check("next_action on component_count mentions joints/attach",
      "compile_joints" in na or "attach" in na, na[:120])

print(f"\n{ok}/{total} layout affordance checks passed", "✓" if ok == total else "✗")
sys.exit(0 if ok == total else 1)
