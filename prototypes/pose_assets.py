"""Pose-control capabilities and optional assets.

Qwen Image 2.1 understands an OpenPose skeleton directly.  Krea 2 Turbo used to
be wired to the community OpenPose Control-LoRA + Ostris nodes, but its results
on complex poses were not reliable enough, so pose control is disabled for it.
The asset helpers below are kept dormant so the support can be re-enabled
later without re-downloading anything.
"""

from __future__ import annotations

import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Callable

from models_tools import (
    CACHE_DIR,
    DownloadToken,
    comfyui_app_dir,
    comfyui_root,
    download_file,
)

KREA2_TURBO_PROFILE = "krea2_turbo"
KREA2_POSE_NODE_DIR = "ComfyUI-Krea2-Ostris-Edit"
KREA2_POSE_NODE_ZIP = (
    "https://github.com/ostris/ComfyUI-Krea2-Ostris-Edit/"
    "archive/refs/heads/main.zip"
)
KREA2_POSE_LORA_REL = "Krea2/krea2_turbo_openpose_controlnet.safetensors"
KREA2_POSE_LORA_URL = (
    "https://huggingface.co/thedeoxen/Krea-2-pose-controlnet/resolve/main/"
    "krea2_turbo_openpose_controlnet.safetensors"
)
KREA2_POSE_LORA_SIZE = 228_587_504
KREA2_TURBO_GGUF = "Krea-2-Turbo-Q4_K_M.gguf"

# Profile-level capability map.  Only Qwen Image 2.1 has pose control now.
POSE_CAPABILITIES: dict[str, dict[str, Any]] = {
    "qwen_image_21": {
        "mode": "native",
        "label": "Qwen Image 2.1",
        "reason": "",
    },
    KREA2_TURBO_PROFILE: {
        "mode": "none",
        "label": "Krea 2 Turbo",
        "reason": (
            "Le contrôle de pose a été désactivé pour Krea 2 Turbo : résultats "
            "insuffisants sur les poses complexes. Utilise Qwen Image 2.1."
        ),
    },
    "krea2_edit": {
        "mode": "none",
        "label": "Krea 2 Edit",
        "reason": (
            "Ce modèle Edit identity fusionné ne suit pas le squelette "
            "(testé). Utilise Qwen Image 2.1."
        ),
    },
    "krea2_general_edit": {
        "mode": "none",
        "label": "Krea 2 General Edit",
        "reason": "Utilise Qwen Image 2.1 pour le contrôle de pose.",
    },
    "flux3_klein": {
        "mode": "none",
        "label": "FLUX.3 Klein",
        "reason": "Aucun ControlNet/LoRA pose compatible testé pour ce profil.",
    },
    "flux2_klein_9b": {
        "mode": "none",
        "label": "FLUX.2 Klein 9B",
        "reason": "Aucun ControlNet/LoRA pose compatible testé pour ce profil.",
    },
    "minimax_h3_image": {
        "mode": "none",
        "label": "MiniMax H3 Image",
        "reason": "Aucun contrôle de pose compatible pour ce profil.",
    },
    "moss_image_sft": {
        "mode": "none",
        "label": "MOSS-Image",
        "reason": "Aucun contrôle de pose compatible pour ce profil.",
    },
}


def pose_capability(profile_key: str) -> dict[str, Any]:
    return POSE_CAPABILITIES.get(
        profile_key,
        {
            "mode": "none",
            "label": profile_key,
            "reason": "Ce profil n'a pas de contrôle de pose compatible.",
        },
    )


def pose_supported(profile_key: str) -> bool:
    return pose_capability(profile_key).get("mode") != "none"


def _app_dir(cfg: dict[str, Any]) -> Path | None:
    return comfyui_app_dir(comfyui_root(cfg))


def node_path(cfg: dict[str, Any]) -> Path | None:
    app = _app_dir(cfg)
    return app / "custom_nodes" / KREA2_POSE_NODE_DIR if app else None


def lora_path(cfg: dict[str, Any]) -> Path | None:
    app = _app_dir(cfg)
    return app / "models" / "loras" / KREA2_POSE_LORA_REL if app else None


def base_model_path(cfg: dict[str, Any]) -> Path | None:
    app = _app_dir(cfg)
    return app / "models" / "unet" / KREA2_TURBO_GGUF if app else None


def pose_assets_ready(cfg: dict[str, Any], profile_key: str) -> bool:
    mode = pose_capability(profile_key).get("mode")
    if mode == "native":
        return True
    if mode != "krea2_lora":
        return False
    node = node_path(cfg)
    lora = lora_path(cfg)
    return bool(
        node
        and (node / "nodes.py").exists()
        and lora
        and lora.exists()
        and lora.stat().st_size > 100_000_000
    )


def pose_status(cfg: dict[str, Any], profile_key: str) -> str:
    mode = pose_capability(profile_key).get("mode")
    if mode == "native":
        return "Le squelette seul suffit : aucun LoRA/node à installer."
    if mode != "krea2_lora":
        return ""
    node = node_path(cfg)
    lora = lora_path(cfg)
    base = base_model_path(cfg)
    parts = []
    parts.append(
        "node OK"
        if node and (node / "nodes.py").exists()
        else "node à installer"
    )
    parts.append(
        "LoRA OK"
        if lora and lora.exists() and lora.stat().st_size > 100_000_000
        else "LoRA 228 Mo à télécharger"
    )
    parts.append(
        "base GGUF OK"
        if base and base.exists()
        else "base Krea2 Turbo à télécharger"
    )
    return " · ".join(parts)


def _install_node(
    cfg: dict[str, Any],
    *,
    progress: Callable[[int, int], None] | None = None,
    cancel: DownloadToken | Any | None = None,
) -> bool:
    destination = node_path(cfg)
    if destination is None:
        raise RuntimeError("Dossier custom_nodes introuvable.")
    if (destination / "nodes.py").exists():
        return False
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    archive = CACHE_DIR / "krea2-ostris-edit-main.zip"
    download_file(KREA2_POSE_NODE_ZIP, archive, progress=progress, cancel=cancel)
    temp_dir = Path(tempfile.mkdtemp(prefix="stablecraft-pose-node-", dir=str(CACHE_DIR)))
    try:
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(temp_dir)
        roots = [p for p in temp_dir.iterdir() if p.is_dir()]
        if not roots:
            raise RuntimeError("Archive du node Ostris invalide.")
        source = roots[0]
        if not (source / "nodes.py").exists():
            raise RuntimeError("Le node Ostris ne contient pas nodes.py.")
        if destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(destination))
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    return True


def _download_lora(
    cfg: dict[str, Any],
    *,
    progress: Callable[[int, int], None] | None = None,
    cancel: DownloadToken | Any | None = None,
) -> bool:
    target = lora_path(cfg)
    if target is None:
        raise RuntimeError("Dossier loras introuvable.")
    if target.exists() and target.stat().st_size > 100_000_000:
        return False
    download_file(KREA2_POSE_LORA_URL, target, progress=progress, cancel=cancel)
    return True


def ensure_pose_assets(
    cfg: dict[str, Any],
    profile_key: str,
    *,
    progress: Callable[[int, int], None] | None = None,
    cancel: DownloadToken | Any | None = None,
) -> dict[str, Any]:
    """Install the small pose assets.  The base model remains a model download."""
    mode = pose_capability(profile_key).get("mode")
    if mode == "native":
        return {"ok": True, "restart_required": False, "installed": False}
    if mode != "krea2_lora":
        raise RuntimeError(
            str(pose_capability(profile_key).get("reason") or "Pose non compatible.")
        )
    node_installed = _install_node(cfg, progress=progress, cancel=cancel)
    lora_installed = _download_lora(cfg, progress=progress, cancel=cancel)
    return {
        "ok": True,
        "restart_required": node_installed,
        "installed": node_installed or lora_installed,
        "base_ready": bool(
            base_model_path(cfg) and base_model_path(cfg).exists()  # type: ignore[union-attr]
        ),
        "status": pose_status(cfg, profile_key),
    }
