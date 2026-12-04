"""Shared by the headless entry points (optimize_asset.py and unwrap_asset.py)."""
import json
import os
import sys

import bpy

ADDON_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ADDON_ROOT)
import ai_asset_finisher  # noqa: E402
from ai_asset_finisher import core  # noqa: E402

# Files starting with "_" are for the app (later UV edits, the viewer); they are left out of the download package.
SOURCE_BLEND = "_source.blend"
TOPOLOGY_JSON = "_topology.json"
LOW_NAME = "asset_high_low"


def stage(name, frac):
    print(f"[STAGE] {name} {frac:.2f}", flush=True)


def start():
    stage("starting Blender", 0.02)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    ai_asset_finisher.register()


def settings(out_dir, resolution):
    s = bpy.context.scene.aaf
    s.resolution = resolution
    s.samples = 16
    s.bake_ao = True
    s.out_dir = out_dir
    s.use_gpu = True
    s.hide_high = True
    return s


def source_cleanup(s, args):
    """Apply [shade_smooth 0|1, smoothing passes, subdivision levels] from the command line, if given."""
    for key, value in zip(core.SOURCE_SETTINGS, args):
        setattr(s, key, bool(int(value)) if key == "source_shade_smooth" else int(value))


def import_high(src):
    stage("importing mesh", 0.05)
    if src.lower().endswith((".glb", ".gltf")):
        bpy.ops.import_scene.gltf(filepath=src)
    else:
        bpy.ops.wm.obj_import(filepath=src)
    meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
    if not meshes:
        raise SystemExit("no mesh found in input file")
    if len(meshes) > 1:
        bpy.ops.object.select_all(action="DESELECT")
        for o in meshes:
            o.select_set(True)
        bpy.context.view_layer.objects.active = meshes[0]
        bpy.ops.object.join()
    high = meshes[0]  # (join merges into the active object, which we set to meshes[0])
    # glTF import parents meshes under empties; detach so transforms are baked into the mesh.
    if high.parent is not None:
        mw = high.matrix_world.copy()
        high.parent = None
        high.matrix_world = mw
    bpy.context.view_layer.objects.active = high
    high.select_set(True)
    high.name = "asset_high"
    return high


def write_topology(low, out_dir):
    with open(os.path.join(out_dir, TOPOLOGY_JSON), "w", encoding="utf-8") as f:
        json.dump(core.topology(low), f, separators=(",", ":"))


def bake_and_export(s, out_dir):
    ctx = bpy.context
    stage("baking maps", 0.55)
    core.bake_textures(ctx, s)
    stage("exporting", 0.92)
    files = []
    for fmt in ("GLB", "FBX", "OBJ"):
        s.export_format = fmt
        p = core.export_asset(ctx, s)
        if p:
            files.append(os.path.basename(p))
    low = core.get_low(s)
    write_topology(low, out_dir)
    core.save_mesh_object(low, os.path.join(out_dir, SOURCE_BLEND), LOW_NAME)
    return files


def result(s, uv, files, extra=None):
    low = core.get_low(s)
    data = {
        "tris": core.count_tris(low),
        "faces": len(low.data.polygons),
        "quads": sum(1 for p in low.data.polygons if len(p.vertices) == 4),
        "uv": uv,
        "report": s.report,
        "source": {key: int(getattr(s, key)) for key in core.SOURCE_SETTINGS},
        "files": files,
        "glb": f"{low.name}.glb",
        **(extra or {}),
    }
    print("[RESULT] " + json.dumps(data), flush=True)
    stage("done", 1.0)
