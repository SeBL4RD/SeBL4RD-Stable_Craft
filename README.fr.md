# StableCraft

**L'édition par lasso de Stable.art, dans PhotoCraft, avec ComfyUI.**

StableCraft est une application compagne pour PhotoCraft : on entoure une zone au
lasso, on décrit le changement, et le résultat arrive dans un **nouveau calque masqué**.
Tout tourne en local, sur son propre GPU, avec ComfyUI comme moteur de génération.

![Version](https://img.shields.io/badge/version-0.2.15-3b82f6)
![Statut](https://img.shields.io/badge/statut-MVP%20fonctionnel-22c55e)
![Plateforme](https://img.shields.io/badge/plateforme-Windows%20x64%20%2F%20Linux%20x64-6b7280)
![Licence](https://img.shields.io/badge/licence-MIT-8b5cf6)

## Présentation

- lasso → prompt → édition → calque PhotoCraft ;
- calque avec **masque et feather** ;
- **galerie persistante par calque** : régénérer, comparer, changer de génération,
  favoris ;
- génération par lot jusqu'à 16 images, appliquées dès qu'elles sont prêtes ;
- outil **XYZ Plot** (sampler, scheduler, steps, denoise, LoRA, CFG, prompt S/R) ;
- fenêtre **Outils** avec **captioning** local (image → prompt), un **viewer de
  métadonnées** (A1111 / Forge / ComfyUI) et un éditeur de squelette
  **OpenPose 2D**, plus un bouton **Purge memory** ;
- image de référence ;
- **contrôle de pose** optionnel depuis un squelette OpenPose (Qwen 2.1 natif ;
  les autres profils sont grisés avec une raison) ;
- régénération possible même si la sélection a été perdue ;
- **trois modes** : EDIT (image source), T2I (texte seul) et IMG2IMG (retouche rapide Krea 2), EDIT par défaut ;
- **gestion des LoRA** avec une UI ergonomique et des miniatures ;
- **6 familles de modèles**, dont Krea 2 Turbo GGUF ;
- gestionnaire de modèles à la demande (**Localiser** / **Télécharger**) et vérification
  automatique des nœuds custom requis ;
- UI anglais/français, langue du système par défaut (`language = "auto"`).


<a href="./demo/t2i_forest.png" target="_blank"><img src="./demo/t2i_forest.png" alt="Image 1" width="400"></a> <a href="./demo/DEMO_StableCraft_EDIT.jpg" target="_blank"><img src="./demo/DEMO_StableCraft_EDIT.jpg" alt="Image 2" width="400"></a>


<a href="./demo/DEMO_full.jpg" target="_blank">
  <img src="./demo/DEMO_full.jpg" alt="image info" width="600">
</a>

**▶ [Vidéo de démonstration — 5 min](https://youtu.be/NSQNIQ6Ij0g)** : T2I, suppression d'objet, personnage en LoRA, texte sur le vêtement, nouvel arrière-plan.

<a href="https://youtu.be/NSQNIQ6Ij0g" target="_blank">
  <img src="https://i.ytimg.com/vi/NSQNIQ6Ij0g/maxresdefault.jpg" alt="Voir la démonstration StableCraft" width="640">
</a>

## Fondement

StableCraft ne modifie pas PhotoCraft et n'est pas un fork.

PhotoCraft est piloté par son **control channel local** : lecture de la sélection,
sauvegarde du composite, insertion du calque, création du masque. ComfyUI est piloté en
HTTP. Les deux applications restent indépendantes et peuvent être mises à jour
séparément. La compatibilité est vérifiée par les commandes disponibles, pas par un
numéro de version figé.

## Dépendances

### Matériel

- Windows 10/11 **x64**, ou Linux **x86_64**.
- **Indépendant du GPU** : StableCraft pilote ComfyUI, donc le support suit ton
  build ComfyUI (NVIDIA/CUDA, AMD/ROCm, Intel Arc/XPU, CPU). C'est
  validé sur **NVIDIA** avec **12 Go de VRAM** (RTX 3080 Ti) et 32 Go de RAM ;
  en dessous de 12 Go ce n'est pas validé aujourd'hui (MOSS INT8 peut passer
  avec l'offloading ComfyUI).
- **AMD** : sous Linux, ROCm est la voie réaliste. Sous Windows, cela dépend du
  build ROCm/DirectML de ComfyUI et n'est pas validé par StableCraft.
- **Intel Arc et CPU** fonctionnent dans la mesure où ComfyUI fonctionne, mais ne
  sont pas validés et sont plus lents.
- Limites liées au matériel dans les workflows fournis :
  - Le captioning GPU (CapRL/Qwen/JoyCaption) passe par un wheel CUDA 13.2 de
    `llama-cpp-python` sous Windows x64 (NVIDIA avec un pilote récent). Sur
    AMD/Intel, installe un build vision adapté à ton backend, ou fais tourner
    sur CPU ; Florence-2 fonctionne partout.
  - Les variantes **NVFP4** et ConvRot INT4 de MiniMax H3 sont orientées NVIDIA ;
    utilise INT8 / W4A8 sur les autres GPU.
  - Les profils GGUF nécessitent un build ComfyUI-GGUF / llama.cpp compatible
    avec ton backend.

### Logiciel

- **PhotoCraft 0.16.0** ou supérieur.
- **ComfyUI** assez récent : `0.42.1+` pour Qwen Image 2.1 et Krea 2,
  `0.43+` pour MOSS-Image EDIT, `0.45+` pour MiniMax H3 Image.
- **Python 3.11+** avec **Tkinter**. Le Python embarqué de ComfyUI ne peut pas
  être utilisé : c'est une build « embeddable » sans Tkinter, et StableCraft
  n'écrit jamais dans l'environnement ComfyUI.

### Modèles

Les poids ne sont **pas** fournis. Ils doivent être visibles par ComfyUI.
StableCraft peut localiser ou télécharger les fichiers manquants à la demande, avec
confirmation explicite.

| Profil | UNet | Text encoder | VAE | Steps / CFG |
|---|---|---|---|---|
| **FLUX.3 Klein** (défaut) | `flux-3-image-klein-Q8_0.gguf` | `qwen3vl_4b_fp8_scaled.safetensors` | `flux2_vae.safetensors` | 16 / 1.0 |
| **FLUX.2 Klein 9B** | `flux-2-klein-Distilled-9b-Q8_0.gguf` | `Qwen3-8B-Q4_K_M.gguf` | `flux2_vae.safetensors` | 4 / 1.0 |
| **Krea 2 General Edit** | `krea2_turbo_fp8_scaled.safetensors` + `krea2_general_edit_v2.safetensors` | `qwen3vl_4b_fp8_scaled.safetensors` | `qwen_image_vae.safetensors` | 8 / 1.0 |
| **Krea 2 Identity Edit** | `krea2_turbo_edit-Q4_K_M.gguf` (Q6_K / Q8_0 disponibles) | `qwen3vl_4b_fp8_scaled.safetensors` | `qwen_image_vae.safetensors` | 8 / 1.0 |
| **Krea 2 Turbo (GGUF)** | `Krea-2-Turbo-Q4_K_M.gguf` (Q3–Q8 disponibles) | `qwen3vl_4b_fp8_scaled.safetensors` | `qwen_image_vae.safetensors` | 10 / 1.0 |
| **Qwen Image 2.1** | `qwen_image_2.1_Q4_K_M.gguf` (ou Q8_0) | `qwen3vl_8b_w4a8.safetensors` (ou INT8) | `qwen_image_2.1_vae_bf16.safetensors` | 25 / 1.0 |
| **MOSS-Image SFT** | `moss_image_sft_int8_convrot.safetensors` | `qwen3.5_9b_w4a8_gptq.safetensors` (ou W4A8 5,4 Go / INT8) | `flux2-vae_small.safetensors` | 50 / 3.0 (T2I) · 30 / 4.0 (EDIT) |
| **MiniMax H3 Image** | `minimax_h3_image_pruned_w4a8.safetensors` (ou INT8) | `qwen3vl_32b_minimax_h3_int4_convrot.safetensors` (ou NVFP4 / INT8) | `minimax_h3_image_vae_fp16.safetensors` | 6 / 1.0 |

Notes :

- **Krea 2 EDIT est expérimental** ; préférez **General Edit** (base + LoRA) pour
  l'édition générale et **Identity Edit** pour les personnages. En T2I, General Edit
  utilise la base seule.
- **Krea 2 `ref_boost > 1`** construit un biais d'attention `[L,L]` complet.
  StableCraft logue un avertissement au-delà de ~4096 tokens ; à 1440x2560
  (~29k tokens) c'est très lent et il faut ~1,7 Go de VRAM en plus. Mets
  `ref_boost = 1.0` pour le désactiver.
- **Krea 2 conserve la résolution de ta sélection** (aucun downscale
  automatique). Au-delà de ~1 MP sur 12 Go, le premier step peut prendre
  plusieurs minutes et ComfyUI peut paginer en mémoire partagée. Pour garder la
  résolution : `ref_boost = 1.0`, active SageAttention
  (`extra_args = ["--use-sage-attention"]`) et/ou réserve de la VRAM
  (`extra_args = ["--vram-headroom", "2"]`), ou utilise un quant Krea 2 plus
  petit.
- Le GGUF `Qwen3VL-4B-Instruct-Q4_K_M.gguf` testé n'est compatible ni avec FLUX.3 ni
  avec Krea 2 ; utilisez le FP8.
- Qwen Image 2.1 utilise un VAE dédié et un text encoder Qwen3-VL-8B. W4A8 est la
  valeur par défaut (6,3 Go) ; INT8 (9,35 Go) est disponible pour plus de fidélité.
- **MOSS-Image** passe par le chemin INT8 natif de ComfyUI.
  W4A8 est le text encoder par défaut ; le W4A8 5,4 Go est plus léger mais
  communautaire, INT8 est la fidélité maximale. EDIT charge un LoRA de 297 Mo
  (GPL-3.0) et nécessite ComfyUI 0.43+. Une description complète de la scène donne
  les meilleurs résultats ; l'enhancer de prompt optionnel n'est pas inclus. Le
  LoRA 8-step communautaire n'est pas fourni.
- **MiniMax H3 Image** est natif ~16 MP et distillé sans CFG : 6 steps, CFG 1.0.
  StableCraft met le crop à l'échelle 4× sa surface, bornée entre 4 et 16 MP, **sans
  plafond à 2048 px** : un canvas plein rend quasiment en natif. Il **exige
  l'encodeur Qwen3-VL 32B** (dimension 5120, lu à la couche 50) : le 9B Qwen3.5
  n'est que l'expandeur de prompt optionnel et échoue dans le sampler avec
  `mat1 and mat2 shapes cannot be multiplied`. Aucun encodeur plus petit n'existe.
  La version la plus légère est l'INT4 ConvRot communautaire (13,3 Go), soit
  ~27 Go de poids au total ; il faut un ComfyUI récent avec les kernels
  `comfy_kitchen` convrot. Les images de référence sont réservées au mode EDIT
  pour l'instant.
- Le **captioning** est optionnel et tourne entièrement dans ComfyUI.
  **Florence-2** (`comfyui-florence2` + un modèle dans `ComfyUI/models/LLM`)
  reste la solution sans installation. Le gestionnaire de moteurs intégré
  propose trois moteurs plus gros, installés à la demande :
  **CapRL-Qwen3VL-4B** (captioner par défaut, ~3,2 Go),
  **JoyCaption Beta One 8B** (tags LoRA / NSFW, ~5,4 Go) et
  **Qwen3.5-9B** (généraliste + OCR, ~6,6 Go). Les deux Qwen passent par le nœud
  GGUF `ComfyUI-QwenVL`, JoyCaption par `ComfyUI-JoyCaption` ; le backend vision
  `llama-cpp-python` est embarqué dans ComfyUI, sans serveur séparé. Aucun profil
  de génération n'en dépend.

---

## Installation

StableCraft s'exécute depuis le dossier du projet.

### Installation Windows

Double-cliquez sur **`InstallStableCraft.bat`** à la racine du projet.

L'installateur configure **le dossier courant** : il détecte PhotoCraft et ComfyUI,
crée `user\` et `models\`, écrit `config.toml` si nécessaire et ajoute un raccourci
**StableCraft** sur votre bureau (et menu démarrer).
Lancez votre raccourci StableCraft : il lancera ComfyUI, PhotoCraft et StableCraft.
Vous pouvez aussi double-cliquer sur **`StableCraft.bat`** à la racine du projet.

Ou, en ligne de commande :

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File installer\install.ps1
```

Si ComfyUI utilise un autre port, passez `-ComfyEndpoint` ou modifiez
`[comfyui] endpoint` dans `config.toml` après l'installation :

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File installer\install.ps1 `
  -ComfyEndpoint "http://127.0.0.1:12452"
```

#### ComfyUI Desktop

L'installateur et le lanceur détectent les builds **Comfy Desktop** (Standalone,
build portable/git ajouté à Desktop, ou build avec son propre `.venv`) via
`installations.json` et les dossiers `ComfyUI-Installs`. Pour ces builds,
StableCraft écrit `manage = false` et utilise le Python du build
(`.venv\Scripts\python.exe`), car c'est Desktop qui gère le processus.

Si la détection rate votre build, pointez `config.toml` dessus :

```toml
[comfyui]
endpoint = "http://127.0.0.1:8188"
manage = false
# Dossier qui contient main.py, ou dossier de build qui contient ComfyUI\main.py.
root = "C:/Users/vous/AppData/Local/Comfy-Desktop/ComfyUI-Installs/ComfyUI/ComfyUI"
python = "C:/Users/vous/AppData/Local/Comfy-Desktop/ComfyUI-Installs/ComfyUI/ComfyUI/.venv/Scripts/python.exe"
start_command = ""
```

Démarrez le build depuis Comfy Desktop, puis lancez StableCraft. Redémarrez-le
depuis Desktop après l'installation d'un nœud custom ou du backend vision de
captioning. Les modèles téléchargés par StableCraft vont dans son dossier
`models\` et restent visibles via `extra_model_paths.yaml` ; les modèles
partagés de Desktop ne sont pas touchés.

**Les installations existantes** sont réparées automatiquement : si les chemins
de `config.toml` sont vides ou pointent vers une installation absente, le
lanceur détecte le build Desktop au démarrage et réécrit `[comfyui]` une fois
(`manage = false`, `start_command = ""`), sans réinstallation. Relancer
l'installateur met aussi ces chemins à jour, et migre un ancien
`language = "fr"` vers `"auto"` si l'OS n'est pas français.

### Installation Linux

Debian/Ubuntu, Fedora/RHEL et Arch sont pris en charge. Sous Linux, StableCraft utilise
un **venv local**. Python 3.11+ et Tkinter sont obligatoires ; les distributions plus
anciennes ne sont volontairement pas prises en charge.

```bash
bash install.sh
```

L'installateur installe les paquets système manquants (Python, Tkinter, venv),
crée `.venv`, installe `prototypes/requirements.txt`, crée `config.toml` si
nécessaire et ajoute un raccourci applicatif. Il demande l'autorisation avant
d'utiliser `sudo` ; utilisez `bash install.sh --yes` pour une installation sans
confirmation. Il ne télécharge aucun modèle et ne modifie pas ComfyUI. Lancez avec
`./StableCraft.sh` ou le raccourci applicatif.

Dépendances Linux (installées automatiquement si absentes) :

| Distribution | Paquets |
|---|---|
| Debian / Ubuntu / Mint | `python3 python3-tk python3-venv` |
| Fedora / RHEL / Rocky / Alma | `python3 python3-tkinter` |
| Arch / Manjaro | `python tk` |

Python **3.11+** est obligatoire car StableCraft utilise `tomllib`. Cela exclut
Ubuntu 22.04 (Python 3.10) et RHEL 9 (Python 3.9) sans installation d'un Python plus
récent.

> **Fedora 45+ (Python 3.15) :** StableCraft s'installe et fonctionne avec Python
> 3.15. Les dépendances de ComfyUI n'ont pas encore toutes de wheels Python 3.15
> (`sentencepiece`, `kornia-rs`) ; utilisez le `python3.13` (ou `python3.14`) de
> Fedora pour le venv de ComfyUI.

Sous Linux, `manage = false` est la valeur par défaut ; démarrez ComfyUI vous-même.

```toml
[comfyui]
endpoint = "http://127.0.0.1:8188"
manage = false
```

Pour que StableCraft le démarre, passez `manage = true` et pointez l'installation :

```toml
[comfyui]
endpoint = "http://127.0.0.1:8188"
manage = true
root = "/home/seb/ComfyUI-Installs/ComfyUI"
python = "/home/seb/ComfyUI-Installs/ComfyUI/.venv/bin/python"
# Optionnel ; sinon <root>/ComfyUI/main.py ou <root>/main.py est utilisé.
start_command = ""
# Ouvrir un terminal visible pour ComfyUI (sinon sortie dans le log).
open_console = true
# Arguments supplémentaires pour main.py. Sur une VM sans GPU, ou pour forcer le CPU :
# extra_args = ["--cpu"]
extra_args = []
```

`open_console` ouvre un terminal du bureau si disponible ; sinon StableCraft écrit
dans `user/logs/comfyui.log`.

PhotoCraft est détecté automatiquement sous Linux. S'il n'est pas détecté
correctement, renseignez `executable` manuellement :

```toml
[photocraft]
executable = "/usr/bin/photocraft"
control_port = 7990
```

Préférez l'AppImage, le `.deb`, le `.rpm` ou le tarball ; le sandbox Flatpak peut
bloquer `automation_root`.

Si ComfyUI ne voit pas les modèles téléchargés par StableCraft, renseignez le
dossier d'installation dans `[comfyui] root` : StableCraft y ajoutera
`extra_model_paths.yaml`.

### Configuration

L'installateur crée `config.toml` pour vous. Les chemins peuvent rester vides si
l'auto-détection suffit. Les chemins importants :

```toml
[photocraft]
executable = "D:/.../photocraft.exe"
control_port = 7990

[comfyui]
endpoint = "http://127.0.0.1:8188"
root = "F:/ComfyUI_windows_portable"
python = "F:/ComfyUI_windows_portable/python_embeded/python.exe"
```

Le port de contrôle utilisé par StableCraft est par défaut **7990**.

L'endpoint ComfyUI par défaut est **http://127.0.0.1:8188**, le port par défaut de
ComfyUI. Si votre ComfyUI écoute sur un autre port, changez `endpoint` :

```toml
[comfyui]
endpoint = "http://127.0.0.1:12452"
```

En cas de crash, consultez `user/logs/` (`launcher.log`, `ui.log`, `comfyui.log`).
Un chemin manquant affiche un message clair ; les modèles manquants sont signalés par
l'UI et ouvrent le gestionnaire.

## Utilisation

Lasso → prompt → **Générer** ; le résultat devient un calque StableCraft masqué.
En **T2I**, le prompt génère une image au format du crop, puis PhotoCraft la masque ;
une sélection rectangulaire est préférable.
En **IMG2IMG** (profils Krea 2), le crop est encodé par le VAE puis échantillonné
avec le denoise choisi : 0.4–0.6 conserve la scène, 0.7–0.85 change davantage.
La résolution reste pleine, sans image de référence ni pose, et c'est beaucoup
plus rapide que l'EDIT Krea 2 en haute résolution.

Mémoire persistante par calque : les générations et les réglages précédents sont
mémorisés.

### Réglages

- **Steps / CFG** : forcés à `6` / `1.0` pour MiniMax H3 Image, dont le planning
  distillé et les têtes de sortie fusionnées sont fixes. Plus de steps ajoute du
  bruit, pas du détail.
- **Purge memory** (à côté du negative prompt) décharge les modèles de ComfyUI et
  libère les blocs de VRAM en cache, sans redémarrer ComfyUI. Le bouton est
  désactivé pendant une génération.
- Réglages enregistrés par génération ; les modifier invalide la détection de doublon.

### Galerie et lot

- **Régénérer** met à jour le même calque ; chaque génération reste dans la galerie.
- **Favoris** : étoile enregistrée dans `session.json`.
- **Lot** : seed fixe → `seed`, `seed+1`, … ; `-1` → aléatoire. Chaque image est
  appliquée dès qu'elle est prête.

### XYZ Plot

- Outil séparé ; il n'écrit jamais dans le calque courant.
- Axes : Sampler, Scheduler, Steps, Denoise (FLUX.2 Klein 9B EDIT), LoRA, CFG,
  Prompt S/R, Negative prompt S/R.
- Valeurs séparées par des virgules ; plages `5-15(+2)` ou `5-15[5]`.
- **Prompt S/R** : 1re valeur = texte recherché, toutes = remplacements
  (prompt + negative). **Negative prompt S/R** : negative uniquement.
- X = colonnes, Y = lignes, Z = sous-tableaux côte à côte ; **seed fixe**.
- Sortie : `user/xyz/<run>/` (`plot.png`, `plot_z*.png`, `cells/`, `job.json`,
  `cells.json`).

### Outils et captioning

Le bouton **Outils** ouvre un petit catalogue. On y trouve **XYZ Plot**, puis
**Captioning**, qui transforme n'importe quelle image en prompt sans toucher au
calque courant ni au workflow de génération, le gestionnaire
**Moteurs de captioning**, **Métadonnées** et **Pose 2D**.

- **Métadonnées** lit les chunks PNG et l'EXIF des JPEG/WebP. Les `parameters`
  A1111/Forge sont affichés à plat ; les graphes ComfyUI `prompt`/`workflow`
  deviennent une carte par sampler (base, hires, refiner, upscale) avec tous les
  textes du graphe, sans écraser les workflows multi-prompt. On peut parcourir
  un dossier et glisser une image sur la fenêtre (drag & drop Windows) ; ailleurs,
  utilise le sélecteur de fichiers.
- **Pose 2D** extrait un squelette OpenPose COCO-18 d'une photo, permet de
  déplacer les articulations, faire un miroir, masquer/afficher des points,
  charger/sauver le JSON OpenPose et exporter le PNG de contrôle sur fond noir à
  la taille de la sélection. Les articulations hors champ sont conservées et
  affichées en losange sur le bord ; utilise le bouton ou le double-clic dans la
  liste pour en masquer une. L'extraction est optionnelle : elle utilise un
  environnement séparé `user/runtime/pose-venv` avec `rtmlib` + `onnxruntime`,
  installé à la demande et jamais dans ComfyUI. L'éditeur manuel fonctionne sans.

- **Florence-2** (`comfyui-florence2` + un modèle dans `ComfyUI/models/LLM` ;
  `Florence-2-base-PromptGen-v2.0` est préféré) reste disponible sans
  téléchargement supplémentaire.
- **Moteurs de captioning** installe les moteurs optionnels à la demande :
  nœud, backend vision et fichiers GGUF, avec progression, annulation et
  redémarrage de ComfyUI quand le nœud doit se charger. Rien n'est installé par
  `install.ps1` / `install.sh`. Sous Windows, le wheel vision
  `llama-cpp-python` est fourni ; sous Linux, installe le backend vision avec
  le guide du nœud, puis laisse le gestionnaire télécharger les modèles.
  - **CapRL-Qwen3VL-4B** — moteur par défaut : prompts génératifs riches, plus
    des descriptions détaillées et factuelles avec moins d'hallucinations
    (~3,2 Go).
  - **JoyCaption Beta One 8B** — captions de diffusion, tags booru, datasets
    LoRA et NSFW (~5,4 Go).
  - **Qwen3.5-9B** — analyse de scène généraliste et OCR (~6,6 Go).
- Chaque moteur propose plusieurs formats. Les moteurs Qwen commencent par
  **Prompt génératif** (un prompt riche et structuré, façon GPT, avec
  composition, lumière, ambiance et mots-clés de style), puis **Prompt
  cinématique** (la même scène réimaginée en concept-art épique, avec une
  échelle monumentale explicite), description détaillée, concise, tags et
  analyse de scène. JoyCaption propose descriptif, décontracté, factuel,
  prompt SD, tags booru et critique d'art. Florence garde Description / Prompt
  mixte / Tags. Si une passe « tags » renvoie de la prose, le texte est conservé
  comme description et signalé.
- Le captioning GPU de CapRL/Qwen/JoyCaption utilise le wheel vision CUDA 13.2
  sous Windows x64 (NVIDIA, pilote récent). Sur AMD/Intel, installe un build
  vision `llama-cpp-python` adapté à ton backend ou utilise le CPU ; Florence-2
  fonctionne partout.
- Le résultat est modifiable et peut remplacer ou compléter le prompt principal.
- Chaque moteur est déchargé après l'analyse. Si ComfyUI a dû libérer de la
  VRAM, le modèle de génération se recharge à la génération suivante.
- Les jobs sont dans `user/caption_jobs/` ; l'image normalisée est
  `user/caption/input.png`.

### Image de référence

Vous pouvez ajouter une image de référence ; cliquez sur **Guide** en cas de besoin.

### Contrôle de pose

Les squelettes OpenPose ne sont compatibles qu'avec **Qwen Image 2.1**.

### LoRA

- **10 max par profil**, force 0–1, enregistrée par profil et copiée dans
  `session.json`.
- Sélecteur avec navigation par dossiers et miniatures ; StableCraft ne copie
  aucun fichier.
- Une case **Flouter les LoRA NSFW** persistante floute les aperçus matures dans le
  gestionnaire et le sélecteur.
- Le gestionnaire avertit en cas d'architecture incompatible, sans bloquer.

## Stockage

`user/` contient les sessions, les plots XYZ, les jobs et entrées de captioning,
les références en attente, les aperçus LoRA et les journaux ; `models/` contient
les modèles.

## Langue

Anglais/français, sélecteur dans l'en-tête, enregistré dans `config.toml`
(`[app] language`), redémarrage requis. Une installation neuve utilise `"auto"`
et suit la langue du système ; mets `"en"` ou `"fr"` pour forcer.

## Mises à jour

Vérification de la dernière Release GitHub au démarrage. `git pull` permet également
de mettre à jour si vous avez téléchargé ce projet avec git.

## Soutien

Vous souhaitez soutenir mon travail ? Payez-moi un Ko-fi ! :)

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/sebl4rd)

[ko-fi.com/sebl4rd](https://ko-fi.com/sebl4rd)

## Crédits

- **Stable.art** — inspiration pour l'expérience lasso + prompt :
  [isekaidev/stable.art](https://github.com/isekaidev/stable.art).
- **PhotoCraft** — application hôte et control channel :
  [storytold/photocraft](https://github.com/storytold/photocraft).
- **ComfyUI** — moteur de génération :
  [comfyanonymous/ComfyUI](https://github.com/comfyanonymous/ComfyUI).
- **FLUX.3 Klein / FLUX.2 Klein** — Black Forest Labs.
- **Krea 2** — Krea.
- **Qwen** — équipe Qwen, Alibaba.
- **MOSS-Image** — équipe OpenMOSS, LoRA d'édition par
  [chinoll](https://huggingface.co/chinoll/Moss-Image-Edit).
- **ComfyUI-GGUF** — [city96/ComfyUI-GGUF](https://github.com/city96/ComfyUI-GGUF).
- **comfyui-krea2edit** — [lbouaraba/comfyui-krea2edit](https://github.com/lbouaraba/comfyui-krea2edit).

StableCraft n'est affilié ni à Stable.art, ni à PhotoCraft, ni à ComfyUI, ni aux
fournisseurs de modèles.

## Licence

Le code de StableCraft est sous licence **MIT** (voir [`LICENSE`](LICENSE)).
Les modèles, ComfyUI et PhotoCraft conservent leurs licences respectives. Aucun poids
de modèle n'est distribué dans ce dépôt.
