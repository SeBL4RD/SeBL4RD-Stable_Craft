"""Decode an arbitrary image to a Tk-friendly PNG preview.

The StableCraft UI runs on the system Python, which deliberately has no
Pillow dependency.  Pillow lives in ComfyUI's Python, so this helper asks that
interpreter for a downscaled PNG and caches it.  If the ComfyUI Python is not
configured, PNG files can still be opened directly by Tk.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _creation_flags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


def _cache_dir() -> Path:
    path = ROOT / "user" / "cache" / "image_preview"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _cache_key(source: Path, size_key: str) -> str:
    try:
        stat = source.stat()
        payload = (
            f"{source.resolve()}|{stat.st_mtime_ns}|{stat.st_size}|{size_key}"
        )
    except OSError:
        payload = f"{source}|{size_key}"
    return hashlib.sha1(payload.encode("utf-8", "replace")).hexdigest()


def preview_path(source: str | Path, max_size: int = 1800) -> Path:
    source = Path(source)
    return _cache_dir() / f"{_cache_key(source, str(max_size))}.png"


def make_preview(
    python: str | None,
    source: str | Path,
    max_size: int = 1800,
    *,
    timeout: float = 60.0,
) -> tuple[Path | None, int, int, str | None]:
    """Return a square-bound preview (kept for the metadata viewer)."""
    return make_preview_box(
        python,
        source,
        max_size,
        max_size,
        allow_upscale=False,
        timeout=timeout,
    )


def make_preview_box(
    python: str | None,
    source: str | Path,
    max_width: int,
    max_height: int,
    *,
    allow_upscale: bool = True,
    timeout: float = 60.0,
) -> tuple[Path | None, int, int, str | None]:
    """Return ``(preview_png, original_width, original_height, error)``.

    The preview is resized to fit exactly inside ``max_width × max_height``
    while preserving the source aspect ratio.  Tk can then display it 1:1,
    which avoids the tiny image produced by ``PhotoImage.subsample`` on a
    landscape photo inside a wide canvas.  When Pillow is unavailable, PNG
    sources fall back to the original file.
    """
    source = Path(source)
    if not source.exists():
        return None, 0, 0, "Fichier introuvable."
    max_width = max(32, int(max_width))
    max_height = max(32, int(max_height))
    size_key = f"{max_width}x{max_height}-{'up' if allow_upscale else 'down'}"
    target = _cache_dir() / f"{_cache_key(source, size_key)}.png"
    if target.exists() and target.stat().st_size > 0:
        width, height = _png_size(target)
        if width and height:
            # The script reports the original size; cache it next to the PNG.
            meta = target.with_suffix(".size")
            try:
                values = meta.read_text(encoding="ascii").split()
                if len(values) == 2:
                    return target, int(values[0]), int(values[1]), None
            except (OSError, ValueError):
                pass
            return target, width, height, None
        try:
            target.unlink()
        except OSError:
            pass
    if not python or not Path(python).exists():
        if source.suffix.lower() == ".png":
            width, height = _png_size(source)
            return source, width, height, None
        return None, 0, 0, (
            "Aperçu indisponible : renseigne [comfyui] python dans config.toml "
            "(Pillow est requis pour les JPEG/WebP)."
        )
    script = (
        "import sys\n"
        "from PIL import Image, ImageOps\n"
        "src, dst, mw, mh, up = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), sys.argv[5] == '1'\n"
        "im = Image.open(src)\n"
        "im = ImageOps.exif_transpose(im)\n"
        "w, h = im.size\n"
        "scale = min(mw / max(1, w), mh / max(1, h))\n"
        "if not up:\n"
        "    scale = min(1.0, scale)\n"
        "nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))\n"
        "im = im.resize((nw, nh), Image.LANCZOS)\n"
        "im.convert('RGB').save(dst, 'PNG', compress_level=1)\n"
        "print(w, h)\n"
    )
    try:
        result = subprocess.run(
            [
                python,
                "-c",
                script,
                str(source),
                str(target),
                str(max_width),
                str(max_height),
                "1" if allow_upscale else "0",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_creation_flags(),
        )
    except Exception as exc:  # noqa: BLE001
        return None, 0, 0, f"Aperçu impossible : {exc}"
    if result.returncode != 0 or not target.exists():
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        message = detail[-1] if detail else f"code {result.returncode}"
        return None, 0, 0, f"Aperçu impossible : {message}"
    width, height = 0, 0
    for line in reversed((result.stdout or "").splitlines()):
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            width, height = int(parts[0]), int(parts[1])
            break
    if not width or not height:
        width, height = _png_size(target)
    try:
        target.with_suffix(".size").write_text(f"{width} {height}", encoding="ascii")
    except OSError:
        pass
    return target, width, height, None


def _png_size(path: Path) -> tuple[int, int]:
    try:
        with path.open("rb") as handle:
            header = handle.read(24)
        if header[:8] == b"\x89PNG\r\n\x1a\n" and len(header) >= 24:
            return (
                int.from_bytes(header[16:20], "big"),
                int.from_bytes(header[20:24], "big"),
            )
    except OSError:
        pass
    return 0, 0
