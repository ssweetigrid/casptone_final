# SKILL: joint-centric layout (load with `load_skill("joints")`)

**DEFAULT multi-part LAYOUT path** for any design where rigid pieces must meet in space
(furniture, vehicles, frames/trusses, shafts+wheels, peg-in-hole, mug+handle, laptop stands,
flanges, gearboxes…). Prefer this over inventing absolute Euler or baking all world coords only
inside custom `code_sketch` (custom is for local freeform shape, not layout).

CadQuery KB = *how to make a local solid*. Joints = *how parts meet*. Host owns pose math.

## Tools (host_tools MCP)
```python
async def call(server, tool, **kw):
    r = await mcp_call(server, tool, **kw)
    return json.loads(r) if isinstance(r, str) else r

# 1) validate structure (no CAD)
v = await call("host_tools", "validate_joints", parts=parts, nodes=nodes, joints=joints)

# 2) compile → GeometryPlan (host places everything)
c = await call("host_tools", "compile_joints",
               parts=parts, nodes=nodes, joints=joints,
               assembly_kind="assembly", title="...")
P = c["plan"]   # only if c["ok"]

# 3) optional one tube without a full graph
m = await call("host_tools", "compile_member",
               from_pt=[0,0,0], to_pt=[100,0,50], radius=6, name="stay")
# m["step"] is a primitives_sequence entry (host-oriented cylinder)

# 4) build + verify (geometry_kernel)
v = await call("geometry_kernel", "build_verify_render", plan=P)
# On FAIL read v["joint_reports"] — fix the NAMED joint, recompile, rebuild.
```

## Joint types (pick the minimum numbers each needs)

| type | You supply | Host does |
|------|------------|-----------|
| **flush** | `a`, `b`, `at` / `my_anchor` | attach + snap (chairs, caps, seats) |
| **member** | node `from`/`to` (or coords), `radius` | cylinder with **host-computed** pose (you never invent Euler) |
| **coaxial** | point `at`, `axis` X\|Y\|Z, `parts` | places parts on that axis |
| **point** | point `at`, `parts` | centers meet |
| **insertion** | `parts` [a,b] | allows controlled burial (or set `insertion:true` on coaxial/point) |

## Patterns by failure class (from real runs — general)

- **Floating / disconnect** → every free body needs a flush/coaxial/point chain into the main body  
- **Wheel / shaft / handle through a hole** → `coaxial` + `insertion: true` (do NOT “pull flush”)  
- **Frame tubes / trusses / stays** → `member` between nodes (never cylinder+atan2)  
- **Boolean fuse explosions** → `assembly_kind: "assembly"` + joints (default)  
- **Stacked furniture** → flush chain is enough  

## Minimal example (coaxial hub — any wheeled object)
```python
nodes = {"hub": [0, 0, 50]}
parts = {
  "axle":  {"primitive_type": "cylinder", "parameters": {"radius": 5, "height": 80},
            "local_axis": "Z", "rationale": "axle through the hub center line"},
  "wheel": {"primitive_type": "cylinder", "parameters": {"radius": 40, "height": 12},
            "local_axis": "Z", "rationale": "wheel disk on the same axle axis"},
}
joints = [{
  "name": "hub_axis", "type": "coaxial", "at": "hub", "axis": "Y",
  "parts": ["axle", "wheel"], "insertion": True,
}]
c = await call("host_tools", "compile_joints", parts=parts, nodes=nodes, joints=joints)
P = c["plan"]
```

## Minimal example (triangle frame)
```python
nodes = {"a":[0,0,0], "b":[100,0,0], "c":[50,0,80]}
joints = [
  {"name":"ab","type":"member","from":"a","to":"b","radius":5,"part":"frame"},
  {"name":"bc","type":"member","from":"b","to":"c","radius":5,"part":"frame"},
  {"name":"ca","type":"member","from":"c","to":"a","radius":5,"part":"frame"},
]
c = await call("host_tools", "compile_joints", parts={}, nodes=nodes, joints=joints,
               assembly_kind="single_solid")
```

## Loop
1. Draft parts (local dims only) + nodes + joints  
2. `validate_joints` → fix errors  
3. `compile_joints` → `P`  
4. `build_verify_render(P)`  
5. If FAIL: read **`joint_reports`** (and `pair_gaps` / `part_frames`); edit **that joint or node**; goto 3  
6. PASS → embed token → FINAL  

## Don't
- Don't invent tube orientation with `atan2` / Euler — use `member` / `compile_member`  
- Don't use CadQuery KB for world placement (KB is local freeform only)  
- Don't re-submit an identical joint graph after FAIL (forbidden thrash)  
- Don't force flush contact on intentional insertions  
