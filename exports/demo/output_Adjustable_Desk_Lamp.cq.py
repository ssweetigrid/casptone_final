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

# title: Adjustable Desk Lamp    assembly_kind: assembly (EXACT placement from build trace)

# step 1: Base (cylinder)  op=new
s1_Base = cq.Workplane("XY").cylinder(25, 80).translate((0.0, 0.0, 12.5))
result = s1_Base

# step 2: Lower_Arm (box)  op=new
s2_Lower_Arm = cq.Workplane("XY").box(15, 15, 250).rotate((0,0,0),(0, 1, 0),30.0).translate((-0.0, -0.0, 137.003175))
result = result.union(s2_Lower_Arm)  # part 'Lower_Arm': exact resolved placement (from build trace)

# step 3: Upper_Arm (box)  op=new
s3_Upper_Arm = cq.Workplane("XY").box(15, 15, 250).rotate((0,0,0),(0, 1, 0),-60.0).translate((-12.124585, -0.0, 297.001144))
result = result.union(s3_Upper_Arm)  # part 'Upper_Arm': exact resolved placement (from build trace)

# step 4: Shade (cone)  op=new
s4_Shade = cq.Workplane("XY").add(cq.Solid.makeCone(30/2.0, 150/2.0, 140)).rotate((0,0,0),(0, 1, 0),90.0).translate((-116.627763, 6.073771, 380.926844))
result = result.union(s4_Shade)  # part 'Shade': exact resolved placement (from build trace)

# step 5: Shade_Cavity (cone)  op=cut
s5_Shade_Cavity = cq.Workplane("XY").add(cq.Solid.makeCone(26/2.0, 146/2.0, 140)).translate((-46.627763, 6.073771, 315.826844))
result = result.union(s5_Shade_Cavity)  # part 'Shade_Cavity': exact resolved placement (from build trace)

# the final solid is `result`
try:
    show_object(result)
except NameError:
    pass
