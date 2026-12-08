"""Small 2D OpenPose skeleton model and pure-Python PNG renderer.

The UI has no Pillow dependency, so the editor stores 18 normalised COCO
keypoints and this module renders the black-background skeleton map that
ControlNet/OpenPose expects.  No external image library is required.
"""

from __future__ import annotations

import json
import math
import struct
import zlib
from pathlib import Path
from typing import Any

# The classic COCO-18 order used by OpenPose ControlNet.
JOINT_NAMES = [
    "nez",
    "cou",
    "épaule D",
    "coude D",
    "poignet D",
    "épaule G",
    "coude G",
    "poignet G",
    "hanche D",
    "genou D",
    "cheville D",
    "hanche G",
    "genou G",
    "cheville G",
    "œil D",
    "œil G",
    "oreille D",
    "oreille G",
]

# Limb connections: (start, end, colour index).
BODY_EDGES = [
    (1, 0, 0),    # neck - nose
    (1, 2, 1),    # neck - right shoulder
    (2, 3, 2),    # right shoulder - elbow
    (3, 4, 3),    # right elbow - wrist
    (1, 5, 4),    # neck - left shoulder
    (5, 6, 5),    # left shoulder - elbow
    (6, 7, 6),    # left elbow - wrist
    (1, 8, 7),    # neck - right hip
    (8, 9, 8),    # right hip - knee
    (9, 10, 9),   # right knee - ankle
    (1, 11, 10),  # neck - left hip
    (11, 12, 11),
    (12, 13, 12),
    (0, 14, 13),  # nose - right eye
    (14, 16, 14),
    (0, 15, 15),
    (15, 17, 16),
    (2, 8, 17),   # right shoulder - right hip
    (5, 11, 1),   # left shoulder - left hip
]

# Standard-ish OpenPose RGB colours, one per limb.
COLORS = [
    (255, 0, 0),
    (255, 85, 0),
    (255, 170, 0),
    (255, 255, 0),
    (170, 255, 0),
    (85, 255, 0),
    (0, 255, 0),
    (0, 255, 85),
    (0, 255, 170),
    (0, 255, 255),
    (0, 170, 255),
    (0, 85, 255),
    (0, 0, 255),
    (85, 0, 255),
    (170, 0, 255),
    (255, 0, 255),
    (255, 0, 170),
    (255, 0, 85),
]


def default_pose() -> list[list[float]]:
    """A relaxed standing pose in normalised [0..1] coordinates."""
    raw = [
        (0.500, 0.120),  # nose
        (0.500, 0.205),  # neck
        (0.420, 0.215),  # right shoulder
        (0.355, 0.330),  # right elbow
        (0.320, 0.450),  # right wrist
        (0.580, 0.215),  # left shoulder
        (0.645, 0.330),  # left elbow
        (0.680, 0.450),  # left wrist
        (0.445, 0.485),  # right hip
        (0.435, 0.680),  # right knee
        (0.425, 0.880),  # right ankle
        (0.555, 0.485),  # left hip
        (0.565, 0.680),  # left knee
        (0.575, 0.880),  # left ankle
        (0.480, 0.105),  # right eye
        (0.520, 0.105),  # left eye
        (0.455, 0.110),  # right ear
        (0.545, 0.110),  # left ear
    ]
    return [[x, y, 1.0] for x, y in raw]


def _hex(color: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*color)


TK_COLORS = [_hex(color) for color in COLORS]


def _chunk(kind: bytes, body: bytes) -> bytes:
    return (
        struct.pack(">I", len(body))
        + kind
        + body
        + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    )


def _draw_disc(
    pixels: bytearray,
    width: int,
    height: int,
    cx: float,
    cy: float,
    radius: float,
    color: tuple[int, int, int],
) -> None:
    if radius < 0.4:
        return
    x0 = max(0, int(math.floor(cx - radius)))
    x1 = min(width - 1, int(math.ceil(cx + radius)))
    y0 = max(0, int(math.floor(cy - radius)))
    y1 = min(height - 1, int(math.ceil(cy + radius)))
    rr = radius * radius
    for y in range(y0, y1 + 1):
        dy = y - cy
        row = y * width * 3
        for x in range(x0, x1 + 1):
            dx = x - cx
            if dx * dx + dy * dy <= rr:
                offset = row + x * 3
                pixels[offset : offset + 3] = bytes(color)


def _draw_line(
    pixels: bytearray,
    width: int,
    height: int,
    start: tuple[float, float],
    end: tuple[float, float],
    color: tuple[int, int, int],
    thickness: float,
) -> None:
    x1, y1 = start
    x2, y2 = end
    distance = max(abs(x2 - x1), abs(y2 - y1))
    steps = max(1, int(distance))
    radius = max(1.0, thickness / 2.0)
    for step in range(steps + 1):
        t = step / steps
        _draw_disc(
            pixels,
            width,
            height,
            x1 + (x2 - x1) * t,
            y1 + (y2 - y1) * t,
            radius,
            color,
        )


def render_pose(
    width: int,
    height: int,
    points: list[list[float]],
    *,
    thickness: float | None = None,
    joint_radius: float | None = None,
    background: tuple[int, int, int] = (0, 0, 0),
) -> bytearray:
    width = max(16, int(width))
    height = max(16, int(height))
    pixels = bytearray(bytes(background) * (width * height))
    if thickness is None:
        thickness = max(2.0, min(width, height) * 0.006)
    if joint_radius is None:
        joint_radius = max(2.0, thickness * 0.85)
    coords = [
        (float(point[0]) * width, float(point[1]) * height, float(point[2]) > 0)
        for point in points
    ]
    for start, end, color_index in BODY_EDGES:
        if start >= len(coords) or end >= len(coords):
            continue
        sx, sy, s_visible = coords[start]
        ex, ey, e_visible = coords[end]
        if not (s_visible and e_visible):
            continue
        _draw_line(
            pixels,
            width,
            height,
            (sx, sy),
            (ex, ey),
            COLORS[color_index % len(COLORS)],
            thickness,
        )
    for index, (x, y, visible) in enumerate(coords):
        if not visible:
            continue
        _draw_disc(
            pixels,
            width,
            height,
            x,
            y,
            joint_radius,
            COLORS[index % len(COLORS)],
        )
    return pixels


def encode_png(width: int, height: int, pixels: bytearray) -> bytes:
    raw = bytearray()
    stride = width * 3
    for y in range(height):
        raw.append(0)
        raw.extend(pixels[y * stride : (y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + _chunk(b"IEND", b"")
    )


def save_pose_png(
    path: str | Path,
    width: int,
    height: int,
    points: list[list[float]],
    *,
    thickness: float | None = None,
) -> Path:
    path = Path(path)
    pixels = render_pose(width, height, points, thickness=thickness)
    path.write_bytes(encode_png(width, height, pixels))
    return path


def to_openpose_json(
    width: int,
    height: int,
    points: list[list[float]],
    *,
    score: float = 1.0,
) -> dict[str, Any]:
    keypoints: list[float] = []
    for point in points[:18]:
        x = float(point[0]) * width
        y = float(point[1]) * height
        visible = float(point[2])
        confidence = score if visible > 0 else 0.0
        keypoints.extend([round(x, 2), round(y, 2), round(confidence, 4)])
    return {
        "canvas_width": int(width),
        "canvas_height": int(height),
        "people": [
            {
                "pose_keypoints_2d": keypoints,
                "face_keypoints_2d": [],
                "hand_left_keypoints_2d": [],
                "hand_right_keypoints_2d": [],
            }
        ],
    }


def save_openpose_json(
    path: str | Path,
    width: int,
    height: int,
    points: list[list[float]],
) -> Path:
    path = Path(path)
    path.write_text(
        json.dumps(to_openpose_json(width, height, points), indent=2),
        encoding="utf-8",
    )
    return path


def parse_openpose_json(value: str | Path | dict[str, Any]) -> list[list[float]]:
    if isinstance(value, (str, Path)):
        data = json.loads(Path(value).read_text(encoding="utf-8"))
    else:
        data = value
    if not isinstance(data, dict):
        raise ValueError("JSON OpenPose invalide.")
    people = data.get("people")
    if not isinstance(people, list) or not people:
        raise ValueError("Aucune personne dans le JSON.")
    first = people[0] if isinstance(people[0], dict) else {}
    raw = first.get("pose_keypoints_2d") or first.get("pose_keypoints")
    if not isinstance(raw, list) or len(raw) < 54:
        raise ValueError("pose_keypoints_2d incomplet (54 valeurs attendues).")
    canvas_w = float(
        data.get("canvas_width") or data.get("width") or 0
    )
    canvas_h = float(
        data.get("canvas_height") or data.get("height") or 0
    )
    xs = [float(raw[index]) for index in range(0, len(raw), 3)]
    ys = [float(raw[index]) for index in range(1, len(raw), 3)]
    if canvas_w <= 0:
        canvas_w = max([abs(value) for value in xs] + [1.0])
    if canvas_h <= 0:
        canvas_h = max([abs(value) for value in ys] + [1.0])
    points: list[list[float]] = []
    for index in range(18):
        x, y, confidence = raw[index * 3 : index * 3 + 3]
        points.append(
            [
                float(x) / canvas_w,
                float(y) / canvas_h,
                1.0 if float(confidence) > 0 else 0.0,
            ]
        )
    return points
