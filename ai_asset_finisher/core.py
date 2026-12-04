"""Pipeline: source cleanup -> retopology -> seams/UV -> bake high->low -> rebuild material -> export."""
import contextlib
import heapq
import itertools
import json
import math
import os
import shutil
import subprocess
import tempfile
import time

import bmesh
import bpy
from mathutils import Vector

PREFIX = "AAF"
# Quadriflow is slow on very dense meshes (photoscans are often millions of faces),
# so decimate first. The collapse pass preserves the shape well enough to remesh from.
PREDECIMATE_ABOVE = 150_000
PREDECIMATE_TO = 120_000
# Pre-subdivision multiplies the face count by about 4 per level; never build a source bigger than this.
SUBDIVIDE_LIMIT = 2_000_000
# Before smoothing, edges longer than this fraction of the object size are split (see _split_long_edges).
SMOOTH_EDGE_FRACTION = 1 / 180
SPLIT_LIMIT = 600_000
DEGENERATE_FRACTION = 0.1  # of the split length: shorter edges are collapsed before smoothing
SOURCE_SETTINGS = ("source_shade_smooth", "source_smooth_passes", "source_subdivide")


def log(msg):
    print(f"[AAF] {msg}", flush=True)


# --------------------------------------------------------------------------- helpers
def world_diag(obj):
    pts = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
    mn = Vector([min(p[i] for p in pts) for i in range(3)])
    mx = Vector([max(p[i] for p in pts) for i in range(3)])
    return max((mx - mn).length, 1e-9)


def ensure_object_mode():
    obj = bpy.context.view_layer.objects.active
    if obj is not None and obj.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")


def select_only(*objs, active=None):
    ensure_object_mode()
    for o in bpy.context.view_layer.objects:
        o.select_set(False)
    for o in objs:
        o.hide_set(False)
        o.select_set(True)
    bpy.context.view_layer.objects.active = active or objs[-1]


def get_high(context, s):
    obj = s.high_obj or context.active_object
    if obj is None or obj.type != "MESH":
        raise RuntimeError("Pick a high-poly mesh object (or make it the active object).")
    return obj


def get_low(s):
    low = s.low_obj
    if low is None or low.name not in bpy.data.objects:
        raise RuntimeError("No low-poly yet. Run 'Retopologize' first.")
    return low


# --------------------------------------------------------------------------- 0. source cleanup
# Whatever the high-poly looks like is what gets baked into the normal map: the facets of a flat-shaded import
# (AI meshes usually carry no normals), and the ripples and dents of the generated surface. These options remove
# them from a temporary copy, which both the remesher and the baker then use. The original is never modified.
def _collapse_short_edges(bm, length):
    """Merge the two ends of every edge shorter than `length`, except where that would pinch the surface into
    non-manifold geometry (the ends may share only the two corners opposite the edge)."""
    for _ in range(60):  # clusters of tiny edges take several rounds
        taken, batch = set(), []
        for e in bm.edges:
            if len(e.link_faces) != 2 or e.calc_length() >= length:
                continue
            a, b = e.verts
            if a.is_boundary and b.is_boundary:
                continue
            ring_a = {x.other_vert(a) for x in a.link_edges}
            ring_b = {x.other_vert(b) for x in b.link_edges}
            ring = ring_a | ring_b
            if len(ring) > 4 and len(ring_a & ring_b) == 2 and ring.isdisjoint(taken):  # batched collapses must not touch
                taken |= ring
                batch.append(e)
        if not batch:
            break
        bmesh.ops.collapse(bm, edges=batch, uvs=True)


def _split_long_edges(obj, length):
    """Cut long edges until the triangles are of comparable size. Decimated AI meshes are full of long slivers,
    and smoothing those turns an even surface into a string of beads. Splitting keeps shape and UVs as they are.
    Always halving the longest remaining edge keeps the new triangles well shaped."""
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bmesh.ops.triangulate(bm, faces=bm.faces[:])
    # microscopic triangles would be turned inside out by the first smoothing pass and shade as dark specks
    _collapse_short_edges(bm, length * DEGENERATE_FRACTION)
    bmesh.ops.triangulate(bm, faces=bm.faces[:])
    queue = []
    order = itertools.count()

    def offer(edge):
        size = edge.calc_length()
        if size > length:
            heapq.heappush(queue, (-size, next(order), edge))

    for e in bm.edges:
        offer(e)
    faces = len(bm.faces)
    while queue and faces < SPLIT_LIMIT:
        edge = heapq.heappop(queue)[2]
        if not edge.is_valid or edge.calc_length() <= length:
            continue
        sides = list(edge.link_faces)
        _, middle = bmesh.utils.edge_split(edge, edge.verts[0], 0.5)
        for face in sides:
            loop = next(lp for lp in face.loops if lp.vert == middle)
            bmesh.utils.face_split(face, middle, loop.link_loop_next.link_loop_next.vert)
            faces += 1
        for e in middle.link_edges:
            offer(e)
    bm.to_mesh(obj.data)
    bm.free()
    obj.data.update()


def _taubin_smooth(me, passes):
    """Volume-preserving smoothing (a shrinking step, then a slightly stronger inflating one), so ripples go
    without the object getting thinner. Vertices on open borders stay where they are."""
    import numpy as np

    n = len(me.vertices)
    co = np.empty(n * 3, np.float32)
    me.vertices.foreach_get("co", co)
    co = co.reshape(n, 3).astype(np.float64)
    ends = np.empty(len(me.edges) * 2, np.int32)
    me.edges.foreach_get("vertices", ends)
    ends = ends.reshape(-1, 2)
    corners = np.empty(len(me.loops), np.int32)
    me.loops.foreach_get("edge_index", corners)
    a, b = ends[:, 0], ends[:, 1]
    degree = np.bincount(ends.ravel(), minlength=n).astype(np.float64)
    move = degree > 0
    move[ends[np.bincount(corners, minlength=len(me.edges)) != 2].ravel()] = False
    for _ in range(passes):
        for factor in (0.5, -0.53):
            total = np.stack(
                [np.bincount(a, co[b, k], n) + np.bincount(b, co[a, k], n) for k in range(3)], axis=1
            )
            co[move] += factor * (total[move] / degree[move, None] - co[move])
    me.vertices.foreach_set("co", co.astype(np.float32).ravel())
    me.update()


def _clean_source(obj, s):
    select_only(obj)
    if obj.data.has_custom_normals:  # they describe the old surface
        bpy.ops.mesh.customdata_custom_splitnormals_clear()
    before = len(obj.data.polygons)
    # glTF splits vertices along UV seams and hard edges: weld them, or smoothing would tear the surface open
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=world_diag(obj) * max(s.weld_fraction, 1e-6))
    bm.to_mesh(obj.data)
    bm.free()
    obj.data.update()
    done = []
    if s.source_smooth_passes > 0:
        _split_long_edges(obj, world_diag(obj) * SMOOTH_EDGE_FRACTION)
        _taubin_smooth(obj.data, s.source_smooth_passes)
        done.append(f"{s.source_smooth_passes} smoothing passes")
    levels = s.source_subdivide
    while levels and len(obj.data.polygons) * 4**levels > SUBDIVIDE_LIMIT:
        levels -= 1
    if levels != s.source_subdivide:
        log(f"The mesh is already very dense: pre-subdivision limited to {levels} level(s)")
    if levels:
        select_only(obj)
        mod = obj.modifiers.new("AAF_subdivide", "SUBSURF")
        mod.subdivision_type = "CATMULL_CLARK"
        mod.levels = mod.render_levels = levels
        mod.uv_smooth = "NONE"  # the source textures must stay exactly where they were
        bpy.ops.object.modifier_apply(modifier=mod.name)
        done.append(f"subdivided x{levels}")
    if s.source_shade_smooth:
        select_only(obj)
        bpy.ops.object.shade_smooth()
        try:  # real creases stay hard, by the same angle as on the low-poly
            bpy.ops.object.shade_smooth_by_angle(angle=s.smooth_angle)
        except (RuntimeError, AttributeError):
            pass
        done.append("shade smooth")
    log(f"Source cleanup ({', '.join(done) or 'welded'}): {before:,} -> {len(obj.data.polygons):,} faces")


@contextlib.contextmanager
def prepared_source(context, s, high):
    """The mesh to remesh and bake from: `high` itself, or a cleaned-up temporary copy of it."""
    if not (s.source_shade_smooth or s.source_smooth_passes or s.source_subdivide):
        yield high
        return
    ensure_object_mode()
    deps = context.evaluated_depsgraph_get()
    mesh = bpy.data.meshes.new_from_object(high.evaluated_get(deps), preserve_all_data_layers=True, depsgraph=deps)
    source = high.copy()
    source.data = mesh
    source.name = f"{high.name}.aaf_source"
    source.modifiers.clear()  # already applied in the copied mesh
    source.constraints.clear()
    source.matrix_world = high.matrix_world.copy()
    context.scene.collection.objects.link(source)
    source.hide_set(False)
    source.hide_render = False
    was_hidden = high.hide_render
    high.hide_render = True  # it overlaps the copy and would shadow it in the ambient occlusion bake
    try:
        _clean_source(source, s)
        yield source
    finally:
        high.hide_render = was_hidden
        mesh = source.data
        bpy.data.objects.remove(source, do_unlink=True)
        if mesh.users == 0:
            bpy.data.meshes.remove(mesh)


# --------------------------------------------------------------------------- 1. retopology
def _duplicate_as_low(high, source):
    name = f"{high.name}_low"
    old = bpy.data.objects.get(name)
    if old is not None:
        mesh = old.data
        bpy.data.objects.remove(old, do_unlink=True)
        if mesh and mesh.users == 0:
            bpy.data.meshes.remove(mesh)
    low = source.copy()
    low.data = source.data.copy()
    low.name = name
    low.data.name = name
    for coll in high.users_collection:
        coll.objects.link(low)
    low.modifiers.clear()
    return low


def _clean_mesh(obj, weld_fraction, fill_sides):
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    dist = world_diag(obj) * weld_fraction
    if dist > 0:
        bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=dist)
    loose = [v for v in bm.verts if not v.link_edges]
    if loose:
        bmesh.ops.delete(bm, geom=loose, context="VERTS")
    if fill_sides > 0:
        boundary = [e for e in bm.edges if e.is_boundary]
        if boundary:
            res = bmesh.ops.holes_fill(bm, edges=boundary, sides=fill_sides)
            if res.get("faces"):
                bmesh.ops.triangulate(bm, faces=res["faces"])
    bmesh.ops.dissolve_degenerate(bm, dist=max(dist, 1e-9), edges=bm.edges)
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    bm.to_mesh(obj.data)
    bm.free()
    obj.data.update()


def count_tris(obj):
    me = obj.data
    me.calc_loop_triangles()
    return len(me.loop_triangles)


def _remove_small_islands(obj, min_fraction):
    """Delete floating fragments (scan debris, AI floaters) smaller than min_fraction of the biggest piece."""
    if min_fraction <= 0:
        return 0
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bm.faces.ensure_lookup_table()
    seen = set()
    islands = []
    for f in bm.faces:
        if f.index in seen:
            continue
        stack, comp = [f], []
        seen.add(f.index)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for e in cur.edges:
                for nb in e.link_faces:
                    if nb.index not in seen:
                        seen.add(nb.index)
                        stack.append(nb)
        islands.append(comp)
    removed = 0
    if len(islands) > 1:
        biggest = max(len(c) for c in islands)
        kill = [f for c in islands if len(c) < biggest * min_fraction for f in c]
        if kill:
            removed = len(kill)
            bmesh.ops.delete(bm, geom=kill, context="FACES")
            loose = [v for v in bm.verts if not v.link_faces]
            bmesh.ops.delete(bm, geom=loose, context="VERTS")
    bm.to_mesh(obj.data)
    bm.free()
    obj.data.update()
    return removed


def _decimate_to_tris(obj, target_tris):
    """Collapse-decimate to a triangle budget (output is triangles)."""
    n = count_tris(obj)
    if n <= target_tris:
        return
    select_only(obj)
    mod = obj.modifiers.new("AAF_decimate", "DECIMATE")
    mod.decimate_type = "COLLAPSE"
    mod.ratio = max(min(target_tris / n, 1.0), 0.0001)
    mod.use_collapse_triangulate = True
    bpy.ops.object.modifier_apply(modifier=mod.name)


def _quadriflow(obj, s, quads):
    select_only(obj)
    try:
        res = bpy.ops.object.quadriflow_remesh(
            use_mesh_symmetry=False,
            use_preserve_sharp=s.preserve_sharp,
            use_preserve_boundary=s.preserve_boundary,
            smooth_normals=True,
            mode="FACES",
            target_faces=int(max(quads, 50)),
            seed=0,
        )
    except RuntimeError as exc:
        log(f"Quadriflow raised: {exc}")
        return False
    ok = "FINISHED" in res and len(obj.data.polygons) > 0
    if not ok:
        log("Quadriflow did not produce a mesh")
    return ok


def _voxel_remesh(obj, divisions):
    select_only(obj)
    obj.data.remesh_voxel_size = world_diag(obj) / divisions
    try:
        bpy.ops.object.voxel_remesh()
    except RuntimeError as exc:
        log(f"Voxel remesh raised: {exc}")
        return False
    if len(obj.data.polygons) == 0:
        return False
    # Voxel output is stair-stepped, and Quadriflow rejects it at fine resolutions even though it is
    # manifold. A light smooth removes the staircase and makes Quadriflow accept it (the bake restores detail).
    mod = obj.modifiers.new("AAF_smooth", "SMOOTH")
    mod.factor = 0.5
    mod.iterations = 5
    bpy.ops.object.modifier_apply(modifier=mod.name)
    return True


def _quad_budget_pass(low, s, base_mesh, target_tris, cap_tris):
    """Quadriflow aims at a quad count but can overshoot; retry lower until under the cap."""
    quads = target_tris / 2.0
    for attempt in range(1, 5):
        low.data = base_mesh.copy()
        if not _quadriflow(low, s, quads):
            return False
        tris = count_tris(low)
        log(f"Quadriflow attempt {attempt}: asked {int(quads):,} quads -> {tris:,} tris")
        if tris <= cap_tris:
            return True
        quads *= (target_tris / tris) * 0.93
    return False


def quality_report(low, high_eval_obj):
    """Shape deviation of low vs high (closest-surface distance, as % of size) plus topology health."""
    from mathutils.bvhtree import BVHTree

    diag = world_diag(low)
    deps = bpy.context.evaluated_depsgraph_get()
    bvh = BVHTree.FromObject(high_eval_obj, deps)
    mw = low.matrix_world
    inv = high_eval_obj.matrix_world.inverted()
    devs = []
    for v in low.data.vertices:
        hit = bvh.find_nearest(inv @ (mw @ v.co))
        if hit and hit[0] is not None:
            devs.append(((high_eval_obj.matrix_world @ hit[0]) - (mw @ v.co)).length)
    devs.sort()
    # The other direction (original -> new) catches detail the new mesh fills in or rounds off
    # (grilles, slots, thin fins), which the low -> high distance alone never sees.
    lbvh = BVHTree.FromObject(low, deps)
    linv = mw.inverted()
    hmw = high_eval_obj.matrix_world
    hverts = high_eval_obj.data.vertices
    step = max(1, len(hverts) // 40000)
    loss = []
    for i in range(0, len(hverts), step):
        p = hmw @ hverts[i].co
        hit = lbvh.find_nearest(linv @ p)
        if hit and hit[0] is not None:
            loss.append(((mw @ hit[0]) - p).length)
    loss.sort()
    me = low.data
    quads = sum(1 for p in me.polygons if len(p.vertices) == 4)
    ngons = sum(1 for p in me.polygons if len(p.vertices) > 4)
    bm = bmesh.new()
    bm.from_mesh(me)
    nonman = sum(1 for e in bm.edges if not e.is_manifold)
    bm.free()
    return {
        "tris": count_tris(low),
        "faces": len(me.polygons),
        "quads": quads,
        "ngons": ngons,
        "non_manifold_edges": nonman,
        "mean_dev_pct": (sum(devs) / len(devs) / diag * 100) if devs else 0.0,
        "p99_dev_pct": (devs[int(len(devs) * 0.99)] / diag * 100) if devs else 0.0,
        "max_dev_pct": (devs[-1] / diag * 100) if devs else 0.0,
        "loss_mean_pct": (sum(loss) / len(loss) / diag * 100) if loss else 0.0,
        "loss_p99_pct": (loss[int(len(loss) * 0.99)] / diag * 100) if loss else 0.0,
    }


def report_text(rep):
    return (
        f"{rep['tris']:,} tris / {rep['faces']:,} faces ({rep['quads']:,} quads, {rep['ngons']} ngons); "
        f"{rep['non_manifold_edges']} non-manifold edges; "
        f"deviation mean {rep['mean_dev_pct']:.2f}% p99 {rep['p99_dev_pct']:.2f}% max {rep['max_dev_pct']:.2f}%; "
        f"detail lost mean {rep['loss_mean_pct']:.2f}% p99 {rep['loss_p99_pct']:.2f}%"
    )


def retopologize(context, s):
    high = get_high(context, s)
    with prepared_source(context, s, high) as source:
        return _retopologize(context, s, high, source)


def _retopologize(context, s, high, source):
    cap = int(s.max_tris)
    target = min(int(s.target_tris), cap)
    low = _duplicate_as_low(high, source)
    s.high_obj = high
    s.low_obj = low
    select_only(low)

    n0 = len(low.data.polygons)
    log(f"Retopology: {high.name} has {n0:,} faces; budget {target:,} tris (hard cap {cap:,})")
    _clean_mesh(low, s.weld_fraction, s.fill_holes_sides)

    if n0 > PREDECIMATE_ABOVE:
        log(f"Pre-decimating to {PREDECIMATE_TO:,} tris so the remesher stays fast")
        _decimate_to_tris(low, PREDECIMATE_TO)
        _clean_mesh(low, s.weld_fraction, s.fill_holes_sides)  # decimation can leave pinholes that break Quadriflow
    removed = _remove_small_islands(low, s.drop_island_pct / 100.0)
    if removed:
        log(f"Removed {removed:,} faces of floating debris")

    method_used = s.retopo_method
    if s.retopo_method == "QUADRIFLOW":
        base = low.data.copy()
        ok = _quad_budget_pass(low, s, base, target, cap)
        if not ok:
            log("Falling back: voxel remesh (rebuilds a watertight surface), then quad remesh again")
            method_used = "VOXEL+QUADRIFLOW"
            # Noisy scans give Quadriflow trouble at fine voxel sizes, so go from coarse to fine.
            for div in (120, 80, 200, 60):
                low.data = base.copy()
                if _voxel_remesh(low, div):
                    base2 = low.data.copy()
                    ok = _quad_budget_pass(low, s, base2, target, cap)
                    bpy.data.meshes.remove(base2)
                    if ok:
                        break
        if not ok:
            log("Falling back: decimate")
            method_used = "DECIMATE (fallback)"
            low.data = base.copy()
            _decimate_to_tris(low, target)
        if base.users == 0:
            bpy.data.meshes.remove(base)
    else:
        _decimate_to_tris(low, target)

    # last line of defence: never exceed the cap
    if count_tris(low) > cap:
        log(f"Still over cap ({count_tris(low):,}); decimating to {target:,}")
        _decimate_to_tris(low, target)
        method_used += " + cap decimate"

    # AI meshes carry vertex data we are about to rebuild; keep only the shape.
    me = low.data
    me.name = low.name
    while me.uv_layers:
        me.uv_layers.remove(me.uv_layers[0])
    if s.triangulate:
        select_only(low)
        mod = low.modifiers.new("AAF_tri", "TRIANGULATE")
        bpy.ops.object.modifier_apply(modifier=mod.name)
    select_only(low)
    bpy.ops.object.shade_smooth()
    try:
        bpy.ops.object.shade_smooth_by_angle(angle=s.smooth_angle)
    except (RuntimeError, AttributeError):
        pass

    # remembered with the mesh, so a later re-bake (the app's UV editor) cleans the source the same way
    for key in SOURCE_SETTINGS:
        low[f"aaf_{key}"] = int(getattr(s, key))

    rep = quality_report(low, source)
    s.report = report_text(rep)
    low["aaf_loss_p99"] = rep["loss_p99_pct"]
    low["aaf_non_manifold"] = rep["non_manifold_edges"]
    s.status = f"Retopology: {n0:,} -> {rep['tris']:,} tris ({method_used})"
    log(s.status)
    log(s.report)
    return low


# --------------------------------------------------------------------------- 1b. best of two remeshes
VARIANT_NAME = "aaf_variant_sharp"
_VARIANT_SETTINGS = (
    "retopo_method", "target_tris", "max_tris", "drop_island_pct", "preserve_boundary",
    "weld_fraction", "fill_holes_sides", "triangulate", "smooth_angle",
)


def save_mesh_object(obj, path, name):
    """Write only this object's geometry (no materials, modifiers or parent) to a .blend file."""
    copy = obj.copy()
    copy.data = obj.data.copy()
    copy.parent = None
    copy.matrix_world = obj.matrix_world.copy()
    copy.modifiers.clear()
    copy.constraints.clear()
    copy.data.materials.clear()
    original = obj.name
    obj.name = f"{original}.aaf_tmp"
    copy.name = name
    try:
        bpy.data.libraries.write(path, {copy}, fake_user=True)
    finally:
        mesh = copy.data
        bpy.data.objects.remove(copy, do_unlink=True)
        if mesh.users == 0:
            bpy.data.meshes.remove(mesh)
        obj.name = original


def load_mesh_object(context, path, name):
    with bpy.data.libraries.load(path) as (data_from, data_to):
        data_to.objects = [n for n in data_from.objects if n == name]
    for obj in data_to.objects:
        if obj is not None:
            obj.use_fake_user = False
            context.scene.collection.objects.link(obj)
            return obj
    raise RuntimeError(f"'{name}' was not found in {os.path.basename(path)}")


def retopologize_best(context, s, on_stage=None):
    """Two quad remeshes: free flow, and one that follows sharp creases; keep the one that loses the least of the
    original's detail (hard-surface parts like grilles and panel lines need the second). Quadriflow can hang
    forever with sharp edges on, so that variant runs in its own Blender process, in parallel, with a time limit.
    The add-on panel and the CreativelabsStudio app both use this, so they produce the same mesh."""
    if s.retopo_method != "QUADRIFLOW" or not s.try_sharp or s.preserve_sharp:
        return retopologize(context, s)
    high = get_high(context, s)
    s.high_obj = high
    with prepared_source(context, s, high) as source:
        return _best_of_two(context, s, high, source, on_stage)


def _best_of_two(context, s, high, source, on_stage):
    tmp = tempfile.mkdtemp(prefix="aaf_variant_")
    src, out, cfg = (os.path.join(tmp, n) for n in ("high.blend", "sharp.blend", "settings.json"))
    child = None
    try:
        save_mesh_object(source, src, "aaf_variant_source")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({k: getattr(s, k) for k in _VARIANT_SETTINGS}, f)
        worker = os.path.join(os.path.dirname(os.path.abspath(__file__)), "variant_worker.py")
        child = subprocess.Popen(
            [bpy.app.binary_path, "-b", "--factory-startup", "--python", worker, "--", src, out, cfg],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        t0 = time.time()
        free = _retopologize(context, s, high, source)
        free.name = "aaf_candidate_free"
        candidates = [(float(free["aaf_loss_p99"]), int(free["aaf_non_manifold"]), False, free, s.report)]
        if on_stage:
            on_stage("retopology (sharp-edge variant)")
        try:
            child.wait(timeout=max(45.0, 2.0 * (time.time() - t0)))
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            log("Sharp-edge remesh took too long; keeping the free-flow remesh")
        if child.returncode == 0 and os.path.exists(out):
            cand = load_mesh_object(context, out, VARIANT_NAME)
            rep = quality_report(cand, source)  # re-measured here, against this process's high-poly
            cand["aaf_loss_p99"] = rep["loss_p99_pct"]
            for key in SOURCE_SETTINGS:
                cand[f"aaf_{key}"] = int(getattr(s, key))
            candidates.append((rep["loss_p99_pct"], rep["non_manifold_edges"], True, cand, report_text(rep)))
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()
        shutil.rmtree(tmp, ignore_errors=True)
    candidates.sort(key=lambda c: (c[0] * (1.0 + 0.02 * c[1]), c[2]))
    loss, _non_manifold, sharp, low, report = candidates[0]
    for c in candidates[1:]:
        mesh = c[3].data
        bpy.data.objects.remove(c[3], do_unlink=True)
        if mesh.users == 0:
            bpy.data.meshes.remove(mesh)
    low.name = f"{high.name}_low"
    low.data.name = low.name
    s.low_obj, s.report = low, report
    kind = "sharp-edge" if sharp else "free-flow"
    s.status = f"Retopology: {count_tris(low):,} tris ({kind} quad remesh)"
    log(f"Kept the {kind} remesh (detail lost p99 {loss:.2f}%)")
    low["aaf_sharp"] = sharp
    select_only(low)
    return low


# --------------------------------------------------------------------------- 2. seams + UV

def _merge_small_uv_islands(obj, max_islands, cone_deg, min_area_frac=0.012):
    """Cut down the island count: merge the smallest charts into the neighbour they share the longest border
    with, as long as the merged chart is still a topological disk (Euler characteristic 1) and does not curve
    around more than `cone_deg` (so the unwrap stays low-distortion). Works on the seam flags of obj."""
    import math
    import bmesh

    me = obj.data
    bm = bmesh.new()
    bm.from_mesh(me)
    bm.faces.ensure_lookup_table()
    bm.edges.ensure_lookup_table()

    def charts():
        cid = {}
        n = 0
        for f in bm.faces:
            if f.index in cid:
                continue
            stack = [f]
            cid[f.index] = n
            while stack:
                x = stack.pop()
                for e in x.edges:
                    if e.seam:
                        continue
                    for g in e.link_faces:
                        if g.index not in cid:
                            cid[g.index] = n
                            stack.append(g)
            n += 1
        return cid, n

    cid, n = charts()
    if n <= 1:
        bm.free()
        return n, n
    start = n
    total_area = sum(f.calc_area() for f in bm.faces) or 1.0
    groups = {}
    for f in bm.faces:
        groups.setdefault(cid[f.index], set()).add(f.index)
    area = {c: sum(bm.faces[i].calc_area() for i in fs) for c, fs in groups.items()}
    stuck = set()

    def is_disk(face_ids):
        verts, edges = set(), set()
        for i in face_ids:
            f = bm.faces[i]
            verts.update(v.index for v in f.verts)
            edges.update(e.index for e in f.edges)
        return len(verts) - len(edges) + len(face_ids) == 1

    def cone_ok(face_ids):
        nrm = sum((bm.faces[i].normal * bm.faces[i].calc_area() for i in face_ids), type(bm.faces[0].normal)())
        if nrm.length < 1e-9:
            return False
        nrm.normalize()
        lim = math.cos(math.radians(cone_deg))
        return all(bm.faces[i].normal.dot(nrm) >= lim for i in face_ids if bm.faces[i].calc_area() > 1e-12)

    while True:
        live = [c for c in groups if c not in stuck]
        count = len(groups)
        small = [c for c in live if count > max_islands or area[c] < min_area_frac * total_area]
        if not small:
            break
        c = min(small, key=lambda k: area[k])
        shared = {}
        for i in groups[c]:
            for e in bm.faces[i].edges:
                if e.seam and len(e.link_faces) == 2:
                    other = [g for g in e.link_faces if cid[g.index] != c]
                    if other:
                        shared.setdefault(cid[other[0].index], []).append(e)
        merged = False
        for nb in sorted(shared, key=lambda k: -sum(e.calc_length() for e in shared[k])):
            union = groups[c] | groups[nb]
            if is_disk(union) and cone_ok(union):
                for e in shared[nb]:
                    e.seam = False
                for i in groups[c]:
                    cid[i] = nb
                groups[nb] = union
                area[nb] += area[c]
                del groups[c], area[c]
                merged = True
                break
        if not merged:
            stuck.add(c)
    for e in bm.edges:
        me.edges[e.index].use_seam = e.seam
    bm.free()
    return start, len(groups)

def build_uvs(context, s):
    low = get_low(s)
    select_only(low)
    me = low.data
    while me.uv_layers:
        me.uv_layers.remove(me.uv_layers[0])
    me.uv_layers.new(name="UVMap")

    if s.triangulate:
        mod = low.modifiers.new("AAF_tri", "TRIANGULATE")
        mod.quad_method = "BEAUTY"
        mod.keep_custom_normals = True
        bpy.ops.object.modifier_apply(modifier=mod.name)
        select_only(low)

    margin = _uv_margin(s)

    ts = context.scene.tool_settings
    prev_sync = ts.use_uv_select_sync
    ts.use_uv_select_sync = True
    try:
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.mesh.mark_seam(clear=True)
        # 1. Angle-based projection decides *where* the cuts go ...
        bpy.ops.uv.smart_project(
            angle_limit=s.uv_angle, island_margin=margin,
            area_weight=0.0, correct_aspect=True, scale_to_bounds=False,
        )
        # 2. ... we turn those island borders into real seams ...
        bpy.ops.uv.seams_from_islands(mark_seams=True, mark_sharp=False)
        # 2b. ... then merge the many tiny islands smart-project produces into their neighbours.
        bpy.ops.object.mode_set(mode="OBJECT")
        before, after = _merge_small_uv_islands(low, int(s.uv_max_islands), math.degrees(s.uv_merge_cone))
        log(f"UV islands merged: {before} -> {after}")
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="SELECT")
        # 3. ... and unwrap properly across them. Smart-project islands are flat
        # projections and stretch on curved surfaces; a real unwrap does not.
        _unwrap_and_pack(s, margin)
    finally:
        bpy.ops.object.mode_set(mode="OBJECT")
        ts.use_uv_select_sync = prev_sync

    seams = sum(1 for e in low.data.edges if e.use_seam)
    s.status = f"UV: {seams:,} seam edges, margin {margin:.4f}"
    log(s.status)
    return uv_report(low)


def _uv_margin(s):
    # Keep a gap between islands at least as wide as the bake padding.
    return max(s.uv_margin, (s.margin_px * 1.0) / float(s.resolution))


def _unwrap_and_pack(s, margin):
    """Edit mode, all faces selected: unwrap along the seams, even out texel density, pack."""
    bpy.ops.uv.select_all(action="SELECT")
    bpy.ops.uv.unwrap(method=s.unwrap_method, fill_holes=True, correct_aspect=True, margin=margin)
    bpy.ops.uv.average_islands_scale()
    bpy.ops.uv.pack_islands(rotate=True, margin=margin)


def set_seams(obj, pairs):
    """Replace all seams with the edges given as vertex-index pairs. Returns how many pairs matched no edge."""
    me = obj.data
    by_verts = {tuple(sorted(e.vertices)): e for e in me.edges}
    for e in me.edges:
        e.use_seam = False
    missing = 0
    for a, b in pairs:
        edge = by_verts.get((min(a, b), max(a, b)))
        if edge is None:
            missing += 1
        else:
            edge.use_seam = True
    return missing


def unwrap_from_seams(context, s):
    """Unwrap and pack the low-poly along the seams it already has (hand-placed or edited)."""
    low = get_low(s)
    select_only(low)
    me = low.data
    while me.uv_layers:
        me.uv_layers.remove(me.uv_layers[0])
    me.uv_layers.new(name="UVMap")
    ts = context.scene.tool_settings
    prev_sync = ts.use_uv_select_sync
    ts.use_uv_select_sync = True
    try:
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="SELECT")
        _unwrap_and_pack(s, _uv_margin(s))
    finally:
        bpy.ops.object.mode_set(mode="OBJECT")
        ts.use_uv_select_sync = prev_sync
    s.status = f"UV: unwrapped along {sum(1 for e in low.data.edges if e.use_seam):,} seam edges"
    log(s.status)
    return uv_report(low)


def topology(obj):
    """Polygons, UVs and seams as plain data, in glTF (Y-up) coordinates, so a viewer can show the real quads."""
    me = obj.data
    mw = obj.matrix_world
    verts = []
    for v in me.vertices:
        p = mw @ v.co
        verts.append([round(p.x, 5), round(p.z, 5), round(-p.y, 5)])
    uv = me.uv_layers.active.data if me.uv_layers.active else None
    uvs = []
    if uv is not None:
        for poly in me.polygons:
            uvs.append([round(c, 5) for i in poly.loop_indices for c in uv[i].uv])
    return {
        "verts": verts,
        "faces": [list(p.vertices) for p in me.polygons],
        "uvs": uvs,
        "seams": [list(e.vertices) for e in me.edges if e.use_seam],
    }


def uv_report(obj):
    """Cheap sanity numbers: how much of 0-1 space is used and whether anything left it."""
    me = obj.data
    uv = me.uv_layers.active.data
    if len(uv) == 0:
        return {"coverage": 0.0, "out_of_bounds": 0, "islands": 0}
    out = 0
    area = 0.0
    for poly in me.polygons:
        pts = [uv[i].uv for i in poly.loop_indices]
        for p in pts:
            if p.x < -1e-4 or p.x > 1 + 1e-4 or p.y < -1e-4 or p.y > 1 + 1e-4:
                out += 1
        for i in range(1, len(pts) - 1):
            a, b, c = pts[0], pts[i], pts[i + 1]
            area += abs((b.x - a.x) * (c.y - a.y) - (c.x - a.x) * (b.y - a.y)) * 0.5
    return {"coverage": area, "out_of_bounds": out, "islands": _count_islands(me)}


def _count_islands(me):
    uv = me.uv_layers.active.data
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    key = {}
    for poly in me.polygons:
        for li in poly.loop_indices:
            k = (poly.vertices[li - poly.loop_start], round(uv[li].uv.x, 5), round(uv[li].uv.y, 5))
            key[li] = k
            find(k)
    for poly in me.polygons:
        loops = list(poly.loop_indices)
        for a, b in zip(loops, loops[1:] + loops[:1]):
            find(key[a])
            parent[find(key[a])] = find(key[b])
    return len({find(k) for k in key.values()})


# --------------------------------------------------------------------------- 3. bake
def _configure_cycles(context, s):
    scene = context.scene
    scene.render.engine = "CYCLES"
    cy = scene.cycles
    cy.samples = s.samples
    cy.use_denoising = False
    cy.device = "CPU"
    if not s.use_gpu:
        return "CPU"
    try:
        prefs = context.preferences.addons["cycles"].preferences
        for dev_type in ("OPTIX", "CUDA", "HIP", "METAL", "ONEAPI"):
            try:
                prefs.compute_device_type = dev_type
            except TypeError:
                continue
            prefs.get_devices()
            devs = [d for d in prefs.devices if d.type == dev_type]
            if devs:
                for d in prefs.devices:
                    d.use = d.type == dev_type
                cy.device = "GPU"
                return f"GPU ({dev_type})"
    except Exception as exc:  # GPU setup must never block baking
        log(f"GPU setup failed, using CPU: {exc}")
    return "CPU"


def _find_principled(nt, out_node):
    if out_node is not None and out_node.inputs["Surface"].links:
        src = out_node.inputs["Surface"].links[0].from_node
        if src.bl_idname == "ShaderNodeBsdfPrincipled":
            return src
    for n in nt.nodes:
        if n.bl_idname == "ShaderNodeBsdfPrincipled":
            return n
    return None


def _output_node(nt):
    outs = [n for n in nt.nodes if n.bl_idname == "ShaderNodeOutputMaterial"]
    for n in outs:
        if n.is_active_output:
            return n
    return outs[0] if outs else None


class _EmitRewire:
    """Temporarily route one Principled input into an Emission shader so that
    Cycles' EMIT bake returns exactly that channel (Base Color, Roughness, Metallic).
    Cycles' own DIFFUSE/COLOR pass darkens metals, so this is the reliable path."""

    def __init__(self, obj, socket):
        self.obj = obj
        self.socket = socket
        self.undo = []

    def __enter__(self):
        for slot in self.obj.material_slots:
            mat = slot.material
            if mat is None or not mat.node_tree:
                continue
            nt = mat.node_tree
            out = _output_node(nt)
            if out is None:
                continue
            principled = _find_principled(nt, out)
            if principled is None:
                continue
            src = principled.inputs[self.socket]
            emit = nt.nodes.new("ShaderNodeEmission")
            if src.links:
                nt.links.new(src.links[0].from_socket, emit.inputs["Color"])
            else:
                v = src.default_value
                try:
                    emit.inputs["Color"].default_value = (v[0], v[1], v[2], 1.0)
                except TypeError:
                    emit.inputs["Color"].default_value = (v, v, v, 1.0)
            surf = out.inputs["Surface"]
            old = surf.links[0].from_socket if surf.links else None
            nt.links.new(emit.outputs["Emission"], surf)
            self.undo.append((nt, out, emit, old))
        return self

    def __exit__(self, *exc):
        for nt, out, emit, old in self.undo:
            nt.nodes.remove(emit)
            if old is not None:
                nt.links.new(old, out.inputs["Surface"])
        return False


def _ensure_high_material(high):
    """Vertex-color-only or material-less meshes get a temporary material so every
    bake path below works the same way. Returns a cleanup callable."""
    has_nodes = any(sl.material and sl.material.node_tree for sl in high.material_slots)
    if has_nodes:
        return lambda: None
    mat = bpy.data.materials.new(f"{PREFIX}_tmp_high")
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next(n for n in nt.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled")
    attrs = high.data.color_attributes
    if len(attrs):
        attr = attrs.active_color or attrs[0]
        node = nt.nodes.new("ShaderNodeVertexColor")
        node.layer_name = attr.name
        nt.links.new(node.outputs["Color"], bsdf.inputs["Base Color"])
    high.data.materials.clear()
    high.data.materials.append(mat)

    def cleanup():
        high.data.materials.clear()
        bpy.data.materials.remove(mat)

    return cleanup


def _new_image(name, size, color_space):
    old = bpy.data.images.get(name)
    if old is not None:
        bpy.data.images.remove(old)
    img = bpy.data.images.new(name, size, size, alpha=False)
    img.colorspace_settings.name = color_space
    return img


def _bake_one(context, s, high, low, mat, name, img, bake_type, socket=None, extra=None):
    nt = mat.node_tree
    node = nt.nodes.new("ShaderNodeTexImage")
    node.image = img
    node.label = name
    for n in nt.nodes:
        n.select = False
    node.select = True
    nt.nodes.active = node

    diag = world_diag(low)
    select_only(high, low, active=low)
    args = dict(
        type=bake_type,
        margin=s.margin_px,
        margin_type="EXTEND",
        use_selected_to_active=True,
        cage_extrusion=diag * s.cage_extrusion_pct / 100.0,
        max_ray_distance=diag * s.max_ray_pct / 100.0,
        use_clear=True,
        target="IMAGE_TEXTURES",
    )
    if bake_type == "NORMAL":
        args["normal_space"] = "TANGENT"
        args["normal_g"] = "POS_Y" if s.normal_convention == "OPENGL" else "NEG_Y"
    if extra:
        args.update(extra)

    log(f"Baking {name} ({bake_type})...")
    if socket is None:
        bpy.ops.object.bake(**args)
    else:
        with _EmitRewire(high, socket):
            bpy.ops.object.bake(**args)
    return node


def _bake_maps(context, s, high, low, mat, images, nodes):
    size = int(s.resolution)
    cleanup = _ensure_high_material(high)
    try:
        plan = []
        if s.bake_basecolor:
            plan.append(("basecolor", "sRGB", "EMIT", "Base Color"))
        if s.bake_roughness:
            plan.append(("roughness", "Non-Color", "EMIT", "Roughness"))
        if s.bake_metallic:
            plan.append(("metallic", "Non-Color", "EMIT", "Metallic"))
        if s.bake_ao:
            plan.append(("ao", "Non-Color", "AO", None))
        if s.bake_normal:
            plan.append(("normal", "Non-Color", "NORMAL", None))

        for key, cs, bake_type, socket in plan:
            img = _new_image(f"{low.name}_{key}", size, cs)
            nodes[key] = _bake_one(context, s, high, low, mat, f"{key}", img, bake_type, socket)
            images[key] = img
    finally:
        cleanup()


def bake_textures(context, s):
    high = get_high(context, s)
    low = get_low(s)
    if not low.data.uv_layers:
        raise RuntimeError("Low-poly has no UVs. Run 'Seams & UV' first.")
    size = int(s.resolution)
    device = _configure_cycles(context, s)
    log(f"Baking at {size}px on {device}")

    base = low.name
    mat = bpy.data.materials.new(f"{base}_mat")
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next(n for n in nt.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled")
    low.data.materials.clear()
    low.data.materials.append(mat)

    images = {}
    nodes = {}
    with prepared_source(context, s, high) as source:
        _bake_maps(context, s, source, low, mat, images, nodes)

    # --- rebuild a clean material on the optimized asset
    for key, node in nodes.items():
        if key == "basecolor":
            nt.links.new(node.outputs["Color"], bsdf.inputs["Base Color"])
        elif key == "roughness":
            nt.links.new(node.outputs["Color"], bsdf.inputs["Roughness"])
        elif key == "metallic":
            nt.links.new(node.outputs["Color"], bsdf.inputs["Metallic"])
        elif key == "normal":
            nm = nt.nodes.new("ShaderNodeNormalMap")
            nm.space = "TANGENT"
            nm.uv_map = low.data.uv_layers.active.name
            nt.links.new(node.outputs["Color"], nm.inputs["Color"])
            nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])
    _layout_nodes(nt, nodes, bsdf)

    _save_images(s, images)
    s.status = f"Baked {', '.join(images)} at {size}px"
    log(s.status)
    return images


def _layout_nodes(nt, nodes, bsdf):
    y = 300
    for node in nodes.values():
        node.location = (-700, y)
        y -= 300
    bsdf.location = (-100, 0)


def _save_images(s, images):
    out = bpy.path.abspath(s.out_dir) if s.out_dir else ""
    for key, img in images.items():
        if out:
            os.makedirs(out, exist_ok=True)
            path = os.path.join(out, f"{img.name}.png")
            img.filepath_raw = path
            img.file_format = "PNG"
            img.save()
        else:
            img.pack()


# --------------------------------------------------------------------------- 4. export + full run
def export_asset(context, s):
    if s.export_format == "NONE":
        return None
    low = get_low(s)
    out = bpy.path.abspath(s.out_dir) if s.out_dir else os.path.dirname(bpy.data.filepath)
    if not out:
        raise RuntimeError("Set a texture folder (or save the .blend) so there is somewhere to export to.")
    os.makedirs(out, exist_ok=True)
    select_only(low)
    if s.export_format == "GLB":  # glTF can only store triangles; use FBX or OBJ to keep the quads
        path = os.path.join(out, f"{low.name}.glb")
        bpy.ops.export_scene.gltf(filepath=path, export_format="GLB", use_selection=True)
    elif s.export_format == "OBJ":
        path = os.path.join(out, f"{low.name}.obj")
        bpy.ops.wm.obj_export(filepath=path, export_selected_objects=True, export_pbr_extensions=True, path_mode="STRIP")
    else:
        path = os.path.join(out, f"{low.name}.fbx")
        bpy.ops.export_scene.fbx(filepath=path, use_selection=True, path_mode="COPY", embed_textures=True)
    log(f"Exported {path}")
    return path


def run_all(context, s):
    retopologize_best(context, s)
    report = build_uvs(context, s)
    bake_textures(context, s)
    path = export_asset(context, s)
    high, low = get_high(context, s), get_low(s)
    if s.hide_high:
        high.hide_set(True)
    select_only(low)
    s.status = f"Done: {len(low.data.polygons):,} faces" + (f", exported {os.path.basename(path)}" if path else "")
    return report
