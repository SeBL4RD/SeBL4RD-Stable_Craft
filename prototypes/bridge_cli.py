"""StableCraft bridge CLI (proof of concept).

Runs the full loop against a live PhotoCraft and ComfyUI:

    selection in PhotoCraft
      -> save composite
      -> crop with context
      -> FLUX.3 Klein edit in ComfyUI
      -> insert result as a new layer at the crop offset
      -> layer mask from the selection, feathered
      -> restore the selection

PhotoCraft must be running with the control channel. ComfyUI must be running with
the FLUX.3 models. See config.example.toml.

Usage:
    python prototypes/bridge_cli.py --prompt "Change the dress to royal blue"

    # geometry only, no ComfyUI call
    python prototypes/bridge_cli.py --prompt "..." --dry-run

    # generate, do not insert into PhotoCraft
    python prototypes/bridge_cli.py --prompt "..." --no-apply
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import random
import re
import shutil
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parent))
from caption_engines import ENGINE_BY_ID, style_by_id  # noqa: E402
from comfy_progress import ComfyProgress  # noqa: E402
from control_client import ControlClient, ControlError, read_token  # noqa: E402
from models_tools import resolve_filename  # noqa: E402
from reference_image import normalize_reference  # noqa: E402
from session_store import SessionStore, session_layer_name  # noqa: E402
from xyz_axes import (  # noqa: E402
    AXIS_IDS,
    AXIS_TYPES,
    axis_label,
    describe_axis,
    format_value,
    parse_values,
    sr_search,
    type_info,
)
from xyz_plot import compose_plot  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

KREA_PROFILES = {"krea2_edit", "krea2_general_edit", "krea2_turbo"}
IMG2IMG_PROFILES = KREA_PROFILES
KREA2_TURBO_PROFILE = "krea2_turbo"
KREA2_POSE_LORA = "Krea2\\krea2_turbo_openpose_controlnet.safetensors"
QWEN_POSE_INSTRUCTION = (
    "Image 1 is an OpenPose skeleton. Generate the subject in exactly that body "
    "pose. Ignore the black background and the stick-figure appearance; the "
    "prompt defines identity, clothing, lighting and scene.\n\n"
)
QWEN_EDIT_POSE_INSTRUCTION = (
    "Image 1 is the scene to edit. Image 2 is an OpenPose skeleton: apply that "
    "body pose to the subject while keeping image 1's scene, lighting and "
    "identity unchanged.\n\n"
)
QWEN_PROFILE = "qwen_image_21"
MOSS_PROFILE = "moss_image_sft"
MINIMAX_PROFILE = "minimax_h3_image"
# MiniMax H3 Image is trained around 16 MP and documents 4-20 MP as usable.
# Size the generation from the crop: 4x its area, clamped to the model's own
# working range. No 2048 px guard -- an OOM is the user's call to make.
MINIMAX_MIN_MEGAPIXELS = 4.0
MINIMAX_MAX_MEGAPIXELS = 16.0
MINIMAX_SIZE_STEP = 32

# Captioning tool: Florence-2 PromptGen v2.0 is specialised for image prompts.
# Each mode maps to the node task that produced the most usable output in
# testing: a short natural description, a mixed prompt, or booru tags.
CAPTION_MODEL_FALLBACK = "Florence-2-base-PromptGen-v2.0"
CAPTION_TASKS: dict[str, dict[str, Any]] = {
    "description": {
        "task": "more_detailed_caption",
        "max_tokens": 384,
        "do_sample": True,
    },
    "mixed": {
        "task": "prompt_gen_mixed_caption",
        "max_tokens": 512,
        "do_sample": True,
    },
    # PromptGen's tag prompt is stochastic: some seeds return a clean tag
    # list, others fall back to prose. Try a few and keep the best one.
    "tags": {
        "task": "prompt_gen_tags",
        "max_tokens": 128,
        "do_sample": True,
        "attempts": 8,
    },
}
CAPTION_META_PREFIXES = (
    "the image shows ",
    "this image shows ",
    "the image features ",
    "this image features ",
    "the image depicts ",
    "this image depicts ",
    "the picture shows ",
    "this picture shows ",
    "the photo shows ",
    "this photo shows ",
    "in this image, ",
    "in the image, ",
    "this is a photo of ",
    "this is an image of ",
)

REFERENCE_PROFILES = {
    "krea2_edit",
    "krea2_general_edit",
    "flux3_klein",
    "flux2_klein_9b",
    QWEN_PROFILE,
    MOSS_PROFILE,
    MINIMAX_PROFILE,
}
T2I_REFERENCE_PROFILES = {
    "krea2_edit",
    "krea2_general_edit",
    "flux3_klein",
    "flux2_klein_9b",
    QWEN_PROFILE,
}
# Only FLUX.2 Klein EDIT feeds the source crop as the sampling latent. The other
# profiles sample from an empty latent (shape only), so denoise < 1 would start
# from partially noised zeros instead of the source and produce artifacts.
DENOISE_PROFILES = {"flux2_klein_9b"}
REFERENCE_INSTRUCTION = (
    "Image 1 is the scene to edit. Image 2 is the reference image. "
    "Use image 2 only for the requested detail, and keep image 1's scene, "
    "pose, lighting and identity unchanged.\n\n"
)
FLUX3_REFERENCE_INSTRUCTION = (
    "<ref_image_0> is the scene to edit. <ref_image_1> is the reference image. "
    "Use <ref_image_1> only for the requested detail, and keep <ref_image_0>'s "
    "scene, pose, lighting and identity unchanged.\n\n"
)
FLUX3_T2I_REFERENCE_INSTRUCTION = (
    "<ref_image_0> is a reference image. Use its subject, style and details only "
    "where the prompt asks, and generate a new image for the requested scene.\n\n"
)
MINIMAX_REFERENCE_INSTRUCTION = (
    "<Picture 1> is the scene to edit. <Picture 2> is the reference image. "
    "Use <Picture 2> only for the requested detail, and keep <Picture 1>'s "
    "scene, pose, lighting and identity unchanged.\n\n"
)
KREA2_T2I_REFERENCE_INSTRUCTION = (
    "Create a new image from the reference image. Use the reference for the "
    "subject and its details, not for its background or composition. "
)
T2I_REFERENCE_INSTRUCTION = (
    "Image 1 is a reference image. Use its subject, style and details only where "
    "the prompt asks, and generate a new image for the requested scene.\n\n"
)
QWEN_REFERENCE_INSTRUCTION = (
    "Image 1 is the scene to edit. Image 2 is the reference image. "
    "Use <image2> only for the requested detail, and keep <image1>'s scene, "
    "pose, lighting and identity unchanged.\n\n"
)
QWEN_T2I_REFERENCE_INSTRUCTION = (
    "Image 1 is a reference image. Use <image1> for the subject, style and details "
    "requested in the prompt, and generate a new image for the requested scene.\n\n"
)
REFERENCE_SYSTEM_PROMPT = (
    "Image 1 is the scene to edit. Image 2 is the reference image. "
    "Describe both images by detailing the color, shape, size, texture, "
    "quantity, text and spatial relationships of the objects and background. "
    "Use image 2 only for the requested detail, and keep image 1's scene, "
    "pose, lighting and identity unchanged."
)
FLUX3_IMAGE_REF_RE = re.compile(
    r"\bimage[\s_\-]*(?:n[°ºo]\.?[\s_\-]*|#[\s_\-]*)?([12])\b",
    re.IGNORECASE,
)


def flux3_reference_prompt(prompt: str, single: bool = False) -> str:
    """Map the UI's 'Image 1/2' wording to FLUX.3's <ref_image_N> tags.

    In T2I there is only one reference, so every image ordinal maps to it.
    """
    return FLUX3_IMAGE_REF_RE.sub(
        lambda match: (
            "<ref_image_0>"
            if single or match.group(1) == "1"
            else "<ref_image_1>"
        ),
        prompt,
    )


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def load_config(path: Path) -> dict[str, Any]:
    with path.open("rb") as f:
        return tomllib.load(f)


def manifest_profile(profile: str) -> dict[str, Any]:
    manifest = json.loads((ROOT / "models.json").read_text(encoding="utf-8"))
    try:
        return manifest["profiles"][profile]
    except KeyError as exc:
        raise SystemExit(f"unknown profile {profile!r}") from exc


def as_path(value: str | Path, base: Path = ROOT) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (base / path)


def default_user_dir() -> Path:
    return ROOT / "user"


def comfy_temp_dir(cfg: dict[str, Any]) -> Path | None:
    section = cfg.get("comfyui", {})
    configured = str(section.get("temp_dir", "") or "")
    if configured:
        return as_path(configured)
    root = str(section.get("root", "") or os.environ.get("STABLECRAFT_COMFY_ROOT", "") or "")
    if not root:
        return None
    base = as_path(root)
    nested = base / "ComfyUI"
    if (nested / "main.py").exists() or (nested / "temp").exists():
        return nested / "temp"
    return base / "temp"


# ---------------------------------------------------------------------------
# ComfyUI
# ---------------------------------------------------------------------------


class ComfyError(RuntimeError):
    pass


class ComfyClient:
    def __init__(self, endpoint: str, timeout: float = 600.0, temp_dir: Path | None = None) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout
        self.temp_dir = Path(temp_dir) if temp_dir else None
        self.client_id = (
            f"stablecraft-{random.randrange(1 << 30)}-{int(time.time() * 1000)}"
        )
        self._options_cache: dict[tuple[str, str], list[str]] = {}

    def _get(self, path: str, **kwargs: Any) -> requests.Response:
        response = requests.get(self.endpoint + path, timeout=30, **kwargs)
        response.raise_for_status()
        return response

    def _post(self, path: str, **kwargs: Any) -> requests.Response:
        response = requests.post(self.endpoint + path, timeout=60, **kwargs)
        response.raise_for_status()
        return response

    def status(self) -> dict[str, Any]:
        return self._get("/system_stats").json()

    def options(self, node: str, key: str) -> list[str]:
        cache_key = (node, key)
        cached = self._options_cache.get(cache_key)
        if cached is not None:
            return list(cached)
        info = self._get(f"/object_info/{node}").json()
        spec = info[node]["input"]["required"][key]
        if isinstance(spec, list) and spec and isinstance(spec[0], list):
            values = list(spec[0])
        else:
            values = []
        self._options_cache[cache_key] = values
        return list(values)

    def require(self, node: str, key: str, value: str) -> None:
        options = self.options(node, key)
        if value not in options:
            raise ComfyError(
                f"{value!r} is not visible to ComfyUI ({node}.{key}).\n"
                f"Available: {', '.join(options[:20]) or '(none)'}\n"
                "Add the file to ComfyUI's model folders or configure extra_model_paths.yaml."
            )

    def require_node(self, node: str, hint: str = "") -> None:
        detail = (
            f" {hint}"
            if hint
            else " Install the custom node required by this profile."
        )
        try:
            info = self._get(f"/object_info/{node}").json()
        except requests.RequestException as exc:
            raise ComfyError(f"ComfyUI node {node} is missing.{detail}") from exc
        if node not in info:
            raise ComfyError(f"ComfyUI node {node} is missing.{detail}")

    def upload(self, path: Path, name: str) -> str:
        with path.open("rb") as f:
            response = self._post(
                "/upload/image",
                files={"image": (name, f, "image/png")},
                data={"type": "input", "overwrite": "true"},
            )
        return response.json()["name"]

    def queue(self, workflow: dict[str, Any]) -> str:
        response = self._post(
            "/prompt",
            json={
                "prompt": workflow,
                "client_id": self.client_id,
                "extra_data": {"preview_method": "auto"},
            },
        )
        body = response.json()
        if "prompt_id" not in body:
            raise ComfyError(f"ComfyUI rejected the workflow: {json.dumps(body)[:2000]}")
        return body["prompt_id"]

    def wait(self, prompt_id: str) -> dict[str, Any]:
        deadline = time.time() + self.timeout
        last_note = 0.0
        while time.time() < deadline:
            history = self._get(f"/history/{prompt_id}").json()
            entry = history.get(prompt_id)
            if entry:
                status = entry.get("status", {})
                if status.get("status_str") == "error":
                    raise ComfyError(comfy_error_message(status))
                if status.get("completed"):
                    return entry
            now = time.time()
            if now - last_note > 5:
                print(f"  ... sampling ({int(now - (deadline - self.timeout))}s)")
                last_note = now
            time.sleep(1.0)
        raise ComfyError(f"ComfyUI timed out after {self.timeout:.0f}s")

    def download(self, image: dict[str, Any]) -> Image.Image:
        response = self._get(
            "/view",
            params={
                "filename": image["filename"],
                "subfolder": image.get("subfolder", ""),
                "type": image.get("type", "output"),
            },
        )
        return Image.open(io.BytesIO(response.content)).convert("RGB")

    def cleanup(self, image: dict[str, Any]) -> None:
        if image.get("type") != "temp" or self.temp_dir is None:
            return
        path = self.temp_dir / image.get("subfolder", "") / image["filename"]
        try:
            path.unlink()
        except OSError:
            pass

    def interrupt(self) -> None:
        try:
            self._post("/interrupt")
        except Exception:
            pass


def comfy_error_message(status: dict[str, Any]) -> str:
    for message in status.get("messages", []):
        if isinstance(message, list) and len(message) == 2 and message[0] == "execution_error":
            data = message[1]
            node = data.get("node_type", "?")
            text = data.get("exception_message", "unknown error").splitlines()[0]
            return f"ComfyUI error in {node}: {text}"
    return "ComfyUI reported an error"


def parse_preview_max(value: str | None) -> tuple[int, int]:
    """Parse the UI canvas size (WxH) used to pre-scale previews."""
    if value:
        match = re.fullmatch(r"\s*(\d+)\s*[xX]\s*(\d+)\s*", str(value))
        if match:
            return max(1, int(match.group(1))), max(1, int(match.group(2)))
    return 446, 286


class LivePreviewWriter:
    """Save ComfyUI sampler previews as a PNG the UI can display."""

    def __init__(
        self,
        path: Path,
        interval: float = 0.12,
        max_size: tuple[int, int] | None = None,
    ) -> None:
        self.path = path
        self.temp_path = path.with_name(path.stem + ".tmp" + path.suffix)
        self.interval = max(0.0, float(interval))
        self.max_size = max_size
        self.last = 0.0

    def reset(self) -> None:
        self.last = 0.0
        for candidate in (self.path, self.temp_path):
            try:
                candidate.unlink()
            except OSError:
                pass

    def __call__(self, data: bytes, _mime: str) -> None:
        now = time.monotonic()
        if self.interval and now - self.last < self.interval:
            return
        self.last = now
        try:
            image = Image.open(io.BytesIO(data)).convert("RGB")
        except Exception:  # noqa: BLE001 - previews are optional
            return
        if self.max_size:
            image.thumbnail(self.max_size, Image.LANCZOS)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            image.save(self.temp_path, format="PNG", compress_level=1)
            os.replace(self.temp_path, self.path)
        except OSError:
            return
        print(f"LIVE_PREVIEW: {self.path}", flush=True)


def clip_loader_for(text_encoder: str) -> str:
    return "CLIPLoaderGGUF" if text_encoder.lower().endswith(".gguf") else "CLIPLoader"


def unet_loader_for(unet: str) -> str:
    return "UnetLoaderGGUF" if unet.lower().endswith(".gguf") else "UNETLoader"


def fit_generation_size(
    width: int,
    height: int,
    megapixels: float = 1.0,
    step: int = 16,
    max_side: int = 2048,
) -> tuple[int, int]:
    """Return a generation size with the same aspect ratio as the crop.

    Qwen Image 2.1's text encoder returns an empty latent at ``resolution``
    squared whenever no reference image is connected. Sampling that square
    latent and then compositing it into a 16:9 selection stretches the image,
    hence the default 2048 px guard. Pass ``max_side=0`` for models that are
    trained well above that (MiniMax H3 Image is native at 16 MP).
    """
    if width <= 0 or height <= 0:
        return 1024, 1024
    scale = math.sqrt(max(0.01, megapixels) * 1024 * 1024 / (width * height))
    gen_w = max(step, round(width * scale / step) * step)
    gen_h = max(step, round(height * scale / step) * step)
    longest = max(gen_w, gen_h)
    if max_side and longest > max_side:
        factor = max_side / longest
        gen_w = max(step, round(gen_w * factor / step) * step)
        gen_h = max(step, round(gen_h * factor / step) * step)
    return gen_w, gen_h


KREA2_MAX_BOOST_TOKENS = 4096


def krea2_ref_boost_for_size(
    ref_boost: float, width: int, height: int, *, refs: int = 1
) -> float:
    """Warn when Krea 2's ref_boost becomes a VRAM/attention trap.

    >1 builds a full [L,L] attention bias. Krea2 uses 16 px per token
    (VAE/8 then patch/2): a 1440x2560 edit is a 90x160 grid per image (~29k
    tokens with one reference), which forces attention off the flash path and
    can stall or OOM on a 12 GB card. The value is left untouched: the user
    owns the resolution/VRAM trade-off.
    """
    if ref_boost <= 1.0:
        return ref_boost
    tokens = max(1, width // 16) * max(1, height // 16) * (1 + max(1, refs))
    if tokens > KREA2_MAX_BOOST_TOKENS:
        print(
            f"WARNING: ref_boost={ref_boost:g} on {width}x{height} means a "
            f"{tokens}-token sequence and a full attention bias. This is very "
            "slow and needs extra VRAM; set ref_boost=1.0 to disable it.",
            flush=True,
        )
    return ref_boost


POSE_CONTROL_MAX_SIDE = 1024


def fit_pose_to_target(
    source: Path, width: int, height: int, out_dir: Path | None = None
) -> Path:
    """Pad (never stretch) a pose skeleton to the target aspect ratio.

    A 768x512 skeleton used for a 1024x1024 crop gives the Control-LoRA a
    reference latent with a different grid; it produces broken anatomy.  The
    target aspect is kept and the skeleton is centered on black.
    """
    from PIL import Image  # noqa: PLC0415 - only needed by the bridge

    source = Path(source)
    width = max(1, int(width))
    height = max(1, int(height))
    if width >= height:
        box_w = POSE_CONTROL_MAX_SIDE
        box_h = max(64, round(height * POSE_CONTROL_MAX_SIDE / width))
    else:
        box_h = POSE_CONTROL_MAX_SIDE
        box_w = max(64, round(width * POSE_CONTROL_MAX_SIDE / height))
    box_w = max(64, (box_w // 8) * 8)
    box_h = max(64, (box_h // 8) * 8)
    with Image.open(source) as opened:
        image = opened.convert("RGB")
        source_ratio = image.width / max(1, image.height)
        target_ratio = width / height
        if abs(source_ratio - target_ratio) <= 0.01:
            return source
        scale = min(box_w / image.width, box_h / image.height)
        new_w = max(1, round(image.width * scale))
        new_h = max(1, round(image.height * scale))
        resized = image.resize((new_w, new_h), Image.LANCZOS)
        canvas = Image.new("RGB", (box_w, box_h), (0, 0, 0))
        canvas.paste(resized, ((box_w - new_w) // 2, (box_h - new_h) // 2))
        directory = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"stablecraft_pose_fit_{time.time_ns()}.png"
        canvas.save(target, "PNG")
        return target


def minimax_generation_size(width: int, height: int) -> tuple[int, int]:
    """Size for MiniMax H3 Image: 4x the crop area, clamped to 4-16 MP.

    The model is native at ~16 MP and documents 4-20 MP as usable. Scaling a
    lasso crop to 4x its area keeps real detail for small selections, a full
    canvas lands near native, and nothing is capped at 2048 px any more.
    """
    area_mp = (width * height) / 1_000_000
    target = min(MINIMAX_MAX_MEGAPIXELS, max(MINIMAX_MIN_MEGAPIXELS, area_mp * 4.0))
    return fit_generation_size(
        width, height, target, MINIMAX_SIZE_STEP, max_side=0
    )


def build_workflow(
    profile: str,
    *,
    image_name: str | None,
    prompt: str,
    negative: str,
    unet: str,
    text_encoder: str,
    vae: str,
    steps: int,
    cfg: float,
    sampler: str = "euler",
    scheduler: str = "simple",
    denoise: float = 1.0,
    seed: int,
    width: int,
    height: int,
    prefix: str,
    ref_boost: float = 1.0,
    grounding_px: int = 768,
    reference_image: str | None = None,
    pose_image: str | None = None,
    pose_lora: str | None = None,
    pose_strength: float = 1.0,
    mode: str = "edit",
    lora: str | None = None,
    lora_strength: float = 1.0,
    loras: list[tuple[str, float]] | None = None,
) -> dict[str, Any]:
    if mode not in {"edit", "t2i", "img2img"}:
        raise ComfyError(f"unknown generation mode {mode!r}")
    if mode in {"edit", "img2img"} and not image_name:
        raise ComfyError("le mode EDIT/IMG2IMG nécessite une image source")
    denoise = max(0.0, min(1.0, float(denoise)))
    if mode == "t2i" or (mode == "edit" and profile not in DENOISE_PROFILES):
        denoise = 1.0
    if profile == MINIMAX_PROFILE:
        # The checkpoint ships six fused PDD output heads with a fixed sigma
        # grid; the official API rejects any other step count and guidance.
        # More steps only add noise, so the UI values are clamped here.
        steps = 6
        cfg = 1.0

    def start(apply_lora: bool = False) -> tuple[dict[str, Any], list[Any]]:
        unet_inputs: dict[str, Any] = {"unet_name": unet}
        if not unet.lower().endswith(".gguf"):
            # ComfyUI's UNETLoader requires weight_dtype; GGUF has its own loader.
            unet_inputs["weight_dtype"] = "default"
        workflow: dict[str, Any] = {
            "1": {
                "class_type": unet_loader_for(unet),
                "inputs": unet_inputs,
            }
        }
        model: list[Any] = ["1", 0]
        next_id = 900

        def add_lora(name: str, strength: float) -> None:
            nonlocal model, next_id
            workflow[str(next_id)] = {
                "class_type": "LoraLoaderModelOnly",
                "inputs": {
                    "model": model,
                    "lora_name": name,
                    "strength_model": max(0.0, min(1.0, float(strength))),
                },
            }
            model = [str(next_id), 0]
            next_id += 1

        if apply_lora and lora:
            add_lora(lora, lora_strength)
        for name, strength in loras or []:
            add_lora(name, strength)
        return workflow, model

    # ------------------------------------------------------------------
    # Krea 2 Turbo + OpenPose LoRA. This is the ai-toolkit/Ostris Edit path:
    # the skeleton is an image reference, the model patch consumes its
    # latents at timestep 0, and the pose LoRA is applied after the patch.
    # Pose control is currently disabled for Krea 2 Turbo (unreliable on
    # complex poses), so this branch is dormant unless re-enabled.
    # ------------------------------------------------------------------
    if pose_image and profile == KREA2_TURBO_PROFILE:
        workflow, model = start()
        pose_lora_name = (pose_lora or KREA2_POSE_LORA).replace("/", "\\")
        workflow["20"] = {
            "class_type": "Krea2OstrisEditModelPatch",
            "inputs": {"model": model, "kv_cache": True},
        }
        model = ["20", 0]
        workflow["21"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "model": model,
                "lora_name": pose_lora_name,
                "strength_model": max(0.0, min(2.0, float(pose_strength))),
            },
        }
        model = ["21", 0]
        workflow.update(
            {
                "22": {
                    "class_type": "CLIPLoader",
                    "inputs": {"clip_name": text_encoder, "type": "krea2"},
                },
                "23": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
                "24": {"class_type": "LoadImage", "inputs": {"image": pose_image}},
                "25": {
                    "class_type": "TextEncodeKrea2OstrisEdit",
                    "inputs": {
                        "clip": ["22", 0],
                        "prompt": prompt,
                        "vae": ["23", 0],
                        "image1": ["24", 0],
                    },
                },
                "26": {
                    "class_type": "TextEncodeKrea2OstrisEdit",
                    "inputs": {
                        "clip": ["22", 0],
                        "prompt": negative,
                        "vae": ["23", 0],
                        "image1": ["24", 0],
                    },
                },
                "27": {
                    "class_type": "FluxKontextMultiReferenceLatentMethod",
                    "inputs": {
                        "conditioning": ["25", 0],
                        "reference_latents_method": "index_timestep_zero",
                    },
                },
                "28": {
                    "class_type": "FluxKontextMultiReferenceLatentMethod",
                    "inputs": {
                        "conditioning": ["26", 0],
                        "reference_latents_method": "index_timestep_zero",
                    },
                },
                "29": {
                    "class_type": "EmptyLatentImage",
                    "inputs": {"width": width, "height": height, "batch_size": 1},
                },
                "30": {
                    "class_type": "KSampler",
                    "inputs": {
                        "model": model,
                        "seed": seed,
                        "steps": steps,
                        "cfg": cfg,
                        "sampler_name": sampler,
                        "scheduler": scheduler,
                        "positive": ["27", 0],
                        "negative": ["28", 0],
                        "latent_image": ["29", 0],
                        "denoise": 1.0,
                    },
                },
                "31": {
                    "class_type": "VAEDecode",
                    "inputs": {"samples": ["30", 0], "vae": ["23", 0]},
                },
                "32": {
                    "class_type": "PreviewImage",
                    "inputs": {"images": ["31", 0]},
                },
            }
        )
        return workflow

    # ------------------------------------------------------------------
    # Fast img2img: the source crop is VAE-encoded and sampled directly with
    # a partial denoise.  No reference/edit latent is injected, so it is much
    # cheaper than the Krea 2 EDIT path at high resolution.
    # ------------------------------------------------------------------
    if mode == "img2img":
        if profile not in IMG2IMG_PROFILES:
            raise ComfyError(
                f"Le mode IMG2IMG n'est pas disponible pour le profil {profile}."
            )
        workflow, model = start(apply_lora=profile == "krea2_general_edit")
        workflow.update(
            {
                "2": {
                    "class_type": "CLIPLoader",
                    "inputs": {"clip_name": text_encoder, "type": "krea2"},
                },
                "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
                "4": {"class_type": "LoadImage", "inputs": {"image": image_name}},
                "5": {
                    "class_type": "VAEEncode",
                    "inputs": {"pixels": ["4", 0], "vae": ["3", 0]},
                },
                "6": {
                    "class_type": "CLIPTextEncode",
                    "inputs": {"clip": ["2", 0], "text": prompt},
                },
                "7": {
                    "class_type": "CLIPTextEncode",
                    "inputs": {"clip": ["2", 0], "text": negative},
                },
                "8": {
                    "class_type": "KSampler",
                    "inputs": {
                        "model": model,
                        "seed": seed,
                        "steps": steps,
                        "cfg": cfg,
                        "sampler_name": sampler,
                        "scheduler": scheduler,
                        "positive": ["6", 0],
                        "negative": ["7", 0],
                        "latent_image": ["5", 0],
                        "denoise": denoise,
                    },
                },
                "9": {
                    "class_type": "VAEDecode",
                    "inputs": {"samples": ["8", 0], "vae": ["3", 0]},
                },
                "10": {
                    "class_type": "PreviewImage",
                    "inputs": {"images": ["9", 0]},
                },
            }
        )
        return workflow

    # ------------------------------------------------------------------
    # Text-to-image: no scene image, but the same crop-sized canvas. The
    # result is still masked by PhotoCraft, so a rectangular selection is
    # the natural way to use this mode.
    # ------------------------------------------------------------------
    if mode == "t2i":
        if profile == "flux3_klein" and reference_image:
            text = (
                f"{FLUX3_T2I_REFERENCE_INSTRUCTION}"
                f"{flux3_reference_prompt(prompt, single=True)}"
            )
            workflow, model = start()
            workflow.update(
                {
                    "2": {
                        "class_type": "CLIPLoader",
                        "inputs": {"clip_name": text_encoder, "type": "flux3"},
                    },
                    "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
                    "4": {
                        "class_type": "CLIPTextEncode",
                        "inputs": {"clip": ["2", 0], "text": text},
                    },
                    "5": {
                        "class_type": "CLIPTextEncode",
                        "inputs": {"clip": ["2", 0], "text": negative},
                    },
                    "6": {
                        "class_type": "LoadImage",
                        "inputs": {"image": reference_image},
                    },
                    "7": {
                        "class_type": "ReferenceMultiLatent",
                        "inputs": {
                            "positive": ["4", 0],
                            "negative": ["5", 0],
                            "vae": ["3", 0],
                            "images.image0": ["6", 0],
                            "resolution": "resize",
                            "resolution.megapixels": 1.0,
                        },
                    },
                    "12": {
                        "class_type": "EmptyFlux2LatentImage",
                        "inputs": {"width": width, "height": height, "batch_size": 1},
                    },
                    "8": {
                        "class_type": "KSampler",
                        "inputs": {
                            "model": model,
                            "seed": seed,
                            "steps": steps,
                            "cfg": cfg,
                            "sampler_name": sampler,
                            "scheduler": scheduler,
                            "positive": ["7", 0],
                            "negative": ["7", 1],
                            "latent_image": ["12", 0],
                            "denoise": denoise,
                        },
                    },
                    "9": {
                        "class_type": "VAEDecode",
                        "inputs": {"samples": ["8", 0], "vae": ["3", 0]},
                    },
                    "10": {
                        "class_type": "PreviewImage",
                        "inputs": {"images": ["9", 0]},
                    },
                }
            )
            return workflow

        if profile in {"flux3_klein", "flux2_klein_9b"}:
            flux2_reference = profile == "flux2_klein_9b" and reference_image
            text = (
                f"{T2I_REFERENCE_INSTRUCTION}{prompt}"
                if flux2_reference
                else prompt
            )
            workflow, model = start()
            clip_type = "flux3" if profile == "flux3_klein" else "flux2"
            workflow.update(
                {
                    "2": {
                        "class_type": clip_loader_for(text_encoder),
                        "inputs": {"clip_name": text_encoder, "type": clip_type},
                    },
                    "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
                    "4": {
                        "class_type": "CLIPTextEncode",
                        "inputs": {"clip": ["2", 0], "text": text},
                    },
                    "5": {
                        "class_type": "CLIPTextEncode",
                        "inputs": {"clip": ["2", 0], "text": negative},
                    },
                    "6": {
                        "class_type": "EmptyFlux2LatentImage",
                        "inputs": {"width": width, "height": height, "batch_size": 1},
                    },
                    "7": {
                        "class_type": "KSampler",
                        "inputs": {
                            "model": model,
                            "seed": seed,
                            "steps": steps,
                            "cfg": cfg,
                            "sampler_name": sampler,
                            "scheduler": scheduler,
                            "positive": ["4", 0],
                            "negative": ["5", 0],
                            "latent_image": ["6", 0],
                            "denoise": denoise,
                        },
                    },
                    "8": {
                        "class_type": "VAEDecode",
                        "inputs": {"samples": ["7", 0], "vae": ["3", 0]},
                    },
                    "9": {
                        "class_type": "PreviewImage",
                        "inputs": {"images": ["8", 0]},
                    },
                }
            )
            if flux2_reference:
                workflow.update(
                    {
                        "10": {
                            "class_type": "LoadImage",
                            "inputs": {"image": reference_image},
                        },
                        "11": {
                            "class_type": "ImageScaleToTotalPixels",
                            "inputs": {
                                "image": ["10", 0],
                                "upscale_method": "lanczos",
                                "megapixels": 1.0,
                                "resolution_steps": 1,
                            },
                        },
                        "12": {
                            "class_type": "VAEEncode",
                            "inputs": {"pixels": ["11", 0], "vae": ["3", 0]},
                        },
                        "13": {
                            "class_type": "ReferenceLatent",
                            "inputs": {"conditioning": ["4", 0], "latent": ["12", 0]},
                        },
                        "14": {
                            "class_type": "ReferenceLatent",
                            "inputs": {"conditioning": ["5", 0], "latent": ["12", 0]},
                        },
                    }
                )
                workflow["7"]["inputs"].update(
                    {"positive": ["13", 0], "negative": ["14", 0]}
                )
            return workflow

        if profile in KREA_PROFILES:
            if reference_image:
                # A reference-guided T2I is the Krea edit path with the
                # reference as the source and a fresh empty target canvas.
                workflow, model = start(
                    apply_lora=profile == "krea2_general_edit"
                )
                workflow.update(
                    {
                        "2": {
                            "class_type": "CLIPLoader",
                            "inputs": {"clip_name": text_encoder, "type": "krea2"},
                        },
                        "3": {
                            "class_type": "VAELoader",
                            "inputs": {"vae_name": vae},
                        },
                        "4": {
                            "class_type": "LoadImage",
                            "inputs": {"image": reference_image},
                        },
                        "5": {
                            "class_type": "VAEEncode",
                            "inputs": {"pixels": ["4", 0], "vae": ["3", 0]},
                        },
                        "6": {
                            "class_type": "EmptySD3LatentImage",
                            "inputs": {
                                "width": width,
                                "height": height,
                                "batch_size": 1,
                            },
                        },
                        "7": {
                            "class_type": "Krea2EditModelPatch",
                            "inputs": {
                                "model": model,
                                "source_latent": ["5", 0],
                                "source_image": ["4", 0],
                                "vae": ["3", 0],
                                "target_latent": ["6", 0],
                                "ref_boost": krea2_ref_boost_for_size(
                                    ref_boost, width, height
                                ),
                                "fit_mode": "fit",
                                "ref_position": "aligned (trained)",
                                "ref_position_a": "aligned (trained)",
                            },
                        },
                        "8": {
                            "class_type": "Krea2EditGroundedEncode",
                            "inputs": {
                                "clip": ["2", 0],
                                "prompt": f"{KREA2_T2I_REFERENCE_INSTRUCTION}{prompt}",
                                "image": ["4", 0],
                                "grounding_px": grounding_px,
                            },
                        },
                        "9": {
                            "class_type": "Krea2EditGroundedEncode",
                            "inputs": {
                                "clip": ["2", 0],
                                "prompt": "",
                                "image": ["4", 0],
                                "grounding_px": grounding_px,
                            },
                        },
                        "10": {
                            "class_type": "KSampler",
                            "inputs": {
                                "model": ["7", 0],
                                "seed": seed,
                                "steps": steps,
                                "cfg": cfg,
                                "sampler_name": sampler,
                                "scheduler": scheduler,
                                "positive": ["8", 0],
                                "negative": ["9", 0],
                                "latent_image": ["6", 0],
                                "denoise": denoise,
                            },
                        },
                        "11": {
                            "class_type": "VAEDecode",
                            "inputs": {"samples": ["10", 0], "vae": ["3", 0]},
                        },
                        "12": {
                            "class_type": "PreviewImage",
                            "inputs": {"images": ["11", 0]},
                        },
                    }
                )
                return workflow

            workflow, model = start()
            # The identity profile is a qwen_image-architecture merge and uses
            # the 16-channel SD3 latent. The official Krea 2 base follows the
            # ComfyUI template and uses the generic empty latent.
            empty_latent = (
                "EmptySD3LatentImage"
                if profile == "krea2_edit"
                else "EmptyLatentImage"
            )
            workflow.update(
                {
                    "2": {
                        "class_type": "CLIPLoader",
                        "inputs": {"clip_name": text_encoder, "type": "krea2"},
                    },
                    "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
                    "4": {
                        "class_type": "CLIPTextEncode",
                        "inputs": {"clip": ["2", 0], "text": prompt},
                    },
                    "5": {
                        "class_type": "CLIPTextEncode",
                        "inputs": {"clip": ["2", 0], "text": negative},
                    },
                    "6": {
                        "class_type": empty_latent,
                        "inputs": {"width": width, "height": height, "batch_size": 1},
                    },
                    "7": {
                        "class_type": "KSampler",
                        "inputs": {
                            "model": model,
                            "seed": seed,
                            "steps": steps,
                            "cfg": cfg,
                            "sampler_name": sampler,
                            "scheduler": scheduler,
                            "positive": ["4", 0],
                            "negative": ["5", 0],
                            "latent_image": ["6", 0],
                            "denoise": denoise,
                        },
                    },
                    "8": {
                        "class_type": "VAEDecode",
                        "inputs": {"samples": ["7", 0], "vae": ["3", 0]},
                    },
                    "9": {
                        "class_type": "PreviewImage",
                        "inputs": {"images": ["8", 0]},
                    },
                }
            )
            return workflow

        if profile == QWEN_PROFILE:
            if pose_image:
                qwen_prompt = f"{QWEN_POSE_INSTRUCTION}{prompt}"
                if reference_image:
                    qwen_prompt = (
                        f"{QWEN_POSE_INSTRUCTION}"
                        "Image 2 is a character/style reference for the subject.\n\n"
                        f"{prompt}"
                    )
            elif reference_image:
                qwen_prompt = f"{QWEN_T2I_REFERENCE_INSTRUCTION}{prompt}"
            else:
                qwen_prompt = prompt
            gen_w, gen_h = fit_generation_size(width, height)
            workflow, model = start()
            workflow.update(
                {
                    "2": {
                        "class_type": clip_loader_for(text_encoder),
                        "inputs": {"clip_name": text_encoder, "type": "qwen_image"},
                    },
                    "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
                    "4": {
                        "class_type": "TextEncodeQwenImage21",
                        "inputs": {
                            "clip": ["2", 0],
                            "prompt": qwen_prompt,
                            "negative_prompt": negative,
                            "resolution": 1024,
                        },
                    },
                    "5": {
                        # Qwen Image 2.1 uses a 64-channel latent; the text
                        # encoder returns the matching empty latent on output 2.
                        # That latent is square, so resize it to the crop ratio
                        # instead of stretching the decoded image afterwards.
                        # LatentUpscale assumes an 8x VAE, while Qwen uses 16x:
                        # halving the requested pixel size gives the right shape.
                        "class_type": "LatentUpscale",
                        "inputs": {
                            "samples": ["4", 2],
                            "upscale_method": "nearest-exact",
                            "width": max(8, gen_w // 2),
                            "height": max(8, gen_h // 2),
                            "crop": "disabled",
                        },
                    },
                    "6": {
                        "class_type": "QwenImage21Cache",
                        "inputs": {"model": model, "device": "auto", "dtype": "default"},
                    },
                    "7": {
                        "class_type": "KSampler",
                        "inputs": {
                            "model": ["6", 0],
                            "seed": seed,
                            "steps": steps,
                            "cfg": cfg,
                            "sampler_name": sampler,
                            "scheduler": scheduler,
                            "positive": ["4", 0],
                            "negative": ["4", 1],
                            "latent_image": ["5", 0],
                            "denoise": denoise,
                        },
                    },
                    "8": {
                        "class_type": "VAEDecode",
                        "inputs": {"samples": ["7", 0], "vae": ["3", 0]},
                    },
                    "9": {
                        "class_type": "PreviewImage",
                        "inputs": {"images": ["8", 0]},
                    },
                }
            )
            image_inputs: dict[str, Any] = {}
            if pose_image:
                workflow["11"] = {
                    "class_type": "LoadImage",
                    "inputs": {"image": pose_image},
                }
                image_inputs["images.image_1"] = ["11", 0]
            if reference_image:
                workflow["10"] = {
                    "class_type": "LoadImage",
                    "inputs": {"image": reference_image},
                }
                image_inputs["images.image_2" if pose_image else "images.image_1"] = [
                    "10",
                    0,
                ]
            if image_inputs:
                workflow["4"]["inputs"].update({"vae": ["3", 0], **image_inputs})
            return workflow

        if profile == MINIMAX_PROFILE:
            gen_w, gen_h = minimax_generation_size(width, height)
            workflow, model = start()
            workflow.update(
                {
                    "2": {
                        "class_type": "CLIPLoader",
                        "inputs": {"clip_name": text_encoder, "type": "minimax"},
                    },
                    "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
                    "4": {
                        "class_type": "MiniMaxH3ImageConditioning",
                        "inputs": {
                            "clip": ["2", 0],
                            "vae": ["3", 0],
                            "prompt": prompt,
                            "width": gen_w,
                            "height": gen_h,
                        },
                    },
                    # CFG-distilled checkpoint: the negative branch is never
                    # read, so it is a zeroed copy of the positive.
                    "5": {
                        "class_type": "ConditioningZeroOut",
                        "inputs": {"conditioning": ["4", 0]},
                    },
                    "6": {
                        "class_type": "KSampler",
                        "inputs": {
                            "model": model,
                            "seed": seed,
                            "steps": steps,
                            "cfg": cfg,
                            "sampler_name": sampler,
                            "scheduler": scheduler,
                            "positive": ["4", 0],
                            "negative": ["5", 0],
                            "latent_image": ["4", 1],
                            "denoise": 1.0,
                        },
                    },
                    "7": {
                        "class_type": "VAEDecode",
                        "inputs": {"samples": ["6", 0], "vae": ["3", 0]},
                    },
                    "8": {
                        "class_type": "PreviewImage",
                        "inputs": {"images": ["7", 0]},
                    },
                }
            )
            return workflow

        if profile == MOSS_PROFILE:
            workflow, model = start()
            workflow.update(
                {
                    "2": {
                        "class_type": "CLIPLoader",
                        "inputs": {
                            "clip_name": text_encoder,
                            "type": "moss_image",
                        },
                    },
                    "3": {
                        "class_type": "VAELoader",
                        "inputs": {"vae_name": vae},
                    },
                    "4": {
                        "class_type": "CLIPTextEncode",
                        "inputs": {"clip": ["2", 0], "text": prompt},
                    },
                    "5": {
                        "class_type": "CLIPTextEncode",
                        "inputs": {"clip": ["2", 0], "text": negative},
                    },
                    "6": {
                        "class_type": "EmptyFlux2LatentImage",
                        "inputs": {"width": width, "height": height, "batch_size": 1},
                    },
                    "9": {
                        "class_type": "VAEDecode",
                        "inputs": {"samples": ["8", 0], "vae": ["3", 0]},
                    },
                    "10": {
                        "class_type": "PreviewImage",
                        "inputs": {"images": ["9", 0]},
                    },
                }
            )
            sampler_model = model
            if cfg > 1.0:
                workflow["7"] = {
                    "class_type": "SkipLayerGuidanceDiTSimple",
                    "inputs": {
                        "model": model,
                        "double_layers": "",
                        "single_layers": "22",
                        "start_percent": 0.0,
                        "end_percent": 1.0,
                    },
                }
                sampler_model = ["7", 0]
            workflow["8"] = {
                "class_type": "KSampler",
                "inputs": {
                    "model": sampler_model,
                    "seed": seed,
                    "steps": steps,
                    "cfg": cfg,
                    "sampler_name": sampler,
                    "scheduler": scheduler,
                    "positive": ["4", 0],
                    "negative": ["5", 0],
                    "latent_image": ["6", 0],
                    "denoise": denoise,
                },
            }
            return workflow

        raise ComfyError(f"unknown profile {profile!r}")

    # ------------------------------------------------------------------
    # Instruction editing: the scene crop is the source image.
    # ------------------------------------------------------------------
    if profile == "flux3_klein":
        text = (
            f"{FLUX3_REFERENCE_INSTRUCTION}{flux3_reference_prompt(prompt)}"
            if reference_image
            else prompt
        )
        workflow, model = start()
        workflow.update(
            {
                "2": {
                    "class_type": "CLIPLoader",
                    "inputs": {"clip_name": text_encoder, "type": "flux3"},
                },
                "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
                "4": {
                    "class_type": "CLIPTextEncode",
                    "inputs": {"clip": ["2", 0], "text": text},
                },
                "5": {
                    "class_type": "CLIPTextEncode",
                    "inputs": {"clip": ["2", 0], "text": negative},
                },
                "6": {"class_type": "LoadImage", "inputs": {"image": image_name}},
                "7": {
                    "class_type": "ReferenceMultiLatent",
                    "inputs": {
                        "positive": ["4", 0],
                        "negative": ["5", 0],
                        "vae": ["3", 0],
                        "images.image0": ["6", 0],
                        "resolution": "resize",
                        "resolution.megapixels": 1.0,
                    },
                },
                "8": {
                    "class_type": "KSampler",
                    "inputs": {
                        "model": model,
                        "seed": seed,
                        "steps": steps,
                        "cfg": cfg,
                        "sampler_name": sampler,
                        "scheduler": scheduler,
                        "positive": ["7", 0],
                        "negative": ["7", 1],
                        "latent_image": ["7", 2],
                        "denoise": denoise,
                    },
                },
                "9": {
                    "class_type": "VAEDecode",
                    "inputs": {"samples": ["8", 0], "vae": ["3", 0]},
                },
                "10": {
                    "class_type": "PreviewImage",
                    "inputs": {"images": ["9", 0]},
                },
            }
        )
        if reference_image:
            workflow["11"] = {
                "class_type": "LoadImage",
                "inputs": {"image": reference_image},
            }
            workflow["7"]["inputs"]["images.image1"] = ["11", 0]
        return workflow

    if profile == "flux2_klein_9b":
        text = f"{REFERENCE_INSTRUCTION}{prompt}" if reference_image else prompt
        workflow, model = start()
        workflow.update(
            {
                "2": {
                    "class_type": clip_loader_for(text_encoder),
                    "inputs": {"clip_name": text_encoder, "type": "flux2"},
                },
                "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
                "4": {
                    "class_type": "CLIPTextEncode",
                    "inputs": {"clip": ["2", 0], "text": text},
                },
                "5": {
                    "class_type": "CLIPTextEncode",
                    "inputs": {"clip": ["2", 0], "text": negative},
                },
                "6": {"class_type": "LoadImage", "inputs": {"image": image_name}},
                "7": {
                    "class_type": "ImageScaleToTotalPixels",
                    "inputs": {
                        "image": ["6", 0],
                        "upscale_method": "lanczos",
                        "megapixels": 1.0,
                        "resolution_steps": 1,
                    },
                },
                "8": {
                    "class_type": "VAEEncode",
                    "inputs": {"pixels": ["7", 0], "vae": ["3", 0]},
                },
                "9": {
                    "class_type": "ReferenceLatent",
                    "inputs": {"conditioning": ["4", 0], "latent": ["8", 0]},
                },
                "10": {
                    "class_type": "ConditioningZeroOut",
                    "inputs": {"conditioning": ["4", 0]},
                },
                "11": {
                    "class_type": "ReferenceLatent",
                    "inputs": {"conditioning": ["10", 0], "latent": ["8", 0]},
                },
                "12": {
                    "class_type": "KSampler",
                    "inputs": {
                        "model": model,
                        "seed": seed,
                        "steps": steps,
                        "cfg": cfg,
                        "sampler_name": sampler,
                        "scheduler": scheduler,
                        "positive": ["9", 0],
                        "negative": ["11", 0],
                        "latent_image": ["8", 0],
                        "denoise": denoise,
                    },
                },
                "13": {
                    "class_type": "VAEDecode",
                    "inputs": {"samples": ["12", 0], "vae": ["3", 0]},
                },
                "14": {
                    "class_type": "PreviewImage",
                    "inputs": {"images": ["13", 0]},
                },
            }
        )
        if reference_image:
            # Chain a second reference latent: image 1 stays the scene crop,
            # image 2 is the reference. ComfyUI's ReferenceLatent appends the
            # latent, which is how the FLUX.2 Klein edit model takes several
            # references.
            workflow.update(
                {
                    "15": {
                        "class_type": "LoadImage",
                        "inputs": {"image": reference_image},
                    },
                    "16": {
                        "class_type": "ImageScaleToTotalPixels",
                        "inputs": {
                            "image": ["15", 0],
                            "upscale_method": "lanczos",
                            "megapixels": 1.0,
                            "resolution_steps": 1,
                        },
                    },
                    "17": {
                        "class_type": "VAEEncode",
                        "inputs": {"pixels": ["16", 0], "vae": ["3", 0]},
                    },
                    "18": {
                        "class_type": "ReferenceLatent",
                        "inputs": {"conditioning": ["9", 0], "latent": ["17", 0]},
                    },
                    "19": {
                        "class_type": "ReferenceLatent",
                        "inputs": {"conditioning": ["11", 0], "latent": ["17", 0]},
                    },
                }
            )
            workflow["12"]["inputs"].update(
                {"positive": ["18", 0], "negative": ["19", 0]}
            )
        return workflow

    if profile in KREA_PROFILES:
        workflow, model = start(apply_lora=profile == "krea2_general_edit")
        workflow.update(
            {
                "2": {
                    "class_type": "CLIPLoader",
                    "inputs": {"clip_name": text_encoder, "type": "krea2"},
                },
                "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
                "4": {"class_type": "LoadImage", "inputs": {"image": image_name}},
                "5": {
                    "class_type": "VAEEncode",
                    "inputs": {"pixels": ["4", 0], "vae": ["3", 0]},
                },
                "6": {
                    "class_type": "EmptySD3LatentImage",
                    "inputs": {"width": width, "height": height, "batch_size": 1},
                },
                "7": {
                    "class_type": "Krea2EditModelPatch",
                    "inputs": {
                        "model": model,
                        "source_latent": ["5", 0],
                        "vae": ["3", 0],
                        "source_image": ["4", 0],
                        "ref_boost": krea2_ref_boost_for_size(
                            ref_boost,
                            width,
                            height,
                            refs=2 if reference_image else 1,
                        ),
                        "fit_mode": "fit",
                        "target_latent": ["6", 0],
                    },
                },
                "8": {
                    "class_type": "Krea2EditGroundedEncode",
                    "inputs": {
                        "clip": ["2", 0],
                        "prompt": prompt,
                        "image": ["4", 0],
                        "grounding_px": grounding_px,
                    },
                },
                "9": {
                    "class_type": "Krea2EditGroundedEncode",
                    "inputs": {
                        "clip": ["2", 0],
                        "prompt": "",
                        "image": ["4", 0],
                        "grounding_px": grounding_px,
                    },
                },
                "10": {
                    "class_type": "KSampler",
                    "inputs": {
                        "model": ["7", 0],
                        "seed": seed,
                        "steps": steps,
                        "cfg": cfg,
                        "sampler_name": sampler,
                        "scheduler": scheduler,
                        "positive": ["8", 0],
                        "negative": ["9", 0],
                        "latent_image": ["6", 0],
                        "denoise": denoise,
                    },
                },
                "11": {
                    "class_type": "VAEDecode",
                    "inputs": {"samples": ["10", 0], "vae": ["3", 0]},
                },
                "12": {
                    "class_type": "PreviewImage",
                    "inputs": {"images": ["11", 0]},
                },
            }
        )
        if reference_image:
            workflow["13"] = {
                "class_type": "LoadImage",
                "inputs": {"image": reference_image},
            }
            workflow["7"]["inputs"].update(
                {
                    "source_image_b": ["13", 0],
                    # Trained placement: far cheaper than "beside" here and
                    # better suited to a detail/clothing reference.
                    "ref_position": "aligned (trained)",
                    "ref_position_a": "aligned (trained)",
                    "ref_boost_a": 1.0,
                }
            )
            for node in ("8", "9"):
                workflow[node]["inputs"].update(
                    {
                        "image_b": ["13", 0],
                        "system_prompt": REFERENCE_SYSTEM_PROMPT,
                    }
                )
        return workflow

    if profile == QWEN_PROFILE:
        if pose_image:
            qwen_prompt = f"{QWEN_EDIT_POSE_INSTRUCTION}{prompt}"
            if reference_image:
                qwen_prompt = (
                    f"{QWEN_EDIT_POSE_INSTRUCTION}"
                    "Image 3 is a character/style reference for the subject.\n\n"
                    f"{prompt}"
                )
        elif reference_image:
            qwen_prompt = f"{QWEN_REFERENCE_INSTRUCTION}{prompt}"
        else:
            qwen_prompt = prompt
        workflow, model = start()
        workflow.update(
            {
                "2": {
                    "class_type": clip_loader_for(text_encoder),
                    "inputs": {"clip_name": text_encoder, "type": "qwen_image"},
                },
                "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
                "4": {"class_type": "LoadImage", "inputs": {"image": image_name}},
                "5": {
                    "class_type": "TextEncodeQwenImage21",
                    "inputs": {
                        "clip": ["2", 0],
                        "prompt": qwen_prompt,
                        "negative_prompt": negative,
                        "vae": ["3", 0],
                        "resolution": 1024,
                        "images.image_1": ["4", 0],
                    },
                },
                "6": {
                    "class_type": "QwenImage21Cache",
                    "inputs": {"model": model, "device": "auto", "dtype": "default"},
                },
                "7": {
                    "class_type": "KSampler",
                    "inputs": {
                        "model": ["6", 0],
                        "seed": seed,
                        "steps": steps,
                        "cfg": cfg,
                        "sampler_name": sampler,
                        "scheduler": scheduler,
                        "positive": ["5", 0],
                        "negative": ["5", 1],
                        "latent_image": ["5", 2],
                        "denoise": denoise,
                    },
                },
                "8": {
                    "class_type": "VAEDecode",
                    "inputs": {"samples": ["7", 0], "vae": ["3", 0]},
                },
                "9": {
                    "class_type": "PreviewImage",
                    "inputs": {"images": ["8", 0]},
                },
            }
        )
        if pose_image:
            workflow["11"] = {
                "class_type": "LoadImage",
                "inputs": {"image": pose_image},
            }
            workflow["5"]["inputs"]["images.image_2"] = ["11", 0]
        if reference_image:
            workflow["10"] = {
                "class_type": "LoadImage",
                "inputs": {"image": reference_image},
            }
            workflow["5"]["inputs"][
                "images.image_3" if pose_image else "images.image_2"
            ] = ["10", 0]
        return workflow

    if profile == MINIMAX_PROFILE:
        minimax_prompt = (
            f"{MINIMAX_REFERENCE_INSTRUCTION}{prompt}" if reference_image else prompt
        )
        gen_w, gen_h = minimax_generation_size(width, height)
        workflow, model = start()
        workflow.update(
            {
                "2": {
                    "class_type": "CLIPLoader",
                    "inputs": {"clip_name": text_encoder, "type": "minimax"},
                },
                "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
                "4": {"class_type": "LoadImage", "inputs": {"image": image_name}},
                "5": {
                    "class_type": "MiniMaxH3ImageConditioning",
                    "inputs": {
                        "clip": ["2", 0],
                        "vae": ["3", 0],
                        "images.image_0": ["4", 0],
                        "prompt": minimax_prompt,
                        "width": gen_w,
                        "height": gen_h,
                    },
                },
                # CFG-distilled checkpoint: the negative branch is never read,
                # so it is a zeroed copy of the positive.
                "6": {
                    "class_type": "ConditioningZeroOut",
                    "inputs": {"conditioning": ["5", 0]},
                },
                "7": {
                    "class_type": "KSampler",
                    "inputs": {
                        "model": model,
                        "seed": seed,
                        "steps": steps,
                        "cfg": cfg,
                        "sampler_name": sampler,
                        "scheduler": scheduler,
                        "positive": ["5", 0],
                        "negative": ["6", 0],
                        "latent_image": ["5", 1],
                        "denoise": 1.0,
                    },
                },
                "8": {
                    "class_type": "VAEDecode",
                    "inputs": {"samples": ["7", 0], "vae": ["3", 0]},
                },
                "9": {
                    "class_type": "PreviewImage",
                    "inputs": {"images": ["8", 0]},
                },
            }
        )
        if reference_image:
            workflow["10"] = {
                "class_type": "LoadImage",
                "inputs": {"image": reference_image},
            }
            workflow["5"]["inputs"]["images.image_1"] = ["10", 0]
        return workflow

    if profile == MOSS_PROFILE:
        workflow, model = start(apply_lora=True)
        workflow.update(
            {
                "2": {
                    "class_type": "CLIPLoader",
                    "inputs": {
                        "clip_name": text_encoder,
                        "type": "moss_image",
                    },
                },
                "3": {
                    "class_type": "VAELoader",
                    "inputs": {"vae_name": vae},
                },
                "4": {
                    "class_type": "LoadImage",
                    "inputs": {"image": image_name},
                },
                "5": {
                    "class_type": "TextEncodeMOSSImageEdit",
                    "inputs": {
                        "clip": ["2", 0],
                        "prompt": prompt,
                        "vae": ["3", 0],
                        "edit_format": "Moss-Image-Edit",
                        "image_strength": 1.0,
                        "images.image_0": ["4", 0],
                    },
                },
                "6": {
                    "class_type": "TextEncodeMOSSImageEdit",
                    "inputs": {
                        "clip": ["2", 0],
                        "prompt": negative,
                        "vae": ["3", 0],
                        "edit_format": "Moss-Image-Edit",
                        "image_strength": 1.0,
                        "images.image_0": ["4", 0],
                    },
                },
                "8": {
                    "class_type": "EmptyFlux2LatentImage",
                    "inputs": {"width": width, "height": height, "batch_size": 1},
                },
                "9": {
                    "class_type": "KSampler",
                    "inputs": {
                        "model": ["7", 0],
                        "seed": seed,
                        "steps": steps,
                        "cfg": cfg,
                        "sampler_name": sampler,
                        "scheduler": scheduler,
                        "positive": ["5", 0],
                        "negative": ["6", 0],
                        "latent_image": ["8", 0],
                        "denoise": denoise,
                    },
                },
                "10": {
                    "class_type": "VAEDecode",
                    "inputs": {"samples": ["9", 0], "vae": ["3", 0]},
                },
                "11": {
                    "class_type": "PreviewImage",
                    "inputs": {"images": ["10", 0]},
                },
            }
        )
        sampler_model = model
        if cfg > 1.0:
            workflow["7"] = {
                "class_type": "SkipLayerGuidanceDiTSimple",
                "inputs": {
                    "model": model,
                    "double_layers": "",
                    "single_layers": "22",
                    "start_percent": 0.0,
                    "end_percent": 1.0,
                },
            }
            sampler_model = ["7", 0]
        workflow["9"]["inputs"]["model"] = sampler_model
        if reference_image:
            workflow["12"] = {
                "class_type": "LoadImage",
                "inputs": {"image": reference_image},
            }
            workflow["13"] = {
                "class_type": "ImageScale",
                "inputs": {
                    "image": ["12", 0],
                    "upscale_method": "lanczos",
                    "width": width,
                    "height": height,
                    "crop": "disabled",
                },
            }
            for node in ("5", "6"):
                workflow[node]["inputs"]["images.image_1"] = ["13", 0]
        return workflow

    raise ComfyError(f"unknown profile {profile!r}")


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------


def align16(value: int) -> int:
    return max(16, int(round(value / 16.0)) * 16)


def compute_crop(
    bounds: list[int], doc_w: int, doc_h: int, padding: int
) -> tuple[int, int, int, int]:
    x, y, w, h = (int(v) for v in bounds)
    x0 = max(0, x - padding)
    y0 = max(0, y - padding)
    x1 = min(doc_w, x + w + padding)
    y1 = min(doc_h, y + h + padding)
    cw = min(doc_w, align16(x1 - x0))
    ch = min(doc_h, align16(y1 - y0))
    x0 = min(max(0, x0), doc_w - cw)
    y0 = min(max(0, y0), doc_h - ch)
    return x0, y0, cw, ch


def cover_rect(
    crop: list[int] | tuple[int, int, int, int],
    selection: list[int] | tuple[int, int, int, int],
) -> tuple[int, int, int, int] | None:
    """Return the rectangle needed to cover both the crop and the selection.

    ``compute_crop`` rounds to a multiple of 16, which can leave a few pixels
    of the selection uncovered when the document edge itself is not aligned
    (a 1366 px wide canvas becomes a 1360 px crop).  The generated layer is then
    composited at the crop offset and a blank column remains at the document
    edge.  Stretching the result over the union avoids that gap; the change is
    at most 15 px, so it is invisible in practice.
    """
    x0, y0, cw, ch = (int(v) for v in crop)
    sx, sy, sw, sh = (int(v) for v in selection)
    ux0 = min(x0, sx)
    uy0 = min(y0, sy)
    ux1 = max(x0 + cw, sx + sw)
    uy1 = max(y0 + ch, sy + sh)
    if (ux0, uy0, ux1 - ux0, uy1 - uy0) == (x0, y0, cw, ch):
        return None
    return ux0, uy0, ux1 - ux0, uy1 - uy0


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Persistent sessions (gallery per layer)
# ---------------------------------------------------------------------------


def sessions_root(ctx: dict[str, Any]) -> Path:
    configured = ctx["cfg"].get("app", {}).get("sessions_dir")
    if configured:
        return as_path(str(configured))
    return default_user_dir() / "sessions"


def store_reference(
    store: SessionStore,
    sdata: dict[str, Any],
    source: Path,
    display_name: str | None = None,
) -> Path:
    source = as_path(str(source))
    if not source.exists():
        raise ControlError(f"image de référence introuvable : {source}")
    directory = store.directory(str(sdata["id"]))
    image_path = directory / "reference.png"
    thumb_path = directory / "reference_thumb.png"
    info = normalize_reference(source, image_path, thumb_path)
    sdata["reference"] = {
        "image": "reference.png",
        "thumb": "reference_thumb.png",
        "name": display_name or source.name,
        "enabled": True,
        "width": info.get("width"),
        "height": info.get("height"),
    }
    store.save(sdata)
    return image_path


def session_reference_path(
    store: SessionStore, sdata: dict[str, Any]
) -> Path | None:
    reference = sdata.get("reference")
    if not isinstance(reference, dict) or not reference.get("enabled", True):
        return None
    relative = reference.get("image") or "reference.png"
    path = store.directory(str(sdata["id"])) / str(relative)
    return path if path.exists() else None


def store_pose(
    store: SessionStore,
    sdata: dict[str, Any],
    source: Path,
    display_name: str | None = None,
) -> Path:
    source = as_path(str(source))
    if not source.exists():
        raise ControlError(f"image de pose introuvable : {source}")
    directory = store.directory(str(sdata["id"]))
    image_path = directory / "pose.png"
    thumb_path = directory / "pose_thumb.png"
    info = normalize_reference(source, image_path, thumb_path)
    sdata["pose"] = {
        "image": "pose.png",
        "thumb": "pose_thumb.png",
        "name": display_name or source.name,
        "enabled": True,
        "width": info.get("width"),
        "height": info.get("height"),
    }
    store.save(sdata)
    return image_path


def session_pose_path(
    store: SessionStore, sdata: dict[str, Any]
) -> Path | None:
    pose = sdata.get("pose")
    if not isinstance(pose, dict):
        return None
    relative = pose.get("image") or "pose.png"
    path = store.directory(str(sdata["id"])) / str(relative)
    return path if path.exists() else None


def rel_to_root(ctx: dict[str, Any], path: Path) -> str:
    try:
        return path.resolve().relative_to(ctx["automation_root"].resolve()).as_posix()
    except ValueError as exc:
        raise SystemExit(
            f"{path} n'est pas dans le dossier d'automation de PhotoCraft ({ctx['automation_root']})."
        ) from exc


def connect_control(ctx: dict[str, Any]) -> ControlClient:
    return ControlClient(ctx["host"], ctx["port"], read_token(ctx["token_path"]))


def is_stablecraft_recent(path: object) -> bool:
    normalized = str(path).replace("\\", "/")
    if normalized.startswith("sessions/"):
        return (
            "/generations/" in normalized
            or normalized.endswith(("/mask.png", "/base.png", "/after.png"))
        )
    return "/sessions/" in normalized and "/generations/" in normalized


def clean_recent_files(control: ControlClient) -> None:
    """Drop StableCraft temp documents from PhotoCraft's recent-files list.

    `app.open` is how the bridge brings `result.png` and `mask.png` into
    PhotoCraft, and PhotoCraft records every open in File > Open Recent. Those
    entries are implementation details, not documents the user wants there.
    """
    try:
        recent = control.execute("prefs.get", {"path": "fileHandling.recentFiles"})
        if not isinstance(recent, list):
            return
        kept = [entry for entry in recent if not is_stablecraft_recent(entry)]
        if len(kept) != len(recent):
            control.execute(
                "prefs.set",
                {"path": "fileHandling.recentFiles", "value": kept},
            )
    except ControlError:
        # Older PhotoCraft builds may not expose the preference through
        # automation; the gallery keeps working without this cleanup.
        pass


def save_composite(
    control: ControlClient,
    automation_root: Path,
    path: Path,
    orig_index: int,
) -> None:
    """Save the flattened composite without PhotoCraft's flatten notice.

    Saving a multi-layer document as PNG makes PhotoCraft post a warning notice
    ("layers flattened"), which appears in the lower-right corner. Duplicating
    the document merged produces a single-layer document, so the same PNG save
    has no warning. The temporary document is closed immediately.
    """
    duplicate = control.execute(
        "image.duplicate",
        {
            "name": f"StableCraft Composite {time.time_ns()}",
            "mergedOnly": True,
        },
    )
    duplicate_index = int(duplicate["document"])
    try:
        try:
            relative = path.resolve().relative_to(automation_root.resolve()).as_posix()
        except ValueError as exc:
            raise ControlError(
                f"{path} n'est pas dans le dossier d'automation de PhotoCraft ({automation_root})."
            ) from exc
        control.save(relative)
    finally:
        control.close_quietly(duplicate_index)
        control.activate(orig_index)


def document_has_session_layer(
    control: ControlClient, doc_index: int, session_id: str
) -> bool:
    prefix = f"StableCraft [{session_id}]"
    try:
        listing = control.execute(
            "layer.list", {"document": int(doc_index), "flat": True}
        )
    except ControlError:
        return False
    layers = listing.get("layers", []) if isinstance(listing, dict) else listing
    if not isinstance(layers, list):
        return False

    def walk(items: list[Any]) -> bool:
        for layer in items:
            if not isinstance(layer, dict):
                continue
            if str(layer.get("name", "")).startswith(prefix):
                return True
            if walk(layer.get("children", [])):
                return True
        return False

    return walk(layers)


def find_session_document(
    control: ControlClient,
    docs: list[dict[str, Any]],
    active: int,
    sdata: dict[str, Any],
) -> dict[str, Any] | None:
    """Find the open document that actually contains this session layer.

    A project can be saved/renamed after its StableCraft layer was created, or
    document indexes can shift when another file is closed. The stored
    document name/path is therefore only a fallback; the layer itself is the
    reliable link.
    """
    session_id = str(sdata.get("id") or "")
    if not session_id:
        return None
    stored = sdata.get("document") if isinstance(sdata.get("document"), dict) else {}
    indexes: list[int] = [active]
    try:
        stored_index = stored.get("index")
        if stored_index is not None:
            value = int(stored_index)
            if value not in indexes:
                indexes.append(value)
    except (TypeError, ValueError):
        pass
    for value in (int(d["index"]) for d in docs):
        if value not in indexes:
            indexes.append(value)
    by_index = {int(d["index"]): d for d in docs}
    for index in indexes:
        if index not in by_index:
            continue
        # The active document can be checked without layer.list, which keeps
        # compatibility with PhotoCraft builds where that command is missing.
        if index == active and find_session_layer(control, session_id):
            return by_index[index]
        if document_has_session_layer(control, index, session_id):
            return by_index[index]
    return None


def current_document(control: ControlClient, sdata: dict[str, Any] | None = None) -> dict[str, Any]:
    ui = control.request("ui.inspect")
    docs = ui["session"]["documents"]
    if not docs:
        raise ControlError("aucun document ouvert dans PhotoCraft")
    active = int(ui["session"]["active"])
    doc: dict[str, Any] | None = None
    if sdata is not None:
        doc = find_session_document(control, docs, active, sdata)
        if doc is None:
            name = sdata["document"]["name"]
            path = sdata["document"].get("path")
            matches = [
                d for d in docs
                if d["name"] == name and (path is None or d.get("path") == path)
            ]
            if not matches:
                # The file may have been moved since the session was created. If
                # its name is unique among the open documents, keep it usable.
                by_name = [d for d in docs if d["name"] == name]
                if len(by_name) == 1:
                    matches = by_name
            if not matches:
                raise ControlError(
                    f"le document de la session ({name}) n'est pas ouvert"
                )
            doc = next((d for d in matches if d["index"] == active), matches[0])
    else:
        doc = next(d for d in docs if d["index"] == active)
    control.activate(int(doc["index"]))
    return doc


def find_session_layer(control: ControlClient, session_id: str) -> dict[str, Any] | None:
    prefix = f"StableCraft [{session_id}]"

    def walk(layers: list[dict[str, Any]]) -> dict[str, Any] | None:
        for layer in layers:
            if str(layer.get("name", "")).startswith(prefix):
                return layer
            found = walk(layer.get("children", []))
            if found:
                return found
        return None

    return walk(control.inspect().get("layers", []))


def load_mask_selection(
    control: ControlClient,
    ctx: dict[str, Any],
    store: SessionStore,
    sdata: dict[str, Any],
    orig_index: int,
) -> bool:
    channel = sdata.get("mask_channel")
    if channel:
        try:
            control.execute("select.loadSelection", {"channel": channel})
            return True
        except ControlError:
            pass

    mask_path = store.mask_path(sdata)
    if not mask_path.exists():
        return False
    mask_rel = rel_to_root(ctx, mask_path)
    control.open(mask_rel)
    ui = control.request("ui.inspect")
    mask_docs = [d for d in ui["session"]["documents"] if d["name"] == mask_path.name]
    if not mask_docs:
        return False
    mask_doc = int(mask_docs[-1]["index"])
    control.activate(orig_index)
    control.execute("select.loadSelection", {"channel": "composite", "document": mask_doc})
    control.close_quietly(mask_doc)
    control.activate(orig_index)
    return True


def apply_session_result(
    control: ControlClient,
    ctx: dict[str, Any],
    store: SessionStore,
    sdata: dict[str, Any],
    result_path: Path,
    crop: list[int],
    feather: int,
    orig_index: int,
    restore_selection: bool,
) -> int:
    if not result_path.exists():
        raise ControlError(f"résultat introuvable : {result_path}")
    if not load_mask_selection(control, ctx, store, sdata, orig_index):
        raise ControlError("impossible de recharger le masque de la session")

    # A crop rounded down to a multiple of 16 can miss the last pixels of a
    # selection that touches a non-aligned document edge.  Stretch the result
    # over the union so the applied layer fills the selection completely.
    apply_path = result_path
    cover = cover_rect(crop, sdata.get("selection") or crop)
    if cover is not None:
        with Image.open(result_path) as opened:
            fitted = opened.convert("RGB").resize(
                (cover[2], cover[3]), Image.LANCZOS
            )
        apply_path = result_path.with_name(result_path.stem + "_cover.png")
        fitted.save(apply_path)
        crop = list(cover)

    result_rel = rel_to_root(ctx, apply_path)
    control.open(result_rel)
    ui = control.request("ui.inspect")
    result_docs = [d for d in ui["session"]["documents"] if d["name"] == apply_path.name]
    if not result_docs:
        raise ControlError("le document de résultat n'est pas ouvert")
    result_doc = int(result_docs[-1]["index"])
    control.activate(result_doc)
    result_layer = control.inspect()["activeLayer"]

    control.activate(orig_index)
    target = find_session_layer(control, str(sdata["id"]))
    temporary_layer: int | None = None
    if target:
        control.execute("layer.select", {"layer": target["id"]})
    elif control.inspect().get("activeLayer") is None:
        # `layer.copyToDocument` needs an active destination layer. Some PSDs
        # open with no layer selected, so create one and remove it afterwards.
        created = control.execute(
            "layer.new.layer", {"name": "StableCraft (temporaire)"}
        )
        temporary_layer = int(created["layer"])

    x0, y0, _cw, _ch = crop
    try:
        copied = control.execute(
            "layer.copyToDocument",
            {
                "document": orig_index,
                "source": result_doc,
                "layers": [result_layer],
                "offset": [x0, y0],
                "name": sdata["layer_name"],
            },
        )
    except ControlError:
        if temporary_layer is not None:
            control.execute("layer.delete", {"layer": temporary_layer})
        raise
    new_layer = int(copied["layers"][0])
    if temporary_layer is not None:
        control.execute("layer.delete", {"layer": temporary_layer})
    if target:
        control.execute("layer.delete", {"layer": target["id"]})
    if not control.inspect().get("hasSelection"):
        if not load_mask_selection(control, ctx, store, sdata, orig_index):
            raise ControlError("impossible de recharger le masque avant d'appliquer le calque")
    control.execute("layer.layerMask.revealSelection", {"layer": new_layer})
    control.execute("layer.layerMask.edit", {"layer": new_layer, "feather": feather})
    if restore_selection:
        try:
            load_mask_selection(control, ctx, store, sdata, orig_index)
        except ControlError:
            pass

    control.close_quietly(result_doc)
    if apply_path != result_path:
        try:
            apply_path.unlink()
        except OSError:
            pass
    control.activate(orig_index)
    return new_layer


def save_session_snapshot(
    control: ControlClient,
    ctx: dict[str, Any],
    store: SessionStore,
    sdata: dict[str, Any],
    orig_doc: dict[str, Any],
) -> None:
    base = store.base_path(sdata)
    base.parent.mkdir(parents=True, exist_ok=True)
    save_composite(control, ctx["automation_root"], base, int(orig_doc["index"]))
    if not base.exists():
        raise ControlError(f"PhotoCraft n'a pas écrit {base}")

    sid = str(sdata["id"])
    channel = f"StableCraft Mask {sid}"
    sdata["mask_channel"] = channel
    control.execute("select.saveSelection", {"name": channel, "channel": "new"})
    duplicate = control.execute(
        "channel.duplicate",
        {"channel": channel, "document": "new", "name": f"StableCraft Mask {sid}"},
    )
    mask_doc = int(duplicate["document"])
    mask = store.mask_path(sdata)
    control.save(rel_to_root(ctx, mask))
    control.close(mask_doc)
    control.activate(int(orig_doc["index"]))
    if not control.inspect().get("hasSelection"):
        control.execute("select.loadSelection", {"channel": channel})


def create_session(
    ctx: dict[str, Any],
    control: ControlClient,
    store: SessionStore,
    orig_doc: dict[str, Any],
    inspect: dict[str, Any],
    prompt: str,
) -> dict[str, Any]:
    sid = store.new_id()
    sdata = {
        "id": sid,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "document": {
            "name": orig_doc["name"],
            "path": orig_doc.get("path"),
            "width": int(orig_doc["width"]),
            "height": int(orig_doc["height"]),
            "index": int(orig_doc["index"]),
        },
        "selection": [int(v) for v in inspect["selectionBounds"]],
        "layer_name": session_layer_name(sid, prompt),
        "base": "base.png",
        "mask": "mask.png",
        "mask_channel": f"StableCraft Mask {sid}",
        "profile": ctx["profile_name"],
        "mode": ctx["mode"],
        "settings": {
            "padding": ctx["padding"],
            "feather": ctx["feather"],
            "steps": ctx["steps"],
            "cfg": ctx["cfg_scale"],
            "sampler": ctx["sampler"],
            "scheduler": ctx["scheduler"],
            "denoise": ctx["denoise"],
        },
        "generations": [],
        "current": -1,
    }
    store.create(sdata)
    save_session_snapshot(control, ctx, store, sdata, orig_doc)
    store.save(sdata)
    return sdata


def update_session_document(sdata: dict[str, Any], doc: dict[str, Any]) -> None:
    """Keep the session attached to the current file after Save / Save As."""
    sdata["document"] = {
        "name": doc["name"],
        "path": doc.get("path"),
        "width": int(doc["width"]),
        "height": int(doc["height"]),
        "index": int(doc["index"]),
    }


def _flatten_layers(layers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flat: list[dict[str, Any]] = []
    for layer in layers:
        flat.append(layer)
        flat.extend(_flatten_layers(layer.get("children", [])))
    return flat


def _layers_for_session(doc: dict[str, Any], session_id: str) -> list[dict[str, Any]]:
    prefix = f"StableCraft [{session_id}]"
    return [
        layer
        for layer in _flatten_layers(doc.get("layers", []))
        if str(layer.get("name", "")).startswith(prefix)
    ]


def _session_prompt(sdata: dict[str, Any]) -> str:
    generations = sdata.get("generations", [])
    current = int(sdata.get("current", -1))
    if 0 <= current < len(generations):
        return str(generations[current].get("prompt", "") or "")
    return ""


def _clone_session_for_layer(
    store: SessionStore,
    sdata: dict[str, Any],
    layer: dict[str, Any],
    doc: dict[str, Any],
) -> dict[str, Any]:
    source = store.directory(str(sdata["id"]))
    if not source.exists():
        raise ControlError(f"session source introuvable : {source}")
    new_id = store.new_id()
    while store.directory(new_id).exists():
        new_id = store.new_id()
    store.clone_directory(str(sdata["id"]), new_id)
    cloned = store.load(new_id)
    cloned["id"] = new_id
    cloned["layer_id"] = int(layer["id"])
    cloned["layer_name"] = session_layer_name(new_id, _session_prompt(cloned))
    cloned["mask_channel"] = f"StableCraft Mask {new_id}"
    update_session_document(cloned, doc)
    store.save(cloned)
    return cloned


def ensure_unique_session_layer(
    control: ControlClient,
    store: SessionStore,
    sdata: dict[str, Any],
    doc: dict[str, Any],
) -> dict[str, Any]:
    """Detach duplicated PhotoCraft layers from the same session.

    PhotoCraft duplicates the layer name, including ``StableCraft [id]``. The
    clone must not keep writing into the original session, so every duplicate
    gets its own session directory and a new id in the layer name.
    """
    session_id = str(sdata.get("id") or "")
    try:
        inspect = control.inspect()
    except ControlError:
        return sdata
    layers = _layers_for_session(inspect, session_id)
    if not layers:
        return sdata
    ids = {int(layer["id"]) for layer in layers}
    canonical: int | None = None
    stored_layer_id = sdata.get("layer_id")
    try:
        value = int(stored_layer_id)
        if value in ids:
            canonical = value
    except (TypeError, ValueError):
        pass
    if canonical is None:
        named = [
            layer
            for layer in layers
            if str(layer.get("name", "")) == str(sdata.get("layer_name", ""))
        ]
        if len(named) == 1:
            canonical = int(named[0]["id"])
        else:
            canonical = min(ids)
    sdata["layer_id"] = canonical

    if len(layers) <= 1:
        return sdata

    active: int | None = None
    try:
        active_value = inspect.get("activeLayer")
        if active_value is not None:
            active = int(active_value)
    except (TypeError, ValueError):
        active = None

    selected = sdata
    for layer in sorted(layers, key=lambda item: int(item["id"])):
        layer_id = int(layer["id"])
        if layer_id == canonical:
            continue
        cloned: dict[str, Any] | None = None
        try:
            cloned = _clone_session_for_layer(store, sdata, layer, doc)
            new_name = str(cloned["layer_name"])
            control.execute(
                "layer.renameLayer", {"layer": layer_id, "name": new_name}
            )
        except Exception as exc:  # noqa: BLE001
            if cloned is not None:
                shutil.rmtree(store.directory(str(cloned["id"])), ignore_errors=True)
            if layer_id == active:
                raise ControlError(
                    "impossible de séparer le calque dupliqué de sa session "
                    f"d'origine : {exc}"
                ) from exc
            print(f"Avertissement: duplication de session ignorée : {exc}")
            continue
        if layer_id == active:
            selected = cloned
        print(
            f"Session clonée pour le calque dupliqué {layer_id}: "
            f"{session_id} -> {cloned['id']}"
        )
    return selected


def parse_lora_args(values: list[str] | None) -> list[tuple[str, float]]:
    """Parse repeated ``--lora NAME=STRENGTH`` arguments."""
    loras: list[tuple[str, float]] = []
    seen: set[str] = set()
    for raw in values or []:
        text = str(raw).strip()
        if not text:
            continue
        name = text
        strength = 1.0
        head, separator, tail = text.rpartition("=")
        if separator and head.strip():
            try:
                strength = float(tail.replace(",", "."))
                name = head.strip()
            except ValueError:
                name = text
        name = name.strip()
        if not name:
            continue
        if strength <= 0:
            continue
        key = name.replace("\\", "/").casefold()
        if key in seen:
            raise SystemExit(f"LoRA en double : {name}")
        seen.add(key)
        loras.append((name, max(0.0, min(1.0, strength))))
    if len(loras) > 10:
        raise SystemExit("Maximum 10 LoRA par génération.")
    return loras


def validate_loras(
    comfy: ComfyClient, loras: list[tuple[str, float]] | None
) -> list[tuple[str, float]]:
    """Resolve names against ComfyUI's lora list and clamp strengths."""
    values = list(loras or [])
    if not values:
        return []
    options = comfy.options("LoraLoaderModelOnly", "lora_name")
    lookup = {
        str(option).replace("\\", "/").casefold(): str(option) for option in options
    }
    normalized: list[tuple[str, float]] = []
    missing: list[str] = []
    for name, strength in values[:10]:
        actual = lookup.get(str(name).replace("\\", "/").casefold())
        if actual is None:
            missing.append(str(name))
        else:
            normalized.append((actual, max(0.0, min(1.0, float(strength)))))
    if missing:
        raise ComfyError(
            "LoRA introuvable(s) dans ComfyUI : "
            + ", ".join(missing)
            + "\nOuvre la page LoRA Manager et vérifie que le fichier est visible."
        )
    if len(values) > 10:
        raise ComfyError("Maximum 10 LoRA par génération.")
    return normalized


def validate_sampling(comfy: ComfyClient, sampler: str, scheduler: str) -> None:
    samplers = comfy.options("KSampler", "sampler_name")
    if sampler not in samplers:
        raise ComfyError(
            f"Sampler inconnu : {sampler}.\n"
            f"Disponibles : {', '.join(samplers[:20]) or '(aucun)'}"
        )
    schedulers = comfy.options("KSampler", "scheduler")
    if scheduler not in schedulers:
        raise ComfyError(
            f"Scheduler inconnu : {scheduler}.\n"
            f"Disponibles : {', '.join(schedulers) or '(aucun)'}"
        )


def comfy_generate(
    ctx: dict[str, Any],
    comfy: ComfyClient,
    image_path: Path,
    width: int,
    height: int,
    prompt: str,
    negative: str,
    seed: int,
    reference_path: Path | None = None,
    pose_path: Path | None = None,
    *,
    uploaded_image: str | None = None,
    uploaded_reference: str | None = None,
    uploaded_pose: str | None = None,
    pose_strength: float = 1.0,
    progress: ComfyProgress | None = None,
    progress_scope: str = "generate",
    progress_index: int = 0,
    progress_count: int = 1,
) -> Image.Image:
    mode = ctx["mode"]
    profile = ctx["profile_name"]
    if profile == MOSS_PROFILE and mode == "edit":
        comfy.require_node("TextEncodeMOSSImageEdit")
    ctx["loras"] = validate_loras(comfy, list(ctx.get("loras") or []))
    sampler = str(ctx.get("sampler") or "euler")
    scheduler = str(ctx.get("scheduler") or "simple")
    validate_sampling(comfy, sampler, scheduler)
    comfy.require(unet_loader_for(ctx["unet"]), "unet_name", ctx["unet"])
    comfy.require(clip_loader_for(ctx["text_encoder"]), "clip_name", ctx["text_encoder"])
    comfy.require("VAELoader", "vae_name", ctx["vae"])
    krea2_pose = bool(pose_path and profile == KREA2_TURBO_PROFILE)
    if krea2_pose:
        comfy.require_node("Krea2OstrisEditModelPatch")
        comfy.require_node("TextEncodeKrea2OstrisEdit")
        comfy.require_node("FluxKontextMultiReferenceLatentMethod")
        comfy.require(
            "LoraLoaderModelOnly",
            "lora_name",
            str(ctx.get("pose_lora") or KREA2_POSE_LORA),
        )
    elif profile in KREA_PROFILES and mode == "edit":
        comfy.require_node("Krea2EditModelPatch")
        comfy.require_node("Krea2EditGroundedEncode")
        comfy.require_node("EmptySD3LatentImage")
    elif profile == "krea2_edit":
        comfy.require_node("EmptySD3LatentImage")
    if profile == QWEN_PROFILE:
        comfy.require_node("TextEncodeQwenImage21")
        comfy.require_node("QwenImage21Cache")
    if profile == MINIMAX_PROFILE:
        comfy.require_node(
            "MiniMaxH3ImageConditioning",
            hint=(
                "It ships with ComfyUI 0.45+, so this ComfyUI build is too old: "
                "run update\\update_comfyui_stable.bat and restart."
            ),
        )
    if mode in {"edit", "img2img"} and ctx.get("lora"):
        comfy.require("LoraLoaderModelOnly", "lora_name", ctx["lora"])
    if mode == "img2img" and reference_path is not None:
        raise ComfyError("Le mode IMG2IMG n'utilise pas d'image de référence.")
    if mode == "img2img" and pose_path is not None:
        raise ComfyError("Le mode IMG2IMG n'utilise pas de pose.")
    if reference_path is not None and profile not in REFERENCE_PROFILES:
        raise ComfyError(
            f"L'image de référence n'est pas disponible pour le profil {profile}."
        )

    uploaded = uploaded_image
    if mode in {"edit", "img2img"} and not uploaded:
        uploaded = comfy.upload(image_path, f"stablecraft_{time.time_ns()}.png")
    reference_name = uploaded_reference
    if reference_path is not None and not reference_name:
        reference_name = comfy.upload(
            reference_path, f"stablecraft_ref_{time.time_ns()}.png"
        )
    if reference_path is None:
        reference_name = None
    if pose_path is not None and profile not in {QWEN_PROFILE}:
        raise ComfyError(
            f"Le contrôle de pose n'est pas disponible pour le profil {profile}."
        )
    pose_name = uploaded_pose
    if pose_path is not None and not pose_name:
        fitted_pose = fit_pose_to_target(
            pose_path, width, height, comfy.temp_dir
        )
        pose_name = comfy.upload(
            fitted_pose, f"stablecraft_pose_{time.time_ns()}.png"
        )
    if pose_path is None:
        pose_name = None
    workflow = build_workflow(
        profile,
        image_name=uploaded,
        prompt=prompt,
        negative=negative,
        unet=ctx["unet"],
        text_encoder=ctx["text_encoder"],
        vae=ctx["vae"],
        steps=ctx["steps"],
        cfg=ctx["cfg_scale"],
        sampler=sampler,
        scheduler=scheduler,
        denoise=float(ctx.get("denoise", 1.0)),
        seed=seed,
        width=width,
        height=height,
        prefix="StableCraft",
        ref_boost=ctx["ref_boost"],
        grounding_px=ctx["grounding_px"],
        reference_image=reference_name,
        pose_image=pose_name,
        pose_lora=ctx.get("pose_lora"),
        pose_strength=pose_strength,
        mode=mode,
        lora=ctx.get("lora"),
        lora_strength=float(ctx.get("lora_strength", 1.0)),
        loras=ctx.get("loras"),
    )
    prompt_id = comfy.queue(workflow)
    print(
        f"ComfyUI:   queued {prompt_id} (mode {mode.upper()}, seed {seed}, "
        f"{ctx['steps']} steps, cfg {ctx['cfg_scale']})"
    )
    if progress is not None:
        progress.track(
            workflow,
            prompt_id,
            scope=progress_scope,
            index=progress_index,
            count=progress_count,
        )
    entry = comfy.wait(prompt_id)
    images: list[dict[str, Any]] = []
    for node in entry.get("outputs", {}).values():
        images.extend(node.get("images", []))
    if not images:
        raise ComfyError("ComfyUI returned no image")
    image = images[0]
    try:
        result = comfy.download(image)
    finally:
        comfy.cleanup(image)
    if result.size != (width, height):
        # Never stretch: crop to the target ratio, then resize. Models should
        # already generate at the crop ratio, so this only trims a few pixels
        # from rounding, but it also protects against a square fallback.
        result = ImageOps.fit(
            result, (width, height), method=Image.LANCZOS, centering=(0.5, 0.5)
        )
    return result


def run_session_generate(ctx: dict[str, Any]) -> None:
    args = ctx["args"]
    store = SessionStore(sessions_root(ctx))
    try:
        control = connect_control(ctx)
        clean_recent_files(control)
    except (ControlError, OSError) as exc:
        print("ERROR:", exc, file=sys.stderr)
        raise SystemExit(1)
    comfy = ComfyClient(
        ctx["comfy_endpoint"], timeout=args.timeout, temp_dir=comfy_temp_dir(ctx["cfg"])
    )
    live_preview = LivePreviewWriter(
        ROOT / "user" / "live_preview.png",
        max_size=ctx.get("preview_max"),
    )
    live_preview.reset()
    progress = ComfyProgress(
        ctx["comfy_endpoint"],
        comfy.client_id,
        lambda data: print(
            "PROGRESS: " + json.dumps(data, separators=(",", ":")), flush=True
        ),
        on_preview=live_preview,
    )
    try:
        if args.session:
            sdata = store.load(args.session)
            if args.mode is None:
                generations = sdata.get("generations", [])
                current = int(sdata.get("current", -1))
                if 0 <= current < len(generations):
                    ctx["mode"] = str(generations[current].get("mode", "edit"))
                else:
                    ctx["mode"] = str(sdata.get("mode", "edit"))
            orig_doc = current_document(control, sdata)
            sdata = ensure_unique_session_layer(control, store, sdata, orig_doc)
            update_session_document(sdata, orig_doc)
            store.save(sdata)
            base_abs = store.base_path(sdata)
            if not base_abs.exists():
                raise ControlError(f"base de session introuvable : {base_abs}")
            selection = [int(v) for v in sdata["selection"]]
            print(f"Session:   {sdata['id']} ({len(sdata['generations'])} génération(s))")
        else:
            orig_doc = current_document(control)
            inspect = control.inspect()
            if not inspect.get("hasSelection"):
                raise SystemExit(
                    "Aucune sélection active dans PhotoCraft.\n"
                    "Fais un lasso autour de la zone à modifier."
                )
            selection = [int(v) for v in inspect["selectionBounds"]]
            sdata = create_session(ctx, control, store, orig_doc, inspect, args.prompt)
            base_abs = store.base_path(sdata)
            print(f"Session:   {sdata['id']} (nouvelle)")

        prompt = (args.prompt or "").strip()
        if not prompt:
            raise SystemExit("--prompt est requis pour une génération")

        reference_path: Path | None = None
        if args.reference:
            if ctx["mode"] == "img2img":
                raise SystemExit(
                    "Le mode IMG2IMG n'utilise pas d'image de référence."
                )
            if ctx["profile_name"] not in REFERENCE_PROFILES:
                raise SystemExit(
                    "L'image de référence est disponible pour Krea 2, FLUX.2 Klein 9B, "
                    "FLUX.3 Klein et Qwen Image 2.1, pas pour ce profil."
                )
            if (
                ctx["mode"] == "t2i"
                and ctx["profile_name"] not in T2I_REFERENCE_PROFILES
            ):
                raise SystemExit(
                    "Ce profil n'utilise pas la référence en T2I ; passe en mode EDIT."
                )
            reference_path = store_reference(
                store,
                sdata,
                as_path(args.reference),
                display_name=args.reference_name,
            )
            print(f"Reference: {reference_path}")
        elif (
            ctx["profile_name"] in REFERENCE_PROFILES
            and (
                ctx["mode"] == "edit"
                or (
                    ctx["mode"] == "t2i"
                    and ctx["profile_name"] in T2I_REFERENCE_PROFILES
                )
            )
        ):
            reference_path = session_reference_path(store, sdata)
            if reference_path is not None:
                print(f"Reference: {reference_path}")

        pose_path: Path | None = None
        if getattr(args, "no_pose", False):
            if isinstance(sdata.get("pose"), dict):
                sdata["pose"] = None
                store.save(sdata)
        elif args.pose:
            if ctx["profile_name"] not in {QWEN_PROFILE}:
                raise SystemExit(
                    "Le contrôle de pose n'est disponible que pour Qwen Image 2.1."
                )
            pose_path = store_pose(
                store,
                sdata,
                as_path(args.pose),
                display_name=args.pose_name,
            )
            print(f"Pose:      {pose_path}")
        elif ctx["profile_name"] in {QWEN_PROFILE}:
            pose_path = session_pose_path(store, sdata)
            if pose_path is not None:
                print(f"Pose:      {pose_path}")

        orig_index = int(orig_doc["index"])
        base = Image.open(base_abs).convert("RGB")
        x0, y0, cw, ch = compute_crop(selection, base.width, base.height, ctx["padding"])
        crop_image = base.crop((x0, y0, x0 + cw, y0 + ch))
        sid = str(sdata["id"])
        sdir = store.directory(sid)
        crop_path = sdir / "crop_last.png"
        crop_image.save(crop_path)
        print(f"Crop:      ({x0},{y0}) {cw}x{ch}, padding={ctx['padding']}")

        if args.dry_run:
            print("Dry run: session créée, arrêt avant ComfyUI.")
            print(f"SESSION: {sid}")
            return

        batch = max(1, min(16, int(getattr(args, "batch", 1) or 1)))
        if args.seed is not None and args.seed >= 0:
            seeds = [
                int(args.seed + index) % (2**63) for index in range(batch)
            ]
        else:
            seeds = [random.randrange(0, 2**63 - 1) for _ in range(batch)]

        # Upload the source crop and the reference once for the whole batch.
        uploaded_image = None
        if ctx["mode"] in {"edit", "img2img"}:
            uploaded_image = comfy.upload(
                crop_path, f"stablecraft_{time.time_ns()}.png"
            )
        uploaded_reference = None
        if reference_path is not None:
            uploaded_reference = comfy.upload(
                reference_path, f"stablecraft_ref_{time.time_ns()}.png"
            )
        uploaded_pose = None
        if pose_path is not None:
            fitted_pose = fit_pose_to_target(
                pose_path, cw, ch, comfy.temp_dir
            )
            uploaded_pose = comfy.upload(
                fitted_pose, f"stablecraft_pose_{time.time_ns()}.png"
            )

        sdata["layer_name"] = session_layer_name(sid, prompt)
        sdata["profile"] = ctx["profile_name"]
        sdata["mode"] = ctx["mode"]
        sdata["settings"] = {
            "padding": ctx["padding"],
            "feather": ctx["feather"],
            "steps": ctx["steps"],
            "cfg": ctx["cfg_scale"],
            "sampler": ctx["sampler"],
            "scheduler": ctx["scheduler"],
            "denoise": ctx["denoise"],
        }
        orig_index = int(orig_doc["index"])
        applied_any = False
        for batch_index, seed in enumerate(seeds):
            started = time.time()
            result = comfy_generate(
                ctx,
                comfy,
                crop_path,
                cw,
                ch,
                prompt,
                args.negative,
                seed,
                reference_path=reference_path,
                pose_path=pose_path,
                uploaded_image=uploaded_image,
                uploaded_reference=uploaded_reference,
                uploaded_pose=uploaded_pose,
                pose_strength=float(getattr(args, "pose_strength", 1.0) or 1.0),
                progress=progress,
                progress_scope="generate",
                progress_index=batch_index,
                progress_count=batch,
            )
            elapsed = time.time() - started

            index = len(sdata["generations"])
            gdir = store.generation_dir(sdata, index)
            gdir.mkdir(parents=True, exist_ok=True)
            result_path = gdir / "result.png"
            result.save(result_path)
            crop_image.save(gdir / "crop.png")
            preview = result.copy()
            preview.thumbnail(
                ctx.get("preview_max") or (446, 286), Image.LANCZOS
            )
            try:
                preview.save(gdir / "preview.png")
            except OSError:
                pass
            thumb = result.copy()
            # The gallery cell is 4:3 (128x96).  Keep the thumbnail inside
            # that box; the UI centres it without cropping the result.
            thumb.thumbnail((128, 96), Image.LANCZOS)
            thumb.save(gdir / "thumb.png")
            generation = {
                "prompt": prompt,
                "negative": args.negative,
                "seed": seed,
                "steps": ctx["steps"],
                "cfg": ctx["cfg_scale"],
                "sampler": ctx["sampler"],
                "scheduler": ctx["scheduler"],
                "denoise": ctx["denoise"],
                "profile": ctx["profile_name"],
                "mode": ctx["mode"],
                "feather": ctx["feather"],
                "padding": ctx["padding"],
                "loras": [
                    {"name": name, "strength": strength}
                    for name, strength in (ctx.get("loras") or [])
                ],
                "crop": [x0, y0, cw, ch],
                "crop_offset": [x0, y0],
                "crop_size": [cw, ch],
                "result": f"generations/{index}/result.png",
                "preview": f"generations/{index}/preview.png",
                "thumb": f"generations/{index}/thumb.png",
                "reference": (
                    (sdata.get("reference") or {}).get("name")
                    if reference_path
                    and isinstance(sdata.get("reference"), dict)
                    else None
                ),
                "elapsed": round(elapsed, 1),
                "batch": batch,
                "batch_index": batch_index + 1,
                "favorite": False,
            }
            store.add_generation(sdata, generation)
            store.save(sdata)
            print(f"Result:    {result_path} ({elapsed:.1f}s)")
            print(f"SESSION: {sid}")
            print(f"GENERATION: {index}")

            if args.no_apply:
                continue

            # PhotoCraft may close an idle control connection during sampling.
            control.close_socket()
            control = connect_control(ctx)
            orig_doc = current_document(control, sdata)
            update_session_document(sdata, orig_doc)
            store.save(sdata)
            orig_index = int(orig_doc["index"])
            new_layer = apply_session_result(
                control,
                ctx,
                store,
                sdata,
                result_path,
                [x0, y0, cw, ch],
                ctx["feather"],
                orig_index,
                restore_selection=True,
            )
            sdata["layer_name"] = session_layer_name(sid, prompt)
            sdata["layer_id"] = int(new_layer)
            sdata["current"] = index
            store.save(sdata)
            applied_any = True
            print(f"Layer:     {new_layer} {sdata['layer_name']}")

        if args.no_apply:
            print("No-apply: génération(s) enregistrée(s), calque non modifié.")
        elif args.save_preview and applied_any:
            # Reconnect in case PhotoCraft closed the connection after the last
            # apply; save_composite reads the current composite.  A preview is
            # optional and must not turn a successful batch into an error.
            preview = sdir / "after.png"
            try:
                control.close_socket()
                control = connect_control(ctx)
                save_composite(
                    control, ctx["automation_root"], preview, orig_index
                )
                print(f"Preview:   {preview}")
            except (ControlError, OSError) as exc:
                print(f"Preview:   unavailable ({exc})", file=sys.stderr)

        print("Done.")
    except (
        ControlError,
        ComfyError,
        requests.RequestException,
        ValueError,
        OSError,
    ) as exc:
        print("ERROR:", exc, file=sys.stderr)
        comfy.interrupt()
        raise SystemExit(1)
    finally:
        progress.stop()
        try:
            clean_recent_files(control)
        except (ControlError, OSError):
            pass
        control.close_socket()


def run_session_apply(ctx: dict[str, Any]) -> None:
    args = ctx["args"]
    store = SessionStore(sessions_root(ctx))
    sdata = store.load(args.apply)
    generations = sdata.get("generations", [])
    if not generations:
        raise SystemExit(f"la session {args.apply} n'a aucune génération")
    index = args.generation if args.generation is not None else int(sdata.get("current", -1))
    if index < 0:
        index = len(generations) - 1
    if index >= len(generations):
        raise SystemExit(f"génération {index} hors limites (0..{len(generations) - 1})")
    generation = generations[index]
    result_path = store.directory(str(sdata["id"])) / generation["result"]
    if not result_path.exists():
        raise SystemExit(f"résultat introuvable : {result_path}")
    crop = [int(v) for v in generation.get("crop", [0, 0, 0, 0])]
    if crop[2] <= 0 or crop[3] <= 0:
        base = Image.open(store.base_path(sdata))
        crop = list(compute_crop(sdata["selection"], base.width, base.height, int(sdata["settings"].get("padding", 96))))
    feather = int(generation.get("feather", sdata["settings"].get("feather", 10)))
    sdata["layer_name"] = session_layer_name(str(sdata["id"]), generation.get("prompt", ""))

    try:
        control = connect_control(ctx)
        clean_recent_files(control)
    except (ControlError, OSError) as exc:
        print("ERROR:", exc, file=sys.stderr)
        raise SystemExit(1)
    try:
        orig_doc = current_document(control, sdata)
        sdata = ensure_unique_session_layer(control, store, sdata, orig_doc)
        update_session_document(sdata, orig_doc)
        store.save(sdata)
        orig_index = int(orig_doc["index"])
        new_layer = apply_session_result(
            control, ctx, store, sdata, result_path, crop, feather,
            orig_index, restore_selection=False,
        )
        sdata["current"] = index
        sdata["mode"] = str(generation.get("mode", "edit"))
        sdata["layer_id"] = int(new_layer)
        store.save(sdata)
        print(f"SESSION: {sdata['id']}")
        print(f"GENERATION: {index}")
        print(f"Layer:     {new_layer} {sdata['layer_name']}")
        if args.save_preview:
            preview = store.directory(str(sdata["id"])) / "after.png"
            save_composite(control, ctx["automation_root"], preview, orig_index)
            print(f"Preview:   {preview}")
        print("Done.")
    finally:
        clean_recent_files(control)
        control.close_socket()


def _xyz_axis_value_label(axis: dict[str, Any], value: Any) -> str:
    type_id = str(axis.get("type") or "none")
    if type_id == "none":
        return ""
    label = axis_label(type_id)
    if type_id == "lora":
        name = str(axis.get("lora") or axis.get("lora_resolved") or "")
        if name:
            label = f"LoRA {name}"
    text = f"{label} = {format_value(value)}"
    if len(text) > 64:
        text = text[:63].rstrip() + "…"
    return text


def _xyz_cell_settings(
    ctx: dict[str, Any],
    axes: dict[str, dict[str, Any]],
    values: dict[str, Any],
) -> dict[str, Any]:
    """Apply the X, Y and Z values to a copy of the base generation settings."""
    args = ctx["args"]
    prompt = str(args.prompt or "")
    negative = str(args.negative or "")
    steps = int(ctx["steps"])
    cfg = float(ctx["cfg_scale"])
    sampler = str(ctx["sampler"])
    scheduler = str(ctx["scheduler"])
    denoise = float(ctx["denoise"])
    loras = list(ctx.get("loras") or [])
    for axis_id in AXIS_IDS:
        axis = axes[axis_id]
        type_id = str(axis.get("type") or "none")
        if type_id == "none":
            continue
        value = values.get(axis_id)
        if type_id == "prompt_sr":
            search = sr_search(axis["values"])
            replacement = str(value)
            prompt = prompt.replace(search, replacement)
            negative = negative.replace(search, replacement)
        elif type_id == "negative_sr":
            search = sr_search(axis["values"])
            negative = negative.replace(search, str(value))
        elif type_id == "sampler":
            sampler = str(value)
        elif type_id == "scheduler":
            scheduler = str(value)
        elif type_id == "steps":
            steps = int(value)
        elif type_id == "cfg":
            cfg = float(value)
        elif type_id == "denoise":
            denoise = float(value)
        elif type_id == "lora":
            name = str(axis.get("lora_resolved") or axis.get("lora") or "")
            key = name.replace("\\", "/").casefold()
            loras = [
                (existing, strength)
                for existing, strength in loras
                if existing.replace("\\", "/").casefold() != key
            ]
            strength = float(value)
            if strength > 0:
                loras.append((name, strength))
    return {
        "prompt": prompt,
        "negative": negative,
        "steps": steps,
        "cfg": cfg,
        "sampler": sampler,
        "scheduler": scheduler,
        "denoise": denoise,
        "loras": loras,
    }


def default_caption_model(options: list[str]) -> str:
    """Prefer a PromptGen build, then any large Florence-2, then the first."""
    if not options:
        return ""
    if CAPTION_MODEL_FALLBACK in options:
        return CAPTION_MODEL_FALLBACK
    for marker in ("promptgen", "large"):
        for name in options:
            if marker in str(name).lower():
                return str(name)
    return str(options[0])


def florence_caption_workflow(
    image_name: str,
    *,
    model: str,
    task: str = "description",
    seed: int = 42,
    max_new_tokens: int | None = None,
    keep_model_loaded: bool = False,
) -> dict[str, Any]:
    """Build the independent Florence-2 workflow used by the caption tool."""
    key = task if task in CAPTION_TASKS else "description"
    spec = CAPTION_TASKS[key]
    return {
        "1": {
            "class_type": "Florence2ModelLoader",
            "inputs": {"model": model, "precision": "fp16"},
        },
        "2": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "3": {
            "class_type": "Florence2Run",
            "inputs": {
                "image": ["2", 0],
                "florence2_model": ["1", 0],
                "text_input": "",
                "task": spec["task"],
                "fill_mask": False,
                # The last attempt unloads Florence-2; the user's generation
                # model is evicted only if ComfyUI needs the room.
                "keep_model_loaded": bool(keep_model_loaded),
                "max_new_tokens": int(max_new_tokens or spec["max_tokens"]),
                "num_beams": 3,
                "do_sample": bool(spec["do_sample"]),
                "seed": int(seed),
            },
        },
        "4": {"class_type": "PreviewAny", "inputs": {"source": ["3", 2]}},
    }


def qwen_caption_workflow(
    image_name: str,
    *,
    model: str,
    prompt: str,
    preset_prompt: str = "🖼️ Detailed Description",
    seed: int = 42,
    max_tokens: int = 512,
    device: str = "auto",
    temperature: float = 0.2,
) -> dict[str, Any]:
    """Build a QwenVL GGUF workflow from the 1038lab node."""
    cpu = device == "cpu"
    return {
        "1": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "2": {
            "class_type": "AILab_QwenVL_GGUF_Advanced",
            "inputs": {
                "model_name": model,
                "device": "cpu" if cpu else "auto",
                "preset_prompt": preset_prompt,
                "custom_prompt": prompt,
                "max_tokens": int(max_tokens),
                "temperature": float(temperature),
                "top_p": 0.9,
                "repetition_penalty": 1.1,
                "frame_count": 16,
                "video_frame_size": "auto",
                "ctx": 8192,
                "n_batch": 512,
                "gpu_layers": 0 if cpu else -1,
                "image_max_tokens": 4096,
                "top_k": 0,
                "pool_size": 4194304,
                "keep_model_loaded": False,
                "seed": int(seed),
                "image": ["1", 0],
            },
        },
        "3": {"class_type": "PreviewAny", "inputs": {"source": ["2", 0]}},
    }


def joy_caption_workflow(
    image_name: str,
    *,
    model: str,
    prompt_style: str,
    caption_length: str = "any",
    device: str = "auto",
) -> dict[str, Any]:
    """Build a JoyCaption GGUF workflow from the 1038lab node."""
    return {
        "1": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "2": {
            "class_type": "JC_GGUF",
            "inputs": {
                "image": ["1", 0],
                "model": model,
                "processing_mode": "CPU" if device == "cpu" else "Auto",
                "prompt_style": prompt_style,
                "caption_length": caption_length,
                "memory_management": "Clear After Run",
            },
        },
        "3": {"class_type": "PreviewAny", "inputs": {"source": ["2", 0]}},
    }


def looks_like_tags(text: str) -> bool:
    """True for a compact comma-separated tag list (no prose sentences)."""
    value = str(text or "").strip()
    if not value or len(value) > 1000:
        return False
    if value.count(",") < 2:
        return False
    if value.count(".") > 1 or value.count("\n") > 1:
        return False
    return True


def best_caption_candidate(candidates: list[str], *, task: str) -> str:
    """Pick the most tag-like attempt, or the shortest non-empty text."""
    usable = [value for value in candidates if str(value or "").strip()]
    if not usable:
        return ""
    if task == "tags":
        for value in sorted(usable, key=len):
            if looks_like_tags(value):
                return value
    return min(usable, key=len)


def _dedupe_caption_sentences(text: str) -> str:
    """Drop repeated sentences; PromptGen tends to ramble on longer modes."""
    kept: list[str] = []
    seen: set[str] = set()
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        key = re.sub(r"[^a-z0-9]+", " ", sentence.lower()).strip()
        if len(key) >= 6 and key in seen:
            continue
        if key:
            seen.add(key)
        kept.append(sentence)
    return " ".join(kept)


def clean_caption_text(text: str, *, task: str = "description") -> str:
    """Turn raw Florence-2 text into something usable as a prompt."""
    value = str(text or "").replace("\r\n", "\n")
    for token in ("<s>", "</s>", "<pad>", "</pad>"):
        value = value.replace(token, "")
    value = value.strip()
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    if task == "description":
        lowered = value.lower()
        for prefix in CAPTION_META_PREFIXES:
            if lowered.startswith(prefix):
                value = value[len(prefix) :].lstrip()
                break
    if task == "mixed":
        value = _dedupe_caption_sentences(value)
    if value and task != "tags":
        value = value[0].upper() + value[1:]
    return value.strip()


_CAPTION_META_LABEL = re.compile(
    r"(?:^|\s)(?:ASSET|STYLE|COLORS?|TEXTURES?|LOCATION|OBJECTS?|TAGS?|"
    r"DESCRIPTION|TECHNIQUE|LIGHTING|COMPOSITION|MOOD|CAMERA|MEDIUM|SUBJECT|"
    r"SETTING|BACKGROUND|FOREGROUND)\s*:",
    re.IGNORECASE,
)


def _trim_caption_meta(text: str) -> str:
    """Drop JoyCaption-style ASSET/STYLE/TAGS sections from a caption."""
    match = _CAPTION_META_LABEL.search(text)
    if match is not None and match.start() >= 60:
        return text[: match.start()].rstrip(" ;,\n")
    return text


_ASSISTANT_MARKER = re.compile(r"\bASSISTANT\s*:", re.IGNORECASE)
_ABSENCE_NOUNS = (
    r"(?:text|people|humans?|persons?|figures?|logos?|watermarks?|"
    r"signatures?)"
)
_ABSENCE_SENTENCE = re.compile(
    r"^(?:there\s+(?:is|are)\s+)?(?:no|without|absence\s+of)\b[^.!?]{0,140}"
    rf"\b{_ABSENCE_NOUNS}\b",
    re.IGNORECASE,
)
_ABSENCE_CLAUSE = re.compile(
    r"(?:[;,]\s*|\s+and\s+)(?:with\s+)?(?:no|without)\s+(?:any\s+)?"
    r"(?:visible\s+)?"
    rf"{_ABSENCE_NOUNS}"
    rf"(?:\s+(?:or\s+|and\s+|nor\s+)?(?:any\s+)?(?:visible\s+)?{_ABSENCE_NOUNS})*"
    r"(?:\s+(?:present|visible))?",
    re.IGNORECASE,
)


def _scene_for_image(match: re.Match[str]) -> str:
    word = match.group(0)
    return "The scene" if word[:1].isupper() else "the scene"


def _strip_caption_absences(text: str) -> str:
    """Remove 'no visible text / no people' clauses: useless in a prompt."""
    value = _ABSENCE_CLAUSE.sub("", text)
    sentences = re.split(r"(?<=[.!?])\s+", value)
    kept = [
        sentence
        for sentence in sentences
        if not _ABSENCE_SENTENCE.match(sentence.strip())
    ]
    return " ".join(kept)


def _dedupe_paragraphs(text: str) -> str:
    """Drop sentences repeated across paragraphs (JoyCaption tends to)."""
    seen: set[str] = set()
    paragraphs: list[str] = []
    for paragraph in re.split(r"\n{2,}", text):
        kept: list[str] = []
        for sentence in re.split(r"(?<=[.!?])\s+", paragraph.strip()):
            key = re.sub(r"[^a-z0-9]+", " ", sentence.lower()).strip()
            if len(key) >= 8 and key in seen:
                continue
            if key:
                seen.add(key)
            kept.append(sentence)
        if kept:
            paragraphs.append(" ".join(kept))
    return "\n\n".join(paragraphs)


def clean_prompt_text(
    text: str,
    *,
    join_paragraphs: bool = False,
    tags: bool = False,
    trim_meta: bool = False,
) -> str:
    """Clean QwenVL/JoyCaption output for use as a prompt."""
    value = str(text or "").replace("\r\n", "\n")
    value = re.sub(r"<\|[^|]{1,40}\|>", "", value)
    for token in ("<s>", "</s>", "<pad>", "</pad>"):
        value = value.replace(token, "")
    value = re.sub(
        r"(?:Thinking Process:|<think>).*?(?:</think>|$)",
        "",
        value,
        flags=re.IGNORECASE | re.DOTALL,
    )
    # Qwen sometimes answers in Markdown: drop emphasis and headings.
    value = re.sub(r"\*{1,3}([^*\n]+)\*{1,3}", r"\1", value)
    value = value.replace("**", "").replace("__", "").replace("`", "")
    value = re.sub(r"(?m)^\s*#{1,6}\s*", "", value)
    value = re.sub(
        r"^(?:based on|here is|sure|certainly|of course)[^\n]{0,220}:\s*\n?",
        "",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(
        r"^(?:the|this)\s+(?:image|picture|photo|photograph|scene|"
        r"illustration|artwork)\s+(?:features|shows|depicts|displays|"
        r"contains|presents|portrays)\s+",
        "",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(
        r"^(?:the|this)\s+(?:image|picture|photo|photograph)\s+is\s+(?:an?\s+)?",
        "",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(
        r"(?:please|let me know|i hope this helps|would you like)[^.\n]{0,200}"
        r"\.?\s*$",
        "",
        value,
        flags=re.IGNORECASE,
    )
    marker = _ASSISTANT_MARKER.search(value)
    if marker is not None and marker.start() >= 40:
        value = value[: marker.start()].rstrip(" ;,\n")
    if not tags:
        if trim_meta:
            value = _trim_caption_meta(value)
        value = _strip_caption_absences(value)
        value = re.sub(
            r"\b(?:this|the)\s+(?:image|picture|photograph)\b",
            _scene_for_image,
            value,
            flags=re.IGNORECASE,
        )
    value = re.sub(r"(?m)^\s*\*\*[^*\n]{2,90}\*\*\s*:?\s*$", "", value)
    value = re.sub(r"(?im)^\s*style\s+keywords?\s*:\s*", "", value)
    value = re.sub(
        r"(?i)([.!?])\s+style\s+keywords?\s*:\s*(\w)",
        lambda m: f"{m.group(1)} {m.group(2).upper()}",
        value,
    )
    value = re.sub(r"(?m)^\s*[-*•]\s+", "", value)
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value).strip()
    if join_paragraphs:
        paragraphs = [
            " ".join(paragraph.split())
            for paragraph in re.split(r"\n{2,}", value)
            if paragraph.strip()
        ]
        value = " ".join(paragraphs)
    if not tags:
        value = _dedupe_paragraphs(value)
    if tags:
        value = _normalise_tags(value)
    elif value:
        value = value[0].upper() + value[1:]
    return value.strip()


_TAG_STOPWORDS = {
    "a",
    "an",
    "the",
    "and",
    "or",
    "of",
    "with",
    "in",
    "on",
    "at",
    "to",
    "for",
    "by",
    "is",
    "are",
}


def _normalise_tags(text: str) -> str:
    """Lowercase, trim and dedupe a comma-separated tag list."""
    value = re.split(
        r"\bassistant\s*:", str(text or ""), maxsplit=1, flags=re.IGNORECASE
    )[0]
    parts: list[str] = []
    seen: set[str] = set()
    for chunk in re.split(r"[,\n;]+", value.lower()):
        item = chunk.strip(" \t.*-•:;\"'")
        item = re.sub(r"[ ]+", " ", item)
        if len(item) < 2 or len(item) > 48:
            continue
        if item in _TAG_STOPWORDS or item in seen:
            continue
        if "here is the list" in item or "tags for the image" in item:
            continue
        seen.add(item)
        parts.append(item)
    return ", ".join(parts)


def resolve_caption_model(
    comfy: ComfyClient, engine: Any, requested: str = ""
) -> str:
    """Match the catalogue entry with the node's real dropdown value."""
    field = "model_name" if engine.family == "qwen_vl" else "model"
    try:
        options = comfy.options(engine.node_class, field)
    except Exception:  # noqa: BLE001 - reported by require_node afterwards
        return requested or engine.model_value or engine.catalog_name
    wanted = (requested or engine.model_value or engine.catalog_name).strip()
    if wanted in options:
        return wanted
    filenames = [item.filename for item in engine.model_files]
    for option in options:
        if option in filenames or any(
            option.endswith(name) or name in option for name in filenames
        ):
            return option
    return wanted


def caption_from_entry(entry: dict[str, Any]) -> str:
    """Read the text PreviewAny stored in a ComfyUI history entry."""
    for node in (entry.get("outputs") or {}).values():
        if not isinstance(node, dict):
            continue
        value = node.get("text")
        if isinstance(value, list) and value:
            value = value[0]
        if isinstance(value, str) and value.strip():
            return value
    return ""


def run_caption(cfg: dict[str, Any], job: dict[str, Any]) -> None:
    """Caption an arbitrary image without touching PhotoCraft or sessions."""
    image_value = str(job.get("image") or "").strip()
    if not image_value:
        raise SystemExit("Captioning : aucune image.")
    image_path = as_path(image_value)
    if not image_path.exists():
        raise SystemExit(f"Captioning : image introuvable {image_path}")

    engine_id = str(job.get("engine") or "florence2").strip().lower()
    engine = ENGINE_BY_ID.get(engine_id)
    if engine is None:
        raise SystemExit(f"Captioning : moteur inconnu {engine_id!r}.")
    style_id = str(job.get("style") or job.get("task") or engine.default_style)
    style = style_by_id(engine, style_id)
    seed = int(job.get("seed") or random.randrange(1, 2**31 - 1))
    device = str(job.get("device") or "auto").strip().lower()
    model = str(job.get("model") or engine.model_value or engine.catalog_name).strip()
    endpoint = str(
        cfg.get("comfyui", {}).get("endpoint") or "http://127.0.0.1:8188"
    )
    comfy = ComfyClient(endpoint, timeout=600.0, temp_dir=comfy_temp_dir(cfg))
    upload_path: Path | None = None
    uploaded = ""
    started = time.time()
    tag_style = style_id == "tags" or any(
        word in style.value.lower()
        for word in ("tag", "booru", "danbooru", "e621", "rule34")
    )
    try:
        comfy.require_node("PreviewAny", "Mets ComfyUI à jour (0.45 ou plus).")
        if engine.family == "florence":
            comfy.require_node(
                "Florence2ModelLoader",
                "Installe comfyui-florence2 et place un modèle dans models/LLM.",
            )
            comfy.require_node("Florence2Run", "Mets comfyui-florence2 à jour.")
            if not model:
                model = default_caption_model(
                    comfy.options("Florence2ModelLoader", "model")
                )
            if not model:
                raise ComfyError(
                    "Aucun modèle Florence-2 visible dans models/LLM. "
                    "Place Florence-2-base-PromptGen-v2.0 dans le dossier LLM."
                )
            comfy.require("Florence2ModelLoader", "model", model)
        elif engine.family == "qwen_vl":
            comfy.require_node(
                engine.node_class,
                "Installe ComfyUI-QwenVL depuis le gestionnaire de moteurs.",
            )
            model = resolve_caption_model(comfy, engine, model)
            comfy.require(engine.node_class, "model_name", model)
        elif engine.family == "joycaption":
            comfy.require_node(
                engine.node_class,
                "Installe ComfyUI-JoyCaption depuis le gestionnaire de moteurs.",
            )
            model = resolve_caption_model(comfy, engine, model)
            comfy.require(engine.node_class, "model", model)
        else:
            raise SystemExit(f"Captioning : famille inconnue {engine.family!r}.")

        # Normalise and cap the input once; the caption nodes resize internally
        # and this keeps the upload small.
        with Image.open(image_path) as opened:
            image = ImageOps.exif_transpose(opened).convert("RGB")
            image.thumbnail((2048, 2048), Image.LANCZOS)
            upload_dir = default_user_dir() / "caption"
            upload_dir.mkdir(parents=True, exist_ok=True)
            upload_path = upload_dir / f"upload_{time.time_ns()}.png"
            image.save(upload_path, "PNG")

        uploaded = comfy.upload(
            upload_path, f"stablecraft_caption_{int(time.time())}.png"
        )

        candidates: list[str] = []
        attempts = 5 if engine.family == "florence" and style_id == "tags" else 1
        for attempt in range(attempts):
            if engine.family == "florence":
                workflow = florence_caption_workflow(
                    uploaded,
                    model=model,
                    task=style_id,
                    seed=seed + attempt * 7919,
                    keep_model_loaded=attempt < attempts - 1,
                )
            elif engine.family == "qwen_vl":
                preset = "🖼️ Detailed Description"
                try:
                    options = comfy.options(engine.node_class, "preset_prompt")
                    if options:
                        preset = options[0]
                except Exception:  # noqa: BLE001
                    pass
                workflow = qwen_caption_workflow(
                    uploaded,
                    model=model,
                    prompt=style.value,
                    preset_prompt=preset,
                    seed=seed,
                    max_tokens=style.max_tokens,
                    device=device,
                    temperature=0.0 if tag_style else style.temperature,
                )
            else:
                workflow = joy_caption_workflow(
                    uploaded,
                    model=model,
                    prompt_style=style.value,
                    caption_length=style.caption_length or engine.caption_length,
                    device=device,
                )
            prompt_id = comfy.queue(workflow)
            print(
                f"ComfyUI:   queued {prompt_id} (caption {engine.id}/{style_id}, "
                f"model {model})",
                flush=True,
            )
            entry = comfy.wait(prompt_id)
            value = caption_from_entry(entry)
            if not value.strip():
                continue
            if engine.family == "florence":
                cleaned = clean_caption_text(value, task=style_id)
            else:
                join = style_id in {
                    "description",
                    "concise",
                    "descriptive",
                    "casual",
                    "straightforward",
                }
                cleaned = clean_prompt_text(
                    value,
                    join_paragraphs=join,
                    tags=tag_style,
                    trim_meta=engine.family == "joycaption",
                )
            if cleaned.strip():
                candidates.append(cleaned)
        text = best_caption_candidate(
            candidates, task="tags" if tag_style else "description"
        )
        if not text:
            raise ComfyError(f"{engine.label} n'a renvoyé aucun texte.")
        print(
            "CAPTION: "
            + json.dumps(
                {
                    "text": text,
                    "task": style_id,
                    "engine": engine.id,
                    "model": model,
                    "tags_ok": looks_like_tags(text) if tag_style else None,
                    "elapsed": round(time.time() - started, 1),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
    except (ComfyError, requests.RequestException, OSError) as exc:
        print("ERROR:", exc, file=sys.stderr)
        raise SystemExit(1) from exc
    finally:
        if upload_path is not None:
            try:
                upload_path.unlink()
            except OSError:
                pass
        if uploaded and comfy.temp_dir is not None:
            try:
                (comfy.temp_dir.parent / "input" / uploaded).unlink()
            except OSError:
                pass


def run_xyz(ctx: dict[str, Any], job: dict[str, Any]) -> None:
    """Generate an X/Y/Z matrix and compose a labelled contact sheet.

    The run never touches the active PhotoCraft document except to capture the
    source composite when there is no reusable session.  Each cell is saved at
    full resolution; the page is a separate PNG.
    """
    args = ctx["args"]
    store = SessionStore(sessions_root(ctx))

    # ------------------------------------------------------------------
    # Axes and job validation
    # ------------------------------------------------------------------
    axes: dict[str, dict[str, Any]] = {}
    raw_axes = job.get("axes") or []
    if not isinstance(raw_axes, list):
        raise SystemExit("XYZ job invalide : 'axes' doit être une liste.")
    for raw in raw_axes:
        if not isinstance(raw, dict):
            continue
        axis_id = str(raw.get("axis") or "").lower()
        if axis_id not in AXIS_IDS:
            continue
        type_id = str(raw.get("type") or "none")
        info = type_info(type_id)
        if type_id not in {item["id"] for item in AXIS_TYPES}:
            raise SystemExit(f"Axe {axis_id.upper()} : type inconnu {type_id!r}.")
        values = raw.get("values")
        if info["kind"] == "none":
            values = [None]
        elif not values:
            values = parse_values(str(raw.get("raw") or ""), info["kind"])
        values = list(values or [])
        if info["kind"] == "int":
            values = [int(value) for value in values]
        elif info["kind"] == "float":
            values = [float(value) for value in values]
        elif info["kind"] in {"choice", "sr"}:
            values = [str(value) for value in values]
        if info["kind"] != "none" and not values:
            raise SystemExit(f"Axe {axis_id.upper()} : aucune valeur.")
        axes[axis_id] = {
            "axis": axis_id,
            "type": type_id,
            "values": values,
            "lora": str(raw.get("lora") or ""),
        }
    for axis_id in AXIS_IDS:
        axes.setdefault(
            axis_id, {"axis": axis_id, "type": "none", "values": [None], "lora": ""}
        )
    xs = list(axes["x"]["values"])
    ys = list(axes["y"]["values"])
    zs = list(axes["z"]["values"])

    if not (args.prompt or "").strip():
        raise SystemExit("XYZ : le prompt est vide.")

    # Denoise is only meaningful on FLUX.2 Klein EDIT (same rule as the UI).
    for axis in axes.values():
        if axis["type"] == "denoise" and (
            ctx["mode"] != "edit" or ctx["profile_name"] not in DENOISE_PROFILES
        ):
            raise SystemExit(
                "XYZ : l'axe Denoise n'est disponible qu'en EDIT avec FLUX.2 Klein 9B."
            )

    for axis_id in AXIS_IDS:
        axis = axes[axis_id]
        type_id = axis["type"]
        if type_id in {"prompt_sr", "negative_sr"}:
            search = sr_search(axis["values"])
            if not search:
                raise SystemExit(f"Axe {axis_id.upper()} : texte recherché vide.")
            if type_id == "negative_sr":
                if search not in (args.negative or ""):
                    raise SystemExit(
                        f"Axe {axis_id.upper()} : « {search} » absent du negative prompt."
                    )
            elif search not in (args.prompt or "") and search not in (args.negative or ""):
                raise SystemExit(
                    f"Axe {axis_id.upper()} : « {search} » absent du prompt "
                    "et du negative prompt."
                )
        elif type_id == "steps":
            if any(value < 1 or value > 100 for value in axis["values"]):
                raise SystemExit(f"Axe {axis_id.upper()} : Steps doit rester entre 1 et 100.")
        elif type_id == "cfg":
            if any(value < 0 or value > 20 for value in axis["values"]):
                raise SystemExit(f"Axe {axis_id.upper()} : CFG doit rester entre 0 et 20.")
        elif type_id == "denoise":
            if any(value < 0 or value > 1 for value in axis["values"]):
                raise SystemExit(f"Axe {axis_id.upper()} : Denoise doit rester entre 0 et 1.")
        elif type_id == "lora":
            if not axis["lora"]:
                raise SystemExit(f"Axe {axis_id.upper()} : aucun LoRA choisi.")
            if any(value < 0 or value > 1 for value in axis["values"]):
                raise SystemExit(f"Axe {axis_id.upper()} : force LoRA entre 0 et 1.")

    # ------------------------------------------------------------------
    # Source / reference
    # ------------------------------------------------------------------
    run_dir = (
        ctx["automation_root"]
        / "xyz"
        / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.urandom(2).hex()}"
    )
    run_dir.mkdir(parents=True, exist_ok=True)
    print(f"XYZ_START: {run_dir}", flush=True)
    try:
        control = connect_control(ctx)
    except (ControlError, OSError) as exc:
        print("ERROR:", exc, file=sys.stderr)
        raise SystemExit(1)
    comfy = ComfyClient(
        ctx["comfy_endpoint"], timeout=args.timeout, temp_dir=comfy_temp_dir(ctx["cfg"])
    )
    progress = ComfyProgress(
        ctx["comfy_endpoint"],
        comfy.client_id,
        lambda data: print(
            "PROGRESS: " + json.dumps(data, separators=(",", ":")), flush=True
        ),
    )
    try:
        session_id = str(job.get("session") or "").strip()
        sdata: dict[str, Any] | None = None
        reference_path: Path | None = None
        if session_id:
            sdata = store.load(session_id)
            orig_doc = current_document(control, sdata)
            base_abs = store.base_path(sdata)
            selection = [int(value) for value in sdata["selection"]]
            if not base_abs.exists():
                base_abs = run_dir / "base.png"
                save_composite(
                    control, ctx["automation_root"], base_abs, int(orig_doc["index"])
                )
            if args.reference:
                reference_path = as_path(str(args.reference))
            else:
                reference_path = session_reference_path(store, sdata)
        else:
            orig_doc = current_document(control)
            inspect = control.inspect()
            if not inspect.get("hasSelection"):
                raise SystemExit(
                    "XYZ : aucune sélection active dans PhotoCraft. "
                    "Fais un lasso autour de la zone à comparer."
                )
            selection = [int(value) for value in inspect["selectionBounds"]]
            base_abs = run_dir / "base.png"
            save_composite(
                control, ctx["automation_root"], base_abs, int(orig_doc["index"])
            )
            if args.reference:
                reference_path = as_path(str(args.reference))

        if reference_path is not None:
            if not reference_path.exists():
                raise SystemExit(f"XYZ : image de référence introuvable : {reference_path}")
            if ctx["profile_name"] not in REFERENCE_PROFILES:
                raise SystemExit(
                    "XYZ : l'image de référence n'est pas disponible pour ce profil."
                )
            if (
                ctx["mode"] == "t2i"
                and ctx["profile_name"] not in T2I_REFERENCE_PROFILES
            ):
                raise SystemExit(
                    "XYZ : ce profil n'utilise pas la référence en T2I ; passe en EDIT."
                )

        base = Image.open(base_abs).convert("RGB")
        x0, y0, cw, ch = compute_crop(
            selection, base.width, base.height, ctx["padding"]
        )
        crop_image = base.crop((x0, y0, x0 + cw, y0 + ch))
        crop_path = run_dir / "crop.png"
        crop_image.save(crop_path)
        print(f"Crop:      ({x0},{y0}) {cw}x{ch}, padding={ctx['padding']}")

        # ------------------------------------------------------------------
        # Validate sampler/scheduler/LoRA values against ComfyUI before any
        # generation, so a typo does not waste a whole plot.
        # ------------------------------------------------------------------
        samplers = comfy.options("KSampler", "sampler_name")
        schedulers = comfy.options("KSampler", "scheduler")
        lora_options: list[str] = []
        if any(axis["type"] == "lora" for axis in axes.values()):
            lora_options = comfy.options("LoraLoaderModelOnly", "lora_name")
        lora_lookup = {
            option.replace("\\", "/").casefold(): option for option in lora_options
        }
        for axis_id in AXIS_IDS:
            axis = axes[axis_id]
            type_id = axis["type"]
            values = axis["values"]
            if type_id == "sampler":
                for value in values:
                    if str(value) not in samplers:
                        raise SystemExit(
                            f"Axe {axis_id.upper()} : sampler inconnu {value!r}."
                        )
            elif type_id == "scheduler":
                for value in values:
                    if str(value) not in schedulers:
                        raise SystemExit(
                            f"Axe {axis_id.upper()} : scheduler inconnu {value!r}."
                        )
            elif type_id == "lora":
                resolved = lora_lookup.get(axis["lora"].replace("\\", "/").casefold())
                if resolved is None:
                    raise SystemExit(
                        f"Axe {axis_id.upper()} : LoRA introuvable dans ComfyUI : "
                        f"{axis['lora']}"
                    )
                axis["lora_resolved"] = resolved

        uploaded_image = None
        if ctx["mode"] == "edit":
            uploaded_image = comfy.upload(
                crop_path, f"stablecraft_xyz_{time.time_ns()}.png"
            )
        uploaded_reference = None
        if reference_path is not None:
            uploaded_reference = comfy.upload(
                reference_path, f"stablecraft_xyz_ref_{time.time_ns()}.png"
            )

        seed = (
            int(args.seed)
            if args.seed is not None and int(args.seed) >= 0
            else random.randrange(0, 2**63 - 1)
        )
        total = len(xs) * len(ys) * len(zs)
        if total <= 0:
            raise SystemExit("XYZ : aucune cellule à générer.")
        print(
            f"XYZ:       {total} images ({len(xs)}x{len(ys)}x{len(zs)}), seed {seed}"
        )

        cells: list[dict[str, Any]] = []
        done = 0
        for iz, z_value in enumerate(zs):
            for iy, y_value in enumerate(ys):
                for ix, x_value in enumerate(xs):
                    settings = _xyz_cell_settings(
                        ctx,
                        axes,
                        {"x": x_value, "y": y_value, "z": z_value},
                    )
                    prompt = settings["prompt"]
                    negative = settings["negative"]
                    cell_ctx = dict(ctx)
                    cell_ctx["steps"] = settings["steps"]
                    cell_ctx["cfg_scale"] = settings["cfg"]
                    cell_ctx["sampler"] = settings["sampler"]
                    cell_ctx["scheduler"] = settings["scheduler"]
                    cell_ctx["denoise"] = settings["denoise"]
                    cell_ctx["loras"] = settings["loras"]

                    result = comfy_generate(
                        cell_ctx,
                        comfy,
                        crop_path,
                        cw,
                        ch,
                        prompt,
                        negative,
                        seed,
                        reference_path=reference_path,
                        uploaded_image=uploaded_image,
                        uploaded_reference=uploaded_reference,
                        progress=progress,
                        progress_scope="xyz",
                        progress_index=done,
                        progress_count=total,
                    )
                    cell_path = (
                        run_dir
                        / "cells"
                        / f"{done + 1:03d}_x{ix + 1}_y{iy + 1}_z{iz + 1}.png"
                    )
                    cell_path.parent.mkdir(parents=True, exist_ok=True)
                    result.save(cell_path)
                    cells.append(
                        {
                            "path": str(cell_path),
                            "ix": ix,
                            "iy": iy,
                            "iz": iz,
                            "x": x_value,
                            "y": y_value,
                            "z": z_value,
                            "prompt": prompt,
                            "negative": negative,
                            "seed": seed,
                        }
                    )
                    done += 1
                    print(f"XYZ_CELL: {done}/{total} {cell_path}", flush=True)

        # ------------------------------------------------------------------
        # Plot
        # ------------------------------------------------------------------
        x_labels = (
            [""]
            if axes["x"]["type"] == "none"
            else [format_value(value) for value in xs]
        )
        y_labels = (
            [""]
            if axes["y"]["type"] == "none"
            else [format_value(value) for value in ys]
        )
        if axes["z"]["type"] == "none":
            z_labels = [""]
        else:
            z_labels = [
                _xyz_axis_value_label(axes["z"], value) for value in zs
            ]
        axis_lines = [
            f"{axis_id.upper()}: {describe_axis(axes[axis_id])}"
            for axis_id in AXIS_IDS
            if axes[axis_id]["type"] != "none"
        ]
        prompt_preview = " ".join((args.prompt or "").split())
        if len(prompt_preview) > 160:
            prompt_preview = prompt_preview[:159].rstrip() + "…"
        negative_preview = " ".join((args.negative or "").split())
        if len(negative_preview) > 160:
            negative_preview = negative_preview[:159].rstrip() + "…"
        legend = [
            f"Seed {seed} · CFG {ctx['cfg_scale']} · Padding {ctx['padding']} "
            f"· Feather {ctx['feather']}"
        ]
        if negative_preview:
            legend.append(f"Negative: {negative_preview}")
        if prompt_preview:
            legend.append(f"Prompt: {prompt_preview}")
        options = job.get("options") if isinstance(job.get("options"), dict) else {}
        try:
            cell_max = int(options.get("cell_max", 512))
        except (TypeError, ValueError):
            cell_max = 512
        cell_max = max(128, min(1024, cell_max))
        try:
            preview_max = int(options.get("preview_max", 1600))
        except (TypeError, ValueError):
            preview_max = 1600
        preview_max = max(320, min(4096, preview_max))
        dark = bool(options.get("dark", True))

        plot_path = run_dir / "plot.png"
        preview_path = run_dir / "plot_preview.png"
        profile_manifest = ctx["manifest"]
        if str(ctx["cfg"].get("app", {}).get("language", "en")).lower().startswith("fr"):
            profile_label = str(
                profile_manifest.get("label") or ctx["profile_name"]
            )
        else:
            profile_label = str(
                profile_manifest.get("label_en")
                or profile_manifest.get("label")
                or ctx["profile_name"]
            )
        plot_info = compose_plot(
            cells=cells,
            x_values=x_labels,
            y_values=y_labels,
            z_values=z_labels,
            title=f"StableCraft XYZ — {profile_label} — {ctx['mode'].upper()}",
            axis_lines=axis_lines,
            legend=legend,
            out_path=plot_path,
            preview_path=preview_path,
            cell_max=cell_max,
            preview_max=preview_max,
            dark=dark,
            sub_grid_dir=run_dir,
        )

        resolved_job = dict(job)
        resolved_job["resolved"] = {
            "seed": seed,
            "profile": ctx["profile_name"],
            "mode": ctx["mode"],
            "settings": {
                "steps": ctx["steps"],
                "cfg": ctx["cfg_scale"],
                "sampler": ctx["sampler"],
                "scheduler": ctx["scheduler"],
                "denoise": ctx["denoise"],
            },
            "padding": ctx["padding"],
            "feather": ctx["feather"],
            "crop": [x0, y0, cw, ch],
            "axes": axes,
            "total": total,
            "run_dir": str(run_dir),
        }
        (run_dir / "job.json").write_text(
            json.dumps(resolved_job, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        (run_dir / "cells.json").write_text(
            json.dumps(cells, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        print(f"XYZ_RESULT: {plot_path}")
        print(f"XYZ_PREVIEW: {preview_path}")
        print(f"XYZ_DIR: {run_dir}")
        print(f"XYZ_DONE: {len(cells)}")
        if plot_info.get("sub_grid_paths"):
            for sub_path in plot_info["sub_grid_paths"]:
                print(f"XYZ_SUBGRID: {sub_path}")
        print("Done.")
    except (
        ControlError,
        ComfyError,
        requests.RequestException,
        ValueError,
        OSError,
    ) as exc:
        print("ERROR:", exc, file=sys.stderr)
        comfy.interrupt()
        raise SystemExit(1)
    finally:
        progress.stop()
        control.close_socket()


def run_session_mode(ctx: dict[str, Any]) -> None:
    if ctx["args"].apply:
        run_session_apply(ctx)
    else:
        run_session_generate(ctx)


def main() -> None:
    ap = argparse.ArgumentParser(description="StableCraft bridge")
    ap.add_argument("--config", type=Path, default=ROOT / "config.toml")
    ap.add_argument("--prompt", default="")
    ap.add_argument("--negative", default="")
    ap.add_argument("--profile", default=None)
    ap.add_argument("--mode", choices=("edit", "t2i", "img2img"), default=None)
    ap.add_argument("--padding", type=int, default=None)
    ap.add_argument("--feather", type=int, default=None)
    ap.add_argument("--steps", type=int, default=None)
    ap.add_argument("--cfg", type=float, default=None)
    ap.add_argument("--sampler", default=None, help="KSampler sampler_name")
    ap.add_argument("--scheduler", default=None, help="KSampler scheduler")
    ap.add_argument(
        "--denoise",
        type=float,
        default=None,
        help="EDIT only, 0..1 (FLUX.2 Klein only; forced to 1.0 elsewhere)",
    )
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument(
        "--batch",
        type=int,
        default=1,
        help="number of images to generate in this session (1..16)",
    )
    ap.add_argument(
        "--xyz-job",
        type=Path,
        default=None,
        help="JSON job for an X/Y/Z plot run",
    )
    ap.add_argument(
        "--caption-job",
        type=Path,
        default=None,
        help="JSON job for an image captioning run",
    )
    ap.add_argument("--dry-run", action="store_true", help="only save the composite and crop")
    ap.add_argument("--no-apply", action="store_true", help="generate but do not insert into PhotoCraft")
    ap.add_argument("--save-preview", action="store_true", help="also save a flattened after.png")
    ap.add_argument(
        "--preview-max",
        default=None,
        help="UI preview size in pixels, WxH (default 446x286)",
    )
    ap.add_argument("--timeout", type=float, default=600.0)
    ap.add_argument("--session-mode", action="store_true", help="create a persistent session for this selection")
    ap.add_argument("--session", default=None, help="regenerate an existing session id")
    ap.add_argument("--apply", default=None, help="apply an existing generation of a session id")
    ap.add_argument("--generation", type=int, default=None, help="generation index for --apply")
    ap.add_argument("--sessions-dir", type=Path, default=None, help="override the sessions root")
    ap.add_argument(
        "--reference",
        type=Path,
        default=None,
        help="reference image for the current session (Krea 2, FLUX.2/3 Klein, Qwen 2.1)",
    )
    ap.add_argument(
        "--reference-name",
        default=None,
        help="original filename to record with --reference",
    )
    ap.add_argument(
        "--pose",
        type=Path,
        default=None,
        help="OpenPose skeleton image for pose control",
    )
    ap.add_argument(
        "--pose-name",
        default=None,
        help="original filename to record with --pose",
    )
    ap.add_argument(
        "--pose-strength",
        type=float,
        default=1.0,
        help="pose LoRA strength (Krea 2), default 1.0",
    )
    ap.add_argument(
        "--no-pose",
        action="store_true",
        help="disable a pose stored in the session",
    )
    ap.add_argument(
        "--lora",
        action="append",
        default=[],
        metavar="NAME=STRENGTH",
        help="user LoRA to apply (repeatable, max 10, strength 0..1)",
    )
    args = ap.parse_args()
    caption_job: dict[str, Any] | None = None
    if args.caption_job:
        try:
            caption_job = json.loads(
                args.caption_job.read_text(encoding="utf-8-sig")
            )
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"Caption job illisible : {exc}") from exc
        if not isinstance(caption_job, dict):
            raise SystemExit("Caption job invalide : objet JSON attendu.")
    xyz_job: dict[str, Any] | None = None
    if args.xyz_job:
        try:
            xyz_job = json.loads(args.xyz_job.read_text(encoding="utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"XYZ job illisible : {exc}") from exc
        if not isinstance(xyz_job, dict):
            raise SystemExit("XYZ job invalide : objet JSON attendu.")
        if xyz_job.get("profile"):
            args.profile = str(xyz_job["profile"])
        if xyz_job.get("mode") in {"edit", "t2i"}:
            args.mode = str(xyz_job["mode"])
        args.prompt = str(xyz_job.get("prompt") or args.prompt)
        args.negative = str(xyz_job.get("negative") or "")
        settings = xyz_job.get("settings") or {}
        if isinstance(settings, dict):
            if settings.get("steps") is not None:
                args.steps = int(settings["steps"])
            if settings.get("cfg") is not None:
                args.cfg = float(settings["cfg"])
            if settings.get("sampler"):
                args.sampler = str(settings["sampler"])
            if settings.get("scheduler"):
                args.scheduler = str(settings["scheduler"])
            if settings.get("denoise") is not None:
                args.denoise = float(settings["denoise"])
        if xyz_job.get("padding") is not None:
            args.padding = int(xyz_job["padding"])
        if xyz_job.get("feather") is not None:
            args.feather = int(xyz_job["feather"])
        if xyz_job.get("seed") is not None:
            args.seed = int(xyz_job["seed"])
        if xyz_job.get("reference"):
            args.reference = Path(str(xyz_job["reference"]))
            args.reference_name = xyz_job.get("reference_name")
        args.lora = []
        for item in xyz_job.get("loras") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            try:
                strength = float(item.get("strength", 1.0))
            except (TypeError, ValueError):
                strength = 1.0
            args.lora.append(f"{name}={strength}")

    loras = parse_lora_args(args.lora)

    cfg = load_config(args.config)
    if caption_job is not None:
        run_caption(cfg, caption_job)
        return

    profile_name = args.profile or cfg.get("app", {}).get("default_profile", "flux3_klein")
    pcfg = cfg.get("profiles", {}).get(profile_name, {})
    manifest = manifest_profile(profile_name)

    comfy_endpoint = cfg.get("comfyui", {}).get("endpoint", "http://127.0.0.1:8188")
    host = cfg.get("photocraft", {}).get("control_host", "127.0.0.1")
    port = int(cfg.get("photocraft", {}).get("control_port", 7990))
    token_path = as_path(
        str(
            cfg.get("photocraft", {}).get("control_token_file")
            or (default_user_dir() / "control.token")
        )
    )
    automation_root = as_path(
        str(cfg.get("photocraft", {}).get("automation_root") or default_user_dir())
    )

    padding = args.padding if args.padding is not None else int(pcfg.get("context_padding", 96))
    feather = args.feather if args.feather is not None else int(pcfg.get("feather", 10))
    preview_max = parse_preview_max(args.preview_max)
    mode = args.mode or "edit"
    settings = manifest.get("settings", {})
    edit_settings = (
        manifest.get("edit_settings", {}) if mode in {"edit", "img2img"} else {}
    )
    if mode in {"edit", "img2img"}:
        steps = (
            args.steps
            if args.steps is not None
            else int(
                pcfg.get(
                    "edit_steps",
                    edit_settings.get(
                        "steps", pcfg.get("steps", settings.get("steps", 16))
                    ),
                )
            )
        )
        cfg_scale = (
            args.cfg
            if args.cfg is not None
            else float(
                pcfg.get(
                    "edit_cfg",
                    edit_settings.get(
                        "cfg", pcfg.get("cfg", settings.get("cfg", 1.0))
                    ),
                )
            )
        )
        sampler = args.sampler or str(
            pcfg.get(
                "edit_sampler",
                edit_settings.get(
                    "sampler",
                    pcfg.get("sampler", settings.get("sampler", "euler")),
                ),
            )
        )
        scheduler = args.scheduler or str(
            pcfg.get(
                "edit_scheduler",
                edit_settings.get(
                    "scheduler",
                    pcfg.get("scheduler", settings.get("scheduler", "simple")),
                ),
            )
        )
    else:
        steps = (
            args.steps
            if args.steps is not None
            else int(pcfg.get("steps", settings.get("steps", 16)))
        )
        cfg_scale = (
            args.cfg
            if args.cfg is not None
            else float(pcfg.get("cfg", settings.get("cfg", 1.0)))
        )
        sampler = args.sampler or str(
            pcfg.get("sampler", settings.get("sampler", "euler"))
        )
        scheduler = args.scheduler or str(
            pcfg.get("scheduler", settings.get("scheduler", "simple"))
        )
    denoise = (
        args.denoise
        if args.denoise is not None
        else float(pcfg.get("denoise", settings.get("denoise", 1.0)))
    )
    denoise = max(0.0, min(1.0, denoise))
    ref_boost = float(pcfg.get("ref_boost", manifest.get("settings", {}).get("ref_boost", 4.0)))
    grounding_px = int(pcfg.get("grounding_px", manifest.get("settings", {}).get("grounding_px", 768)))

    unet = resolve_filename(profile_name, "unet", pcfg, manifest)
    text_encoder = resolve_filename(profile_name, "text_encoder", pcfg, manifest)
    vae = resolve_filename(profile_name, "vae", pcfg, manifest)
    lora_file = manifest["files"].get("lora")
    lora = (
        resolve_filename(profile_name, "lora", pcfg, manifest) if lora_file else None
    )
    lora_strength = float(
        pcfg.get(
            "lora_strength",
            manifest.get("settings", {}).get("lora_strength", 1.0),
        )
    )
    if mode == "t2i" or (mode == "edit" and profile_name not in DENOISE_PROFILES):
        denoise = 1.0

    if args.reference and not (
        args.session_mode or args.session or xyz_job is not None
    ):
        raise SystemExit(
            "--reference nécessite --session-mode (nouvelle session), --session <id> "
            "ou --xyz-job."
        )
    if args.reference and mode == "t2i" and profile_name not in T2I_REFERENCE_PROFILES:
        raise SystemExit(
            "Ce profil n'utilise pas la référence en T2I ; passe en mode EDIT."
        )

    pose_manifest = (
        manifest.get("profiles", {}).get(profile_name, {}).get("pose") or {}
    )
    ctx = {
        "args": args,
        "cfg": cfg,
        "profile_name": profile_name,
        "mode": mode,
        "pcfg": pcfg,
        "manifest": manifest,
        "comfy_endpoint": comfy_endpoint,
        "host": host,
        "port": port,
        "token_path": token_path,
        "automation_root": automation_root,
        "padding": padding,
        "feather": feather,
        "preview_max": preview_max,
        "steps": steps,
        "cfg_scale": cfg_scale,
        "sampler": sampler,
        "scheduler": scheduler,
        "denoise": denoise,
        "ref_boost": ref_boost,
        "grounding_px": grounding_px,
        "unet": unet,
        "text_encoder": text_encoder,
        "vae": vae,
        "lora": lora,
        "lora_strength": lora_strength,
        "loras": loras,
        "pose_lora": str(
            pose_manifest.get("lora") or KREA2_POSE_LORA
        ).replace("/", "\\"),
    }
    if args.sessions_dir:
        cfg.setdefault("app", {})["sessions_dir"] = str(args.sessions_dir)

    if xyz_job is not None:
        run_xyz(ctx, xyz_job)
        return

    if args.session_mode or args.session or args.apply:
        run_session_mode(ctx)
        return

    if not args.prompt.strip():
        raise SystemExit("--prompt est requis")

    run_rel = f"stablecraft/{time.strftime('%Y%m%d-%H%M%S')}"
    run_abs = automation_root / run_rel
    run_abs.mkdir(parents=True, exist_ok=True)

    print("PhotoCraft:", f"{host}:{port}")
    print("ComfyUI:   ", comfy_endpoint)
    print("Profile:   ", profile_name, f"({unet}, {text_encoder}, {vae})")

    control = ControlClient(host, port, read_token(token_path))
    clean_recent_files(control)
    comfy = ComfyClient(
        comfy_endpoint, timeout=args.timeout, temp_dir=comfy_temp_dir(cfg)
    )
    if profile_name == MOSS_PROFILE and mode == "edit":
        comfy.require_node("TextEncodeMOSSImageEdit")
    result_doc_index: int | None = None

    try:
        session = control.session()
        orig_index = int(session["active"])
        orig_doc = next(d for d in session["documents"] if d["index"] == orig_index)
        inspect = control.inspect()

        if not inspect.get("hasSelection"):
            raise SystemExit(
                "Aucune sélection active dans PhotoCraft.\n"
                "Fais un lasso (ou une sélection) autour de la zone à modifier, puis relance."
            )

        x0, y0, cw, ch = compute_crop(
            inspect["selectionBounds"], int(orig_doc["width"]), int(orig_doc["height"]), padding
        )
        print(f"Document:  {orig_doc['name']} {orig_doc['width']}x{orig_doc['height']}")
        print(f"Selection: {inspect['selectionBounds']}")
        print(f"Crop:      ({x0},{y0}) {cw}x{ch}, padding={padding}")

        # Save a channel so we can restore the selection after applying the mask.
        alpha_names = [c["name"] for c in inspect["channels"]["alpha"]]
        if "StableCraft Mask" in alpha_names:
            control.execute(
                "select.saveSelection",
                {"name": "StableCraft Mask", "channel": "StableCraft Mask", "operation": "replace"},
            )
        else:
            control.execute(
                "select.saveSelection",
                {"name": "StableCraft Mask", "channel": "new", "operation": "new"},
            )

        # Composite, then crop with context.
        save_composite(
            control, automation_root, run_abs / "composite.png", orig_index
        )
        composite_path = run_abs / "composite.png"
        if not composite_path.exists():
            raise SystemExit(f"PhotoCraft did not write {composite_path}")
        composite = Image.open(composite_path).convert("RGB")
        crop = composite.crop((x0, y0, x0 + cw, y0 + ch))
        crop_path = run_abs / "crop.png"
        crop.save(crop_path)
        print("Crop saved:", crop_path)

        if args.dry_run:
            print("Dry run: stopping before ComfyUI.")
            return

        comfy.require(unet_loader_for(unet), "unet_name", unet)
        comfy.require(clip_loader_for(text_encoder), "clip_name", text_encoder)
        comfy.require("VAELoader", "vae_name", vae)
        validate_sampling(comfy, sampler, scheduler)
        loras = validate_loras(comfy, loras)
        if profile_name == "krea2_edit":
            comfy.require_node("Krea2EditModelPatch")
            comfy.require_node("Krea2EditGroundedEncode")
            comfy.require_node("EmptySD3LatentImage")

        upload_name = f"stablecraft_{int(time.time())}.png"
        uploaded = comfy.upload(crop_path, upload_name)
        seed = args.seed if args.seed is not None and args.seed >= 0 else random.randrange(0, 2**63 - 1)
        workflow = build_workflow(
            profile_name,
            image_name=uploaded,
            prompt=args.prompt,
            negative=args.negative,
            unet=unet,
            text_encoder=text_encoder,
            vae=vae,
            steps=steps,
            cfg=cfg_scale,
            sampler=sampler,
            scheduler=scheduler,
            denoise=denoise,
            seed=seed,
            width=cw,
            height=ch,
            prefix="StableCraft",
            ref_boost=ref_boost,
            grounding_px=grounding_px,
            loras=loras,
            mode=mode,
            lora=lora,
            lora_strength=lora_strength,
        )
        started = time.time()
        prompt_id = comfy.queue(workflow)
        print(
            f"ComfyUI:   queued {prompt_id} (seed {seed}, {steps} steps, "
            f"cfg {cfg_scale}, {sampler}/{scheduler}, denoise {denoise:.2f})"
        )
        entry = comfy.wait(prompt_id)
        outputs = entry.get("outputs", {})
        images = []
        for node in outputs.values():
            images.extend(node.get("images", []))
        if not images:
            raise ComfyError("ComfyUI returned no image")
        image = images[0]
        try:
            result = comfy.download(image)
        finally:
            comfy.cleanup(image)
        cover = cover_rect(
            [x0, y0, cw, ch], inspect["selectionBounds"]
        )
        if cover is not None:
            x0, y0, cw, ch = cover
            result = ImageOps.fit(
                result, (cw, ch), method=Image.LANCZOS, centering=(0.5, 0.5)
            )
        elif result.size != (cw, ch):
            result = result.resize((cw, ch), Image.LANCZOS)
        result_path = run_abs / "result.png"
        result.save(result_path)
        print(f"Result:    {result_path} ({time.time() - started:.1f}s)")

        if args.no_apply:
            print("No-apply: result generated but not inserted.")
            return

        # PhotoCraft may close an idle control connection while ComfyUI samples.
        # Reconnect before the apply phase, then find the original document again.
        control.close_socket()
        control = ControlClient(host, port, read_token(token_path))
        clean_recent_files(control)
        ui = control.request("ui.inspect")
        docs = ui["session"]["documents"]
        candidates = [
            d for d in docs
            if d["name"] == orig_doc["name"] and d.get("path") == orig_doc.get("path")
        ]
        if not candidates:
            raise ControlError("the original document is no longer open")
        original = next((d for d in candidates if d["index"] == orig_index), candidates[0])
        orig_index = int(original["index"])
        control.activate(orig_index)

        # Open the result as a temporary document, then copy its layer into the original.
        control.open(f"{run_rel}/result.png")
        ui = control.request("ui.inspect")
        docs = ui["session"]["documents"]
        result_docs = [d for d in docs if d["name"] == "result.png"]
        if not result_docs:
            raise ControlError("the result document is not open")
        result_doc = result_docs[-1]
        result_doc_index = int(result_doc["index"])

        control.activate(result_doc_index)
        result_inspect = control.inspect()
        result_layer = result_inspect["activeLayer"]

        control.activate(orig_index)
        if not control.inspect().get("hasSelection"):
            control.execute("select.loadSelection", {"channel": "StableCraft Mask"})

        layer_name = "StableCraft — " + args.prompt.strip().replace("\n", " ")[:48]
        copied = control.execute(
            "layer.copyToDocument",
            {
                "document": orig_index,
                "source": result_doc_index,
                "layers": [result_layer],
                "offset": [x0, y0],
                "name": layer_name,
            },
        )
        new_layer = int(copied["layers"][0])
        print("Layer:     ", new_layer, layer_name)

        control.execute("layer.layerMask.revealSelection", {"layer": new_layer})
        control.execute("layer.layerMask.edit", {"layer": new_layer, "feather": feather})
        # Put the selection back so the user can iterate or refine.
        try:
            control.execute("select.loadSelection", {"channel": "StableCraft Mask"})
        except ControlError:
            pass

        final = control.inspect()
        layer = next((l for l in final["layers"] if l["id"] == new_layer), None)
        print("Applied:   ", json.dumps(layer, indent=2) if layer else "(layer not found)")
        print("Mask:      ", "yes" if layer and layer.get("hasMask") else "no")

        if args.save_preview:
            save_composite(
                control, automation_root, run_abs / "after.png", orig_index
            )
            print("Preview:   ", run_abs / "after.png")

        print("Done.")
    except (ControlError, ComfyError, requests.RequestException) as exc:
        print("ERROR:", exc, file=sys.stderr)
        comfy.interrupt()
        raise SystemExit(1)
    finally:
        if result_doc_index is not None:
            control.close_quietly(result_doc_index)
        clean_recent_files(control)
        control.close_socket()


if __name__ == "__main__":
    main()
