"""Headless entry point used by the CreativelabsStudio app (and usable by hand):

  blender -b --factory-startup --python cli/optimize_asset.py -- <in.glb> <out_dir> <target_tris> <max_tris> <resolution>
      [<shade_smooth 0|1> <smoothing_passes> <subdivision_levels>]

Imports a (textured) mesh, then runs the AI Asset Finisher pipeline: retopology under the triangle
budget, seams + UVs, bake normal/base colour/roughness/metallic/AO into the new UVs, and exports
GLB (triangles) + FBX and OBJ (quads) + PNG maps to out_dir. Prints `[STAGE] <name> <0-1>` progress
lines and a final `[RESULT] {json}` line.
"""
import os
import sys

import bpy

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402
from common import core, stage  # noqa: E402

argv = sys.argv[sys.argv.index("--") + 1:]
src, out_dir = argv[0], os.path.abspath(argv[1])
target_tris, max_tris, resolution = int(argv[2]), int(argv[3]), argv[4]
os.makedirs(out_dir, exist_ok=True)

common.start()
high = common.import_high(src)
s = common.settings(out_dir, resolution)
s.high_obj = high
s.retopo_method = "QUADRIFLOW"
s.target_tris = min(target_tris, max_tris)
s.max_tris = max_tris
common.source_cleanup(s, argv[5:8])

ctx = bpy.context
stage("retopology (quad remesh)", 0.10)
low = core.retopologize_best(ctx, s, on_stage=lambda text: stage(text, 0.25))
stage("seams and UV unwrap", 0.40)
uv = core.build_uvs(ctx, s)
files = common.bake_and_export(s, out_dir)
common.result(
    s,
    uv,
    files,
    {"detail_loss_p99_pct": round(float(low.get("aaf_loss_p99", 0.0)), 3), "preserve_sharp": bool(low.get("aaf_sharp", False))},
)
