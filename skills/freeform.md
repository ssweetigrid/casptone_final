# SKILL: freeform planning via the CadQuery KB (loaded on demand)

Use this when no primitive can represent a shape. Do NOT guess CadQuery — look it up.

HOW TO QUERY THE KB (this is the key): it is indexed by GEOMETRIC OPERATION, not by object name.
Decompose your object into the operations/features that BUILD it, then look those up. (Searching the
object word — "spoon", "bracket" — is the wrong vocabulary; search "revolve", "sweep", "hollow
shell", "round edges" instead. Designer words like "turn"/"tube"/"rounded"/"hollow" are understood
and map to the right ops.)

1. ONE CALL — `r = await mcp_call("host_tools", "cadquery_lookup", query="<operation/feature, e.g. 'revolve a profile'>")`.
   Returns the matching ops with EXACT signatures (`r["ops"]`), runnable worked examples
   (`r["examples"]`), and the selector grammar (`r["selectors"]`) — everything to write the step.
   This NEVER comes back empty; prefer it over the steps below.
2. (Optional drill-down) `cadquery_doc(id_or_name=...)` for one op's full docstring/params, or
   `cadquery_example(id_or_query=...)` for one full example, or `cadquery_search(query=...)` /
   `cadquery_browse()` to explore. Use these only to go deeper than `cadquery_lookup` already gave you.
3. Use the EXACT signatures returned — never invent arguments. Adapt the example code; don't copy blindly.
4. Emit a `custom` step with **exactly** these parameter keys (no others, no aliases):

```python
{
    "sequence_id": N,
    "name": "...",
    "primitive_type": "custom",
    "parameters": {
        "shape_description": "plain English: what this step builds",          # str, required
        "cadquery_operations": ["Workplane.revolve", "Workplane.ellipseArc"], # list[str], required — exact ids from KB
        "code_sketch": "import cadquery as cq\nresult = cq.Workplane('XY')...",# str, required — binds `result`
        "declared_dimensions": {"outer_dia_mm": 80.0, "height_mm": 120.0}    # dict[str,float], required (can be {})
    },
    "operation": "new",    # or join / cut / intersect
    "position": [0, 0, 0],
    "rotation": [0, 0, 0],
    "rationale": "Why no primitive can represent this shape, so a freeform step is required"
}
```

**WRONG** (will be rejected by Pydantic):
```python
"parameters": {"description": "my shape"}          # wrong key name
"parameters": {"shape": "star", "arms": 5}         # invented keys
"parameters": {"shape_description": "..."}         # missing cadquery_operations, code_sketch
```

5. A `custom` step ships `needs_review` — sound + right-sized can be checked later, but "the right object" cannot be certified. Do not claim otherwise.
