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

# title: Turbine Blade with Mounting Root    assembly_kind: single_solid (EXACT placement from build trace)

# step 1: mounting_rotor_hub (revolved_profile)  op=new
s1_mounting_rotor_hub = revolve_profile([[20, 0], [20, 40], [21, 43], [23, 46], [26, 48], [30, 50]], 0).translate((0.0, 0.0, -50.0))
result = s1_mounting_rotor_hub

# step 2: turbine_blade (twisted_loft)  op=join
s2_turbine_blade = twisted_loft([[-40, 0], [-20, -4], [0, -5], [20, -3], [40, 0], [20, 5], [0, 10], [-20, 8]], [[0, 0, 45, 1], [200, 0, 27.5, 0.75], [400, 0, 10, 0.5]]).translate((0.0, 0.0, -0.1))
result = result.union(s2_turbine_blade)  # exact resolved placement (from build trace)

# step 3: keep_blade_surface (twisted_loft)  op=join
s3_keep_blade_surface = twisted_loft([[-1, 0], [1, 0], [0, 1]], [[0, 0, 0, 1], [1, 0, 0, 1]]).translate((0.0, -0.5, 199.4))
result = result.union(s3_keep_blade_surface)  # exact resolved placement (from build trace)

# step 4: blade_body (twisted_loft)  op=join
s4_blade_body = twisted_loft([[-1, 0], [1, 0], [0, 1]], [[0, 0, 0, 1], [1, 0, 0, 1]]).translate((0.0, -0.5, 199.4))
result = result.union(s4_blade_body)  # exact resolved placement (from build trace)

# step 5: length_along_axi (twisted_loft)  op=join
s5_length_along_axi = twisted_loft([[-1, 0], [1, 0], [0, 1]], [[0, 0, 0, 1], [1, 0, 0, 1]]).translate((0.0, -0.5, 199.4))
result = result.union(s5_length_along_axi)  # exact resolved placement (from build trace)

# step 6: along_blade_length (twisted_loft)  op=join
s6_along_blade_length = twisted_loft([[-1, 0], [1, 0], [0, 1]], [[0, 0, 0, 1], [1, 0, 0, 1]]).translate((0.0, -0.5, 199.4))
result = result.union(s6_along_blade_length)  # exact resolved placement (from build trace)

# step 7: blade_primary_axi (twisted_loft)  op=join
s7_blade_primary_axi = twisted_loft([[-1, 0], [1, 0], [0, 1]], [[0, 0, 0, 1], [1, 0, 0, 1]]).translate((0.0, -0.5, 199.4))
result = result.union(s7_blade_primary_axi)  # exact resolved placement (from build trace)

# step 8: blade_airfoil_shape (twisted_loft)  op=join
s8_blade_airfoil_shape = twisted_loft([[-1, 0], [1, 0], [0, 1]], [[0, 0, 0, 1], [1, 0, 0, 1]]).translate((0.0, -0.5, 199.4))
result = result.union(s8_blade_airfoil_shape)  # exact resolved placement (from build trace)

# the final solid is `result`
try:
    show_object(result)
except NameError:
    pass
