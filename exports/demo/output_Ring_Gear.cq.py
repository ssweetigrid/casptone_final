# ============================================================================
# ForgeCAD — reconstructed CadQuery for the WHOLE design.
# Per-part geometry (primitives/contours/custom) is EXACT (kernel templates + your custom
# code). Relational `attach` placement is APPROXIMATED for readability — the authoritative
# build is the kernel executing the plan. Run with cadquery installed.
# ============================================================================
import cadquery as cq
import math
from cad_kernel.kernel import (swept_circle,
    _contour_revolve_profile as revolve_profile,
    _contour_loft_sections as loft_sections,
    _contour_sweep_profile as sweep_profile,
    _contour_twisted_loft as twisted_loft)

# title: Ring Gear    assembly_kind: single_solid (EXACT placement from build trace)

# step 1: ring_body (hollow_cylinder)  op=new
s1_ring_body = cq.Workplane("XY").circle(75).circle(60).extrude(25)
result = s1_ring_body

# step 2: tooth_cut (custom CadQuery)
def _build_s2_tooth_cut():
    import cadquery as cq
    pts = [(-1.5, 59.0), (-0.5, 66.0), (0.5, 66.0), (1.5, 59.0)]
    result = cq.Workplane('XY').polarArray(0, 0, 360, 100).polyline(pts).close().extrude(27.0)
    return result
s2_tooth_cut = _build_s2_tooth_cut()
result = result.cut(s2_tooth_cut)

# the final solid is `result`
try:
    show_object(result)
except NameError:
    pass
