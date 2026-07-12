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

# title: Centrifugal Compressor Impeller    assembly_kind: single_solid (EXACT placement from build trace)

# step 1: impeller (custom CadQuery)
def _build_s1_impeller():
    
    import cadquery as cq
    
    # 1. Hub and backplate (solid, no bore yet)
    pts = [
        (0, 0),
        (500, 0),
        (500, 20),
        (250, 50),
        (125, 80),
        (125, 150),
        (0, 150)
    ]
    hub = cq.Workplane("XZ").polyline(pts).close().revolve(360, (0,0,0), (0,1,0))
    
    # 2. Single blade
    blade_sketch = (
        cq.Workplane("XY")
        .moveTo(40, -10)
        .threePointArc((250, 200), (0, 510))
        .lineTo(-20, 510)
        .threePointArc((230, 220), (40, 10))
        .close()
    )
    blade = blade_sketch.extrude(160).translate((0,0,-5))
    
    # 3. Shroud cut
    shroud_pts = [
        (0, 150),
        (125, 150),
        (500, 50),
        (600, 50),
        (600, 200),
        (0, 200)
    ]
    shroud_cut = cq.Workplane("XZ").polyline(shroud_pts).close().revolve(360, (0,0,0), (0,1,0))
    blade = blade.cut(shroud_cut)
    
    # 4. Pattern blades
    blades = blade
    for i in range(1, 5):
        blades = blades.union(blade.rotate((0,0,0), (0,0,1), i * 72))
    
    # 5. Union hub and blades
    result = hub.union(blades)
    
    # 6. Bottom cut
    bottom_cut = cq.Workplane("XY").workplane(offset=-10).rect(1200, 1200).extrude(10)
    result = result.cut(bottom_cut)
    
    # 7. Outer cut (trims blades flush with backplate)
    outer_cut = cq.Workplane("XY").workplane(offset=-10).circle(600).circle(500).extrude(170)
    result = result.cut(outer_cut)
    
    # 8. Cut bore and keyway
    bore = cq.Workplane("XY").workplane(offset=-10).circle(50).extrude(170)
    # Make keyway very obvious: 30 wide, 30 deep, centered at Y=50
    keyway = cq.Workplane("XY").workplane(offset=-10).center(0, 50).rect(30, 30).extrude(170)
    result = result.cut(bore).cut(keyway)
    return result
s1_impeller = _build_s1_impeller()
result = s1_impeller

# the final solid is `result`
try:
    show_object(result)
except NameError:
    pass
