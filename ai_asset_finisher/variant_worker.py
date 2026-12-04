"""Runs the sharp-edge remesh in its own Blender process (Quadriflow can hang forever with sharp edges on).
Started by core.retopologize_best:

  blender -b --factory-startup --python variant_worker.py -- <high.blend> <out.blend> <settings.json>
"""
import importlib
import json
import os
import sys

import bpy

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(here))
addon = importlib.import_module(os.path.basename(here))

src, out, cfg = sys.argv[sys.argv.index("--") + 1 :][:3]
bpy.ops.wm.read_factory_settings(use_empty=True)
addon.register()
core = addon.core

high = core.load_mesh_object(bpy.context, src, "aaf_variant_source")
bpy.context.view_layer.objects.active = high
s = bpy.context.scene.aaf
with open(cfg, encoding="utf-8") as f:
    for key, value in json.load(f).items():
        setattr(s, key, value)
s.high_obj = high
s.source_shade_smooth = False  # the mesh handed over is already the cleaned-up source
s.preserve_sharp = True
low = core.retopologize(bpy.context, s)
core.save_mesh_object(low, out, core.VARIANT_NAME)
print("[VARIANT] saved", flush=True)
