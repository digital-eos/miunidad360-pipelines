"""convertir_ifc.py — Convierte un modelo IFC en archivos listos para la web.

Uso:
    python convertir_ifc.py proyecto.ifc
    python convertir_ifc.py proyecto.ifc --salida mi_proyecto   (por defecto: salidas/proyecto)
    python convertir_ifc.py diseno.ifc --planificacion obra.ifc

Genera en la carpeta de salida:
    building.glb  modelo 3D (comprimido si gltf-transform está instalado)
    data.json     unidades, pisos, semanas de obra y un reporte de la conversión

Detección de unidades: los locales (IfcSpace) se agrupan por el prefijo
numérico de su nombre ("2.03", "2-03", "2_03" → unidad 2). Cambialo con
--patron-unidad si el estudio usa otra convención.
"""
import argparse, collections, datetime, json, multiprocessing, os, re, shutil, subprocess, sys
import numpy as np
import ifcopenshell, ifcopenshell.geom
import ifcopenshell.util.element as ue
import ifcopenshell.util.placement as up
import ifcopenshell.util.unit as uu
import trimesh
from shapely.geometry import Polygon
from shapely.ops import unary_union

CATEGORIA = {
    "IfcWall": "muros", "IfcWallStandardCase": "muros", "IfcCurtainWall": "aberturas",
    "IfcSlab": "losas", "IfcRoof": "revestimientos", "IfcBeam": "estructura", "IfcColumn": "estructura",
    "IfcMember": "estructura", "IfcFooting": "estructura", "IfcPlate": "fachada",
    "IfcWindow": "aberturas", "IfcDoor": "aberturas", "IfcRailing": "barandas",
    "IfcStair": "escaleras", "IfcStairFlight": "escaleras", "IfcRamp": "escaleras",
    "IfcCovering": "revestimientos", "IfcBuildingElementPart": "fachada",
    "IfcBuildingElementProxy": "otros", "IfcFurnishingElement": "otros",
}
DORMITORIO = re.compile(r"dormitorio|habitaci|bedroom|slaapkamer|chambre|schlafzimmer", re.I)


def ajustes():
    s = ifcopenshell.geom.settings()
    s.set("use-world-coords", True)
    s.set("weld-vertices", True)
    return s


def z_arriba_a_y_arriba(v):
    # IFC tiene el eje vertical en Z; glTF/Three.js en Y.
    return np.column_stack([v[:, 0], v[:, 2], -v[:, 1]])


def recorrer(modelo, tipos):
    elems = [e for t in tipos for e in modelo.by_type(t)]
    if not elems:
        return
    it = ifcopenshell.geom.iterator(ajustes(), modelo, multiprocessing.cpu_count(), include=elems)
    if not it.initialize():
        return
    while True:
        sh = it.get()
        g = sh.geometry
        v = np.array(g.verts, dtype=np.float64).reshape(-1, 3)
        f = np.array(g.faces, dtype=np.int64).reshape(-1, 3)
        yield modelo.by_id(sh.id), v, f, g.materials, np.array(g.material_ids, dtype=np.int64)
        if not it.next():
            break


def color(m):
    try:
        c = m.diffuse
        rgb = (c.r(), c.g(), c.b())
    except Exception:
        rgb = (0.8, 0.8, 0.8)
    a = 1.0 - float(getattr(m, "transparency", 0.0) or 0.0)
    return tuple(round(float(x), 2) for x in rgb), round(a, 2)


def fecha(x):
    if x is None:
        return None
    if isinstance(x, str):  # IFC4: texto ISO
        return datetime.date.fromisoformat(x[:10])
    d = x.DateComponent  # IFC2x3: IfcDateAndTime
    return datetime.date(d.YearComponent, d.MonthComponent, d.DayComponent)


def leer_planificacion(modelo):
    """Devuelve {id_elemento: (fecha_inicio, nombre_tarea)} si el modelo trae cronograma."""
    tarea_fecha = {}
    for r in modelo.by_type("IfcRelAssignsTasks") if modelo.schema == "IFC2X3" else []:
        tc = r.TimeForTask
        for t in r.RelatedObjects:
            if tc and tc.ScheduleStart:
                tarea_fecha[t.id()] = fecha(tc.ScheduleStart)
    for t in modelo.by_type("IfcTask"):  # IFC4: TaskTime en la propia tarea
        tt = getattr(t, "TaskTime", None)
        if tt and getattr(tt, "ScheduleStart", None):
            tarea_fecha[t.id()] = fecha(tt.ScheduleStart)
    resultado = {}
    for r in modelo.by_type("IfcRelAssignsToProcess"):
        t = r.RelatingProcess
        if t.id() not in tarea_fecha:
            continue
        d = tarea_fecha[t.id()]
        for o in r.RelatedObjects:
            if o.is_a("IfcProduct") and (o.id() not in resultado or d < resultado[o.id()][0]):
                resultado[o.id()] = (d, t.Name or "Tarea")
    return resultado


def piso_de(elem):
    st = ue.get_container(elem)
    if st is None and getattr(elem, "Decomposes", None):
        st = elem.Decomposes[0].RelatingObject
    return st if st is not None and st.is_a("IfcBuildingStorey") else None


def superficie(espacio):
    for pset in ue.get_psets(espacio).values():
        for k, v in pset.items():
            if isinstance(v, (int, float)) and re.search(r"net.*area|netfloorarea|^area$|grossfloorarea|area", k, re.I):
                return float(v)
    return 0.0


def poligono_de_espacio(esp, escala):
    """Contorno del local en coordenadas mundo (m), su cota y su altura."""
    try:  # 1) volumen real, si el modelo lo tiene
        sh = ifcopenshell.geom.create_shape(ajustes(), esp)
        v = np.array(sh.geometry.verts).reshape(-1, 3)
        f = np.array(sh.geometry.faces).reshape(-1, 3)
        malla = trimesh.Trimesh(v, f, process=True)
        sombra = unary_union([Polygon(t[:, :2]).buffer(0) for t in malla.triangles if Polygon(t[:, :2]).area > 1e-6])
        return sombra, float(v[:, 2].min()), float(np.ptp(v[:, 2])) or 2.6
    except Exception:
        pass
    fp = caja = None  # 2) contorno 2D ("FootPrint") + caja, como exporta Archicad
    for r in (esp.Representation.Representations if esp.Representation else []):
        if r.RepresentationIdentifier == "FootPrint" and r.Items:
            item = r.Items[0]
            fp = item.Elements[0] if item.is_a("IfcGeometricCurveSet") else item
        if r.RepresentationIdentifier == "Box" and r.Items:
            caja = r.Items[0]
    if fp is None or not hasattr(fp, "Points"):
        return None
    M = up.get_local_placement(esp.ObjectPlacement).copy()
    M[:3, 3] *= escala
    pts = [(M @ np.array([p.Coordinates[0] * escala, p.Coordinates[1] * escala, 0, 1]))[:3] for p in fp.Points]
    alto = caja.ZDim * escala if caja else 2.6
    return Polygon([(p[0], p[1]) for p in pts]).buffer(0), float(pts[0][2]), alto


def comprimir(entrada, salida):
    """Compresión meshopt con gltf-transform (Node.js). Si no está, deja el GLB sin comprimir."""
    aqui = os.path.dirname(os.path.abspath(__file__))
    local = [os.path.join(aqui, "node_modules", ".bin", n) for n in ("gltf-transform.cmd", "gltf-transform")]
    cmd = next((p for p in local if os.path.exists(p)), None) or shutil.which("gltf-transform") or shutil.which("gltf-transform.cmd")
    if cmd:
        r = subprocess.run([cmd, "meshopt", entrada, salida], capture_output=True, text=True, shell=cmd.endswith(".cmd"))
        if r.returncode == 0:
            os.remove(entrada)
            return True
    os.replace(entrada, salida)
    return False


def main():
    ap = argparse.ArgumentParser(description="Convierte un IFC en building.glb + data.json para la web.")
    ap.add_argument("ifc", help="modelo IFC del proyecto (con pisos y locales)")
    ap.add_argument("--planificacion", help="IFC con el cronograma de obra vinculado (opcional)")
    ap.add_argument("--salida", help="carpeta de salida (por defecto: salidas/<nombre del IFC> junto al script)")
    ap.add_argument("--patron-unidad", default=r"^\s*(\d+)\s*[.\-_ ]", help="regex que captura el número de unidad en el nombre del local")
    args = ap.parse_args()
    if not os.path.isfile(args.ifc):
        sys.exit(f"No encuentro el archivo: {args.ifc}")
    if not args.salida:
        nombre = os.path.splitext(os.path.basename(args.ifc))[0].strip().replace(" ", "_")
        args.salida = os.path.join(os.path.dirname(os.path.abspath(__file__)), "salidas", nombre)
    os.makedirs(args.salida, exist_ok=True)
    avisos = []

    print("1/5 Leyendo el modelo…")
    diseno = ifcopenshell.open(args.ifc)
    obra = ifcopenshell.open(args.planificacion) if args.planificacion else diseno
    escala = uu.calculate_unit_scale(diseno)  # unidades del archivo → metros

    print("2/5 Buscando el cronograma de obra…")
    plan = leer_planificacion(obra)
    if plan:
        d0 = min(d for d, _ in plan.values())
        semana = lambda d: (d - d0).days // 7
    else:
        d0 = None
        avisos.append("El modelo no trae cronograma: el modo «Avance de obra» no estará disponible.")

    print("3/5 Calculando la geometría (puede tardar unos minutos)…")
    pisos = sorted(diseno.by_type("IfcBuildingStorey"), key=lambda s: s.Elevation or 0)
    grupos = collections.defaultdict(lambda: {"partes": [], "tareas": collections.Counter()})
    mn, mx = np.full(3, 1e18), np.full(3, -1e18)
    total = 0
    for el, v, f, mats, mids in recorrer(obra, list(CATEGORIA)):
        if len(v) == 0 or len(f) == 0:
            continue
        cat = CATEGORIA.get(el.is_a(), "otros")
        d, tarea = plan.get(el.id(), (None, None))
        sem = semana(d) if d else -1
        v = z_arriba_a_y_arriba(v)
        mn, mx = np.minimum(mn, v.min(0)), np.maximum(mx, v.max(0))
        for mi in (np.unique(mids) if len(mids) else [-1]):
            sel = f[mids == mi] if len(mids) else f
            rgb, a = color(mats[mi]) if mi >= 0 and len(mats) else ((0.8, 0.8, 0.8), 1.0)
            g = grupos[(sem, cat, rgb, a)]
            g["partes"].append((v, sel))
            if tarea:
                g["tareas"][tarea] += 1
        total += 1
    if total == 0:
        sys.exit("No se encontró geometría en el modelo. ¿Es un IFC de arquitectura?")
    centro = np.array([(mn[0] + mx[0]) / 2, mn[1], (mn[2] + mx[2]) / 2])

    escena = trimesh.Scene()
    datos = {"origen": os.path.basename(args.ifc), "fecha_inicio_obra": d0.isoformat() if d0 else None,
             "tamano_m": [round(float(x), 2) for x in (mx - mn)],
             "pisos": [{"indice": i, "nombre": p.Name, "cota_m": round((p.Elevation or 0) * escala, 2)} for i, p in enumerate(pisos)],
             "grupos": [], "semanas": {}, "unidades": []}
    for i, ((sem, cat, rgb, a), g) in enumerate(sorted(grupos.items(), key=lambda kv: kv[0][0])):
        vs, fs, off = [], [], 0
        for v, f in g["partes"]:
            usados = np.unique(f)
            remap = np.full(len(v), -1)
            remap[usados] = np.arange(len(usados))
            vs.append(v[usados] - centro); fs.append(remap[f] + off); off += len(usados)
        malla = trimesh.Trimesh(np.vstack(vs), np.vstack(fs), process=True)
        malla.visual = trimesh.visual.TextureVisuals(material=trimesh.visual.material.PBRMaterial(
            baseColorFactor=[*rgb, a], metallicFactor=0.0, roughnessFactor=0.85,
            alphaMode="BLEND" if a < 0.99 else "OPAQUE", doubleSided=True))
        nombre = f"G{i:04d}_w{sem}_{cat}"
        escena.add_geometry(malla, node_name=nombre, geom_name=nombre)
        datos["grupos"].append({"nombre": nombre, "semana": sem, "categoria": cat})

    if plan:
        por_semana = collections.defaultdict(collections.Counter)
        for d, t in plan.values():
            por_semana[semana(d)][t] += 1
        for s, c in sorted(por_semana.items()):
            datos["semanas"][s] = {"fecha": (d0 + datetime.timedelta(weeks=s)).isoformat(),
                                   "tareas": [t for t, _ in c.most_common(4)]}

    print("4/5 Detectando las unidades…")
    patron = re.compile(args.patron_unidad)
    idx_piso = {p.id(): i for i, p in enumerate(pisos)}
    unidades = collections.defaultdict(lambda: {"poligonos": [], "locales": [], "m2": 0.0, "piso": None, "z": None, "alto": 0.0})
    sin_numero = 0
    for esp in diseno.by_type("IfcSpace"):
        m = patron.match(esp.Name or "")
        if not m:
            sin_numero += 1
            continue
        geo = poligono_de_espacio(esp, escala)
        if geo is None or geo[0].is_empty:
            continue
        u = unidades[int(m.group(1))]
        u["poligonos"].append(geo[0])
        u["z"] = geo[1] if u["z"] is None else min(u["z"], geo[1])
        u["alto"] = max(u["alto"], geo[2])
        u["m2"] += superficie(esp)
        u["locales"].append(esp.LongName or esp.Name or "")
        p = piso_de(esp)
        if p is not None:
            u["piso"] = p
    if sin_numero:
        avisos.append(f"{sin_numero} locales sin número de unidad (circulaciones, áreas comunes…): no se usan como unidades.")
    if not unidades:
        avisos.append("No se detectaron unidades. Revisá cómo se nombran los locales y probá con --patron-unidad.")
    for n, u in sorted(unidades.items()):
        forma = unary_union(u["poligonos"]).buffer(0.15).buffer(-0.15)  # cierra el espesor de los muros
        if forma.geom_type == "MultiPolygon":
            forma = max(forma.geoms, key=lambda g: g.area)
        malla = trimesh.creation.extrude_polygon(forma.simplify(0.02), u["alto"])
        malla.apply_translation([0, 0, u["z"]])
        malla = trimesh.Trimesh(z_arriba_a_y_arriba(malla.vertices) - centro, malla.faces, process=True)
        malla.visual = trimesh.visual.TextureVisuals(material=trimesh.visual.material.PBRMaterial(
            baseColorFactor=[0.2, 0.6, 0.4, 0.5], alphaMode="BLEND", doubleSided=True))
        escena.add_geometry(malla, node_name=f"APT-{n}", geom_name=f"APT-{n}")
        p = u["piso"]
        datos["unidades"].append({
            "nombre": f"APT-{n}", "numero": n, "piso": p.Name if p else None,
            "piso_indice": idx_piso.get(p.id()) if p else None,
            "m2": round(u["m2"] or forma.area, 1), "m2_contorno": round(forma.area, 1),
            "dormitorios": sum(1 for r in u["locales"] if DORMITORIO.search(r)),
            "locales": len(u["locales"])})

    print("5/5 Guardando y comprimiendo…")
    tmp = os.path.join(args.salida, "_sin_comprimir.glb")
    escena.export(tmp)
    if not comprimir(tmp, os.path.join(args.salida, "building.glb")):
        avisos.append("gltf-transform no está instalado: el GLB quedó sin comprimir (más pesado).")
    datos["reporte"] = {"elementos": total, "grupos": len(grupos), "pisos": len(pisos),
                        "unidades": len(datos["unidades"]), "semanas_de_obra": len(datos["semanas"]),
                        "avisos": avisos}
    with open(os.path.join(args.salida, "data.json"), "w", encoding="utf-8") as fh:
        json.dump(datos, fh, ensure_ascii=False, indent=1)

    peso = os.path.getsize(os.path.join(args.salida, "building.glb")) / 1e6
    print(f"\nListo → {args.salida}/building.glb ({peso:.1f} MB) y {args.salida}/data.json")
    print(f"  {total} elementos · {len(pisos)} pisos · {len(datos['unidades'])} unidades · {len(datos['semanas'])} semanas de obra")
    for a in avisos:
        print("  ⚠", a)


if __name__ == "__main__":
    main()
