# MVP presentation talk track

## What you are showing (architecture)

**RLM (fast-rlm)** proposes a GeometryPlan in a sandbox; **host** builds (CadQuery/MeshLib), grades
(verify battery), mints HMAC token. Human Approve = product PASS. Not “agent grades itself.”

## Hard boundaries (MVP scorecard — honest)

1. **Single-part performance:** first-pass rate **>80%**, mean repair iterations **&lt;2**  
2. **Latency:** single-part workflow **p50 &lt; 5 minutes**  
3. **Zero silent geometry failures:** invalid solid / collision / un-watertight → **explicit FAIL** (no token)

**Important:** The MVP log scorecard often looks **worse than real delivered capability**. Multi-part
designs (chair, helicopter, bicycle, gearbox, Mini concept) already ship with tokens + STL. Always
show **capability from exports** next to the strict MVP table.

## What ForgeCAD already does

| Boundary | Platform evidence |
|----------|-------------------|
| Zero silent geom failures | Schema → build → MeshLib verify → HMAC token. No token without host PASS. |
| Multi-part capability | attach, joints (`compile_joints`), assembly coherence, bag-of-parts FAIL |
| Human release | Review queue: STL + render + report → Approve = product PASS |
| Delivered exports | `python scripts/run_benchmark.py --from-exports` |

## How to prove it live

```bash
cd /Users/makumar/Documents/forgecad_v5
source .venv/bin/activate

# 1) Capability the platform actually ships (recommended for the team)
python scripts/run_benchmark.py --from-exports

# 2) Strict single_solid MVP scorecard (may be red on latency/first-pass — be honest)
python scripts/run_benchmark.py --from-logs
# open http://127.0.0.1:8765/benchmark

# 3) Demo UI — DIRECT mode (do not check Temporal unless badge is healthy + single stack)
python ui_server.py
# New run → Live → Review → Approve/Reject
```

## Ops rule (prevents Temporal crashes / ghost runs)

- **One** Temporal only. If both Docker `gah-temporal` and `temporal start-dev` bind **:7233**,
  durable mode is unsafe — UI falls back to **direct**.
- Prefer **direct** for demos. Temporal is optional durability, not required for the RLM loop.

## Product language (use this wording)

| Badge | Meaning |
|-------|---------|
| **Geometry OK** | Host verify PASS + valid token |
| **Needs human review** | Geometry OK but form/policy requires a human (or not yet approved) |
| **PASS (human approved)** | Human saw STL + multi-view + report and clicked Approve |
| **Geometry FAIL** | Explicit host check failed — never silent |

## Mini Cooper–class demos

Blocky but connected models must **not** be called product PASS. Show:

1. Geometry OK (if host passed)  
2. Needs human review + reasons  
3. STL download + render  
4. Approve only if you accept the form  

## Temporal

Prefer **direct mode** for the MVP demo. Temporal is durable mode — use only when health badge is **healthy** (gRPC + Web UI + worker owned by ForgeCAD).

## Do not claim

- Multi-part always under 5 minutes  
- Form critic is always right  
- Session “accepted” means form-certified (ingest now defaults needs_review)
