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

# title: Flange with Lofted Transition and Neck    assembly_kind: single_solid (EXACT placement from build trace)

# step 1: Base Flange (box)  op=new
s1_Base_Flange = cq.Workplane("XY").box(70, 50, 3).translate((0.0, 0.0, 1.5))
result = s1_Base_Flange

# step 2: Transition Body (custom CadQuery)
def _build_s2_Transition_Body():
    result = cq.Workplane('XY').rect(60, 40).workplane(offset=50).circle(15).loft(combine=True)
    return result
s2_Transition_Body = _build_s2_Transition_Body()
s2_Transition_Body = s2_Transition_Body.translate((0.0, 0.0, 2.9))
result = result.union(s2_Transition_Body)  # exact resolved placement (from build trace)

# step 3: Cylindrical Neck (cylinder)  op=join
s3_Cylindrical_Neck = cq.Workplane("XY").cylinder(10, 15).translate((0.0, 0.0, 57.8))
result = result.union(s3_Cylindrical_Neck)  # exact resolved placement (from build trace)

# the final solid is `result`
try:
    show_object(result)
except NameError:
    pass
