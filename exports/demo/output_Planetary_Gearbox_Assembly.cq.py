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

# title: Planetary Gearbox Assembly    assembly_kind: assembly (EXACT placement from build trace)

# step 1: Sun_Gear_Blank (cylinder)  op=new
s1_Sun_Gear_Blank = cq.Workplane("XY").cylinder(50, 40)
result = s1_Sun_Gear_Blank

# step 2: Sun_Gear_Bore (cylinder)  op=cut
s2_Sun_Gear_Bore = cq.Workplane("XY").cylinder(50, 10)
result = result.cut(s2_Sun_Gear_Bore)

# step 3: Sun_Gear_Tooth_Cut (cylinder)  op=cut
s3_Sun_Gear_Tooth_Cut = cq.Workplane("XY").cylinder(50, 4).translate((40.0, 0.0, 0.0))
for _i in range(0, 20):
    result = result.union(s3_Sun_Gear_Tooth_Cut.rotate((0,0,0),(0, 0, 1), _i*(360.0/20)))

# step 4: Ring_Gear_Blank (hollow_cylinder)  op=new
s4_Ring_Gear_Blank = cq.Workplane("XY").circle(150).circle(120).extrude(50)
result = result.add(s4_Ring_Gear_Blank)  # operation 'new'

# step 5: Ring_Gear_Tooth_Cut (cylinder)  op=cut
s5_Ring_Gear_Tooth_Cut = cq.Workplane("XY").cylinder(50, 4).translate((120.0, 0.0, 0.0))
for _i in range(0, 60):
    result = result.union(s5_Ring_Gear_Tooth_Cut.rotate((0,0,0),(0, 0, 1), _i*(360.0/60)))

# step 6: Planet_Gear_1_Blank (cylinder)  op=new
s6_Planet_Gear_1_Blank = cq.Workplane("XY").cylinder(45, 40).translate((80.0, 0.0, 0.0))
result = result.add(s6_Planet_Gear_1_Blank)  # operation 'new'

# step 7: Planet_Gear_1_Bore (cylinder)  op=cut
s7_Planet_Gear_1_Bore = cq.Workplane("XY").cylinder(45, 10).translate((80.0, 0.0, 0.0))
result = result.cut(s7_Planet_Gear_1_Bore)

# step 8: Planet_Gear_1_Tooth_Cut (cylinder)  op=cut
s8_Planet_Gear_1_Tooth_Cut = cq.Workplane("XY").cylinder(45, 4).translate((120.0, 0.0, 0.0))
for _i in range(0, 20):
    result = result.union(s8_Planet_Gear_1_Tooth_Cut.rotate((0,0,0),(0, 0, 1), _i*(360.0/20)))

# step 9: Planet_Gear_2_Blank (cylinder)  op=new
s9_Planet_Gear_2_Blank = cq.Workplane("XY").cylinder(45, 40).translate((-40.0, 69.282, 0.0))
result = result.add(s9_Planet_Gear_2_Blank)  # operation 'new'

# step 10: Planet_Gear_2_Bore (cylinder)  op=cut
s10_Planet_Gear_2_Bore = cq.Workplane("XY").cylinder(45, 10).translate((-40.0, 69.282, 0.0))
result = result.cut(s10_Planet_Gear_2_Bore)

# step 11: Planet_Gear_2_Tooth_Cut (cylinder)  op=cut
s11_Planet_Gear_2_Tooth_Cut = cq.Workplane("XY").cylinder(45, 4).translate((0.0, 69.282, 0.0))
for _i in range(0, 20):
    result = result.union(s11_Planet_Gear_2_Tooth_Cut.rotate((0,0,0),(0, 0, 1), _i*(360.0/20)))

# step 12: Planet_Gear_3_Blank (cylinder)  op=new
s12_Planet_Gear_3_Blank = cq.Workplane("XY").cylinder(45, 40).translate((-40.0, -69.282, 0.0))
result = result.add(s12_Planet_Gear_3_Blank)  # operation 'new'

# step 13: Planet_Gear_3_Bore (cylinder)  op=cut
s13_Planet_Gear_3_Bore = cq.Workplane("XY").cylinder(45, 10).translate((-40.0, -69.282, 0.0))
result = result.cut(s13_Planet_Gear_3_Bore)

# step 14: Planet_Gear_3_Tooth_Cut (cylinder)  op=cut
s14_Planet_Gear_3_Tooth_Cut = cq.Workplane("XY").cylinder(45, 4).translate((0.0, -69.282, 0.0))
for _i in range(0, 20):
    result = result.union(s14_Planet_Gear_3_Tooth_Cut.rotate((0,0,0),(0, 0, 1), _i*(360.0/20)))

# step 15: Carrier_Plate_Blank (cylinder)  op=new
s15_Carrier_Plate_Blank = cq.Workplane("XY").cylinder(20, 100).translate((0.0, 0.0, 35.0))
result = result.add(s15_Carrier_Plate_Blank)  # operation 'new'

# step 16: Carrier_Plate_Center_Bore (cylinder)  op=cut
s16_Carrier_Plate_Center_Bore = cq.Workplane("XY").cylinder(20, 15).translate((0.0, 0.0, 35.0))
result = result.cut(s16_Carrier_Plate_Center_Bore)

# step 17: Carrier_Plate_Axle_Bores (cylinder)  op=cut
s17_Carrier_Plate_Axle_Bores = cq.Workplane("XY").cylinder(20, 10).translate((80.0, 0.0, 35.0))
for _i in range(0, 3):
    result = result.union(s17_Carrier_Plate_Axle_Bores.rotate((0,0,0),(0, 0, 1), _i*(360.0/3)))

# the final solid is `result`
try:
    show_object(result)
except NameError:
    pass
