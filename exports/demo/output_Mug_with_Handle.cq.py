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

# title: Mug with Handle    assembly_kind: single_solid (EXACT placement from build trace)

# step 1: mug_body (custom CadQuery)
def _build_s1_mug_body():
    import cadquery as cq
    body = cq.Workplane('XY').circle(40).extrude(100).edges("<Z").fillet(15).faces(">Z").shell(-3)
    
    path = cq.Workplane("XZ").moveTo(38, 90).threePointArc((65, 60), (38, 30))
    handle = cq.Workplane("YZ").workplane(offset=38).center(0, 90).ellipse(8, 4).sweep(path)
    
    result = body.union(handle)
    return result
s1_mug_body = _build_s1_mug_body()
result = s1_mug_body

# the final solid is `result`
try:
    show_object(result)
except NameError:
    pass
