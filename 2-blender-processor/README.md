# 2-blender-processor — MiUnidad360 Blender Asset Processor (prototype)

Prépare un GLB existant pour l'éclairage précalculé (lightmap) :

```
GLB original → Blender (arrière-plan) → UV lightmap → bake Cycles (indirect + AO) → GLB traité + lightmap.png
                                                                                  ↘ comparaison stricte original / résultat
```

Le convertisseur IFC (`1-converter`) et l'application Three.js (`BUILD_YOU_UP`) ne sont **pas modifiés**.
Le GLB d'entrée n'est **jamais** réécrit : son empreinte SHA-256 est vérifiée avant et après le traitement.

**Statut : preuve de concept.** Le traitement a été exécuté de bout en bout sur `zeus3.glb` avec Blender 4.5.16 LTS (résultat : SUCCESS, voir « Résultats de validation »).

---

## 1. Fichiers

| Fichier | Rôle |
|---|---|
| `process.py` | Point d'entrée. Vérifie l'entrée, lance Blender, compare, écrit le manifest. Python standard, sans dépendance. |
| `blender_job.py` | Exécuté **dans** Blender : import, UV, bake, nettoyage, export. Ne pas le lancer directement. |
| `glb_inspect.py` | Lecteur GLB indépendant de Blender, utilisé pour la comparaison. Utilisable seul : `python glb_inspect.py fichier.glb` |
| `config.json` | Tous les réglages (résolution, marge UV, bake, éclairage, chemin Blender). |
| `viewer/index.html` | Page de test Three.js (même version que le site : 0.187). |
| `input/zeus3.glb` | **Copie** de `BUILD_YOU_UP\public\models\zeus3.glb` (identique, SHA-256 `20f9434d…`). |
| `output/` | Résultats (voir plus bas). |
| `logs/` | Un journal par exécution + la commande Blender + le rapport brut de Blender. |

Sorties dans `output/` :

| Fichier | Contenu |
|---|---|
| `zeus3_processed.glb` | GLB avec un canal UV lightmap en plus. Rien d'autre ne change. |
| `lightmap.png` | Éclairage indirect (ciel + rebonds du soleil, **sans** soleil direct), sRGB 8 bits. |
| `ao.png` | Occlusion ambiante, en plus de ce qui était demandé (pour `aoMap` dans Three.js). |
| `manifest.json` | Fichiers, objets, canal UV, résolution, configuration complète, version de Blender, réglages Three.js. |
| `validation_report.json` | Détail de chaque contrôle original / résultat. |
| `original_report.json` | État de référence de l'original (hiérarchie, matériaux, triangles, UV, dimensions). |

## 2. Installation

1. **Blender 4.5 LTS** : https://www.blender.org/download/lts/4-5/ → *Windows – Installer*, options par défaut.
   Le script le trouve tout seul dans `C:\Program Files\Blender Foundation\Blender 4.5\blender.exe`.
   S'il est ailleurs, il suffit d'indiquer le chemin dans `config.json` → `"blender_executable"`.
2. **Python 3.8 ou plus récent.** Celui que vous avez déjà (3.12) suffit, aucun paquet à installer.

Vérification : `"C:\Program Files\Blender Foundation\Blender 4.5\blender.exe" --version` doit afficher `Blender 4.5.x LTS`.

## 3. Exécution

Ouvrir un terminal dans ce dossier, puis :

```
python process.py --input input/zeus3.glb
```

Options : `--resolution 2048`, `--samples 256`, `--blender "C:\chemin\blender.exe"`, `--config autre.json`.
Code de sortie : `0` = SUCCESS, `1` = FAILED.

Durée mesurée pour `zeus3.glb` à 1024 px et 128 échantillons, sur un processeur à 2 cœurs : **environ 4 min 30**. C'est nettement plus rapide sur un PC récent. Le temps est à peu près proportionnel à résolution² × échantillons.

**Repartir d'un autre GLB :** copier le fichier dans `input/` et lancer `python process.py --input input/autre.glb`.
Le GLB doit être **non compressé**. Les fichiers compressés par `gltf-transform meshopt` (sortie par défaut de `convertir.bat`) sont refusés avec un message clair, car Blender ne lit pas cette compression.

## 4. Déroulement

1. **Validation de l'entrée**
   - fichier GLB valide : signature, version, longueur ;
   - mesures de référence : taille, SHA-256, hiérarchie, noms, matériaux, triangles, UV, dimensions ;
   - recherche de Blender et contrôle de sa version ;
   - choix des objets qui recevront la lightmap.
2. **Import dans Blender** (mode arrière-plan, `--factory-startup`), sans fusion de sommets.
3. **UV lightmap** : une nouvelle couche `LightmapUV` est ajoutée sur chaque objet concerné, et les UV d'origine ne sont pas touchées. Smart UV Project suivi d'un packing de **tous les objets dans un seul atlas**, avec une marge exprimée en pixels.
   - Contrôles par rastérisation : aucun texel partagé entre deux triangles, aucun UV hors de [0,1], marge réelle mesurée entre îlots.
   - Les faces qui se replient l'une sur l'autre sont isolées automatiquement dans leur propre îlot (cas réel dans `P0-muros`).
4. **Bake Cycles (CPU)**, en trois passes :
   - **ciel** : lumière directe et rebonds ;
   - **soleil** : rebonds **uniquement**. Le soleil direct n'est jamais baked et reste dynamique dans Three.js ;
   - **AO**.

   L'éclairage est une irradiance (sans la couleur des matériaux), car Three.js multiplie la lightmap par la couleur du matériau.
   Un sol temporaire et la lumière sont ajoutés pour le bake, puis supprimés. Les nœuds image temporaires sont retirés des matériaux, et un contrôle bloque l'export s'il reste la moindre donnée temporaire.
5. **Export GLB** : pas de normales (l'original n'en avait pas), pas d'image intégrée, pas de compression.
6. **Validation** : `glb_inspect.py` relit les deux GLB **sans passer par Blender** et compare :
   - noms, hiérarchie, nombre d'objets et de meshes ;
   - matrices monde, dimensions (par objet et globales) ;
   - affectation des matériaux, couleurs, alpha, métal et rugosité, double face ;
   - nombre de triangles, et **chaque triangle** en position monde (au 0,1 mm, sens des faces compris) ;
   - canaux UV d'origine et canal lightmap ;
   - extras, textures ou extensions ajoutées ;
   - empreinte de l'original.

   Une seule anomalie critique suffit pour que le résultat soit **FAILED**.

## 5. Résultats de validation (exécution réelle, `zeus3.glb`, Blender 4.5.16 LTS)

**SUCCESS : 0 anomalie critique, 1 avertissement.**

| Contrôle | Original | Traité | Statut |
|---|---|---|---|
| Objets / meshes / matériaux | 41 / 41 / 4 | 41 / 41 / 4 | identique |
| Noms et hiérarchie (plate) | — | — | identique |
| Transformations, dimensions (27,40 × 19,60 × 20,01 m) | — | — | identique |
| Matériaux (couleurs, alpha BLEND, double face, rugosité) | — | — | identique |
| Triangles (géométrie comparée triangle par triangle) | 11 352 | 11 348 | 40 objets identiques. `P0-muros` : −4 triangles **de surface nulle** déjà présents dans l'original, retirés par l'import Blender. Aucun triangle visible ne change → avertissement accepté (`validation.allow_degenerate_triangle_removal`) |
| Extras (`processed: true`) | — | — | conservés |
| UV d'origine | aucune | — | rien à préserver |
| UV lightmap | — | `TEXCOORD_0` sur 15 objets | 0 texel en chevauchement, marge ≥ 6 px |
| GLB d'origine | SHA-256 `20f9434d…` | inchangé | OK |

Ce qui change, comme prévu : le nombre de sommets passe de 5 938 à 14 298, à cause des coutures UV. La taille passe de 214 Ko à 361 Ko.

**Test de la comparaison elle-même.** Trois GLB volontairement altérés lui ont été soumis :
- une couleur de matériau modifiée ;
- un objet renommé ;
- un sommet déplacé de 5 cm.

Les trois ont été détectés et marqués FAILED.

**Contrôle visuel dans Three.js 0.187.** La lightmap s'applique correctement : l'orientation et le canal UV sont bons, et l'éclairage du ciel et des rebonds apparaît sur les faces à l'ombre. Le contrôle montre aussi les limites listées ci-dessous.

## 6. Limites connues

- **Testé avec Blender 4.5.16 sous Linux (module `bpy`, même moteur et même exporteur), pas encore avec `blender.exe` sous Windows.** Le premier lancement sur votre PC est le vrai test de cette partie.
- **Le GLB ne contient aucune référence à la lightmap.** glTF n'a pas d'emplacement standard pour une lightmap, et Blender n'en exporte pas. C'est à l'application d'appliquer `lightMap` à partir du manifest (voir section 7).
- **Le canal lightmap est `TEXCOORD_0` pour ce modèle**, parce que l'original n'avait aucune UV. Dans Three.js, il faut donc `lightMap.channel = 0`. Pour un modèle qui a déjà des UV, ce serait `TEXCOORD_1` / `channel = 1`. La valeur est toujours indiquée dans le manifest.
- **La qualité est celle d'un prototype :**
  - à 1024 px, le modèle n'a que **5 px/m** (13 464 m² de surface, 2 018 îlots, 33 % de l'atlas utilisé), d'où un éclairage un peu flou ;
  - un léger bruit, car il n'y a pas de débruitage ;
  - des coutures visibles le long de certaines diagonales de murs.

  Pistes pour la suite : 2048 px, débruitage OIDN, fusion des sommets avant le dépliage UV, exclusion des faces cachées (dessous des dalles et dessus des murs, qui occupent de la place pour rien).
- **Les rebonds du soleil sont calculés pour une seule direction** (azimut 135°, élévation 45°, réglable). Si le soleil bouge dans Three.js, le soleil direct suit mais pas ses rebonds.
- **Les objets transparents (volumes APT-*, baranda) sont exclus** : ils ne reçoivent pas de lightmap et ne bloquent pas la lumière pendant le bake. C'est voulu, et réglable dans `selection`.
- **L'intensité est calibrée seulement comme point de départ** : `lightMapIntensity = π × encode_max`. Le réglage final se fait à l'œil avec le tone mapping du site. Environ 0,5 % des texels sont saturés par l'encodage PNG 8 bits.
- **Formats non gérés :** GLB compressés (meshopt, Draco), accessors *sparse*, buffers externes. Ils sont refusés avec un message explicite.

## 7. Tester le GLB exporté

**Visualiseur fourni.** Les fichiers doivent être servis en HTTP : l'ouverture directe du fichier ne fonctionne pas.

```
cd C:\Users\lione\Documents\MIUNIDAD360_PIPELINES\2-blender-processor
python -m http.server 8000
```

Ouvrir ensuite http://localhost:8000/viewer/. La page offre :
- le choix entre l'original et le GLB traité ;
- l'activation séparée de la lightmap, de l'AO, du soleil et de la lumière ambiante classique ;
- un curseur d'intensité.

Three.js est chargé depuis le CDN jsDelivr, il faut donc une connexion Internet.

**Vérification de structure sans 3D :** https://gltf-viewer.donmccurdy.com. Glisser `zeus3_processed.glb` : le modèle doit être identique à l'original.

**Intégration dans React Three Fiber** (à faire plus tard, dans l'application) :

```js
const lm = useTexture('/models/lightmap.png')
lm.flipY = false
lm.colorSpace = THREE.SRGBColorSpace
lm.channel = manifest.lightmap.threejs.channel      // 0 pour zeus3
scene.traverse(o => {
  if (o.isMesh && manifest.objects.with_lightmap.includes(o.name)) {
    o.material = o.material.clone()
    o.material.lightMap = lm
    o.material.lightMapIntensity = manifest.lightmap.threejs.lightMapIntensity_start
  }
})
// Retirer (ou fortement baisser) la lumière ambiante / hemisphere sur ces objets : la lightmap la remplace.
// Le DirectionalLight (soleil) reste tel quel.
```
