"""maqueta_planos.py — Arma una maqueta 3D a partir de los planos PDF de un proyecto.

Uso:
    python maqueta_planos.py proyectos/zeus3.json --salida C:/ruta/al/sitio

Para cada piso del archivo de configuración:
  - lee los muros del PDF (los polígonos rellenos de gris oscuro) y los levanta a su altura;
  - arma la losa con el contorno de las unidades y el núcleo;
  - crea un volumen por unidad, llamado "APT-<piso><letra>" (p. ej. APT-2B): es lo que se
    puede tocar en el visor;
  - recorta el plano de cada unidad como imagen (planos/<piso>-<letra>.webp).

Genera en la carpeta de salida:
    public/models/<slug>.glb         la maqueta
    public/demos/<slug>/planos/      un plano por unidad
    data/<slug>-geometria.json       pisos y unidades (superficie del contorno, centro…)

Los contornos de las unidades se dibujan a mano en la configuración (en puntos PDF, leídos
sobre el plano): el PDF no dice qué muro separa una unidad de otra.
"""
import argparse, json, os, re, sys
import numpy as np
import pymupdf
import trimesh
from PIL import Image
from shapely.geometry import Polygon, MultiPolygon
from shapely.ops import unary_union
from shapely import affinity

GRIS_MURO = 0.39  # relleno de los muros en los planos de este estudio


def poligonos_pagina(pagina, gris):
    """Polígonos rellenos de un gris dado, en coordenadas de la página girada (como se ve)."""
    m = pagina.rotation_matrix
    salida = []
    for d in pagina.get_drawings():
        f = d.get("fill")
        if not f or abs(f[0] - gris) > 0.02 or abs(f[1] - gris) > 0.02:
            continue
        anillos, actual, ultimo = [], [], None
        for it in d["items"]:
            tipo = it[0]
            if tipo == "re":
                r = it[1] * m
                anillos.append([(r.x0, r.y0), (r.x1, r.y0), (r.x1, r.y1), (r.x0, r.y1)])
                continue
            if tipo == "qu":
                q = it[1]
                anillos.append([((p * m).x, (p * m).y) for p in (q.ul, q.ur, q.lr, q.ll)])
                continue
            a, b = it[1], it[-1]
            if ultimo is None or abs(a.x - ultimo.x) + abs(a.y - ultimo.y) > 0.01:
                if len(actual) >= 3:
                    anillos.append(actual)
                actual = [((a * m).x, (a * m).y)]
            if tipo == "c":
                p0, p1, p2, p3 = it[1:5]
                for t in (0.25, 0.5, 0.75, 1.0):
                    u = 1 - t
                    p = pymupdf.Point(
                        u**3 * p0.x + 3 * u * u * t * p1.x + 3 * u * t * t * p2.x + t**3 * p3.x,
                        u**3 * p0.y + 3 * u * u * t * p1.y + 3 * u * t * t * p2.y + t**3 * p3.y,
                    ) * m
                    actual.append((p.x, p.y))
            else:
                p = b * m
                actual.append((p.x, p.y))
            ultimo = b
        if len(actual) >= 3:
            anillos.append(actual)
        for anillo in anillos:
            pol = Polygon(anillo).buffer(0)
            if pol.area > 0.5:
                salida.append(pol)
    return salida


def ajustar(geom, ajuste):
    """Lleva una geometría de la página a las coordenadas comunes del edificio (pt)."""
    if "escala" in ajuste:
        (x0, y0), (x1, y1), s = ajuste["desde"], ajuste["hacia"], ajuste["escala"]
        geom = affinity.translate(geom, -x0, -y0)
        geom = affinity.scale(geom, s, s, origin=(0, 0))
        return affinity.translate(geom, x1, y1)
    return affinity.translate(geom, ajuste.get("dx", 0), ajuste.get("dy", 0))


def a_metros(geom, cfg):
    cx, cy = cfg["centro_pt"]
    k = 1 / cfg["pt_por_m"]
    return affinity.scale(affinity.translate(geom, -cx, -cy), k, k, origin=(0, 0))


def piezas(geom):
    if geom.is_empty:
        return []
    return list(geom.geoms) if isinstance(geom, MultiPolygon) else [geom]


def extruir(geom, base, alto):
    """Polígono en planta (x, z) → malla con Y hacia arriba, de `base` a `base + alto`."""
    mallas = []
    for p in piezas(geom.buffer(0)):
        if p.area < 1e-4:
            continue
        m = trimesh.creation.extrude_polygon(p, alto)
        v = m.vertices.copy()
        # extrude_polygon: (x, y) en planta, z hacia arriba → (x, z_altura, y)
        m.vertices = np.column_stack([v[:, 0], v[:, 2] + base, v[:, 1]])
        m.invert()  # cambiar dos ejes da vuelta las caras
        mallas.append(m)
    return trimesh.util.concatenate(mallas) if mallas else None


def material(nombre, color, alpha=1.0, rugosidad=0.9):
    return trimesh.visual.material.PBRMaterial(
        name=nombre,
        baseColorFactor=[*color, alpha],
        metallicFactor=0.0,
        roughnessFactor=rugosidad,
        alphaMode="BLEND" if alpha < 0.99 else "OPAQUE",
        doubleSided=alpha < 0.99,
    )


def main():
    ap = argparse.ArgumentParser(description="Maqueta 3D desde planos PDF.")
    ap.add_argument("config")
    ap.add_argument("--salida", required=True, help="carpeta raíz del sitio (MiUnidad360)")
    ap.add_argument("--slug", help="nombre corto del proyecto (por defecto, el del archivo)")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    cfg = json.load(open(args.config, encoding="utf-8"))
    slug = args.slug or os.path.splitext(os.path.basename(args.config))[0]
    doc = pymupdf.open(cfg["pdf"])
    H, LOSA, MURO = cfg["altura_piso_m"], cfg["espesor_losa_m"], cfg["altura_muros_m"]

    dir_planos = os.path.join(args.salida, "public", "demos", slug, "planos")
    os.makedirs(dir_planos, exist_ok=True)
    os.makedirs(os.path.join(args.salida, "public", "models"), exist_ok=True)
    os.makedirs(os.path.join(args.salida, "data"), exist_ok=True)

    MAT = {
        "losa": material("losa", (0.88, 0.87, 0.84)),
        "muro": material("muro", (0.96, 0.95, 0.93)),
        "baranda": material("baranda", (0.62, 0.76, 0.84), 0.35, 0.1),
        "unidad": material("unidad", (0.37, 0.75, 0.48), 0.5),
    }
    escena = trimesh.Scene()

    def agregar(nombre, malla, mat):
        if malla is None:
            return
        malla.visual = trimesh.visual.TextureVisuals(material=MAT[mat])
        escena.add_geometry(malla, node_name=nombre, geom_name=nombre)

    info = {"niveles": [], "unidades": []}
    contornos = []
    for nv in cfg["niveles"]:
        piso, pag = nv["piso"], doc[nv["pagina"] - 1]
        base = piso * H
        unidades = {k: Polygon(v) for k, v in nv["unidades"].items()}
        nucleo = Polygon(nv["nucleo"])
        planta_pt = unary_union([*unidades.values(), nucleo]).buffer(2).buffer(-2)
        planta = a_metros(ajustar(planta_pt, nv["ajuste"]), cfg)
        contornos.append(planta)

        # Losa del piso.
        agregar(f"P{piso}-losa", extruir(planta, base - LOSA, LOSA), "losa")

        # Muros del PDF, recortados a la planta (afuera quedan patios y medianeras).
        muros = unary_union(poligonos_pagina(pag, GRIS_MURO))
        muros = a_metros(ajustar(muros, nv["ajuste"]), cfg).intersection(planta.buffer(0.3))
        agregar(f"P{piso}-muros", extruir(muros, base, MURO), "muro")

        # Baranda de vidrio en el borde de la losa (balcones), salvo en la PB.
        if piso > 0:
            borde = planta.difference(planta.buffer(-0.06))
            agregar(f"P{piso}-baranda", extruir(borde, base, 1.05), "baranda")

        info["niveles"].append({"piso": piso, "nombre": nv["nombre"], "cota_m": round(base, 2)})

        for letra, pol_pt in sorted(unidades.items()):
            pol = a_metros(ajustar(pol_pt, nv["ajuste"]), cfg)
            nombre = f"APT-{piso}{letra}"
            vol = extruir(pol.buffer(-0.12), base + 0.03, MURO - 0.08)
            agregar(nombre, vol, "unidad")
            c = pol.centroid
            info["unidades"].append({
                "objeto3d": nombre, "piso": piso, "letra": letra,
                "contorno_m2": round(pol.area, 1),
                "centro_m": [round(c.x, 2), round(base + MURO / 2, 2), round(c.y, 2)],
            })

            # Plano de la unidad: recorte de la página alrededor de su contorno.
            x0, y0, x1, y1 = pol_pt.bounds
            pad = 18
            clip = pymupdf.Rect(x0 - pad, y0 - pad, x1 + pad, y1 + pad)  # coords. de la página girada
            zoom = 2.6 if "escala" not in nv["ajuste"] else 3.6
            pix = pag.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            img.save(os.path.join(dir_planos, f"{piso}-{letra.lower()}.webp"), quality=82, method=6)

    # Techo (terraza) sobre el último piso, con parapeto.
    ultimo = cfg["niveles"][-1]["piso"] + 1
    techo = contornos[-1]
    agregar(f"P{ultimo}-losa", extruir(techo, ultimo * H - LOSA, LOSA), "losa")
    agregar(f"P{ultimo}-parapeto", extruir(techo.difference(techo.buffer(-0.15)), ultimo * H, 1.0), "muro")

    # Volumen ciego del zócalo (cocheras): de la cota -0.6 a la PB, para que el edificio apoye.
    zocalo = unary_union(contornos[:2]).buffer(0)
    agregar("zocalo", extruir(zocalo.buffer(-0.05), -0.6, 0.35), "losa")

    destino = os.path.join(args.salida, "public", "models", f"{slug}.glb")
    escena.export(destino)
    b = escena.bounds
    info["tamano_m"] = [round(float(x), 2) for x in (b[1] - b[0])]
    info["altura_piso_m"] = H
    with open(os.path.join(args.salida, "data", f"{slug}-geometria.json"), "w", encoding="utf-8") as fh:
        json.dump(info, fh, ensure_ascii=False, indent=1)
    print(f"Listo → {destino} ({os.path.getsize(destino) / 1e6:.1f} MB)")
    print(f"  {len(info['niveles'])} pisos · {len(info['unidades'])} unidades · tamaño {info['tamano_m']} m")
    for u in info["unidades"]:
        print(f"   {u['objeto3d']:8s} piso {u['piso']}  contorno {u['contorno_m2']:6.1f} m²")


if __name__ == "__main__":
    main()
