"""
blender_job.py - Partie executee DANS Blender (mode arriere-plan).

Lance par process.py, ne pas executer directement :
    blender --background --factory-startup --python blender_job.py -- job.json

Etapes : import GLB -> UV lightmap -> bake Cycles (indirect + AO) -> nettoyage -> export GLB.
Ecrit un rapport JSON (job_result) lu ensuite par process.py.
"""
import json
import math
import os
import sys
import time
import traceback

import bpy  # noqa: I001  (bpy doit etre importe avant bmesh)
import bmesh
import numpy as np

LIGHTMAP_UV_NAME = "LightmapUV"
TEMP_PREFIX = "__MIU_TMP_"   # tout objet/donnee temporaire porte ce prefixe et est supprime avant export


def log(msg):
    print(f"[blender] {msg}", flush=True)


# --------------------------------------------------------------------------- utilitaires

def reset_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def mesh_objects():
    return [o for o in bpy.data.objects if o.type == "MESH" and not o.name.startswith(TEMP_PREFIX)]


def tri_count(obj):
    return sum(len(p.vertices) - 2 for p in obj.data.polygons)


def snapshot(objs):
    """Etat Blender apres import (pour detecter un renommage ou une perte des l'import)."""
    out = {}
    for o in bpy.data.objects:
        if o.name.startswith(TEMP_PREFIX):
            continue
        e = {
            "type": o.type,
            "parent": o.parent.name if o.parent else None,
            "matrix_world": [round(v, 6) for row in o.matrix_world for v in row],
        }
        if o.type == "MESH":
            e.update({
                "triangles": tri_count(o),
                "vertices": len(o.data.vertices),
                "uv_layers": [uv.name for uv in o.data.uv_layers],
                "materials": [s.material.name if s.material else None for s in o.material_slots],
                "dimensions": [round(v, 5) for v in o.dimensions],
            })
        out[o.name] = e
    return out


def select_only(objs, active=None):
    bpy.ops.object.mode_set(mode="OBJECT") if bpy.context.object and bpy.context.object.mode != "OBJECT" else None
    for o in bpy.context.view_layer.objects:
        o.select_set(False)
    for o in objs:
        o.select_set(True)
    bpy.context.view_layer.objects.active = active or (objs[0] if objs else None)


# --------------------------------------------------------------------------- UV

def generate_lightmap_uvs(targets, cfg):
    res = cfg["lightmap"]["resolution"]
    pad_px = cfg["uv"]["padding_px"]
    margin = pad_px / res
    info = {}
    for o in targets:
        me = o.data
        if LIGHTMAP_UV_NAME in me.uv_layers:
            raise RuntimeError(f"{o.name} possede deja un UV '{LIGHTMAP_UV_NAME}'")
        if len(me.uv_layers) >= 8:
            raise RuntimeError(f"{o.name} : 8 UV maps deja presentes, impossible d'en ajouter")
        original = [uv.name for uv in me.uv_layers]
        uv = me.uv_layers.new(name=LIGHTMAP_UV_NAME, do_init=False)
        me.uv_layers.active = uv          # les operateurs UV travaillent sur la couche active
        info[o.name] = {
            "original_uv_layers": original,
            "lightmap_uv_index": list(me.uv_layers).index(uv),
        }

    select_only(targets)
    bpy.ops.object.mode_set(mode="EDIT")   # edition multi-objets : un seul atlas partage
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.uv.smart_project(
        angle_limit=math.radians(cfg["uv"]["angle_limit_deg"]),
        island_margin=margin,
        area_weight=0.0,
        correct_aspect=True,
        scale_to_bounds=False,
    )
    bpy.ops.uv.select_all(action="SELECT")
    bpy.ops.uv.pack_islands(rotate=True, scale=True, margin_method="FRACTION", margin=margin)
    bpy.ops.object.mode_set(mode="OBJECT")

    # Correction des chevauchements : faces quasi coplanaires qui se replient l'une sur l'autre
    # (artefacts de modelisation) -> chaque face fautive recoit son propre ilot, puis on repacke tout.
    fixes = []
    for it in range(3):
        bad = find_overlapping_polygons(targets, res)
        if not bad:
            break
        fixes.append({o.name: len(p) for o, p in bad.items()})
        log(f"  chevauchement detecte (passe {it + 1}) : {fixes[-1]} -> faces separees en ilots propres")
        select_only(targets)
        bpy.ops.object.mode_set(mode="EDIT")
        for o in targets:
            sel = bad.get(o, set())
            bm = bmesh.from_edit_mesh(o.data)
            for f in bm.faces:
                f.select_set(False)
            bm.faces.ensure_lookup_table()
            for i in sel:
                bm.faces[i].select_set(True)
            bm.select_flush_mode()
            bmesh.update_edit_mesh(o.data)
        bpy.ops.uv.smart_project(angle_limit=math.radians(0.5), island_margin=margin,
                                 area_weight=0.0, correct_aspect=True, scale_to_bounds=False)
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.uv.select_all(action="SELECT")
        bpy.ops.uv.pack_islands(rotate=True, scale=True, margin_method="FRACTION", margin=margin)
        bpy.ops.object.mode_set(mode="OBJECT")
    for o in targets:
        info[o.name]["overlap_fix_passes"] = fixes

    # Les couches d'origine redeviennent actives pour l'export / le rendu (si elles existent)
    for o in targets:
        me = o.data
        if info[o.name]["original_uv_layers"]:
            me.uv_layers.active_index = 0
            for i, l in enumerate(me.uv_layers):
                l.active_render = (i == 0)
    return info


def _raster_tri(t, res):
    """Texels dont le centre est strictement a l'interieur du triangle UV t (en pixels)."""
    x0, y0 = np.floor(t.min(axis=0)).astype(int)
    x1, y1 = np.ceil(t.max(axis=0)).astype(int)
    x0, y0, x1, y1 = max(x0, 0), max(y0, 0), min(x1, res), min(y1, res)
    if x1 <= x0 or y1 <= y0:
        return None
    xs, ys = np.meshgrid(np.arange(x0, x1) + 0.5, np.arange(y0, y1) + 0.5)
    (ax, ay), (bx, by), (cx, cy) = t
    d = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
    if abs(d) < 1e-12:
        return None
    l1 = ((by - cy) * (xs - cx) + (cx - bx) * (ys - cy)) / d
    l2 = ((cy - ay) * (xs - cx) + (ax - cx) * (ys - cy)) / d
    l3 = 1 - l1 - l2
    eps = 1e-4
    return (x0, y0, x1, y1), (l1 > eps) & (l2 > eps) & (l3 > eps)


def find_overlapping_polygons(targets, res):
    owner = np.full((res, res), -1, dtype=np.int64)
    bad = {}
    for o in targets:
        me = o.data
        me.calc_loop_triangles()
        uvl = me.uv_layers[LIGHTMAP_UV_NAME].data
        uvs = np.empty(len(uvl) * 2, dtype=np.float64)
        uvl.foreach_get("uv", uvs)
        uvs = uvs.reshape(-1, 2)
        for lt in me.loop_triangles:
            r = _raster_tri(uvs[list(lt.loops)] * res, res)
            if r is None:
                continue
            (x0, y0, x1, y1), inside = r
            sub = owner[y0:y1, x0:x1]
            if np.any(inside & (sub >= 0)):
                bad.setdefault(o, set()).add(lt.polygon_index)
            sub[inside & (sub < 0)] = 1
    return bad


def uv_islands(me, uvs):
    """Identifiant d'ilot UV par polygone : deux faces sont dans le meme ilot si elles partagent
    une arete avec les memes coordonnees UV des deux cotes."""
    parent = list(range(len(me.polygons)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    edges = {}
    for p in me.polygons:
        li, vi = list(p.loop_indices), list(p.vertices)
        n = len(vi)
        for k in range(n):
            a, b = vi[k], vi[(k + 1) % n]
            ua = tuple(np.round(uvs[li[k]], 6))
            ub = tuple(np.round(uvs[li[(k + 1) % n]], 6))
            key = (min(a, b), max(a, b))
            sig = (ua, ub) if a < b else (ub, ua)
            for q, s in edges.get(key, []):
                if s == sig:
                    parent[find(p.index)] = find(q)
            edges.setdefault(key, []).append((p.index, sig))
    return [find(i) for i in range(len(me.polygons))]


def world_surface_area(objs):
    total = 0.0
    for o in objs:
        me = o.data
        me.calc_loop_triangles()
        co = np.array([(o.matrix_world @ v.co)[:] for v in me.vertices])
        tris = np.array([lt.vertices[:] for lt in me.loop_triangles])
        if len(tris):
            a, b, c = co[tris[:, 0]], co[tris[:, 1]], co[tris[:, 2]]
            total += float(np.linalg.norm(np.cross(b - a, c - a), axis=1).sum() / 2)
    return total


def check_uv_overlap(targets, res, padding_px):
    """Rasterise tous les triangles UV lightmap dans une grille res x res (centres de texels).
    - chevauchement : texel deja occupe par un autre triangle
    - marge : plus petit nombre de texels vides entre deux ilots differents"""
    owner = np.full((res, res), -1, dtype=np.int64)
    overlap = 0
    covered = 0
    out_of_range = 0
    island_base = 0
    n_islands = 0
    for o in targets:
        me = o.data
        me.calc_loop_triangles()
        uvl = me.uv_layers[LIGHTMAP_UV_NAME].data
        n = len(me.loop_triangles)
        loops = np.empty(n * 3, dtype=np.int64)
        me.loop_triangles.foreach_get("loops", loops)
        polys = np.empty(n, dtype=np.int64)
        me.loop_triangles.foreach_get("polygon_index", polys)
        uvs = np.empty(len(uvl) * 2, dtype=np.float64)
        uvl.foreach_get("uv", uvs)
        uvs = uvs.reshape(-1, 2)
        isl = uv_islands(me, uvs)
        uniq = {v: i for i, v in enumerate(sorted(set(isl)))}
        n_islands += len(uniq)
        tri_island = [island_base + uniq[isl[p]] for p in polys]
        island_base += len(uniq)
        tri_uv = uvs[loops].reshape(n, 3, 2)
        if np.any(tri_uv < -1e-6) or np.any(tri_uv > 1 + 1e-6):
            out_of_range += int(np.sum(np.any((tri_uv < -1e-6) | (tri_uv > 1 + 1e-6), axis=(1, 2))))
        for t, tri_id in zip(tri_uv * res, tri_island):
            x0, y0 = np.floor(t.min(axis=0)).astype(int)
            x1, y1 = np.ceil(t.max(axis=0)).astype(int)
            x0, y0 = max(x0, 0), max(y0, 0)
            x1, y1 = min(x1, res), min(y1, res)
            if x1 <= x0 or y1 <= y0:
                continue
            xs, ys = np.meshgrid(np.arange(x0, x1) + 0.5, np.arange(y0, y1) + 0.5)
            (ax, ay), (bx, by), (cx, cy) = t
            d = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
            if abs(d) < 1e-12:
                continue
            l1 = ((by - cy) * (xs - cx) + (cx - bx) * (ys - cy)) / d
            l2 = ((cy - ay) * (xs - cx) + (ax - cx) * (ys - cy)) / d
            l3 = 1 - l1 - l2
            eps = 1e-4   # centres de texel strictement a l'interieur
            inside = (l1 > eps) & (l2 > eps) & (l3 > eps)
            if not inside.any():
                continue
            sub = owner[y0:y1, x0:x1]
            taken = inside & (sub >= 0)
            overlap += int(taken.sum())
            sub[inside & (sub < 0)] = tri_id
            covered += int((inside & ~taken).sum())

    # Marge reelle entre ilots : plus petite distance (Chebyshev, en texels) entre deux ilots differents
    min_gap = None
    for d in range(1, padding_px + 2):
        hit = False
        for dy in range(-d, d + 1):
            for dx in range(-d, d + 1):
                if max(abs(dx), abs(dy)) != d:
                    continue
                a = owner[max(0, -dy):res - max(0, dy), max(0, -dx):res - max(0, dx)]
                b = owner[max(0, dy):res - max(0, -dy), max(0, dx):res - max(0, -dx)]
                if np.any((a >= 0) & (b >= 0) & (a != b)):
                    hit = True
                    break
            if hit:
                break
        if hit:
            min_gap = d - 1   # texels vides entre les deux ilots
            break
    return {
        "islands": n_islands,
        "texels_covered": covered,
        "coverage_ratio": round(covered / (res * res), 4),
        "overlapping_texels": overlap,
        "triangles_outside_0_1": out_of_range,
        "min_island_gap_px": min_gap if min_gap is not None else f">= {padding_px}",
        "mask": owner >= 0,
    }


# --------------------------------------------------------------------------- bake

def setup_world(strength, color):
    w = bpy.data.worlds.new(TEMP_PREFIX + "world")
    w.use_nodes = True
    bg = w.node_tree.nodes["Background"]
    bg.inputs["Color"].default_value = (*color, 1.0)
    bg.inputs["Strength"].default_value = strength
    bpy.context.scene.world = w
    return w


def add_sun(cfg):
    s = cfg["lighting"]["sun"]
    data = bpy.data.lights.new(TEMP_PREFIX + "sun", type="SUN")
    data.energy = s["strength"]
    data.angle = math.radians(s.get("angle_deg", 0.5))
    obj = bpy.data.objects.new(TEMP_PREFIX + "sun", data)
    bpy.context.scene.collection.objects.link(obj)
    el, az = math.radians(s["elevation_deg"]), math.radians(s["azimuth_deg"])
    # Rotation : la lampe eclaire selon -Z local. Elevation au-dessus de l'horizon, azimut depuis +Y (nord Blender)
    obj.rotation_euler = (math.pi / 2 - el, 0.0, -az)
    return obj


def add_ground(cfg, targets):
    g = cfg["lighting"]["ground"]
    zmin = min((o.matrix_world @ v.co).z for o in targets for v in o.data.vertices)
    size = g["size_m"]
    me = bpy.data.meshes.new(TEMP_PREFIX + "ground")
    h = size / 2
    me.from_pydata([(-h, -h, 0), (h, -h, 0), (h, h, 0), (-h, h, 0)], [], [(0, 1, 2, 3)])
    obj = bpy.data.objects.new(TEMP_PREFIX + "ground", me)
    obj.location.z = zmin - g.get("offset_m", 0.0)
    mat = bpy.data.materials.new(TEMP_PREFIX + "ground_mat")
    mat.use_nodes = True
    mat.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (*g["albedo"], 1.0)
    me.materials.append(mat)
    bpy.context.scene.collection.objects.link(obj)
    return obj


def attach_bake_image(targets, image):
    """Ajoute un noeud Image Texture actif (non connecte) dans chaque materiau des cibles.
    Cycles ecrit le bake dans le noeud actif. Les noeuds sont retires avant l'export."""
    added = []
    for mat in {s.material for o in targets for s in o.material_slots if s.material}:
        if not mat.use_nodes:
            mat.use_nodes = True
        node = mat.node_tree.nodes.new("ShaderNodeTexImage")
        node.name = TEMP_PREFIX + "bake_target"
        node.image = image
        mat.node_tree.nodes.active = node
        added.append(mat.name)
    return added


def detach_bake_images():
    removed = 0
    for mat in bpy.data.materials:
        if mat.node_tree:
            for n in [n for n in mat.node_tree.nodes if n.name.startswith(TEMP_PREFIX)]:
                mat.node_tree.nodes.remove(n)
                removed += 1
    return removed


def run_bake(kind, pass_filter, targets, image, cfg):
    select_only(targets)
    t0 = time.time()
    kw = dict(type=kind, margin=cfg["bake"]["margin_px"], use_clear=True, target="IMAGE_TEXTURES")
    if pass_filter is not None:
        kw["pass_filter"] = pass_filter
    bpy.context.scene.render.bake.margin_type = "EXTEND"
    bpy.ops.object.bake(**kw)
    px = np.empty(image.size[0] * image.size[1] * 4, dtype=np.float32)
    image.pixels.foreach_get(px)
    dt = round(time.time() - t0, 1)
    log(f"  bake {kind} {sorted(pass_filter) if pass_filter else ''} termine en {dt} s")
    return px.reshape(image.size[1], image.size[0], 4).copy(), dt


def save_png(path, rgb, res, colorspace="Non-Color"):
    """rgb : tableau (res, res, 3) deja encode, valeurs 0..1. Ecrit un PNG 8 bits sans conversion."""
    img = bpy.data.images.new(TEMP_PREFIX + os.path.basename(path), width=res, height=res, alpha=False, float_buffer=False)
    img.colorspace_settings.name = colorspace
    rgba = np.ones((res, res, 4), dtype=np.float32)
    rgba[..., :3] = np.clip(rgb, 0.0, 1.0)
    img.pixels.foreach_set(rgba.ravel())
    img.filepath_raw = path
    img.file_format = "PNG"
    img.save()
    bpy.data.images.remove(img)


def linear_to_srgb(x):
    x = np.clip(x, 0.0, None)
    return np.where(x <= 0.0031308, 12.92 * x, 1.055 * np.power(x, 1 / 2.4) - 0.055)


def bake_lightmaps(targets, others, cfg, mask, out_dir):
    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = cfg["bake"]["samples"]
    scene.cycles.use_denoising = False
    scene.cycles.max_bounces = cfg["bake"]["max_bounces"]
    scene.cycles.diffuse_bounces = cfg["bake"]["max_bounces"]
    scene.render.threads_mode = "AUTO"

    res = cfg["lightmap"]["resolution"]
    lighting = cfg["lighting"]
    report = {"passes": {}}

    # Objets exclus : invisibles au rendu -> ni cibles, ni occultants
    hidden_state = {o.name: o.hide_render for o in others}
    for o in others:
        o.hide_render = True

    ground = add_ground(cfg, targets) if lighting["ground"]["enabled"] else None
    image = bpy.data.images.new(TEMP_PREFIX + "bake", width=res, height=res, alpha=False, float_buffer=True)
    image.colorspace_settings.name = "Non-Color"
    report["materials_with_temp_bake_node"] = attach_bake_image(targets, image)

    total = np.zeros((res, res, 3), dtype=np.float32)
    try:
        # Passe 1 : ciel (direct + indirect). Pas de soleil.
        if lighting["sky"]["enabled"]:
            setup_world(lighting["sky"]["strength"], lighting["sky"]["color"])
            px, dt = run_bake("DIFFUSE", {"DIRECT", "INDIRECT"}, targets, image, cfg)
            total += px[..., :3]
            report["passes"]["sky_direct_and_indirect"] = {"seconds": dt}

        # Passe 2 : soleil, lumiere REBONDIE uniquement (pas de soleil direct -> reste dynamique dans Three.js)
        if lighting["sun"]["enabled"]:
            setup_world(0.0, (0.0, 0.0, 0.0))
            sun = add_sun(cfg)
            px, dt = run_bake("DIFFUSE", {"INDIRECT"}, targets, image, cfg)
            total += px[..., :3]
            report["passes"]["sun_indirect_only"] = {"seconds": dt}
            light = sun.data
            bpy.data.objects.remove(sun, do_unlink=True)
            bpy.data.lights.remove(light)

        # Passe 3 : occlusion ambiante
        ao = None
        if cfg["bake"]["ambient_occlusion"]["enabled"]:
            w = setup_world(1.0, (1.0, 1.0, 1.0))
            w.light_settings.distance = cfg["bake"]["ambient_occlusion"]["distance_m"]
            px, dt = run_bake("AO", None, targets, image, cfg)
            ao = px[..., 0]
            report["passes"]["ambient_occlusion"] = {"seconds": dt}
    finally:
        removed = detach_bake_images()
        report["temp_bake_nodes_removed"] = removed
        for name, h in hidden_state.items():
            bpy.data.objects[name].hide_render = h
        if ground:
            mat = ground.data.materials[0]
            me = ground.data
            bpy.data.objects.remove(ground, do_unlink=True)
            bpy.data.meshes.remove(me)
            bpy.data.materials.remove(mat)
        bpy.data.images.remove(image)
        for w in [w for w in bpy.data.worlds if w.name.startswith(TEMP_PREFIX)]:
            bpy.data.worlds.remove(w)
        scene.world = None

    # ----- encodage : lightmap.png = eclairage indirect (irradiance diffuse, sans couleur du materiau)
    lm_cfg = cfg["lightmap"]
    if lm_cfg.get("multiply_ao_into_lightmap") and ao is not None:
        total *= ao[..., None]
    # Pixels hors de tout ilot UV : on les ignore pour le calcul d'exposition
    # (le masque est oriente comme la grille UV : ligne 0 = v bas, comme les pixels Blender)
    dilated = mask
    vals = total[dilated].max(axis=1) if dilated.any() else np.array([1.0])
    if lm_cfg["encode_max"] == "auto":
        encode_max = float(np.percentile(vals, 99.5)) or 1.0
    else:
        encode_max = float(lm_cfg["encode_max"])
    encoded = linear_to_srgb(total / encode_max)
    lm_path = os.path.join(out_dir, lm_cfg["filename"])
    save_png(lm_path, encoded, res)
    report["lightmap"] = {
        "file": lm_cfg["filename"],
        "encoding": "sRGB 8 bits",
        "encode_max": round(encode_max, 6),
        "clipped_texels_ratio": round(float(np.mean(vals > encode_max)), 5),
        "linear_mean": round(float(vals.mean()), 6),
    }
    if ao is not None and cfg["bake"]["ambient_occlusion"]["save_separate_png"]:
        ao_name = cfg["bake"]["ambient_occlusion"]["filename"]
        save_png(os.path.join(out_dir, ao_name), np.repeat(ao[..., None], 3, axis=2), res)
        m = ao[mask] if mask.any() else np.array([0.0])
        report["ao"] = {"file": ao_name, "encoding": "lineaire 8 bits (canal R utilise par Three.js)",
                        "median_on_uv_texels": round(float(np.median(m)), 4),
                        "fully_occluded_ratio": round(float(np.mean(m < 0.02)), 4),
                        "note": "faces cachees (contre le sol, sous les dalles, dans les murs) = AO 0, c'est attendu"}
    return report


# --------------------------------------------------------------------------- export

def leftover_temp_data():
    left = []
    for coll in (bpy.data.objects, bpy.data.meshes, bpy.data.materials, bpy.data.images,
                 bpy.data.lights, bpy.data.worlds):
        left += [d.name for d in coll if d.name.startswith(TEMP_PREFIX)]
    for mat in bpy.data.materials:
        if mat.node_tree:
            left += [f"{mat.name}/{n.name}" for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"]
    return left


def export_glb(path, cfg):
    e = cfg["export"]
    bpy.ops.export_scene.gltf(
        filepath=path,
        export_format="GLB",
        use_selection=False,
        export_apply=False,
        export_yup=True,
        export_texcoords=True,
        export_normals=e["export_normals"],
        export_tangents=False,
        export_materials="EXPORT",
        export_extras=True,
        export_cameras=False,
        export_lights=False,
        export_animations=False,
        export_skins=False,
        export_morph=False,
        export_draco_mesh_compression_enable=False,
    )


# --------------------------------------------------------------------------- main

def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:]
    with open(argv[0], encoding="utf-8") as fh:
        job = json.load(fh)
    cfg = job["config"]
    result = {"ok": False, "blender_version": bpy.app.version_string, "steps": {}}
    try:
        t0 = time.time()
        log(f"Blender {bpy.app.version_string}")
        reset_scene()

        log("Import du GLB ...")
        bpy.ops.import_scene.gltf(filepath=job["input_glb"], merge_vertices=False)
        result["steps"]["import"] = {"objects": snapshot(mesh_objects())}
        log(f"  {len(bpy.data.objects)} objets importes")

        missing = [n for n in job["bake_targets"] if n not in bpy.data.objects]
        if missing:
            raise RuntimeError(f"objets introuvables apres import (renommes ?) : {missing}")
        targets = [bpy.data.objects[n] for n in job["bake_targets"]]
        others = [o for o in mesh_objects() if o.name not in job["bake_targets"]]
        log(f"  {len(targets)} objets recevront la lightmap, {len(others)} exclus")

        log("Generation des UV lightmap ...")
        uv_info = generate_lightmap_uvs(targets, cfg)
        res = cfg["lightmap"]["resolution"]
        ov = check_uv_overlap(targets, res, cfg["uv"]["padding_px"])
        mask = ov.pop("mask")
        area = world_surface_area(targets)
        ov["surface_m2"] = round(area, 1)
        ov["texel_density_px_per_m"] = round(math.sqrt(ov["texels_covered"] / area), 1) if area else None
        result["steps"]["uv"] = {"per_object": uv_info, "check": ov}
        log(f"  {ov['islands']} ilots, couverture {ov['coverage_ratio'] * 100:.1f} %, texels en chevauchement : "
            f"{ov['overlapping_texels']}, densite {ov['texel_density_px_per_m']} px/m, marge mini entre ilots : {ov['min_island_gap_px']} px, "
            f"triangles hors [0,1] : {ov['triangles_outside_0_1']}")
        if ov["triangles_outside_0_1"]:
            raise RuntimeError("des UV lightmap sortent de [0,1] (marge trop grande pour cette resolution ? "
                               "reduire uv.padding_px ou augmenter lightmap.resolution)")
        if isinstance(ov["min_island_gap_px"], int) and ov["min_island_gap_px"] < 2:
            raise RuntimeError(f"ilots UV trop proches ({ov['min_island_gap_px']} px) : fuites de lumiere entre ilots")
        max_ov = cfg["uv"]["max_overlap_texels"]
        if ov["overlapping_texels"] > max_ov:
            raise RuntimeError(f"chevauchement UV : {ov['overlapping_texels']} texels (> {max_ov} autorises)")

        log(f"Bake Cycles {res}x{res}, {cfg['bake']['samples']} echantillons (CPU) ...")
        result["steps"]["bake"] = bake_lightmaps(targets, others, cfg, mask, job["output_dir"])

        left = leftover_temp_data()
        if left:
            raise RuntimeError(f"donnees temporaires restantes avant export : {left}")
        result["steps"]["pre_export_state"] = {"objects": snapshot(mesh_objects())}

        log("Export GLB ...")
        export_glb(job["output_glb"], cfg)
        result["seconds"] = round(time.time() - t0, 1)
        result["ok"] = True
        log("Termine.")
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["traceback"] = traceback.format_exc()
        log("ERREUR : " + result["error"])
    with open(job["result_json"], "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2, ensure_ascii=False)
    sys.exit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
