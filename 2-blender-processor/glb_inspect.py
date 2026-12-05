"""
glb_inspect.py - Lecture d'un fichier GLB en Python pur (bibliotheque standard uniquement).

Volontairement independant de Blender : la validation compare l'original et le
resultat avec un lecteur qui n'est PAS l'outil qui a fait la transformation.

Usage autonome :
    python glb_inspect.py fichier.glb            -> resume JSON sur la sortie standard
"""
import hashlib
import json
import math
import struct
import sys
from array import array

COMPONENT = {  # componentType -> (code array, taille, max pour "normalized")
    5120: ("b", 1, 127.0),
    5121: ("B", 1, 255.0),
    5122: ("h", 2, 32767.0),
    5123: ("H", 2, 65535.0),
    5125: ("I", 4, 4294967295.0),
    5126: ("f", 4, None),
}
NCOMP = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT2": 4, "MAT3": 9, "MAT4": 16}

GEOM_DECIMALS = 4  # 0,1 mm : arrondi utilise pour comparer la geometrie


class GLBError(Exception):
    pass


# --------------------------------------------------------------------------- lecture

def read_glb(path):
    with open(path, "rb") as fh:
        data = fh.read()
    if len(data) < 20:
        raise GLBError("fichier trop petit pour etre un GLB")
    magic, version, length = struct.unpack_from("<III", data, 0)
    if magic != 0x46546C67:
        raise GLBError("signature 'glTF' absente : ce n'est pas un GLB binaire")
    if version != 2:
        raise GLBError(f"version glTF {version} non supportee (2 attendue)")
    if length != len(data):
        raise GLBError(f"longueur declaree {length} != taille reelle {len(data)} (fichier tronque ?)")
    offset, gltf, binchunk = 12, None, b""
    while offset < len(data):
        clen, ctype = struct.unpack_from("<II", data, offset)
        chunk = data[offset + 8: offset + 8 + clen]
        if ctype == 0x4E4F534A:
            gltf = json.loads(chunk.decode("utf-8"))
        elif ctype == 0x004E4942:
            binchunk = chunk
        offset += 8 + clen
    if gltf is None:
        raise GLBError("chunk JSON absent")
    return gltf, binchunk


def read_accessor(gltf, binchunk, idx):
    acc = gltf["accessors"][idx]
    if "sparse" in acc:
        raise GLBError(f"accessor {idx} : 'sparse' non supporte par ce prototype")
    code, csize, norm_max = COMPONENT[acc["componentType"]]
    n = NCOMP[acc["type"]]
    count = acc["count"]
    if "bufferView" not in acc:
        return [tuple([0.0] * n) for _ in range(count)]
    bv = gltf["bufferViews"][acc["bufferView"]]
    if bv.get("buffer", 0) != 0 or "uri" in gltf["buffers"][bv.get("buffer", 0)]:
        raise GLBError("buffers externes non supportes (GLB autonome attendu)")
    if "extensions" in bv:
        raise GLBError(f"bufferView compresse ({list(bv['extensions'])}) non supporte")
    base = bv.get("byteOffset", 0) + acc.get("byteOffset", 0)
    elem = csize * n
    stride = bv.get("byteStride", 0) or elem
    out = []
    if stride == elem:
        arr = array(code)
        arr.frombytes(binchunk[base: base + elem * count])
        if sys.byteorder != "little":
            arr.byteswap()
        vals = list(arr)
        out = [tuple(vals[i * n:(i + 1) * n]) for i in range(count)]
    else:
        for i in range(count):
            arr = array(code)
            s = base + i * stride
            arr.frombytes(binchunk[s: s + elem])
            if sys.byteorder != "little":
                arr.byteswap()
            out.append(tuple(arr))
    if acc.get("normalized") and norm_max:
        out = [tuple(max(v / norm_max, -1.0) for v in t) for t in out]
    return out


# --------------------------------------------------------------------------- matrices

def mat_identity():
    return [1.0 if i % 5 == 0 else 0.0 for i in range(16)]


def mat_mul(a, b):  # colonne-majeur (convention glTF)
    r = [0.0] * 16
    for c in range(4):
        for row in range(4):
            r[c * 4 + row] = sum(a[k * 4 + row] * b[c * 4 + k] for k in range(4))
    return r


def node_local_matrix(node):
    if "matrix" in node:
        return [float(v) for v in node["matrix"]]
    t = node.get("translation", [0.0, 0.0, 0.0])
    x, y, z, w = node.get("rotation", [0.0, 0.0, 0.0, 1.0])
    s = node.get("scale", [1.0, 1.0, 1.0])
    rot = [
        1 - 2 * (y * y + z * z), 2 * (x * y + z * w), 2 * (x * z - y * w), 0,
        2 * (x * y - z * w), 1 - 2 * (x * x + z * z), 2 * (y * z + x * w), 0,
        2 * (x * z + y * w), 2 * (y * z - x * w), 1 - 2 * (x * x + y * y), 0,
        0, 0, 0, 1,
    ]
    m = list(rot)
    for c in range(3):
        for row in range(3):
            m[c * 4 + row] *= s[c]
    m[12], m[13], m[14] = t
    return m


def transform_point(m, p):
    x, y, z = p[0], p[1], p[2]
    return (
        m[0] * x + m[4] * y + m[8] * z + m[12],
        m[1] * x + m[5] * y + m[9] * z + m[13],
        m[2] * x + m[6] * y + m[10] * z + m[14],
    )


# --------------------------------------------------------------------------- analyse

def _canon_triangle(tri):
    """Triangle arrondi, tourne pour commencer par le plus petit sommet (le sens est conserve)."""
    k = min(range(3), key=lambda i: tri[i])
    return tri[k:] + tri[:k]


def material_summary(mat):
    pbr = mat.get("pbrMetallicRoughness", {})
    return {
        "name": mat.get("name"),
        "baseColorFactor": [round(v, 6) for v in pbr.get("baseColorFactor", [1.0, 1.0, 1.0, 1.0])],
        "metallicFactor": round(pbr.get("metallicFactor", 1.0), 6),
        "roughnessFactor": round(pbr.get("roughnessFactor", 1.0), 6),
        "emissiveFactor": [round(v, 6) for v in mat.get("emissiveFactor", [0.0, 0.0, 0.0])],
        "alphaMode": mat.get("alphaMode", "OPAQUE"),
        "alphaCutoff": mat.get("alphaCutoff", 0.5) if mat.get("alphaMode") == "MASK" else None,
        "doubleSided": bool(mat.get("doubleSided", False)),
        "textures": sorted(k for k in list(pbr.keys()) + list(mat.keys()) if k.endswith("Texture")),
        "extensions": sorted(mat.get("extensions", {}).keys()),
    }


def inspect(path):
    gltf, binchunk = read_glb(path)
    nodes = gltf.get("nodes", [])
    meshes = gltf.get("meshes", [])
    materials = gltf.get("materials", [])
    scene_idx = gltf.get("scene", 0)
    scenes = gltf.get("scenes", [])
    roots = scenes[scene_idx]["nodes"] if scenes else list(range(len(nodes)))

    parent = {}
    for i, n in enumerate(nodes):
        for c in n.get("children", []):
            parent[c] = i

    def path_of(i):
        parts = []
        while i is not None:
            parts.append(nodes[i].get("name", f"<node{i}>"))
            i = parent.get(i)
        return "/".join(reversed(parts))

    world = {}

    def walk(i, pm):
        wm = mat_mul(pm, node_local_matrix(nodes[i]))
        world[i] = wm
        for c in nodes[i].get("children", []):
            walk(c, wm)

    for r in roots:
        walk(r, mat_identity())

    objects = []
    gmin = [math.inf] * 3
    gmax = [-math.inf] * 3
    warnings = []
    tri_total = 0
    for i, n in enumerate(nodes):
        name = n.get("name", f"<node{i}>")
        obj = {
            "index": i,
            "name": name,
            "path": path_of(i),
            "parent": nodes[parent[i]].get("name") if i in parent else None,
            "children": [nodes[c].get("name") for c in n.get("children", [])],
            "in_scene": i in world,
            "world_matrix": [round(v, 6) for v in world.get(i, node_local_matrix(n))],
            "extras": n.get("extras"),
        }
        if "mesh" in n:
            mesh = meshes[n["mesh"]]
            wm = world.get(i, node_local_matrix(n))
            omin, omax = [math.inf] * 3, [-math.inf] * 3
            tris_canon = []
            prims_info = []
            tri_count = 0
            vert_count = 0
            for p in mesh.get("primitives", []):
                mode = p.get("mode", 4)
                attrs = p.get("attributes", {})
                pos = read_accessor(gltf, binchunk, attrs["POSITION"])
                vert_count += len(pos)
                if "indices" in p:
                    idx = [t[0] for t in read_accessor(gltf, binchunk, p["indices"])]
                else:
                    idx = list(range(len(pos)))
                uvsets = {}
                for a in sorted(attrs):
                    if a.startswith("TEXCOORD_"):
                        uv = read_accessor(gltf, binchunk, attrs[a])
                        us = [t[0] for t in uv]
                        vs = [t[1] for t in uv]
                        uvsets[a] = {
                            "count": len(uv),
                            "min": [round(min(us), 6), round(min(vs), 6)] if uv else None,
                            "max": [round(max(us), 6), round(max(vs), 6)] if uv else None,
                            "data": uv,
                        }
                mat_i = p.get("material")
                prims_info.append({
                    "mode": mode,
                    "material": materials[mat_i].get("name") if mat_i is not None else None,
                    "attributes": sorted(attrs.keys()),
                    "vertex_count": len(pos),
                    "texcoords": {k: {kk: vv for kk, vv in v.items() if kk != "data"} for k, v in uvsets.items()},
                })
                if mode != 4:
                    warnings.append(f"{name}: primitive mode {mode} (seuls les triangles sont compares)")
                    continue
                wpos = [transform_point(wm, q) for q in pos]
                for q in wpos:
                    for k in range(3):
                        omin[k] = min(omin[k], q[k])
                        omax[k] = max(omax[k], q[k])
                ntri = len(idx) // 3
                tri_count += ntri
                for t in range(ntri):
                    a, b, c = idx[3 * t], idx[3 * t + 1], idx[3 * t + 2]
                    tri = [tuple(round(v, GEOM_DECIMALS) + 0.0 for v in wpos[j]) for j in (a, b, c)]
                    tris_canon.append(tuple(_canon_triangle(tri)))
            tri_total += tri_count
            tris_canon.sort()
            ghash = hashlib.sha1(repr(tris_canon).encode()).hexdigest()
            for k in range(3):
                gmin[k] = min(gmin[k], omin[k])
                gmax[k] = max(gmax[k], omax[k])
            degenerate = sum(1 for t in tris_canon if t[0] == t[1] or t[1] == t[2] or t[0] == t[2])
            obj.update({
                "mesh_name": mesh.get("name"),
                "mesh_extras": mesh.get("extras"),
                "primitive_count": len(prims_info),
                "primitives": prims_info,
                "materials": sorted({pi["material"] for pi in prims_info if pi["material"]}),
                "triangle_count": tri_count,
                "vertex_count": vert_count,
                "degenerate_triangles": degenerate,
                "bbox_min": [round(v, 5) for v in omin],
                "bbox_max": [round(v, 5) for v in omax],
                "dimensions": [round(omax[k] - omin[k], 5) for k in range(3)],
                "geometry_hash": ghash,
                "_triangles": tris_canon,
            })
        objects.append(obj)

    has_bbox = gmin[0] != math.inf
    return {
        "file": path,
        "asset": gltf.get("asset", {}),
        "extensionsUsed": gltf.get("extensionsUsed", []),
        "extensionsRequired": gltf.get("extensionsRequired", []),
        "node_count": len(nodes),
        "mesh_count": len(meshes),
        "mesh_object_count": sum(1 for o in objects if "triangle_count" in o),
        "material_count": len(materials),
        "materials": {m.get("name", f"<mat{i}>"): material_summary(m) for i, m in enumerate(materials)},
        "image_count": len(gltf.get("images", [])),
        "texture_count": len(gltf.get("textures", [])),
        "triangle_count": tri_total,
        "bbox_min": [round(v, 5) for v in gmin] if has_bbox else None,
        "bbox_max": [round(v, 5) for v in gmax] if has_bbox else None,
        "dimensions": [round(gmax[k] - gmin[k], 5) for k in range(3)] if has_bbox else None,
        "root_order": [nodes[r].get("name") for r in roots],
        "objects": objects,
        "warnings": warnings,
    }


def public_view(info):
    """Version serialisable (sans les listes de triangles internes)."""
    out = dict(info)
    out["objects"] = [{k: v for k, v in o.items() if not k.startswith("_")} for o in info["objects"]]
    return out


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: python glb_inspect.py fichier.glb")
        sys.exit(2)
    print(json.dumps(public_view(inspect(sys.argv[1])), indent=2, ensure_ascii=False))
