"""Re-unwrap an optimised asset along hand-edited seams (used by the app's UV editor):

  blender -b --factory-startup --python cli/unwrap_asset.py -- <high.glb> <previous_out_dir> <out_dir> <request.json> <resolution>

request.json: {"seams": [[vertex_a, vertex_b], ...], "bake": true|false}. Without "bake" only the new UV layout
is written (a quick preview); with it the maps are baked again from the high-poly and the asset is re-exported.
"""
import json
import os
import sys

import bpy

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402
from common import core, stage  # noqa: E402

src, prev_dir, out_dir, request_path, resolution = sys.argv[sys.argv.index("--") + 1 :][:5]
out_dir = os.path.abspath(out_dir)
os.makedirs(out_dir, exist_ok=True)
with open(request_path, encoding="utf-8") as f:
    request = json.load(f)

common.start()
high = common.import_high(src) if request["bake"] else None
s = common.settings(out_dir, resolution)
if high is not None:
    s.high_obj = high

stage("loading the mesh", 0.15)
low = core.load_mesh_object(bpy.context, os.path.join(prev_dir, common.SOURCE_BLEND), common.LOW_NAME)
low.name = common.LOW_NAME
low.data.name = common.LOW_NAME
s.low_obj = low
# bake from the source cleaned up the same way the mesh was optimised
for key in core.SOURCE_SETTINGS:
    if f"aaf_{key}" in low:
        value = low[f"aaf_{key}"]
        setattr(s, key, bool(value) if key == "source_shade_smooth" else int(value))
missing = core.set_seams(low, request["seams"])
if missing:
    raise SystemExit(f"{missing} seam edges do not exist on this mesh")

stage("unwrapping", 0.40)
uv = core.unwrap_from_seams(bpy.context, s)
if request["bake"]:
    files = common.bake_and_export(s, out_dir)
else:
    common.write_topology(low, out_dir)
    files = []
common.result(s, uv, files)
