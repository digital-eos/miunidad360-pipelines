# MIUNIDAD360_PIPELINES

Outils qui préparent les modèles 3D pour le site MiUnidad360 (`Documents\DIGITAL-EOS\clients\miunidad360\web`).
Chaque dossier est indépendant ; les numéros donnent l'ordre dans le pipeline.

```
IFC / plans PDF ──► 1-converter ──► GLB ──► 2-blender-processor ──► GLB + lightmap ──► BUILD_YOU_UP (Three.js)
```

| Dossier | Contenu | Doc |
|---|---|---|
| `1-converter` | Copie de `Documents\DIGITAL-EOS\clients\miunidad360\_archive-conversor` : IFC → GLB + data.json, maquette depuis plans PDF, nettoyage GLB | `LISEZMOI.txt` |
| `2-blender-processor` | Prototype : UV lightmap + bake Blender (indirect + AO) + validation stricte | `README.md` |

## Mise en route de 1-converter (une fois)

La copie ne contient ni `.venv` ni `node_modules` : ils contenaient des chemins vers l'ancien dossier.
Double-cliquer sur `1-converter\instalar.bat` pour les recréer, puis tester un `convertir.bat`.
L'ancien dossier `Documents\DIGITAL-EOS\clients\miunidad360\_archive-conversor` n'a pas été touché : le supprimer ou l'archiver
vous-même une fois la copie validée.

Remarque : dans `LISEZMOI.txt`, la commande de `maqueta_planos.py` a perdu ses barres obliques. La bonne commande :

```
.venv\Scripts\python.exe maqueta_planos.py proyectos\zeus3.json --salida C:\Users\lione\Documents\DIGITAL-EOS\clients\miunidad360\web
```

## Important pour 2-blender-processor

Il faut lui donner un GLB **non compressé**. `convertir.bat` compresse en meshopt par défaut ;
`maqueta_planos.py` produit un GLB non compressé (c'est le cas de `zeus3.glb`).
