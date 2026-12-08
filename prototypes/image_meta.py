"""Read generation metadata from images made by ComfyUI, A1111 and Forge.

The Tkinter UI has no Pillow dependency, so this module only uses the standard
library.  It understands:

* PNG text chunks (tEXt, zTXt, iTXt) and eXIf;
* JPEG APP1 EXIF (including the A1111 ``UserComment``) and XMP;
* WebP ``EXIF``/``XMP`` chunks;
* A1111 / Forge ``parameters`` text;
* ComfyUI ``prompt`` (API graph) and ``workflow`` (UI graph) JSON.

ComfyUI does not store a single prompt: it stores a graph.  The reader turns
that graph into a list of *passes* (one per sampler) and keeps every text it
finds so the UI can show the whole picture instead of guessing.
"""

from __future__ import annotations

import json
import re
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

IMAGE_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
}
MAX_TEXT_CHUNK = 64 * 1024 * 1024

TEXT_KEYS = {
    "text",
    "text_g",
    "text_l",
    "prompt",
    "positive",
    "negative",
    "t5xxl",
    "clip_l",
    "clip_g",
    "instruction",
    "system_prompt",
    "string",
    "populated_text",
    "text_positive",
    "text_negative",
    "positive_prompt",
    "negative_prompt",
    "wildcard_text",
}


def _is_text_key(key: str) -> bool:
    """True for literal prompt fields, including indexed ShowText outputs.

    ``ShowText|pysssss`` exposes its resolved text as ``text_0`` in the API
    graph.  Dynamic prompt chains (Florence caption → ShowText → CLIPTextEncode)
    only carry the actual prompt there, so ignoring these keys made the reader
    fall back to an unrelated orphan text-encode node.
    """
    lowered = key.lower()
    if lowered in TEXT_KEYS:
        return True
    return lowered.startswith("text_") and lowered[5:].isdigit()


# Nodes that discard the conditioning they receive.  Their upstream text must
# not be reported (ConditioningZeroOut is commonly used for the negative input).
TEXT_STOP_NODES = {"ConditioningZeroOut"}
# Links that never belong to a conditioning chain.  Following them would drag
# the model/clip/vae loaders (and their strings) into the prompt.
LINK_BLACKLIST = {
    "model",
    "clip",
    "vae",
    "latent_image",
    "latent",
    "samples",
    "image",
    "pixels",
    "mask",
    "control_net",
    "style_model",
    "gligen",
    "noise",
    "sigmas",
    "guider",
    "sampler",
    "upscale_model",
    "clip_vision",
    "ipadapter",
    "insightface",
}
SETTING_KEYS = (
    "seed",
    "noise_seed",
    "steps",
    "cfg",
    "sampler_name",
    "scheduler",
    "denoise",
    "start_at_step",
    "end_at_step",
    "add_noise",
    "return_with_leftover_noise",
    "width",
    "height",
    "batch_size",
    "guidance",
    "mu",
)
MODEL_KEYS = ("ckpt_name", "unet_name", "model_name", "gguf_name")
LATENT_SIZE_NODES = {
    "EmptyLatentImage",
    "EmptySD3LatentImage",
    "EmptyLatentImageCustom",
    "SDXL Empty Latent Image (rgthree)",
    "LatentUpscale",
    "LatentUpscaleBy",
    "ImageScale",
    "ImageScaleBy",
}
OUTPUT_NODES = {"SaveImage", "PreviewImage", "Image Save", "Save Image"}


@dataclass
class ComfyPass:
    """One sampler (base, hires, refiner, detailer...) and its own settings."""

    index: int = 0
    label: str = ""
    node_id: str = ""
    node_type: str = ""
    prompt: str = ""
    negative: str = ""
    prompt_parts: list[tuple[str, str]] = field(default_factory=list)
    negative_parts: list[tuple[str, str]] = field(default_factory=list)
    settings: dict[str, Any] = field(default_factory=dict)
    model: str = ""
    vae: str = ""
    text_encoder: str = ""
    loras: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    raw_inputs: dict[str, Any] = field(default_factory=dict)
    notes: str = ""


@dataclass
class ImageMetadata:
    path: Path
    tool: str = "Inconnu"
    format: str = ""
    width: int = 0
    height: int = 0
    chunks: dict[str, str] = field(default_factory=dict)
    exif: dict[str, str] = field(default_factory=dict)
    parameters: str = ""
    a1111: dict[str, Any] = field(default_factory=dict)
    passes: list[ComfyPass] = field(default_factory=list)
    all_texts: list[tuple[str, str, str]] = field(default_factory=list)
    raw_prompt: dict[str, Any] | None = None
    raw_workflow: dict[str, Any] | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def summary(self) -> dict[str, Any]:
        return summary_for(self)


# ---------------------------------------------------------------------------
# Small binary helpers
# ---------------------------------------------------------------------------


def _text(value: bytes) -> str:
    if not value:
        return ""
    if value.startswith(b"\xff\xfe"):
        return value.decode("utf-16-le", "replace")
    if value.startswith(b"\xfe\xff"):
        return value.decode("utf-16-be", "replace")
    # PNG tEXt is Latin-1 by spec; ComfyUI writes UTF-8 JSON.
    for encoding in ("utf-8", "latin-1"):
        try:
            return value.decode(encoding)
        except UnicodeDecodeError:
            continue
    return value.decode("utf-8", "replace")


def _json_load(raw: str, label: str, errors: list[str]) -> dict[str, Any] | None:
    if not raw or len(raw) > MAX_TEXT_CHUNK:
        return None
    try:
        value = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"{label}: JSON invalide ({exc})")
        return None
    return value if isinstance(value, dict) else None


def _u16(data: bytes, offset: int, endian: str) -> int:
    return struct.unpack_from(endian + "H", data, offset)[0]


def _u32(data: bytes, offset: int, endian: str) -> int:
    return struct.unpack_from(endian + "I", data, offset)[0]


def _decode_exif_value(data: bytes, value_type: int, count: int, offset: int, endian: str) -> Any:
    sizes = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}
    size = sizes.get(value_type, 1) * max(0, count)
    if offset + size > len(data):
        return b""
    raw = data[offset : offset + size]
    if value_type == 2:
        return raw.split(b"\x00", 1)[0]
    if value_type == 7:
        return raw
    if value_type in (3, 8):
        return list(struct.unpack(endian + ("H" if value_type == 3 else "h") * count, raw))
    if value_type in (4, 9):
        return list(struct.unpack(endian + ("I" if value_type == 4 else "i") * count, raw))
    return raw


def _read_ifd(data: bytes, offset: int, endian: str, found: dict[int, Any], depth: int = 0) -> None:
    if depth > 8 or offset <= 0 or offset + 2 > len(data):
        return
    count = _u16(data, offset, endian)
    pos = offset + 2
    for _ in range(count):
        if pos + 12 > len(data):
            return
        tag = _u16(data, pos, endian)
        value_type = _u16(data, pos + 2, endian)
        value_count = _u32(data, pos + 4, endian)
        value_offset = _u32(data, pos + 8, endian)
        sizes = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}
        total = sizes.get(value_type, 1) * max(0, value_count)
        data_offset = pos + 8 if total <= 4 else value_offset
        if tag not in found:
            found[tag] = _decode_exif_value(
                data, value_type, value_count, data_offset, endian
            )
        # ExifIFD / GPSIFD pointers.
        if tag in (0x8769, 0x8825) and isinstance(found[tag], list) and found[tag]:
            _read_ifd(data, int(found[tag][0]), endian, found, depth + 1)
        pos += 12


def parse_exif(data: bytes) -> dict[int, Any]:
    """Parse a TIFF/EXIF blob (without the ``Exif\\0\\0`` prefix)."""
    if data.startswith(b"Exif\x00\x00"):
        data = data[6:]
    if len(data) < 8:
        return {}
    if data[:2] == b"II":
        endian = "<"
    elif data[:2] == b"MM":
        endian = ">"
    else:
        return {}
    if _u16(data, 2, endian) != 42:
        return {}
    offset = _u32(data, 4, endian)
    found: dict[int, Any] = {}
    _read_ifd(data, offset, endian, found)
    return found


def _user_comment(value: Any) -> str:
    if isinstance(value, str):
        return value.strip("\x00")
    if not isinstance(value, (bytes, bytearray)):
        return ""
    raw = bytes(value)
    if raw.startswith(b"ASCII\x00\x00\x00"):
        return raw[8:].decode("ascii", "replace").strip("\x00")
    if raw.startswith(b"UNICODE\x00"):
        raw = raw[8:]
        return raw.decode("utf-16-be", "replace").strip("\x00")
    if raw.startswith(b"\xff\xfe"):
        return raw.decode("utf-16-le", "replace").strip("\x00")
    if raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16-be", "replace").strip("\x00")
    for encoding in ("utf-8", "utf-16-be", "latin-1"):
        try:
            decoded = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if decoded.count("\x00") <= max(1, len(decoded) // 10):
            return decoded.strip("\x00")
    return raw.decode("latin-1", "replace").strip("\x00")


# ---------------------------------------------------------------------------
# Container readers
# ---------------------------------------------------------------------------


def read_png(
    path: Path, wanted: set[str] | None = None
) -> tuple[dict[str, str], int, int]:
    chunks: dict[str, str] = {}
    width = height = 0
    with path.open("rb") as handle:
        if handle.read(8) != b"\x89PNG\r\n\x1a\n":
            return chunks, width, height
        while True:
            raw = handle.read(4)
            if len(raw) < 4:
                break
            length = struct.unpack(">I", raw)[0]
            kind = handle.read(4)
            body = b""
            if kind == b"IHDR":
                body = handle.read(length)
                if len(body) >= 8:
                    width, height = struct.unpack(">II", body[:8])
            elif kind in (b"tEXt", b"zTXt", b"iTXt"):
                # Read the keyword first; skip large chunks such as a full
                # ComfyUI "workflow" when the caller only wants a prompt.
                prefix = handle.read(min(length, 80))
                key_bytes, _, _ = prefix.partition(b"\x00")
                key = _text(key_bytes)
                if wanted is not None and key not in wanted:
                    handle.seek(max(0, length - len(prefix)), 1)
                else:
                    body = prefix + handle.read(max(0, length - len(prefix)))
                    if kind == b"tEXt":
                        _, _, value = body.partition(b"\x00")
                        chunks[key] = _text(value)
                    elif kind == b"zTXt":
                        _, _, rest = body.partition(b"\x00")
                        if len(rest) > 1:
                            try:
                                chunks[key] = zlib.decompress(rest[1:]).decode(
                                    "utf-8", "replace"
                                )
                            except Exception:  # noqa: BLE001
                                pass
                    else:
                        _, _, rest = body.partition(b"\x00")
                        if len(rest) >= 2:
                            compressed = rest[0] == 1
                            payload = rest[2:]
                            # language tag, translated keyword, then UTF-8 text
                            _, _, payload = payload.partition(b"\x00")
                            _, _, payload = payload.partition(b"\x00")
                            if compressed:
                                try:
                                    payload = zlib.decompress(payload)
                                except Exception:  # noqa: BLE001
                                    payload = b""
                            chunks[key] = payload.decode("utf-8", "replace")
            elif kind == b"eXIf":
                if wanted is None or "exif:UserComment" in wanted:
                    body = handle.read(length)
                    for tag, value in parse_exif(body).items():
                        if tag == 0x9286:
                            chunks["exif:UserComment"] = _user_comment(value)
                        elif tag == 0x010E and isinstance(value, (bytes, bytearray)):
                            chunks["exif:ImageDescription"] = _text(bytes(value))
                else:
                    handle.seek(length, 1)
            else:
                # Skip pixel data (IDAT) without loading it: important when a
                # folder contains thousands of 4K PNGs.
                handle.seek(length, 1)
            handle.seek(4, 1)  # CRC
            if kind == b"IEND":
                break
    return chunks, width, height


def read_jpeg(path: Path) -> tuple[dict[str, str], int, int]:
    chunks: dict[str, str] = {}
    width = height = 0
    with path.open("rb") as handle:
        if handle.read(2) != b"\xff\xd8":
            return chunks, width, height
        while True:
            marker_start = handle.read(1)
            if not marker_start:
                break
            if marker_start != b"\xff":
                continue
            marker = handle.read(1)
            while marker == b"\xff":
                marker = handle.read(1)
            if not marker:
                break
            code = marker[0]
            if code in (0xD8, 0xD9):
                if code == 0xD9:
                    break
                continue
            raw_len = handle.read(2)
            if len(raw_len) < 2:
                break
            length = struct.unpack(">H", raw_len)[0]
            payload = handle.read(max(0, length - 2))
            if code in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if len(payload) >= 5:
                    height, width = struct.unpack(">HH", payload[1:5])
            elif code == 0xE1:
                if payload.startswith(b"Exif\x00\x00"):
                    for tag, value in parse_exif(payload[6:]).items():
                        if tag == 0x9286:
                            chunks["exif:UserComment"] = _user_comment(value)
                        elif tag == 0x010E and isinstance(value, (bytes, bytearray)):
                            chunks["exif:ImageDescription"] = _text(bytes(value))
                elif payload.startswith(b"http://ns.adobe.com/xap/1.0/\x00"):
                    chunks["xmp"] = payload.split(b"\x00", 1)[1].decode(
                        "utf-8", "replace"
                    )
            elif code == 0xFE:
                chunks["comment"] = _text(payload)
            elif code == 0xDA:  # start of scan; metadata is before it
                break
    return chunks, width, height


def read_webp(path: Path) -> tuple[dict[str, str], int, int]:
    chunks: dict[str, str] = {}
    width = height = 0
    data = path.read_bytes()
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return chunks, width, height
    pos = 12
    while pos + 8 <= len(data):
        kind = data[pos : pos + 4]
        length = struct.unpack_from("<I", data, pos + 4)[0]
        body = data[pos + 8 : pos + 8 + length]
        pos += 8 + length + (length & 1)
        if kind == b"VP8X" and len(body) >= 10:
            width = 1 + int.from_bytes(body[4:7], "little")
            height = 1 + int.from_bytes(body[7:10], "little")
        elif kind == b"VP8L" and len(body) >= 5:
            bits = int.from_bytes(body[1:5], "little")
            width = (bits & 0x3FFF) + 1
            height = ((bits >> 14) & 0x3FFF) + 1
        elif kind == b"VP8 " and len(body) >= 10 and body[3:6] == b"\x9d\x01\x2a":
            width = struct.unpack_from("<H", body, 6)[0] & 0x3FFF
            height = struct.unpack_from("<H", body, 8)[0] & 0x3FFF
        elif kind == b"EXIF":
            blob = body[6:] if body.startswith(b"Exif\x00\x00") else body
            for tag, value in parse_exif(blob).items():
                if tag == 0x9286:
                    chunks["exif:UserComment"] = _user_comment(value)
                elif tag == 0x010E and isinstance(value, (bytes, bytearray)):
                    chunks["exif:ImageDescription"] = _text(bytes(value))
        elif kind == b"XMP ":
            chunks["xmp"] = body.decode("utf-8", "replace")
    return chunks, width, height


# ---------------------------------------------------------------------------
# A1111 / Forge
# ---------------------------------------------------------------------------

_PARAM_RE = re.compile(
    r'\s*([\w][\w ._/\-]*?):\s*("(?:\\.|[^"])*"|[^,]*)(?:,|$)'
)
_SIZE_RE = re.compile(r"^\s*(\d+)\s*[x×]\s*(\d+)\s*$", re.IGNORECASE)


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            return json.loads(value)
        except Exception:  # noqa: BLE001
            return value[1:-1]
    return value


def parse_a1111(text: str) -> dict[str, Any]:
    """Split the A1111/Forge ``parameters`` blob into prompt + settings."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return {}
    lines = text.split("\n")
    # The settings are the last line with at least three "Key: value" pairs.
    settings_line = ""
    settings_index = -1
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        if len(_PARAM_RE.findall(line)) >= 3 and line.count(":") >= 3:
            settings_line = line.strip()
            settings_index = index
            break
    if settings_index < 0:
        settings_index = len(lines)
    head = lines[:settings_index]
    prompt_lines: list[str] = []
    negative_lines: list[str] = []
    in_negative = False
    for line in head:
        if line.strip().startswith("Negative prompt:"):
            in_negative = True
            rest = line.strip()[len("Negative prompt:") :].strip()
            if rest:
                negative_lines.append(rest)
            continue
        (negative_lines if in_negative else prompt_lines).append(line)
    prompt = "\n".join(prompt_lines).strip()
    negative = "\n".join(negative_lines).strip()

    settings: dict[str, str] = {}
    if settings_line:
        for key, value in _PARAM_RE.findall(settings_line):
            settings[key.strip()] = _unquote(value)
    width = height = 0
    size = settings.get("Size", "")
    match = _SIZE_RE.match(size)
    if match:
        width, height = int(match.group(1)), int(match.group(2))
    loras: list[str] = []
    lora_hashes = settings.get("Lora hashes", "")
    if lora_hashes:
        for part in str(lora_hashes).split(","):
            name = part.split(":", 1)[0].strip()
            if name:
                loras.append(name)
    hashes: dict[str, Any] = {}
    raw_hashes = settings.get("Hashes", "")
    if raw_hashes:
        try:
            parsed = json.loads(raw_hashes)
            if isinstance(parsed, dict):
                hashes = parsed
        except Exception:  # noqa: BLE001
            pass
    return {
        "prompt": prompt,
        "negative": negative,
        "settings": settings,
        "width": width,
        "height": height,
        "loras": loras,
        "hashes": hashes,
        "raw": text,
    }


def _a1111_version_tool(version: str) -> str:
    value = (version or "").strip()
    if not value:
        return "A1111 / Forge"
    if value.lower().startswith("f"):
        return "Forge"
    if value.lower().startswith("comfy"):
        return "ComfyUI"
    return "A1111"


# ---------------------------------------------------------------------------
# ComfyUI graph
# ---------------------------------------------------------------------------


def _is_link(value: Any) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and isinstance(value[0], (str, int))
        and isinstance(value[1], int)
    )


def _node_title(node: dict[str, Any], node_id: str) -> str:
    meta = node.get("_meta") or {}
    title = meta.get("title") or node.get("title") or ""
    class_type = str(node.get("class_type") or node.get("type") or "")
    return str(title).strip() or class_type or f"Nœud {node_id}"


def _node_map(graph: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(graph, dict):
        return {}
    return {
        str(node_id): node
        for node_id, node in graph.items()
        if isinstance(node, dict)
    }


# Nodes that expose several conditioning outputs from one node.  ComfyUI's
# graph links carry the output slot, so we can stay on the right branch.
_COMPOSITE_SLOTS: dict[str, dict[int, str]] = {
    "InpaintModelConditioning": {0: "positive", 1: "negative"},
    "ControlNetApplyAdvanced": {0: "positive", 1: "negative"},
}


def _trace_upstream(
    nodes: dict[str, dict[str, Any]],
    start: Any,
    workflow_nodes: dict[str, dict[str, Any]] | None = None,
) -> list[tuple[str, str, str, str]]:
    """Return ``(text, node_id, class_type, title)`` from a conditioning tree."""
    found: list[tuple[str, str, str, str]] = []
    seen: set[str] = set()

    def visit(value: Any) -> None:
        if not _is_link(value):
            return
        node_id = str(value[0])
        slot = int(value[1]) if len(value) > 1 else 0
        if node_id in seen:
            return
        seen.add(node_id)
        node = nodes.get(node_id)
        if not node:
            return
        class_type = str(node.get("class_type") or node.get("type") or "")
        title = _node_title(node, node_id)
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            inputs = {}
        if class_type in TEXT_STOP_NODES:
            return
        allowed_key = _COMPOSITE_SLOTS.get(class_type, {}).get(slot)
        before = len(found)
        for key, item in inputs.items():
            if allowed_key is not None and key != allowed_key:
                continue
            if isinstance(item, str) and _is_text_key(key) and item.strip():
                found.append((item.strip(), node_id, class_type, title))
            elif _is_link(item):
                lower = key.lower()
                if lower in LINK_BLACKLIST:
                    continue
                visit(item)
        if len(found) == before and workflow_nodes:
            widget_text = _workflow_widget_text(workflow_nodes.get(node_id))
            if widget_text:
                found.append((widget_text, node_id, class_type, title))

    visit(start)
    # Deduplicate while keeping graph order.
    unique: list[tuple[str, str, str, str]] = []
    seen_text: set[str] = set()
    for item in found:
        if item[0] in seen_text:
            continue
        seen_text.add(item[0])
        unique.append(item)
    return unique


def _trace_chain(
    nodes: dict[str, dict[str, Any]],
    start: Any,
    keys: Iterable[str],
) -> list[tuple[str, dict[str, Any]]]:
    """Follow a linear input chain (model, latent...) and return visited nodes."""
    visited: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    allowed = set(keys)

    def visit(value: Any) -> None:
        if not _is_link(value):
            return
        node_id = str(value[0])
        if node_id in seen:
            return
        seen.add(node_id)
        node = nodes.get(node_id)
        if not node:
            return
        visited.append((node_id, node))
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            return
        for key, item in inputs.items():
            if _is_link(item) and key in allowed:
                visit(item)

    visit(start)
    return visited


def _lora_manager_entries(inputs: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Entries of a ``Lora Loader (LoraManager)`` node, if present."""
    raw = inputs.get("loras")
    if isinstance(raw, dict):
        raw = raw.get("__value__")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if isinstance(raw, dict):
            raw = raw.get("__value__")
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return None


def _lora_entry_is_active(entry: dict[str, Any]) -> bool:
    active = entry.get("active", entry.get("on", True))
    if isinstance(active, str):
        return active.strip().lower() not in {"false", "0", "no", "off"}
    return bool(active)


def _lora_entry_label(entry: dict[str, Any]) -> str:
    name = str(
        entry.get("name")
        or entry.get("lora")
        or entry.get("lora_name")
        or ""
    ).strip()
    if not name or name.lower() == "none":
        return ""
    strength = entry.get("strength", entry.get("strength_model", ""))
    return f"{name} ({strength})" if strength != "" else name


def _lora_manager_text(inputs: dict[str, Any]) -> str:
    entries = _lora_manager_entries(inputs)
    if not entries:
        return ""
    parts: list[str] = []
    for entry in entries:
        if not _lora_entry_is_active(entry):
            continue
        label = _lora_entry_label(entry)
        if label:
            parts.append(label)
    return " · ".join(parts)


def _lora_items(node: dict[str, Any]) -> list[str]:
    class_type = str(node.get("class_type") or node.get("type") or "")
    inputs = node.get("inputs") or {}
    items: list[str] = []
    if not isinstance(inputs, dict):
        return items
    if "loramanager" in class_type.lower():
        entries = _lora_manager_entries(inputs)
        if entries is not None:
            return [
                label
                for entry in entries
                if _lora_entry_is_active(entry)
                and (label := _lora_entry_label(entry))
            ]
        return []
    if "lora_name" in inputs and isinstance(inputs["lora_name"], str):
        name = inputs["lora_name"]
        if name and name.lower() != "none":
            strength = inputs.get("strength_model", inputs.get("strength", ""))
            items.append(f"{name} ({strength})" if strength != "" else name)
    for key, value in inputs.items():
        if not key.lower().startswith("lora") or not isinstance(value, dict):
            continue
        if not value.get("on", True):
            continue
        name = str(value.get("lora") or "").strip()
        if not name or name.lower() == "none":
            continue
        strength = value.get("strength", value.get("strength_model", ""))
        items.append(f"{name} ({strength})" if strength != "" else name)
    # Some packs expose a bare widgets array in the UI graph only.
    if "lora" in class_type.lower() and not items:
        values = node.get("widgets_values")
        if isinstance(values, list):
            for item in values:
                if isinstance(item, str) and item.endswith((".safetensors", ".pt", ".ckpt")):
                    items.append(item)
    return items


def _model_info(nodes: dict[str, dict[str, Any]], start: Any) -> tuple[str, str, str, list[str]]:
    model = vae = text_encoder = ""
    loras: list[str] = []
    for _node_id, node in _trace_chain(nodes, start, ("model", "unet", "base_model")):
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        for key in MODEL_KEYS:
            value = inputs.get(key)
            if isinstance(value, str) and value and not model:
                model = value
        if isinstance(inputs.get("vae_name"), str) and not vae:
            vae = inputs["vae_name"]
        for key in ("clip_name", "clip_name1", "clip_name2", "text_encoder"):
            value = inputs.get(key)
            if isinstance(value, str) and value and not text_encoder:
                text_encoder = value
        loras.extend(_lora_items(node))
    # VAE and text encoder are often on side branches; inspect all nodes that
    # are directly referenced by the sampler chain.
    for _node_id, node in _trace_chain(nodes, start, ("model", "unet", "base_model")):
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        for key in ("vae", "clip"):
            value = inputs.get(key)
            if _is_link(value):
                linked = nodes.get(str(value[0]))
                if not linked:
                    continue
                linked_inputs = linked.get("inputs") or {}
                if isinstance(linked_inputs.get("vae_name"), str) and not vae:
                    vae = linked_inputs["vae_name"]
                for name_key in ("clip_name", "clip_name1", "clip_name2"):
                    if isinstance(linked_inputs.get(name_key), str) and not text_encoder:
                        text_encoder = linked_inputs[name_key]
    # Deduplicate loras.
    unique: list[str] = []
    for item in loras:
        if item not in unique:
            unique.append(item)
    return model, vae, text_encoder, unique


def _latent_size(nodes: dict[str, dict[str, Any]], start: Any) -> tuple[int, int]:
    for _node_id, node in _trace_chain(
        nodes, start, ("latent_image", "latent", "samples", "image")
    ):
        class_type = str(node.get("class_type") or node.get("type") or "")
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        width = inputs.get("width")
        height = inputs.get("height")
        dimensions = inputs.get("dimensions")
        if isinstance(dimensions, str):
            match = re.search(r"(\d+)\s*[x×]\s*(\d+)", dimensions)
            if match:
                return int(match.group(1)), int(match.group(2))
        is_size_node = (
            class_type in LATENT_SIZE_NODES
            or "aspect" in class_type.lower()
            or class_type.lower().startswith("empty")
        )
        if is_size_node and isinstance(width, int) and isinstance(height, int):
            return width, height
        if class_type in ("LatentUpscaleBy", "ImageScaleBy") and isinstance(
            inputs.get("scale_by"), (int, float)
        ):
            continue
    return 0, 0


def _downstream_outputs(
    nodes: dict[str, dict[str, Any]], start_id: str
) -> list[str]:
    """Find SaveImage/PreviewImage labels downstream of a node."""
    parents: dict[str, list[str]] = {}
    for node_id, node in nodes.items():
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        for value in inputs.values():
            if _is_link(value):
                parents.setdefault(str(value[0]), []).append(node_id)
    labels: list[str] = []
    seen: set[str] = set()
    queue = [start_id]
    while queue:
        current = queue.pop(0)
        for child_id in parents.get(current, []):
            if child_id in seen:
                continue
            seen.add(child_id)
            child = nodes.get(child_id)
            if not child:
                continue
            class_type = str(child.get("class_type") or child.get("type") or "")
            if class_type in OUTPUT_NODES:
                inputs = child.get("inputs") or {}
                label = ""
                if isinstance(inputs, dict):
                    label = str(inputs.get("filename_prefix") or "")
                label = label or _node_title(child, child_id)
                if label and label not in labels:
                    labels.append(label)
            queue.append(child_id)
    return labels


def _is_sampler(node: dict[str, Any]) -> bool:
    class_type = str(node.get("class_type") or node.get("type") or "")
    lower = class_type.lower()
    if not lower or "samplerselect" in lower or "globalsampler" in lower:
        return False
    inputs = node.get("inputs") or {}
    if not isinstance(inputs, dict):
        return False
    if lower in ("samplercustomadvanced", "samplercustom"):
        return True
    if "upscalerprovider" in lower:
        return any(key in inputs for key in ("seed", "steps", "cfg", "sampler_name"))
    if "sampler" not in lower:
        return False
    # Settings-only helper nodes are not samplers.
    if not any(
        key in inputs
        for key in ("latent_image", "positive", "conditioning", "guider", "samples")
    ):
        return False
    return any(
        key in inputs
        for key in ("steps", "cfg", "sampler_name", "seed", "noise_seed", "denoise")
    )


def _settings_for(node: dict[str, Any]) -> dict[str, Any]:
    inputs = node.get("inputs") or {}
    settings: dict[str, Any] = {}
    if not isinstance(inputs, dict):
        return settings
    for key in SETTING_KEYS:
        value = inputs.get(key)
        if isinstance(value, (str, int, float, bool)):
            settings[key] = value
    return settings


def _linked_settings(
    nodes: dict[str, dict[str, Any]], inputs: dict[str, Any]
) -> dict[str, Any]:
    """Pull seed/steps/cfg/sampler from the helper nodes of SamplerCustom*."""
    settings: dict[str, Any] = {}
    for key in ("noise", "sampler", "sigmas", "guider"):
        link = inputs.get(key)
        if not _is_link(link):
            continue
        node = nodes.get(str(link[0]))
        if not node:
            continue
        node_inputs = node.get("inputs") or {}
        if not isinstance(node_inputs, dict):
            continue
        for setting in SETTING_KEYS:
            value = node_inputs.get(setting)
            if isinstance(value, (str, int, float, bool)) and setting not in settings:
                settings[setting] = value
    return settings


def _guider_inputs(
    nodes: dict[str, dict[str, Any]], inputs: dict[str, Any]
) -> dict[str, Any]:
    link = inputs.get("guider")
    if not _is_link(link):
        return {}
    guider = nodes.get(str(link[0]))
    if not guider:
        return {}
    value = guider.get("inputs")
    return value if isinstance(value, dict) else {}


def _pass_label(
    nodes: dict[str, dict[str, Any]],
    node_id: str,
    node: dict[str, Any],
    index: int,
    workflow_titles: dict[str, str],
) -> str:
    title = workflow_titles.get(node_id) or _node_title(node, node_id)
    outputs = _downstream_outputs(nodes, node_id)
    if outputs:
        return f"{index + 1}. {title} — {outputs[0]}"
    return f"{index + 1}. {title}"


def _workflow_titles(workflow: dict[str, Any] | None) -> dict[str, str]:
    titles: dict[str, str] = {}
    if not isinstance(workflow, dict):
        return titles
    nodes = workflow.get("nodes")
    if not isinstance(nodes, list):
        return titles
    for node in nodes:
        if not isinstance(node, dict):
            continue
        node_id = str(node.get("id", ""))
        title = str(node.get("title") or "").strip()
        if node_id and title:
            titles[node_id] = title
    return titles


def _workflow_node_map(
    workflow: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    if not isinstance(workflow, dict):
        return {}
    nodes = workflow.get("nodes")
    if not isinstance(nodes, list):
        return {}
    return {
        str(node.get("id")): node
        for node in nodes
        if isinstance(node, dict) and node.get("id") is not None
    }


_WIDGET_TEXT_CLASSES = (
    "showtext",
    "show text",
    "previewtext",
    "text preview",
    "text display",
)


def _workflow_widget_text(node: dict[str, Any] | None) -> str:
    """Read the last displayed text from a ShowText-style UI node.

    Florence2 captions are runtime values: some ComfyUI versions store them in
    the API prompt as ``text_0``, others only keep them in the workflow node's
    ``widgets_values``.  Without this fallback the resolver finds no text in the
    sampler chain and shows an unrelated orphan text node instead.
    """
    if not isinstance(node, dict):
        return ""
    class_type = str(node.get("type") or node.get("class_type") or "").lower()
    if not any(marker in class_type for marker in _WIDGET_TEXT_CLASSES):
        return ""
    strings: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, str):
            text = value.strip()
            if text:
                strings.append(text)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(node.get("widgets_values"))
    if not strings:
        return ""
    return max(strings, key=len)


def _chain_has_text_encoder(
    nodes: dict[str, dict[str, Any]], start: Any
) -> bool:
    """True when a conditioning chain reaches a text-encoder node.

    An empty *resolved* text encoder (common on refiner passes and on Kontext
    negative-only graphs) must stay empty.  Only graphs with no text encoder at
    all should use the unattributed fallback.
    """
    seen: set[str] = set()

    def visit(value: Any) -> bool:
        if not _is_link(value):
            return False
        node_id = str(value[0])
        if node_id in seen:
            return False
        seen.add(node_id)
        node = nodes.get(node_id)
        if not node:
            return False
        class_type = str(node.get("class_type") or node.get("type") or "").lower()
        if "textencode" in class_type or "text encode" in class_type:
            return True
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            return False
        for key, item in inputs.items():
            if key.lower() in LINK_BLACKLIST:
                continue
            if _is_link(item) and visit(item):
                return True
        return False

    return visit(start)


def _fallback_prompt(all_texts: list[tuple[str, str, str]]) -> tuple[str, str]:
    """Pick a plausible prompt when a graph has no conditioning link.

    Upscale-only graphs (PixelKSampleUpscalerProvider, IterativeImageUpscale)
    keep the prompt nodes in the graph but do not wire them to the sampler.
    Showing every string would be noisy, so keep the longest text-encoder
    string and say it is not attributed.
    """
    candidates: list[tuple[str, str]] = []
    for label, value, _node_id in all_texts:
        text = value.strip()
        if not text or len(text) > 6000:
            continue
        lowered = label.lower()
        if "system prompt" in lowered or "negative" in lowered:
            continue
        candidates.append((label, text))
    if not candidates:
        return "", ""
    encoded = [
        item for item in candidates if "textencode" in item[0].lower()
    ]
    pool = encoded or candidates
    label, text = max(pool, key=lambda item: len(item[1]))
    return text, f"Prompt non relié à un sampler (source : {label})"


def parse_comfy(
    prompt_graph: dict[str, Any] | None,
    workflow_graph: dict[str, Any] | None,
    image_width: int,
    image_height: int,
) -> tuple[list[ComfyPass], list[tuple[str, str, str]]]:
    nodes = _node_map(prompt_graph)
    if not nodes:
        return [], []
    titles = _workflow_titles(workflow_graph)
    workflow_nodes = _workflow_node_map(workflow_graph)
    all_texts: list[tuple[str, str, str]] = []
    for node_id, node in nodes.items():
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        class_type = str(node.get("class_type") or node.get("type") or "")
        title = _node_title(node, node_id)
        if "loramanager" in class_type.lower():
            entries = _lora_manager_entries(inputs)
            if entries is not None:
                lora_text = _lora_manager_text(inputs)
                if lora_text:
                    all_texts.append(
                        (f"{title} #{node_id} · LoRA", lora_text, node_id)
                    )
                continue
        for key, value in inputs.items():
            if isinstance(value, str) and _is_text_key(key) and value.strip():
                all_texts.append((f"{title} #{node_id} · {key}", value.strip(), node_id))

    sampler_ids = [node_id for node_id, node in nodes.items() if _is_sampler(node)]
    # Topological order, so base passes come before hires/refiner passes.
    order = _topological_order(nodes)
    sampler_ids.sort(key=lambda item: order.get(item, 10**9))

    passes: list[ComfyPass] = []
    for index, node_id in enumerate(sampler_ids):
        node = nodes[node_id]
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        guider = _guider_inputs(nodes, inputs)
        positive_start = inputs.get(
            "positive", inputs.get("positive_conditioning")
        ) or guider.get("positive")
        negative_start = inputs.get(
            "negative", inputs.get("negative_conditioning")
        ) or guider.get("negative")
        if positive_start is None:
            # BasicGuider exposes a single ``conditioning`` input.
            positive_start = guider.get("conditioning")
        chain_start = positive_start
        positive = _trace_upstream(nodes, positive_start, workflow_nodes)
        negative = _trace_upstream(nodes, negative_start, workflow_nodes)
        if not positive:
            # Some custom samplers only expose a single conditioning input.
            for key in ("conditioning", "positive_prompt", "text"):
                if key in inputs:
                    candidate_start = inputs.get(key)
                    positive = _trace_upstream(
                        nodes, candidate_start, workflow_nodes
                    )
                    if positive:
                        chain_start = candidate_start
                        break
                    if chain_start is None:
                        chain_start = candidate_start
        prompt = "\n".join(item[0] for item in positive).strip()
        negative_text = "\n".join(item[0] for item in negative).strip()
        notes = ""
        if not prompt and not _chain_has_text_encoder(nodes, chain_start):
            prompt, notes = _fallback_prompt(all_texts)
        settings = _settings_for(node)
        settings.update(
            {
                key: value
                for key, value in _linked_settings(nodes, inputs).items()
                if key not in settings
            }
        )
        model_start = inputs.get("model") or guider.get("model")
        model, vae, text_encoder, loras = _model_info(nodes, model_start)
        width, height = _latent_size(nodes, inputs.get("latent_image"))
        if not width or not height:
            width, height = image_width, image_height
        if width and height:
            settings.setdefault("width", width)
            settings.setdefault("height", height)
        outputs = _downstream_outputs(nodes, node_id)
        passes.append(
            ComfyPass(
                index=index,
                label=_pass_label(nodes, node_id, node, index, titles),
                node_id=node_id,
                node_type=str(node.get("class_type") or node.get("type") or ""),
                prompt=prompt,
                negative=negative_text,
                prompt_parts=[(item[0], f"{item[3]} #{item[1]}") for item in positive],
                negative_parts=[(item[0], f"{item[3]} #{item[1]}") for item in negative],
                settings=settings,
                model=model,
                vae=vae,
                text_encoder=text_encoder,
                loras=loras,
                outputs=outputs,
                raw_inputs=inputs,
                notes=notes,
            )
        )
    return passes, all_texts


def _topological_order(nodes: dict[str, dict[str, Any]]) -> dict[str, int]:
    indegree = {node_id: 0 for node_id in nodes}
    children: dict[str, list[str]] = {node_id: [] for node_id in nodes}
    for node_id, node in nodes.items():
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        for value in inputs.values():
            if _is_link(value):
                parent = str(value[0])
                if parent in nodes:
                    indegree[node_id] += 1
                    children[parent].append(node_id)
    queue = [node_id for node_id, degree in indegree.items() if degree == 0]
    order: dict[str, int] = {}
    while queue:
        node_id = queue.pop(0)
        order[node_id] = len(order)
        for child in children.get(node_id, []):
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    for node_id in nodes:
        order.setdefault(node_id, len(order))
    return order


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def load_metadata(path: str | Path) -> ImageMetadata:
    path = Path(path)
    meta = ImageMetadata(path=path, format=path.suffix.lower().lstrip("."))
    suffix = path.suffix.lower()
    try:
        if suffix == ".png":
            chunks, width, height = read_png(path)
        elif suffix in (".jpg", ".jpeg"):
            chunks, width, height = read_jpeg(path)
        elif suffix == ".webp":
            chunks, width, height = read_webp(path)
        else:
            chunks, width, height = {}, 0, 0
    except Exception as exc:  # noqa: BLE001
        meta.errors.append(f"Lecture du fichier impossible : {exc}")
        chunks, width, height = {}, 0, 0
    meta.chunks = chunks
    meta.width = width
    meta.height = height

    parameters = chunks.get("parameters", "") or chunks.get("exif:UserComment", "")
    if chunks.get("exif:ImageDescription") and not parameters:
        parameters = chunks["exif:ImageDescription"]
    meta.parameters = parameters

    raw_prompt = chunks.get("prompt", "")
    raw_workflow = chunks.get("workflow", "")
    meta.raw_prompt = _json_load(raw_prompt, "prompt", meta.errors)
    meta.raw_workflow = _json_load(raw_workflow, "workflow", meta.errors)

    if parameters:
        parsed = parse_a1111(parameters)
        meta.a1111 = parsed
        if not meta.width:
            meta.width = int(parsed.get("width") or 0)
        if not meta.height:
            meta.height = int(parsed.get("height") or 0)

    if meta.raw_prompt:
        passes, texts = parse_comfy(
            meta.raw_prompt, meta.raw_workflow, meta.width, meta.height
        )
        meta.passes = passes
        meta.all_texts = texts

    if meta.raw_prompt or meta.raw_workflow:
        if parameters:
            version = str((meta.a1111.get("settings") or {}).get("Version", ""))
            meta.tool = "ComfyUI (Prompt Saver)" if "comfy" in version.lower() else "ComfyUI"
        else:
            meta.tool = "ComfyUI"
    elif parameters:
        version = str((meta.a1111.get("settings") or {}).get("Version", ""))
        meta.tool = _a1111_version_tool(version)
    elif chunks.get("Software"):
        meta.tool = chunks["Software"]
    return meta


def summary_for(meta: ImageMetadata) -> dict[str, Any]:
    """A flat, UI-friendly summary.  Prefer A1111/Forge when present."""
    summary: dict[str, Any] = {
        "Fichier": meta.path.name,
        "Dossier": str(meta.path.parent),
        "Format": meta.format.upper(),
        "Dimensions": f"{meta.width} × {meta.height}" if meta.width and meta.height else "",
        "Outil": meta.tool,
    }
    settings = dict(meta.a1111.get("settings") or {})
    prompt = str(meta.a1111.get("prompt") or "")
    negative = str(meta.a1111.get("negative") or "")
    if not settings and meta.passes:
        pass_ = meta.passes[-1]
        settings = dict(pass_.settings)
        prompt = pass_.prompt
        negative = pass_.negative
    if not settings and not prompt and meta.passes:
        pass_ = meta.passes[0]
        settings = dict(pass_.settings)
        prompt = pass_.prompt
        negative = pass_.negative
    if not prompt and meta.all_texts:
        prompt, _note = _fallback_prompt(meta.all_texts)

    model = (
        meta.a1111.get("settings", {}).get("Model")
        or next((p.model for p in reversed(meta.passes) if p.model), "")
    )
    vae = (
        meta.a1111.get("settings", {}).get("VAE")
        or next((p.vae for p in reversed(meta.passes) if p.vae), "")
    )
    loras = list(meta.a1111.get("loras") or [])
    if not loras:
        for pass_ in reversed(meta.passes):
            if pass_.loras:
                loras = list(pass_.loras)
                break
    if model:
        summary["Modèle"] = model
    if vae:
        summary["VAE"] = vae
    if loras:
        summary["LoRA"] = ", ".join(loras)
    if settings:
        summary["Seed"] = settings.get("Seed") or settings.get("seed") or settings.get("noise_seed")
        summary["Steps"] = settings.get("Steps") or settings.get("steps")
        summary["Sampler"] = settings.get("Sampler") or settings.get("sampler_name")
        summary["Scheduler"] = settings.get("Schedule type") or settings.get("scheduler")
        summary["CFG"] = settings.get("CFG scale") or settings.get("cfg")
        summary["Denoise"] = settings.get("Denoising strength") or settings.get("denoise")
        if settings.get("Hires upscaler"):
            summary["Hires upscaler"] = settings.get("Hires upscaler")
        if settings.get("Hires upscale"):
            summary["Hires upscale"] = settings.get("Hires upscale")
        if settings.get("Version"):
            summary["Version"] = settings.get("Version")
    if prompt:
        summary["Prompt"] = prompt
    if negative:
        summary["Negative"] = negative
    return {key: value for key, value in summary.items() if value not in (None, "")}


def format_text(meta: ImageMetadata, pass_index: int | None = None) -> str:
    """A copy-friendly report, close to the A1111 infotext layout."""
    if meta.parameters and pass_index is None:
        return meta.parameters
    selected: ComfyPass | None = None
    if meta.passes:
        selected = meta.passes[pass_index if pass_index is not None else -1]
    lines: list[str] = []
    if meta.tool:
        lines.append(f"Outil : {meta.tool}")
    if meta.width and meta.height:
        lines.append(f"Taille : {meta.width}x{meta.height}")
    if selected:
        if selected.prompt:
            lines.append("")
            lines.append(selected.prompt)
        if selected.negative:
            lines.append(f"Negative prompt: {selected.negative}")
        settings = selected.settings
        parts = []
        for key in ("seed", "steps", "sampler_name", "scheduler", "cfg", "denoise"):
            if key in settings:
                parts.append(f"{key}={settings[key]}")
        if parts:
            lines.append(", ".join(parts))
        if selected.model:
            lines.append(f"Modèle : {selected.model}")
        if selected.vae:
            lines.append(f"VAE : {selected.vae}")
        if selected.loras:
            lines.append("LoRA : " + ", ".join(selected.loras))
    elif meta.a1111:
        lines.append("")
        lines.append(str(meta.a1111.get("prompt") or ""))
        if meta.a1111.get("negative"):
            lines.append(f"Negative prompt: {meta.a1111.get('negative')}")
        settings = meta.a1111.get("settings") or {}
        if settings:
            lines.append(", ".join(f"{key}: {value}" for key, value in settings.items()))
    return "\n".join(lines).strip()


def quick_list_info(path: str | Path) -> dict[str, str]:
    """Cheap fields for the file list (no image decode, no full graph pass)."""
    path = Path(path)
    suffix = path.suffix.lower()
    info = {"model": "", "seed": "", "size": "", "tool": ""}
    try:
        if suffix == ".png":
            chunks, width, height = read_png(
                path, wanted={"parameters", "prompt", "exif:UserComment"}
            )
        elif suffix in (".jpg", ".jpeg"):
            chunks, width, height = read_jpeg(path)
        elif suffix == ".webp":
            chunks, width, height = read_webp(path)
        else:
            return info
    except Exception:  # noqa: BLE001
        return info
    if width and height:
        info["size"] = f"{width}×{height}"
    parameters = chunks.get("parameters") or chunks.get("exif:UserComment") or ""
    if parameters:
        parsed = parse_a1111(parameters)
        settings = parsed.get("settings") or {}
        info["model"] = str(settings.get("Model") or "")
        info["seed"] = str(settings.get("Seed") or "")
        version = str(settings.get("Version") or "")
        info["tool"] = "ComfyUI" if "comfy" in version.lower() else (
            "Forge" if version.lower().startswith("f") else "A1111"
        )
        return info
    raw = chunks.get("prompt") or ""
    if raw:
        info["tool"] = "ComfyUI"
        # Fast regexes: parsing the full graph for every file would be slow.
        model_match = re.search(
            r'"(?:ckpt_name|unet_name|model_name|gguf_name)"\s*:\s*"([^"]+)"', raw
        )
        if model_match:
            info["model"] = model_match.group(1).replace("\\\\", "\\")
        seed_match = re.search(r'"(?:seed|noise_seed)"\s*:\s*(\d+)', raw)
        if seed_match:
            info["seed"] = seed_match.group(1)
    return info
