# StableCraft

**Stable.art's lasso editing, inside PhotoCraft, powered by ComfyUI.**

StableCraft is a companion app for PhotoCraft: draw a lasso around an area, describe
the change, and the result arrives as a **new masked layer**. Everything runs locally
on your own GPU, with ComfyUI as the generation engine.

![Version](https://img.shields.io/badge/version-0.2.16-3b82f6)
![Status](https://img.shields.io/badge/status-working%20MVP-22c55e)
![Platform](https://img.shields.io/badge/platform-Windows%20x64%20%2F%20Linux%20x64-6b7280)
![License](https://img.shields.io/badge/license-MIT-8b5cf6)

## Highlights

- lasso → prompt → edit → PhotoCraft layer;
- layer with **mask and feather**;
- **persistent gallery per layer**: regenerate, compare, switch generations,
  favorites;
- batch up to 16 images, applied as they finish;
- **XYZ plot** tool (sampler, scheduler, steps, denoise, LoRA, CFG, prompt S/R);
- **Tools** window with local **captioning** (image → prompt), a **metadata
  viewer** (A1111 / Forge / ComfyUI) and a 2D **OpenPose** skeleton editor, plus
  a one-click **Purge memory** button;
- reference image;
- optional **pose control** from an OpenPose skeleton (Qwen 2.1 native;
  other profiles greyed out with a reason);
- regeneration works even after the selection is lost;
- **three modes**: EDIT (source image), T2I (text only) and IMG2IMG (Krea 2 fast edit); EDIT by default;
- **LoRA management** with an ergonomic UI and thumbnails;
- **6 model families**, including Krea 2 Turbo GGUF;
- on-demand model manager (**Locate** / **Download**) and automatic check for the
  required custom nodes;
- English/French UI, follows the OS language by default (`language = "auto"`).


<a href="./demo/t2i_forest.png" target="_blank"><img src="./demo/t2i_forest.png" alt="Image 1" width="400"></a> <a href="./demo/DEMO_StableCraft_EDIT.jpg" target="_blank"><img src="./demo/DEMO_StableCraft_EDIT.jpg" alt="Image 2" width="400"></a>


<a href="./demo/DEMO_full.jpg" target="_blank">
  <img src="./demo/DEMO_full.jpg" alt="image info" width="600">
</a>

**▶ [Demo video — 5 min](https://youtu.be/NSQNIQ6Ij0g)**: T2I, object removal, LoRA character, text on a garment, new background.

<a href="https://youtu.be/NSQNIQ6Ij0g" target="_blank">
  <img src="https://i.ytimg.com/vi/NSQNIQ6Ij0g/maxresdefault.jpg" alt="Watch the StableCraft demo" width="640">
</a>

## How it works

StableCraft does not modify or fork PhotoCraft.

PhotoCraft is driven through its **local control channel**: reading the selection,
saving the composite, inserting the layer and creating the mask. ComfyUI is driven over
HTTP. Both applications stay independent and can be updated separately. Compatibility is
checked through the commands exposed by each build, not through a fixed version number.

## Requirements

### Hardware

- Windows 10/11 **x64**, or Linux **x86_64**.
- **GPU-agnostic**: StableCraft drives ComfyUI, so support follows your ComfyUI
  build (NVIDIA/CUDA, AMD/ROCm, Intel Arc/XPU, CPU). It is
  validated on **NVIDIA** with **12 GB of VRAM** (RTX 3080 Ti) and 32 GB of RAM;
  below 12 GB is not validated today (MOSS INT8 may fit with ComfyUI offloading).
- **AMD**: Linux ROCm is the realistic path. On Windows it depends on ComfyUI's
  ROCm/DirectML build and is not validated by StableCraft.
- **Intel Arc and CPU** work as far as ComfyUI does, but are not validated and
  are slower.
- Vendor limits in the bundled workflows:
  - GPU captioning (CapRL/Qwen/JoyCaption) uses a CUDA 13.2
    `llama-cpp-python` wheel on Windows x64 (NVIDIA with a recent driver). On
    AMD/Intel, install a vision-capable build for your backend, or run it on
    CPU; Florence-2 works on every backend.
  - MiniMax H3's **NVFP4** and ConvRot INT4 variants are NVIDIA-oriented; use the
    INT8 / W4A8 variants on other vendors.
  - GGUF profiles need a ComfyUI-GGUF / llama.cpp build that supports your
    backend.

### Software

- **PhotoCraft 0.16.0** or newer.
- **ComfyUI** recent enough: `0.42.1+` for Qwen Image 2.1 and Krea 2,
  `0.43+` for MOSS-Image EDIT, `0.45+` for MiniMax H3 Image.
- **Python 3.11+** with **Tkinter**. ComfyUI's embedded Python cannot be used:
  it is an embeddable build without Tkinter, and StableCraft never writes into
  the ComfyUI environment.

### Models

Weights are **not** bundled. They must be visible to ComfyUI. StableCraft can locate
or download missing files on demand, with explicit confirmation.

| Profile | UNet | Text encoder | VAE | Steps / CFG |
|---|---|---|---|---|
| **FLUX.3 Klein** (default) | `flux-3-image-klein-Q8_0.gguf` | `qwen3vl_4b_fp8_scaled.safetensors` | `flux2_vae.safetensors` | 16 / 1.0 |
| **FLUX.2 Klein 9B** | `flux-2-klein-Distilled-9b-Q8_0.gguf` | `Qwen3-8B-Q4_K_M.gguf` | `flux2_vae.safetensors` | 4 / 1.0 |
| **Krea 2 General Edit** | `krea2_turbo_fp8_scaled.safetensors` + `krea2_general_edit_v2.safetensors` | `qwen3vl_4b_fp8_scaled.safetensors` | `qwen_image_vae.safetensors` | 8 / 1.0 |
| **Krea 2 Identity Edit** | `krea2_turbo_edit-Q4_K_M.gguf` (Q6_K / Q8_0 available) | `qwen3vl_4b_fp8_scaled.safetensors` | `qwen_image_vae.safetensors` | 8 / 1.0 |
| **Krea 2 Turbo (GGUF)** | `Krea-2-Turbo-Q4_K_M.gguf` (Q3–Q8 available) | `qwen3vl_4b_fp8_scaled.safetensors` | `qwen_image_vae.safetensors` | 10 / 1.0 |
| **Qwen Image 2.1** | `qwen_image_2.1_Q4_K_M.gguf` (or Q8_0) | `qwen3vl_8b_w4a8.safetensors` (or INT8) | `qwen_image_2.1_vae_bf16.safetensors` | 25 / 1.0 |
| **MOSS-Image SFT** | `moss_image_sft_int8_convrot.safetensors` | `qwen3.5_9b_w4a8_gptq.safetensors` (or W4A8 5.4 GB / INT8) | `flux2-vae_small.safetensors` | 50 / 3.0 (T2I) · 30 / 4.0 (EDIT) |
| **MiniMax H3 Image** | `minimax_h3_image_pruned_w4a8.safetensors` (or INT8) | `qwen3vl_32b_minimax_h3_int4_convrot.safetensors` (or NVFP4 / INT8) | `minimax_h3_image_vae_fp16.safetensors` | 6 / 1.0 |

Notes:

- **Krea 2 EDIT is experimental**; prefer **General Edit** (base + LoRA) for general
  edits and **Identity Edit** for characters. In T2I, General Edit uses the base alone.
- **Krea 2 `ref_boost > 1`** builds a full `[L,L]` attention bias. StableCraft
  logs a warning above ~4096 tokens; at 1440x2560 (~29k tokens) it is very slow
  and needs ~1.7 GB extra. Set `ref_boost = 1.0` to disable it.
- **Krea 2 keeps your selection resolution** (no automatic downscale). Above
  ~1 MP on 12 GB, the first step can take minutes and ComfyUI may page to shared
  memory. To keep full resolution: set `ref_boost = 1.0`, enable SageAttention
  (`extra_args = ["--use-sage-attention"]`) and/or reserve headroom
  (`extra_args = ["--vram-headroom", "2"]`), or use a smaller Krea 2 quant.
- The tested `Qwen3VL-4B-Instruct-Q4_K_M.gguf` GGUF is not compatible with FLUX.3 or
  Krea 2; use the FP8 file.
- Qwen Image 2.1 uses a dedicated VAE and a Qwen3-VL-8B text encoder. W4A8 is the
  default (6.3 GB); INT8 (9.35 GB) is available for maximum fidelity.
- **MOSS-Image** uses the native ComfyUI INT8 path. W4A8 is the
  default text encoder; the 5.4 GB W4A8 is lighter but community-built, INT8 is
  maximum fidelity. EDIT loads a 297 MB LoRA (GPL-3.0) and needs ComfyUI 0.43+.
  A full scene caption works best; the optional prompt enhancer is not included.
  The community 8-step LoRA is not bundled.
- **MiniMax H3 Image** is natively ~16 MP and is CFG-distilled: 6 steps, CFG 1.0.
  StableCraft scales the crop to 4× its area, clamped to 4–16 MP, with **no 2048 px
  cap** — a full canvas renders near native. It **requires the 32B Qwen3-VL
  encoder** (5120 dims, read at layer 50): the 9B Qwen3.5 is only the optional
  prompt expander and fails in the sampler with
  `mat1 and mat2 shapes cannot be multiplied`. No smaller encoder exists. The
  lightest build is the community INT4 ConvRot (13.3 GB) for ~27 GB of weights in
  total; that needs a recent ComfyUI with the `comfy_kitchen` convrot kernels.
  Reference images are EDIT-only for now.
- **Captioning** is optional and runs entirely inside ComfyUI. **Florence-2**
  (`comfyui-florence2` + a model in `ComfyUI/models/LLM`) is the zero-install
  fallback. Three larger engines are offered by the in-app caption manager and
  installed on demand: **CapRL-Qwen3VL-4B** (default captioner, ~3.2 GB),
  **JoyCaption Beta One 8B** (LoRA tags / NSFW, ~5.4 GB) and
  **Qwen3.5-9B** (generalist + OCR, ~6.6 GB). The two Qwen models use the
  `ComfyUI-QwenVL` GGUF node, JoyCaption uses `ComfyUI-JoyCaption`; both run
  through the vision `llama-cpp-python` wheel embedded in ComfyUI, with no
  separate server. No generation profile needs captioning.

---

## Installation

StableCraft runs from the project folder.

### Installation Windows

Double-click **`InstallStableCraft.bat`** at the repository root.

The installer configures **the current folder**: it detects PhotoCraft and ComfyUI,
creates `user\` and `models\`, writes `config.toml` when needed and adds a
**StableCraft** shortcut. It does not copy anything to AppData or another folder, and
does not download any model.

Once installed, double-click **`StableCraft.bat`** at the repository root (or the
**StableCraft** shortcut) to launch it.

Command line:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File installer\install.ps1
```

If ComfyUI uses a non-default port, pass `-ComfyEndpoint` or edit
`[comfyui] endpoint` in `config.toml` after installation:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File installer\install.ps1 `
  -ComfyEndpoint "http://127.0.0.1:12452"
```

#### ComfyUI Desktop

The installer and launcher detect **Comfy Desktop** builds (Standalone, a
portable/git build added to Desktop, or a build with its own `.venv`) from
`installations.json` and the documented `ComfyUI-Installs` folders. For those
builds StableCraft sets `manage = false` and uses the build's own Python
(`.venv\Scripts\python.exe`), because Desktop owns the process.

If detection misses your build, point `config.toml` at it:

```toml
[comfyui]
endpoint = "http://127.0.0.1:8188"
manage = false
# Folder that contains main.py, or the build folder that contains ComfyUI\main.py.
root = "C:/Users/you/AppData/Local/Comfy-Desktop/ComfyUI-Installs/ComfyUI/ComfyUI"
python = "C:/Users/you/AppData/Local/Comfy-Desktop/ComfyUI-Installs/ComfyUI/ComfyUI/.venv/Scripts/python.exe"
start_command = ""
```

Start the build from Comfy Desktop, then launch StableCraft. Restart it from
Desktop after installing a custom node or the caption vision backend. Models
downloaded by StableCraft go to its own `models\` folder and stay visible
through `extra_model_paths.yaml`; Desktop's shared models stay untouched.

**Existing installs** are repaired automatically: when the paths in
`config.toml` are empty or point to a missing install, the launcher detects the
Desktop build on startup and rewrites `[comfyui]` once (`manage = false`,
`start_command = ""`), so no reinstall is needed. Re-running the installer also
updates those paths, and migrates an old `language = "fr"` to `"auto"` when the
OS is not French.

### Installation Linux

Debian/Ubuntu, Fedora/RHEL and Arch are supported. StableCraft uses a **local venv**
on Linux. Python 3.11+ and Tkinter are required; older distributions are intentionally
not supported.

```bash
bash install.sh
```

The installer installs any missing system packages (Python, Tkinter, venv),
creates `.venv`, installs `prototypes/requirements.txt`, creates `config.toml`
if needed, and adds an application shortcut. It asks before using `sudo`; use
`bash install.sh --yes` for a non-interactive install. It does **not** download
models or modify ComfyUI. Launch with `./StableCraft.sh` or the application
shortcut.

Linux dependencies (installed automatically when missing):

| Distribution | Packages |
|---|---|
| Debian / Ubuntu / Mint | `python3 python3-tk python3-venv` |
| Fedora / RHEL / Rocky / Alma | `python3 python3-tkinter` |
| Arch / Manjaro | `python tk` |

Python **3.11+** is mandatory because StableCraft uses `tomllib`. This excludes
Ubuntu 22.04 (Python 3.10) and RHEL 9 (Python 3.9) unless a newer Python is installed.

> **Fedora 45+ (Python 3.15):** StableCraft itself installs and runs with Python
> 3.15. ComfyUI's dependencies do not all ship Python 3.15 wheels yet
> (`sentencepiece`, `kornia-rs`); use Fedora's `python3.13` (or `python3.14`) for
> ComfyUI's venv.

On Linux, `manage = false` is the default; start ComfyUI yourself.

```toml
[comfyui]
endpoint = "http://127.0.0.1:8188"
manage = false
```

To let StableCraft start it, set `manage = true` and point to the install:

```toml
[comfyui]
endpoint = "http://127.0.0.1:8188"
manage = true
root = "/home/seb/ComfyUI-Installs/ComfyUI"
python = "/home/seb/ComfyUI-Installs/ComfyUI/.venv/bin/python"
# Optional; otherwise <root>/ComfyUI/main.py or <root>/main.py is used.
start_command = ""
# Open a visible terminal for ComfyUI (falls back to the log without a display).
open_console = true
# Extra arguments for main.py. On a CPU-only VM, or to force CPU:
# extra_args = ["--cpu"]
extra_args = []
```

`open_console` opens a desktop terminal when available; otherwise StableCraft writes
`user/logs/comfyui.log`.

PhotoCraft is detected automatically on Linux. If detection fails, set `executable`
manually:

```toml
[photocraft]
executable = "/usr/bin/photocraft"
control_port = 7990
```

Prefer the AppImage, `.deb`, `.rpm` or tarball; the Flatpak sandbox can block
`automation_root`.

If ComfyUI does not see models downloaded by StableCraft, set the installation
folder in `[comfyui] root`: StableCraft will add `extra_model_paths.yaml` there.

### Configuration

The installer creates `config.toml` for you. Paths can stay empty when auto-detection
is enough. The important paths are:

```toml
[photocraft]
executable = "D:/.../photocraft.exe"
control_port = 7990

[comfyui]
endpoint = "http://127.0.0.1:8188"
root = "F:/ComfyUI_windows_portable"
python = "F:/ComfyUI_windows_portable/python_embeded/python.exe"
```

StableCraft uses control port **7990** by default.

The default ComfyUI endpoint is **http://127.0.0.1:8188**, ComfyUI's own default.
If ComfyUI listens on another port, change `endpoint`:

```toml
[comfyui]
endpoint = "http://127.0.0.1:12452"
```

If it crashes, check `user/logs/` (`launcher.log`, `ui.log`, `comfyui.log`).
Missing paths show a clear message; missing models are reported by the UI and open
the model manager.

## Usage

Lasso → prompt → **Generate**; the result becomes a masked StableCraft layer.
In **T2I**, the prompt generates an image at the crop size, then PhotoCraft masks it;
a rectangular selection is preferable.
In **IMG2IMG** (Krea 2 profiles), the crop is VAE-encoded and sampled with the
chosen denoise: 0.4–0.6 preserves the scene, 0.7–0.85 changes more. It stays at
full resolution, uses no reference image or pose, and is much faster than the
Krea 2 EDIT path at high resolution.

Persistent memory per layer: previous generations and settings are remembered.

### Settings

- **Steps / CFG**: forced to `6` / `1.0` for MiniMax H3 Image, whose distilled
  schedule and fused output heads are fixed. More steps add noise, not detail.
- **Purge memory** (next to the negative prompt) unloads ComfyUI's models and
  frees the cached VRAM blocks without restarting it. It is disabled while a
  generation is running.
- Settings are stored per generation; changing them invalidates duplicate detection.

### Gallery and batch

- **Regenerate** updates the same layer; every generation stays in the gallery.
- **Favorites**: the star is stored in `session.json`.
- **Batch**: fixed seed → `seed`, `seed+1`, …; `-1` → random. Each image is
  applied as soon as it is ready.

### XYZ plot

- Separate tool; never writes into the current layer.
- Axes: Sampler, Scheduler, Steps, Denoise (FLUX.2 Klein 9B EDIT), LoRA, CFG,
  Prompt S/R, Negative prompt S/R.
- Comma-separated values; ranges `5-15(+2)` or `5-15[5]`.
- **Prompt S/R**: first value = search text, all values = replacements
  (prompt + negative). **Negative prompt S/R**: negative only.
- X = columns, Y = rows, Z = sub-grids side by side; **fixed seed**.
- Output: `user/xyz/<run>/` (`plot.png`, `plot_z*.png`, `cells/`, `job.json`,
  `cells.json`).

### Tools and captioning

The **Tools** button opens a small catalogue. **XYZ Plot** is there, plus
**Captioning**, which turns any image into a prompt without touching the current
layer or the generation workflow, the **Caption engines** manager, **Metadata**
and **Pose 2D**.

- **Metadata** reads PNG text chunks and JPEG/WebP EXIF. A1111/Forge
  `parameters` are shown as a flat summary; ComfyUI's `prompt`/`workflow` graphs
  are shown as one card per sampler (base, hires, refiner, upscale) with every
  text found in the graph, so multi-prompt workflows are not flattened. A
  folder can be browsed and images can be dropped on the window (Windows drag &
  drop); elsewhere use the file picker.
- **Pose 2D** extracts an OpenPose COCO-18 skeleton from a photo and lets you
  drag the joints, mirror, hide/show points, load/save OpenPose JSON and export
  the black-background control PNG at the selection size. Out-of-frame joints
  are kept and shown as edge diamonds; use the joint button or double-click the
  list to hide one. Extraction is
  optional: it uses a separate `user/runtime/pose-venv` with `rtmlib` +
  `onnxruntime`, installed on demand and never inside ComfyUI. The manual
  editor works without it.

- **Florence-2** (`comfyui-florence2` + a model in `ComfyUI/models/LLM`;
  `Florence-2-base-PromptGen-v2.0` is preferred) is always available and needs no
  extra download.
- **Caption engines** installs the optional models on demand: node, vision
  backend and GGUF files, with progress, cancel and a ComfyUI restart when the
  node has to load. Nothing is installed by `install.ps1` / `install.sh`.
  The Windows build embeds a ready-made vision `llama-cpp-python` wheel; on
  Linux, install the vision backend with the node's own guide, then let the
  manager download the models.
  - **CapRL-Qwen3VL-4B** — default engine: rich generation prompts, plus
    detailed factual descriptions with fewer hallucinations (~3.2 GB).
  - **JoyCaption Beta One 8B** — diffusion captions, booru tags, LoRA datasets
    and NSFW (~5.4 GB).
  - **Qwen3.5-9B** — generalist scene analysis and OCR (~6.6 GB).
- Each engine exposes several formats. Qwen engines start with **Generation
  prompt** (a rich, structured, GPT-like prompt with composition, light,
  atmosphere and style keywords), then **Cinematic prompt** (the same scene
  reimagined as an epic concept-art still, with explicit monumental scale),
  detailed and concise descriptions, tags and scene analysis. JoyCaption offers
  descriptive, casual, factual, SD prompt, booru tags and art-critic styles.
  Florence keeps Description / Mixed prompt / Tags. If a tag run returns prose,
  the text is kept as a description and flagged.
- GPU captioning for CapRL/Qwen/JoyCaption uses the CUDA 13.2 vision wheel on
  Windows x64 (NVIDIA, recent driver). On AMD/Intel, install a backend-matched
  `llama-cpp-python` vision build or run it on CPU; Florence-2 works everywhere.
- The result is editable and can replace or append to the main prompt.
- Each engine is unloaded after the run; if ComfyUI had to free VRAM, the
  generation model reloads on the next run.
- Jobs are stored in `user/caption_jobs/`; the normalized input is
  `user/caption/input.png`.

### Reference image

You can add a reference image; click **Guide** if needed.

### Pose control

OpenPose skeletons are compatible with **Qwen Image 2.1** only.

### LoRA

- **Up to 10 per profile**, strength 0–1, stored per profile and copied into
  `session.json`.
- Folder navigation and thumbnails in the picker; StableCraft never copies model
  files.
- A persistent **Blur NSFW LoRA** checkbox blurs mature previews in both the
  manager and the picker.
- The manager warns on architecture mismatch without blocking.

## Storage

`user/` holds sessions, XYZ runs, captioning jobs and inputs, pending references,
LoRA previews and logs; `models/` holds model files.

## Language

English/French, selector in the header, saved in `config.toml` (`[app] language`),
restart required. A fresh install uses `"auto"` and follows the OS language; set
`"en"` or `"fr"` to force one.

## Updates

Checks the latest GitHub Release at startup. `git pull` also updates the project if
you downloaded it with git.

## Support

Want to support my work? Buy me a Ko-fi! :)

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/sebl4rd)

[ko-fi.com/sebl4rd](https://ko-fi.com/sebl4rd)

## Credits

- **Stable.art** — inspiration for the lasso + prompt experience:
  [isekaidev/stable.art](https://github.com/isekaidev/stable.art).
- **PhotoCraft** — host application and control channel:
  [storytold/photocraft](https://github.com/storytold/photocraft).
- **ComfyUI** — generation engine:
  [comfyanonymous/ComfyUI](https://github.com/comfyanonymous/ComfyUI).
- **FLUX.3 Klein / FLUX.2 Klein** — Black Forest Labs.
- **Krea 2** — Krea.
- **Qwen** — Qwen team, Alibaba.
- **MOSS-Image** — OpenMOSS team, edit LoRA by
  [chinoll](https://huggingface.co/chinoll/Moss-Image-Edit).
- **ComfyUI-GGUF** — [city96/ComfyUI-GGUF](https://github.com/city96/ComfyUI-GGUF).
- **comfyui-krea2edit** — [lbouaraba/comfyui-krea2edit](https://github.com/lbouaraba/comfyui-krea2edit).

StableCraft is not affiliated with Stable.art, PhotoCraft, ComfyUI or any model provider.

## License

StableCraft code is released under the **MIT** license (see [`LICENSE`](LICENSE)).
Models, ComfyUI and PhotoCraft keep their own licenses. No model weights are
distributed in this repository.
