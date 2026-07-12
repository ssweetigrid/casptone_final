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

# title: Centrifugal Fan Impeller    assembly_kind: single_solid (EXACT placement from build trace)

# step 1: hub_backplate (revolved_profile)  op=new
s1_hub_backplate = revolve_profile([[150, 0], [150, 10], [20, 50]], 0)
result = s1_hub_backplate

# step 2: blades (lofted_sections)  op=join
s2_blades = loft_sections([[20, -45, -2.5, -45, 2.5, -90, 2.5, -90, -2.5], [78.528, -25, 30.027, -25, 35.027, -60, 35.027, -60, 30.027], [106.066, -5, 103.566, -5, 108.566, -30, 108.566, -30, 103.566]]).rotate((0,0,0),(0, 1, 0),90.0)
for _i in range(0, 5):
    result = result.union(s2_blades.rotate((0,0,0),(0, 0, 1), _i*(360.0/5)))

# step 3: shaft_bore (cylinder)  op=cut
s3_shaft_bore = cq.Workplane("XY").cylinder(100, 15)
result = result.cut(s3_shaft_bore)

# the final solid is `result`
try:
    show_object(result)
except NameError:
    pass
