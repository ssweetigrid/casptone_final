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

# title: Wall-Mounted Phone Holder    assembly_kind: single_solid (EXACT placement from build trace)

# step 1: back_plate (custom CadQuery)
def _build_s1_back_plate():
    result = cq.Workplane('XY').box(80, 100, 5).faces('>Z').workplane().pushPoints([(0, 35), (0, -35)]).cskHole(5, 9, 82, depth=5)
    return result
s1_back_plate = _build_s1_back_plate()
result = s1_back_plate

# step 2: support_bracket (custom CadQuery)
def _build_s2_support_bracket():
    result = cq.Workplane('YZ').moveTo(25, 0).lineTo(-25, 0).lineTo(-25, 86.6).close().extrude(40, both=True)
    return result
s2_support_bracket = _build_s2_support_bracket()
s2_support_bracket = s2_support_bracket.translate((0.0, -0.0, 2.4))
result = result.union(s2_support_bracket)  # exact resolved placement (from build trace)

# step 3: phone_ledge (box)  op=join
s3_phone_ledge = cq.Workplane("XY").box(80, 5, 20).translate((-0.0, -27.429289, 98.929289))
result = result.union(s3_phone_ledge)  # exact resolved placement (from build trace)

# step 4: retaining_lip (box)  op=join
s4_retaining_lip = cq.Workplane("XY").box(80, 5, 5).translate((-0.0, -22.5, 106.358579))
result = result.union(s4_retaining_lip)  # exact resolved placement (from build trace)

# the final solid is `result`
try:
    show_object(result)
except NameError:
    pass
