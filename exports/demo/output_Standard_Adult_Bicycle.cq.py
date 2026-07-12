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

# title: Standard Adult Bicycle    assembly_kind: assembly (EXACT placement from build trace)

# step 1: bottom_bracket (cylinder)  op=new
s1_bottom_bracket = cq.Workplane("XY").cylinder(68, 25).rotate((0,0,0),(1, 0, 0),90.0).translate((0.0, -300.0, 0.0))
result = s1_bottom_bracket

# step 2: seat_tube (cylinder)  op=join
s2_seat_tube = cq.Workplane("XY").cylinder(517.2926703662542, 15).rotate((0,0,0),(0, 1, 0),-15.154068).translate((-203.904071, 0.0, 504.230235))
result = result.union(s2_seat_tube)

# step 3: down_tube (cylinder)  op=join
s3_down_tube = cq.Workplane("XY").cylinder(630.5735008989499, 18).rotate((0,0,0),(0, 1, 0),58.392498).translate((528.028156, 0.0, 19.653653))
result = result.union(s3_down_tube)

# step 4: top_tube (cylinder)  op=join
s4_top_tube = cq.Workplane("XY").cylinder(630, 15).rotate((0,0,0),(0, 1, 0),90.0).translate((780.0, 0.0, -175.0))
result = result.union(s4_top_tube)

# step 5: head_tube (cylinder)  op=join
s5_head_tube = cq.Workplane("XY").cylinder(204.92422502470643, 20).rotate((0,0,0),(0, 1, 0),-14.036243).translate((315.296313, 0.0, 800.367563))
result = result.union(s5_head_tube)

# step 6: chainstay_L (cylinder)  op=join
s6_chainstay_L = cq.Workplane("XY").cylinder(474.53272709454046, 10).rotate((0,0,0),(1, 0, 0),5.048701).rotate((0,0,0),(0, 1, 0),-83.659808).translate((-344.856818, -48.523206, -188.067204))
result = result.union(s6_chainstay_L)

# step 7: chainstay_R (cylinder)  op=join
s7_chainstay_R = cq.Workplane("XY").cylinder(474.53272709454046, 10).rotate((0,0,0),(1, 0, 0),-5.048701).rotate((0,0,0),(0, 1, 0),-83.659808).translate((-344.856818, 48.523206, -188.067204))
result = result.union(s7_chainstay_R)

# step 8: seatstay_L (cylinder)  op=join
s8_seatstay_L = cq.Workplane("XY").cylinder(557.4941860150675, 10).rotate((0,0,0),(1, 0, 0),4.267864).rotate((0,0,0),(0, 1, 0),-143.343892).translate((-102.839514, -61.991507, -623.943978))
result = result.union(s8_seatstay_L)

# step 9: seatstay_R (cylinder)  op=join
s9_seatstay_R = cq.Workplane("XY").cylinder(557.4941860150675, 10).rotate((0,0,0),(1, 0, 0),-4.267864).rotate((0,0,0),(0, 1, 0),-143.343892).translate((-102.839514, 61.991507, -623.943978))
result = result.union(s9_seatstay_R)

# step 10: rear_dropout (cylinder)  op=join
s10_rear_dropout = cq.Workplane("XY").cylinder(100, 15).rotate((0,0,0),(1, 0, 0),90.0).translate((-450.0, -350.0, 0.0))
result = result.union(s10_rear_dropout)

# step 11: fork_leg_L (cylinder)  op=join
s11_fork_leg_L = cq.Workplane("XY").cylinder(304.42925306655786, 12).rotate((0,0,0),(1, 0, 0),8.084449).rotate((0,0,0),(0, 1, 0),163.495639).translate((-401.312449, -88.008005, -616.788383))
result = result.union(s11_fork_leg_L)

# step 12: fork_leg_R (cylinder)  op=join
s12_fork_leg_R = cq.Workplane("XY").cylinder(304.42925306655786, 12).rotate((0,0,0),(1, 0, 0),-8.084449).rotate((0,0,0),(0, 1, 0),163.495639).translate((-401.312449, 88.008005, -616.788383))
result = result.union(s12_fork_leg_R)

# step 13: front_dropout (cylinder)  op=join
s13_front_dropout = cq.Workplane("XY").cylinder(100, 15).rotate((0,0,0),(1, 0, 0),90.0).translate((600.0, -350.0, 0.0))
result = result.union(s13_front_dropout)

# step 14: rear_tire (torus)  op=join
s14_rear_tire = cq.Workplane("XY").add(cq.Solid.makeTorus(330, 20)).rotate((0,0,0),(1, 0, 0),90.0).translate((-450.0, -350.0, 0.0))
result = result.union(s14_rear_tire)

# step 15: rear_spokes (cylinder)  op=join
s15_rear_spokes = cq.Workplane("XY").cylinder(5, 330).rotate((0,0,0),(1, 0, 0),90.0).translate((-450.0, -350.0, 0.0))
result = result.union(s15_rear_spokes)

# step 16: front_tire (torus)  op=join
s16_front_tire = cq.Workplane("XY").add(cq.Solid.makeTorus(330, 20)).rotate((0,0,0),(1, 0, 0),90.0).translate((600.0, -350.0, 0.0))
result = result.union(s16_front_tire)

# step 17: front_spokes (cylinder)  op=join
s17_front_spokes = cq.Workplane("XY").cylinder(5, 330).rotate((0,0,0),(1, 0, 0),90.0).translate((600.0, -350.0, 0.0))
result = result.union(s17_front_spokes)

# step 18: seat_post (cylinder)  op=join
s18_seat_post = cq.Workplane("XY").cylinder(172.97058540778355, 12).rotate((0,0,0),(0, 1, 0),-11.309932).translate((-309.863494, 0.0, 809.959638))
result = result.union(s18_seat_post)

# step 19: saddle (box)  op=join
s19_saddle = cq.Workplane("XY").box(250, 150, 30).translate((-160.0, 0.0, 930.0))
result = result.union(s19_saddle)

# step 20: stem (cylinder)  op=join
s20_stem = cq.Workplane("XY").cylinder(124.4030650891055, 15).rotate((0,0,0),(0, 1, 0),16.699244).translate((712.622756, 0.0, 652.758613))
result = result.union(s20_stem)

# step 21: handlebar_bar (cylinder)  op=join
s21_handlebar_bar = cq.Workplane("XY").cylinder(600, 12).rotate((0,0,0),(1, 0, 0),90.0).translate((510.0, -880.0, 0.0))
result = result.union(s21_handlebar_bar)

# step 22: chainring (cylinder)  op=join
s22_chainring = cq.Workplane("XY").cylinder(10, 80).rotate((0,0,0),(1, 0, 0),90.0).translate((0.0, -300.0, 30.0))
result = result.union(s22_chainring)

# step 23: crank_L (box)  op=join
s23_crank_L = cq.Workplane("XY").box(20, 10, 170).translate((0.0, -40.0, 215.0))
result = result.union(s23_crank_L)

# step 24: crank_R (box)  op=join
s24_crank_R = cq.Workplane("XY").box(20, 10, 170).translate((0.0, 40.0, 385.0))
result = result.union(s24_crank_R)

# step 25: pedal_L (box)  op=join
s25_pedal_L = cq.Workplane("XY").box(80, 100, 20).translate((0.0, -90.0, 130.0))
result = result.union(s25_pedal_L)

# step 26: pedal_R (box)  op=join
s26_pedal_R = cq.Workplane("XY").box(80, 100, 20).translate((0.0, 90.0, 470.0))
result = result.union(s26_pedal_R)

# the final solid is `result`
try:
    show_object(result)
except NameError:
    pass
