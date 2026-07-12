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

# title: Ergonomic Gaming Mouse    assembly_kind: assembly (EXACT placement from build trace)

# step 1: main_body (custom CadQuery)
def _build_s1_main_body():
    import cadquery as cq
    # Base profile
    body = cq.Workplane("XY").ellipse(32, 62).workplane(offset=18).ellipse(34, 64).workplane(offset=40).ellipse(22, 45).translate((0, -10, 0)).loft()
    # Thumb rest on the left (negative X)
    thumb = cq.Workplane("XY").transformed(offset=(-30, -10, 0)).ellipse(15, 35).workplane(offset=10).ellipse(10, 30).translate((5, 0, 0)).loft()
    result = body.union(thumb)
    try:
        result = result.edges().fillet(5)
    except:
        pass
    # Cut out the front-top for the click panels
    cutter = cq.Workplane("XY").transformed(offset=(0, 30, 25)).box(80, 70, 40)
    result = result.cut(cutter)
    # Cut out the central channel for the scroll wheel
    channel_cutter = cq.Workplane("XY").transformed(offset=(0, 45, 25)).box(12, 40, 30)
    result = result.cut(channel_cutter)
    return result
s1_main_body = _build_s1_main_body()
result = s1_main_body

# step 2: left_click_panel (custom CadQuery)
def _build_s2_left_click_panel():
    import cadquery as cq
    body = cq.Workplane("XY").ellipse(32, 62).workplane(offset=18).ellipse(34, 64).workplane(offset=40).ellipse(22, 45).translate((0, -10, 0)).loft()
    thumb = cq.Workplane("XY").transformed(offset=(-30, -10, 0)).ellipse(15, 35).workplane(offset=10).ellipse(10, 30).translate((5, 0, 0)).loft()
    full_body = body.union(thumb)
    try:
        full_body = full_body.edges().fillet(5)
    except:
        pass
    cutter = cq.Workplane("XY").transformed(offset=(-25, 30, 25)).box(40, 70, 40)
    result = full_body.intersect(cutter)
    return result
s2_left_click_panel = _build_s2_left_click_panel()
result = result.add(s2_left_click_panel)  # operation 'new'

# step 3: right_click_panel (custom CadQuery)
def _build_s3_right_click_panel():
    import cadquery as cq
    body = cq.Workplane("XY").ellipse(32, 62).workplane(offset=18).ellipse(34, 64).workplane(offset=40).ellipse(22, 45).translate((0, -10, 0)).loft()
    thumb = cq.Workplane("XY").transformed(offset=(-30, -10, 0)).ellipse(15, 35).workplane(offset=10).ellipse(10, 30).translate((5, 0, 0)).loft()
    full_body = body.union(thumb)
    try:
        full_body = full_body.edges().fillet(5)
    except:
        pass
    cutter = cq.Workplane("XY").transformed(offset=(25, 30, 25)).box(40, 70, 40)
    result = full_body.intersect(cutter)
    return result
s3_right_click_panel = _build_s3_right_click_panel()
result = result.add(s3_right_click_panel)  # operation 'new'

# step 4: scroll_wheel (cylinder)  op=new
s4_scroll_wheel = cq.Workplane("XY").cylinder(8, 12).rotate((0,0,0),(0, 1, 0),90.0).translate((25.0, 45.0, 0.0))
result = result.add(s4_scroll_wheel)  # operation 'new'

# step 5: dpi_button_1 (filleted_box)  op=new
s5_dpi_button_1 = cq.Workplane("XY").box(6, 8, 4).fillet(1).translate((-5.104173, 25.0, 60.0))
result = result.union(s5_dpi_button_1)  # part 'dpi_button_1': exact resolved placement (from build trace)

# step 6: dpi_button_2 (filleted_box)  op=new
s6_dpi_button_2 = cq.Workplane("XY").box(6, 8, 4).fillet(1).translate((-5.104173, 15.0, 60.0))
result = result.union(s6_dpi_button_2)  # part 'dpi_button_2': exact resolved placement (from build trace)

# step 7: ventilation_slit (box)  op=cut
s7_ventilation_slit = cq.Workplane("XY").box(40, 2, 10).translate((0.0, -20.0, 40.0))
for _i in range(0, 12):
    result = result.union(s7_ventilation_slit.translate((0*_i, -4*_i, 0*_i)))

# step 8: ventilation_slit_intersecting (box)  op=cut
s8_ventilation_slit_intersecting = cq.Workplane("XY").box(2, 40, 10).rotate((0,0,0),(0, 0, 1),45.0).translate((17.67767, -38.890873, 40.0))
for _i in range(0, 5):
    result = result.union(s8_ventilation_slit_intersecting.translate((8*_i, 0*_i, 0*_i)))

# step 9: scroll_wheel_grip (cylinder)  op=cut
s9_scroll_wheel_grip = cq.Workplane("XY").cylinder(10, 0.5).rotate((0,0,0),(0, 1, 0),90.0).translate((37.0, 45.0, 0.0))
for _i in range(0, 18):
    result = result.union(s9_scroll_wheel_grip.rotate((0,0,0),(1, 0, 0), _i*(360.0/18)))

# the final solid is `result`
try:
    show_object(result)
except NameError:
    pass
