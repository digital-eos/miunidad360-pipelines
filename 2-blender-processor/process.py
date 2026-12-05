"""
MiUnidad360 - Blender Asset Processor (prototype)

    python process.py --input input/zeus3.glb

Original GLB -> Blender (arriere-plan) -> UV lightmap -> bake Cycles (indirect + AO) -> GLB exporte
puis comparaison stricte original / resultat. Bibliotheque standard Python uniquement (3.8+).
"""
import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import glb_inspect  # noqa: E402

LOGFILE = None
TESTED_BLENDER = "4.5"


# --------------------------------------------------------------------------- affichage

def log(msg="", level="INFO"):
    line = msg if level == "INFO" else f"[{level}] {msg}"
    print(line, flush=True)
    if LOGFILE:
        LOGFILE.write(f"{dt.datetime.now():%H:%M:%S} {line}\n")
        LOGFILE.flush()


def step(n, title):
    log("")
    log(f"=== ETAPE {n} - {title} ===")


class Fatal(Exception):
    pass


# --------------------------------------------------------------------------- outils

def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_config(path):
    if not os.path.isfile(path):
        raise Fatal(f"config introuvable : {path}")
    with open(path, encoding="utf-8") as fh:
        try:
            return json.load(fh)
        except json.JSONDecodeError as e:
            raise Fatal(f"config.json invalide (ligne {e.lineno}) : {e.msg}")


def blender_candidates():
    c = []
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                     os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
            c += sorted(glob.glob(os.path.join(base, "Blender Foundation", "Blender *", "blender.exe")), reverse=True)
    elif sys.platform == "darwin":
        c.append("/Applications/Blender.app/Contents/MacOS/Blender")
    w = shutil.which("blender")
    if w:
        c.append(w)
    return c


def is_python_bpy(exe):
    """Mode alternatif : un interpreteur Python avec le module 'bpy' (pip install bpy).
    Meme moteur que blender.exe, utilise pour les tests sans interface."""
    return os.path.basename(exe).lower().startswith("python")


def blender_version(exe):
    if is_python_bpy(exe):
        cmd = [exe, "-c", "import bpy; print('Blender', bpy.app.version_string)"]
    else:
        cmd = [exe, "--background", "--factory-startup", "--version"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, str(e)
    m = re.search(r"Blender (\d+\.\d+(?:\.\d+)?(?: LTS)?)", r.stdout + r.stderr)
    return (m.group(1) if m else None), (r.stdout + r.stderr).strip()[-400:]


def find_blender(cfg_value):
    tried = []
    cands = [cfg_value] if cfg_value and cfg_value != "auto" else blender_candidates()
    for exe in cands:
        tried.append(exe)
        if not os.path.isfile(exe) and not shutil.which(exe):
            continue
        ver, raw = blender_version(exe)
        if ver:
            return exe, ver
        log(f"{exe} ne repond pas comme Blender : {raw}", "WARN")
    raise Fatal(
        "Blender introuvable.\n"
        "  Installer Blender 4.5 LTS : https://www.blender.org/download/lts/4-5/  (Windows - Installer)\n"
        "  ou indiquer le chemin dans config.json -> \"blender_executable\".\n"
        f"  Chemins essayes : {tried or 'aucun'}"
    )


def select_bake_targets(info, cfg):
    sel = cfg["selection"]
    inc = re.compile(sel["include_name_regex"]) if sel.get("include_name_regex") else None
    exc = re.compile(sel["exclude_name_regex"]) if sel.get("exclude_name_regex") else None
    targets, excluded = [], {}
    for o in info["objects"]:
        if "triangle_count" not in o:
            continue
        mats = [info["materials"].get(m, {}) for m in o["materials"]]
        transparent = [m["name"] for m in mats if m.get("alphaMode") == "BLEND" or m.get("baseColorFactor", [1] * 4)[3] < 1.0]
        if inc and not inc.search(o["name"]):
            excluded[o["name"]] = "hors include_name_regex"
        elif exc and exc.search(o["name"]):
            excluded[o["name"]] = "exclude_name_regex"
        elif sel.get("exclude_alpha_blend", True) and transparent:
            excluded[o["name"]] = f"materiau transparent {transparent}"
        else:
            targets.append(o["name"])
    return targets, excluded


# --------------------------------------------------------------------------- comparaison

class Report:
    def __init__(self):
        self.items = []

    def add(self, severity, check, msg):
        self.items.append({"severity": severity, "check": check, "message": msg})

    def count(self, sev):
        return sum(1 for i in self.items if i["severity"] == sev)


def close(a, b, tol):
    return all(abs(x - y) <= tol for x, y in zip(a, b)) and len(a) == len(b)


def compare(orig, proc, targets, lm_uv_index, cfg):
    v = cfg["validation"]
    r = Report()
    o_objs = {o["name"]: o for o in orig["objects"]}
    p_objs = {o["name"]: o for o in proc["objects"]}

    # --- noms / nombres
    missing = sorted(set(o_objs) - set(p_objs))
    extra = sorted(set(p_objs) - set(o_objs))
    if len(o_objs) != len(orig["objects"]):
        r.add("WARNING", "object_names", "l'original contient des noms d'objets en double ; comparaison par nom moins fiable")
    if missing:
        r.add("CRITICAL", "object_names", f"objets disparus : {missing}")
    if extra:
        r.add("CRITICAL", "object_names", f"objets ajoutes : {extra}")
    for key, label in (("node_count", "object_count"), ("mesh_object_count", "mesh_object_count"), ("mesh_count", "mesh_count")):
        if orig[key] != proc[key]:
            r.add("CRITICAL", label, f"{key} : {orig[key]} -> {proc[key]}")
    if orig["root_order"] != proc["root_order"] and not missing and not extra:
        r.add("WARNING", "object_order", "l'ordre des objets racine a change (les noms sont identiques)")

    # --- scene globale
    if not close(orig["dimensions"], proc["dimensions"], v["position_tolerance_m"]):
        r.add("CRITICAL", "dimensions", f"dimensions globales {orig['dimensions']} -> {proc['dimensions']}")
    if orig["triangle_count"] != proc["triangle_count"]:
        r.add("INFO", "triangle_count", f"triangles total {orig['triangle_count']} -> {proc['triangle_count']} (detail par objet ci-dessous)")
    if proc["image_count"] > orig["image_count"] or proc["texture_count"] > orig["texture_count"]:
        r.add("CRITICAL", "textures", f"textures inattendues dans le GLB : images {orig['image_count']} -> {proc['image_count']}")
    if sorted(orig["extensionsUsed"]) != sorted(proc["extensionsUsed"]):
        r.add("WARNING", "extensions", f"extensionsUsed {orig['extensionsUsed']} -> {proc['extensionsUsed']}")
    if proc["extensionsRequired"]:
        r.add("CRITICAL", "extensions", f"extensionsRequired dans le resultat : {proc['extensionsRequired']}")

    # --- materiaux
    for name, om in orig["materials"].items():
        pm = proc["materials"].get(name)
        if not pm:
            r.add("CRITICAL", "materials", f"materiau '{name}' absent du resultat")
            continue
        if not close(om["baseColorFactor"], pm["baseColorFactor"], v["color_tolerance"]):
            r.add("CRITICAL", "material_colors", f"{name} baseColorFactor {om['baseColorFactor']} -> {pm['baseColorFactor']}")
        for k in ("metallicFactor", "roughnessFactor"):
            if abs(om[k] - pm[k]) > v["color_tolerance"]:
                r.add("CRITICAL", "material_properties", f"{name} {k} {om[k]} -> {pm[k]}")
        if not close(om["emissiveFactor"], pm["emissiveFactor"], v["color_tolerance"]):
            r.add("CRITICAL", "material_properties", f"{name} emissiveFactor {om['emissiveFactor']} -> {pm['emissiveFactor']}")
        for k in ("alphaMode", "alphaCutoff", "doubleSided", "textures"):
            if om[k] != pm[k]:
                r.add("CRITICAL", "material_properties", f"{name} {k} {om[k]} -> {pm[k]}")
        if om["extensions"] != pm["extensions"]:
            r.add("WARNING", "material_properties", f"{name} extensions {om['extensions']} -> {pm['extensions']}")
    for name in set(proc["materials"]) - set(orig["materials"]):
        r.add("CRITICAL", "materials", f"materiau ajoute : '{name}'")

    # --- objet par objet
    stats = {"objects_checked": 0, "geometry_identical": 0, "degenerate_only_diff": 0}
    for name in sorted(set(o_objs) & set(p_objs)):
        o, p = o_objs[name], p_objs[name]
        stats["objects_checked"] += 1
        if o["parent"] != p["parent"] or sorted(o["children"]) != sorted(p["children"]):
            r.add("CRITICAL", "hierarchy", f"{name} : parent {o['parent']} -> {p['parent']}, enfants {o['children']} -> {p['children']}")
        if not close(o["world_matrix"], p["world_matrix"], v["matrix_tolerance"]):
            r.add("CRITICAL", "transforms", f"{name} : matrice monde differente")
        if o.get("extras") != p.get("extras"):
            r.add("WARNING", "extras", f"{name} : extras du noeud {o.get('extras')} -> {p.get('extras')}")
        if "triangle_count" not in o:
            if "triangle_count" in p:
                r.add("CRITICAL", "mesh_count", f"{name} : le noeud a recu un mesh")
            continue
        if "triangle_count" not in p:
            r.add("CRITICAL", "mesh_count", f"{name} : mesh perdu")
            continue
        if o.get("mesh_extras") != p.get("mesh_extras"):
            r.add("WARNING", "extras", f"{name} : extras du mesh {o.get('mesh_extras')} -> {p.get('mesh_extras')}")
        if o["materials"] != p["materials"]:
            r.add("CRITICAL", "material_assignments", f"{name} : {o['materials']} -> {p['materials']}")
        if not close(o["dimensions"], p["dimensions"], v["position_tolerance_m"]):
            r.add("CRITICAL", "dimensions", f"{name} : {o['dimensions']} -> {p['dimensions']}")

        # geometrie : comparaison exacte des triangles (positions monde arrondies a 0,1 mm, sens conserve)
        if o["geometry_hash"] == p["geometry_hash"]:
            stats["geometry_identical"] += 1
        else:
            ot, pt = o["_triangles"], p["_triangles"]
            nondeg = lambda ts: [t for t in ts if not (t[0] == t[1] or t[1] == t[2] or t[0] == t[2])]  # noqa: E731
            if v.get("allow_degenerate_triangle_removal") and nondeg(ot) == nondeg(pt):
                stats["degenerate_only_diff"] += 1
                r.add("WARNING", "geometry_integrity",
                      f"{name} : seuls des triangles de surface nulle different ({o['triangle_count']} -> {p['triangle_count']} triangles). "
                      f"Aucun triangle visible n'a change (accepte par validation.allow_degenerate_triangle_removal).")
            else:
                diff = len(set(ot) ^ set(pt))
                r.add("CRITICAL", "geometry_integrity",
                      f"{name} : geometrie modifiee ({o['triangle_count']} -> {p['triangle_count']} triangles, ~{diff} triangles differents)")
        if o["triangle_count"] != p["triangle_count"] and o["geometry_hash"] != p["geometry_hash"] and stats["degenerate_only_diff"] == 0:
            pass  # deja signale ci-dessus

        # UV d'origine conservees
        o_tc = {k for pr in o["primitives"] for k in pr["texcoords"]}
        p_tc = {k for pr in p["primitives"] for k in pr["texcoords"]}
        for ch in sorted(o_tc):
            if ch not in p_tc:
                r.add("CRITICAL", "uv_channels", f"{name} : canal UV d'origine {ch} perdu")
        # canal lightmap
        if name in targets:
            want = f"TEXCOORD_{lm_uv_index[name]}"
            if want not in p_tc:
                r.add("CRITICAL", "uv_channels", f"{name} : canal lightmap {want} absent du GLB exporte")
            else:
                for pr in p["primitives"]:
                    t = pr["texcoords"].get(want)
                    if t and (min(t["min"]) < -1e-4 or max(t["max"]) > 1 + 1e-4):
                        r.add("CRITICAL", "uv_channels", f"{name} : {want} hors de [0,1] ({t['min']} .. {t['max']})")
        else:
            new = p_tc - o_tc
            if new:
                r.add("WARNING", "uv_channels", f"{name} (non baked) : canaux UV ajoutes {sorted(new)}")
        new_attrs = sorted({a for pr in p["primitives"] for a in pr["attributes"]} - {a for pr in o["primitives"] for a in pr["attributes"]} - {f"TEXCOORD_{lm_uv_index.get(name, -1)}"})
        if new_attrs:
            r.add("WARNING", "attributes", f"{name} : attributs ajoutes {new_attrs}")
    return r, stats


# --------------------------------------------------------------------------- main

def main():
    global LOGFILE
    ap = argparse.ArgumentParser(description="MiUnidad360 - Blender Asset Processor (prototype lightmap)")
    ap.add_argument("--input", help="GLB d'entree (par defaut : config.json -> input_filename)")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--blender", help="chemin de blender.exe (remplace config.json)")
    ap.add_argument("--resolution", type=int, help="resolution de la lightmap (remplace config.json)")
    ap.add_argument("--samples", type=int, help="echantillons Cycles (remplace config.json)")
    args = ap.parse_args()

    cfg = load_config(args.config)
    if args.resolution:
        cfg["lightmap"]["resolution"] = args.resolution
    if args.samples:
        cfg["bake"]["samples"] = args.samples

    def rel(p):
        return p if os.path.isabs(p) else os.path.join(HERE, p)

    logs_dir = rel(cfg.get("logs_dir", "logs"))
    out_dir = rel(cfg.get("output_dir", "output"))
    os.makedirs(logs_dir, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(logs_dir, f"process_{stamp}.log")
    LOGFILE = open(log_path, "w", encoding="utf-8")

    status = "FAILED"
    t_start = time.time()
    input_path = os.path.abspath(args.input if args.input else rel(cfg["input_filename"]))
    if args.input and not os.path.isabs(args.input) and not os.path.exists(input_path):
        input_path = os.path.abspath(os.path.join(HERE, args.input))
    stem = os.path.splitext(os.path.basename(input_path))[0]
    out_glb = os.path.join(out_dir, f"{stem}_processed.glb")
    report_path = os.path.join(out_dir, "validation_report.json")
    try:
        log("MiUnidad360 - Blender Asset Processor (prototype)")
        log(f"Journal : {log_path}")

        # ------------------------------------------------------------- 1
        step(1, "VALIDATION DE L'ENTREE")
        if not os.path.isfile(input_path):
            raise Fatal(f"GLB introuvable : {input_path}")
        if not input_path.lower().endswith(".glb"):
            raise Fatal("le fichier d'entree doit etre un .glb")
        in_hash = sha256(input_path)
        in_size = os.path.getsize(input_path)
        log(f"Entree   : {input_path}")
        log(f"Taille   : {in_size} octets   SHA-256 : {in_hash[:16]}...")
        try:
            original = glb_inspect.inspect(input_path)
        except (glb_inspect.GLBError, KeyError, ValueError) as e:
            raise Fatal(f"GLB invalide ou non supporte : {e}")
        if original["extensionsRequired"]:
            raise Fatal(f"GLB compresse/etendu ({original['extensionsRequired']}) : non supporte par ce prototype. "
                        "Utiliser un GLB non compresse (avant gltf-transform meshopt).")
        log(f"Objets   : {original['node_count']} noeuds, {original['mesh_count']} meshes, "
            f"{original['material_count']} materiaux, {original['triangle_count']} triangles")
        log(f"Taille du modele : {original['dimensions']} m")
        uv_in = sorted({k for o in original["objects"] for pr in o.get("primitives", []) for k in pr["texcoords"]})
        log(f"UV existantes : {uv_in or 'aucune'}")
        for w in original["warnings"]:
            log(w, "WARN")
        deg = {o["name"]: o["degenerate_triangles"] for o in original["objects"] if o.get("degenerate_triangles")}
        if deg:
            log(f"Triangles de surface nulle deja presents dans l'original : {deg}", "WARN")

        exe, ver = find_blender(args.blender or cfg.get("blender_executable", "auto"))
        log(f"Blender  : {ver}  ({exe})")
        if not ver.startswith(TESTED_BLENDER):
            log(f"Version testee : {TESTED_BLENDER} LTS. Autre version : resultat non garanti.", "WARN")

        os.makedirs(out_dir, exist_ok=True)
        if os.path.abspath(out_glb) == input_path:
            raise Fatal("le fichier de sortie serait identique a l'entree : refuse")
        with open(os.path.join(out_dir, "original_report.json"), "w", encoding="utf-8") as fh:
            json.dump(glb_inspect.public_view(original), fh, indent=2, ensure_ascii=False)

        targets, excluded = select_bake_targets(original, cfg)
        if not targets:
            raise Fatal("aucun objet eligible pour la lightmap (voir config.json -> selection)")
        log(f"Lightmap : {len(targets)} objets ; exclus : {len(excluded)}")
        for n, why in excluded.items():
            log(f"   exclu  {n:<14} {why}")

        # ------------------------------------------------------------- 2-5 (Blender)
        step("2-5", "BLENDER : IMPORT, UV, BAKE, EXPORT")
        for f in (out_glb, os.path.join(out_dir, cfg["lightmap"]["filename"])):
            if os.path.exists(f):
                os.remove(f)    # sorties d'un run precedent (jamais l'entree)
        job_path = os.path.join(logs_dir, f"job_{stamp}.json")
        result_path = os.path.join(logs_dir, f"blender_result_{stamp}.json")
        with open(job_path, "w", encoding="utf-8") as fh:
            json.dump({"input_glb": input_path, "output_glb": out_glb, "output_dir": out_dir,
                       "result_json": result_path, "bake_targets": targets, "config": cfg}, fh, indent=2)
        script = os.path.join(HERE, "blender_job.py")
        if is_python_bpy(exe):
            cmd = [exe, script, "--", job_path]
        else:
            cmd = [exe, "--background", "--factory-startup", "--python-exit-code", "1", "--python", script, "--", job_path]
        log("Commande : " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
        t0 = time.time()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace")
        for line in proc.stdout:
            line = line.rstrip()
            if line.startswith("[blender]") or "Error" in line or "error" in line.lower()[:20]:
                log("  " + line)
            elif LOGFILE:
                LOGFILE.write("  | " + line + "\n")
        try:
            proc.wait(timeout=cfg.get("blender_timeout_s", 3600))
        except subprocess.TimeoutExpired:
            proc.kill()
            raise Fatal("Blender a depasse le delai maximal (blender_timeout_s)")
        log(f"Blender termine en {time.time() - t0:.0f} s (code {proc.returncode})")
        if not os.path.isfile(result_path):
            raise Fatal("Blender n'a pas produit de rapport : voir le journal")
        with open(result_path, encoding="utf-8") as fh:
            bres = json.load(fh)
        if not bres.get("ok"):
            raise Fatal(f"echec dans Blender : {bres.get('error')}")
        if not os.path.isfile(out_glb):
            raise Fatal("GLB exporte introuvable")

        # ------------------------------------------------------------- 6
        step(6, "VALIDATION ORIGINAL / RESULTAT")
        processed = glb_inspect.inspect(out_glb)
        lm_index = {n: d["lightmap_uv_index"] for n, d in bres["steps"]["uv"]["per_object"].items()}
        rep, stats = compare(original, processed, targets, lm_index, cfg)
        if sha256(input_path) != in_hash:
            rep.add("CRITICAL", "input_untouched", "le GLB d'origine a ete modifie pendant le traitement !")
        uvc = bres["steps"]["uv"]["check"]
        if uvc["overlapping_texels"] > cfg["uv"]["max_overlap_texels"]:
            rep.add("CRITICAL", "uv_overlap", f"{uvc['overlapping_texels']} texels en chevauchement")
        for i in rep.items:
            log(f"{i['check']:<22} {i['message']}", i["severity"] if i["severity"] != "INFO" else "INFO")
        n_crit = rep.count("CRITICAL")
        status = "SUCCESS" if n_crit == 0 else "FAILED"
        log(f"Objets compares : {stats['objects_checked']}, geometrie identique : {stats['geometry_identical']}, "
            f"difference limitee a des triangles nuls : {stats['degenerate_only_diff']}")
        log(f"Critiques : {n_crit}   Avertissements : {rep.count('WARNING')}")

        # ------------------------------------------------------------- manifest
        lm = bres["steps"]["bake"]["lightmap"]
        channels = sorted(set(lm_index.values()))
        manifest = {
            "status": status,
            "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
            "original_glb": os.path.basename(input_path),
            "original_sha256": in_hash,
            "original_size_bytes": in_size,
            "processed_glb": os.path.basename(out_glb),
            "processed_size_bytes": os.path.getsize(out_glb),
            "lightmap": {
                "file": lm["file"],
                "resolution": cfg["lightmap"]["resolution"],
                "content": "irradiance diffuse : ciel (direct + rebonds) + soleil rebondi uniquement. Sans soleil direct, sans couleur des materiaux.",
                "encoding": lm["encoding"],
                "encode_max": lm["encode_max"],
                "threejs": {
                    "colorSpace": "SRGBColorSpace",
                    "flipY": False,
                    "channel": channels[0] if len(channels) == 1 else channels,
                    "lightMapIntensity_start": round(3.14159265 * lm["encode_max"], 4),
                    "note": "lightMapIntensity = PI x encode_max est un point de depart physique ; a ajuster visuellement avec l'eclairage de la scene.",
                },
            },
            "ao": bres["steps"]["bake"].get("ao"),
            "uv": {
                "lightmap_uv_name": "LightmapUV",
                "lightmap_texcoord_per_object": {n: f"TEXCOORD_{i}" for n, i in lm_index.items()},
                "original_uv_channels": uv_in,
                "padding_px": cfg["uv"]["padding_px"],
                "coverage_ratio": uvc["coverage_ratio"],
                "overlapping_texels": uvc["overlapping_texels"],
            },
            "objects": {
                "all": [o["name"] for o in original["objects"]],
                "with_lightmap": targets,
                "without_lightmap": excluded,
            },
            "blender_version": bres["blender_version"],
            "processing_config": cfg,
            "validation": {"status": status, "critical": n_crit, "warnings": rep.count("WARNING"),
                           "report_file": os.path.basename(report_path)},
        }
        with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2, ensure_ascii=False)
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump({"status": status, "summary": stats, "items": rep.items,
                       "uv_check": uvc, "bake": bres["steps"]["bake"],
                       "original": {k: original[k] for k in ("triangle_count", "dimensions", "node_count", "mesh_count")},
                       "processed": {k: processed[k] for k in ("triangle_count", "dimensions", "node_count", "mesh_count")},
                       }, fh, indent=2, ensure_ascii=False)
    except Fatal as e:
        log(str(e), "ERROR")
        status = "FAILED"
    except Exception as e:  # noqa: BLE001
        import traceback
        log(f"Erreur inattendue : {e}\n{traceback.format_exc()}", "ERROR")
        status = "FAILED"

    log("")
    log(f"RESULTAT : {status}   ({time.time() - t_start:.0f} s)")
    if status == "SUCCESS":
        log(f"Sorties  : {out_dir}")
    LOGFILE.close()
    sys.exit(0 if status == "SUCCESS" else 1)


if __name__ == "__main__":
    main()
