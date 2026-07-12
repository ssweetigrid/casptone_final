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

# title: Office Chair    assembly_kind: assembly (EXACT placement from build trace)

# step 1: Base Hub (cylinder)  op=new
s1_Base_Hub = cq.Workplane("XY").cylinder(60, 40).translate((0.0, 0.0, 50.0))
result = s1_Base_Hub

# step 2: Base Leg (box)  op=join
s2_Base_Leg = cq.Workplane("XY").box(40, 280, 40).translate((-0.0, -179.9, 50.0))
for _i in range(0, 5):
    result = result.union(s2_Base_Leg.rotate((0,0,0),(0, 0, 1), _i*(360.0/5)))

# step 3: Caster (cylinder)  op=join
s3_Caster = cq.Workplane("XY").cylinder(20, 20).translate((0.0, -329.829289, 30.070711))
for _i in range(0, 5):
    result = result.union(s3_Caster.rotate((0,0,0),(0, 0, 1), _i*(360.0/5)))

# step 4: Central Column (cylinder)  op=new
s4_Central_Column = cq.Workplane("XY").cylinder(350, 25).translate((0.0, 0.0, 255.0))
result = result.union(s4_Central_Column)  # part 'Central Column': exact resolved placement (from build trace)

# step 5: Seat Mechanism (box)  op=new
s5_Seat_Mechanism = cq.Workplane("XY").box(150, 150, 50).translate((0.0, 0.0, 455.0))
result = result.union(s5_Seat_Mechanism)  # part 'Seat Mechanism': exact resolved placement (from build trace)

# step 6: Seat Cushion (filleted_box)  op=join
s6_Seat_Cushion = cq.Workplane("XY").box(500, 500, 60).fillet(10).translate((-0.0, -0.0, 509.9))
result = result.union(s6_Seat_Cushion)  # part 'Seat Cushion': exact resolved placement (from build trace)

# step 7: Backrest Spine (box)  op=new
s7_Backrest_Spine = cq.Workplane("XY").box(80, 40, 250).translate((0.0, 270.0, 634.9))
result = result.union(s7_Backrest_Spine)  # part 'Backrest Spine': exact resolved placement (from build trace)

# step 8: Backrest Frame (filleted_box)  op=join
s8_Backrest_Frame = cq.Workplane("XY").box(450, 20, 550).fillet(5).translate((0.0, 299.929289, 1034.829289))
result = result.union(s8_Backrest_Frame)  # part 'Backrest Frame': exact resolved placement (from build trace)

# step 9: Armrest Post Left (box)  op=new
s9_Armrest_Post_Left = cq.Workplane("XY").box(30, 30, 200).translate((-265.0, -0.0, 559.9))
result = result.union(s9_Armrest_Post_Left)  # part 'Armrest Post Left': exact resolved placement (from build trace)

# step 10: Armrest Pad Left (filleted_box)  op=join
s10_Armrest_Pad_Left = cq.Workplane("XY").box(50, 250, 30).fillet(5).translate((-280.0, 0.0, 674.8))
result = result.union(s10_Armrest_Pad_Left)  # part 'Armrest Pad Left': exact resolved placement (from build trace)

# step 11: Armrest Post Right (box)  op=new
s11_Armrest_Post_Right = cq.Workplane("XY").box(30, 30, 200).translate((265.0, -0.0, 559.9))
result = result.union(s11_Armrest_Post_Right)  # part 'Armrest Post Right': exact resolved placement (from build trace)

# step 12: Armrest Pad Right (filleted_box)  op=join
s12_Armrest_Pad_Right = cq.Workplane("XY").box(50, 250, 30).fillet(5).translate((280.0, 0.0, 674.8))
result = result.union(s12_Armrest_Pad_Right)  # part 'Armrest Pad Right': exact resolved placement (from build trace)

# step 13: Headrest (filleted_box)  op=join
s13_Headrest = cq.Workplane("XY").box(250, 40, 150).fillet(10).translate((-0.0, 299.929289, 1384.729289))
result = result.union(s13_Headrest)  # part 'Headrest': exact resolved placement (from build trace)

# the final solid is `result`
try:
    show_object(result)
except NameError:
    pass
