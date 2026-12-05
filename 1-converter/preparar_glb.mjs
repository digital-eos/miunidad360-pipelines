// preparar_glb.mjs — Limpia un GLB exportado de SketchUp (u otro programa) para la web.
//
// Uso:
//   node preparar_glb.mjs entrada.glb salida.glb [--radio 150] [--textura 1024] [--simplificar 0.5]
//
// Pasos:
//   1. Quita los triángulos perdidos lejos del edificio (más allá de --radio metros del centro).
//   2. Renombra objetos y materiales con nombres neutros (mat-01, mat-02…): los nombres que
//      vienen de modelos bajados de internet suelen ser basura o, a veces, ofensivos.
//   3. Simplifica las mallas muy pesadas (muebles, parrillas…) sin tocar las livianas.
//   4. Reduce las texturas (--textura px como máximo) y las pasa a WebP.
//   5. Comprime la geometría (meshopt): el visor de MiUnidad360 ya la sabe leer.
import { NodeIO } from "@gltf-transform/core";
import { ALL_EXTENSIONS, EXTMeshoptCompression } from "@gltf-transform/extensions";
import {
  dedup,
  prune,
  weld,
  simplifyPrimitive,
  textureCompress,
  reorder,
  quantize,
  getBounds,
} from "@gltf-transform/functions";
import { MeshoptEncoder, MeshoptDecoder, MeshoptSimplifier } from "meshoptimizer";
import sharp from "sharp";
import { statSync } from "fs";

const args = process.argv.slice(2);
const [entrada, salida] = args.filter((a, i) => !a.startsWith("--") && !args[i - 1]?.startsWith("--"));
const opcion = (nombre, porDefecto) => {
  const i = args.indexOf(`--${nombre}`);
  return i >= 0 ? Number(args[i + 1]) : porDefecto;
};
const RADIO = opcion("radio", 150);
const TEXTURA = opcion("textura", 1024);
// Mallas con más triángulos que esto se simplifican.
const PESADA = opcion("pesada", 40000);
const SIMPLIFICAR = opcion("simplificar", 0.5);

if (!entrada || !salida) {
  console.log("Uso: node preparar_glb.mjs entrada.glb salida.glb [--radio 150] [--textura 1024]");
  process.exit(1);
}

await MeshoptDecoder.ready;
await MeshoptEncoder.ready;
const io = new NodeIO()
  .registerExtensions(ALL_EXTENSIONS)
  .registerDependencies({ "meshopt.decoder": MeshoptDecoder, "meshopt.encoder": MeshoptEncoder });

const contar = (doc) => {
  let t = 0;
  for (const m of doc.getRoot().listMeshes())
    for (const p of m.listPrimitives()) t += (p.getIndices()?.getCount() ?? p.getAttribute("POSITION").getCount()) / 3;
  return Math.round(t);
};

console.log("1/5 Leyendo…");
const doc = await io.read(entrada);
const root = doc.getRoot();
console.log(`    ${contar(doc).toLocaleString()} triángulos, ${root.listMaterials().length} materiales`);

// Centro robusto: la mediana de todos los vértices (los perdidos no la mueven).
console.log("2/5 Quitando geometría perdida…");
const muestras = [[], [], []];
for (const m of root.listMeshes())
  for (const p of m.listPrimitives()) {
    const a = p.getAttribute("POSITION").getArray();
    for (let i = 0; i < a.length; i += 3 * 50) for (let k = 0; k < 3; k++) muestras[k].push(a[i + k]);
  }
const centro = muestras.map((v) => v.sort((x, y) => x - y)[Math.floor(v.length / 2)]);
let quitados = 0;
for (const m of root.listMeshes())
  for (const p of m.listPrimitives()) {
    const a = p.getAttribute("POSITION").getArray();
    const idx = p.getIndices();
    if (!idx) continue;
    const ia = idx.getArray();
    const lejos = (v) =>
      Math.hypot(a[3 * v] - centro[0], a[3 * v + 1] - centro[1], a[3 * v + 2] - centro[2]) > RADIO;
    const quedan = [];
    for (let t = 0; t < ia.length; t += 3) {
      if (lejos(ia[t]) || lejos(ia[t + 1]) || lejos(ia[t + 2])) quitados++;
      else quedan.push(ia[t], ia[t + 1], ia[t + 2]);
    }
    idx.setArray(new Uint32Array(quedan));
    if (quedan.length === 0) p.dispose();
  }
for (const m of root.listMeshes()) if (m.listPrimitives().length === 0) m.dispose();
console.log(`    ${quitados.toLocaleString()} triángulos fuera de ${RADIO} m del centro`);

console.log("3/5 Renombrando y simplificando…");
root.listMaterials().forEach((mat, i) => mat.setName(`mat-${String(i + 1).padStart(2, "0")}`));
for (const node of root.listNodes()) {
  const mesh = node.getMesh();
  const mat = mesh?.listPrimitives()[0]?.getMaterial();
  node.setName(mat ? `parte-${mat.getName().slice(4)}` : "parte");
  mesh?.setName(node.getName());
}
await doc.transform(prune(), dedup(), weld());
for (const mesh of root.listMeshes()) {
  const tris = mesh
    .listPrimitives()
    .reduce((s, p) => s + (p.getIndices()?.getCount() ?? 0) / 3, 0);
  if (tris < PESADA) continue;
  const ratio = Math.max(0.05, Math.min(SIMPLIFICAR, PESADA / tris));
  for (const prim of mesh.listPrimitives()) {
    simplifyPrimitive(prim, { simplifier: MeshoptSimplifier, ratio, error: 0.002 });
  }
}
console.log(`    ${contar(doc).toLocaleString()} triángulos después de simplificar`);

console.log("4/5 Texturas…");
await doc.transform(
  textureCompress({ encoder: sharp, targetFormat: "webp", resize: [TEXTURA, TEXTURA], quality: 82 })
);

console.log("5/5 Comprimiendo…");
await doc.transform(prune(), reorder({ encoder: MeshoptEncoder }), quantize());
doc.createExtension(EXTMeshoptCompression).setRequired(true).setEncoderOptions({ method: EXTMeshoptCompression.EncoderMethod.QUANTIZE });
await io.write(salida, doc);

const b = getBounds(root.listScenes()[0]);
const tam = b.max.map((v, k) => (v - b.min[k]).toFixed(1));
console.log(`\nListo → ${salida} (${(statSync(salida).size / 1e6).toFixed(1)} MB)`);
console.log(`    tamaño ${tam.join(" × ")} m, de [${b.min.map((v) => v.toFixed(1))}] a [${b.max.map((v) => v.toFixed(1))}]`);
