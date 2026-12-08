"""Extract a 2D OpenPose COCO-18 skeleton from a photo.

Run with the optional pose virtualenv (rtmlib + onnxruntime), not with the
Tkinter UI Python.  The result is an OpenPose JSON compatible with ControlNet.

Example:
    pose-venv\\Scripts\\python.exe pose_engine.py --image photo.png --out pose.json
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from typing import Any


# COCO-18 index -> RTMW/COCO-17 index.  RTMW's 0..16 are the COCO body order
# (nose, left eye, right eye, left ear, right ear, left/right shoulder...).
COCO18_FROM_RTMW = {
    0: 0,    # nose
    2: 6,    # right shoulder
    3: 8,    # right elbow
    4: 10,   # right wrist
    5: 5,    # left shoulder
    6: 7,    # left elbow
    7: 9,    # left wrist
    8: 12,   # right hip
    9: 14,   # right knee
    10: 16,  # right ankle
    11: 11,  # left hip
    12: 13,  # left knee
    13: 15,  # left ankle
    14: 2,   # right eye
    15: 1,   # left eye
    16: 4,   # right ear
    17: 3,   # left ear
}


def _point(keypoints: Any, scores: Any, index: int) -> tuple[float, float, float]:
    try:
        x = float(keypoints[index][0])
        y = float(keypoints[index][1])
        score = float(scores[index])
    except (IndexError, TypeError, ValueError):
        return 0.0, 0.0, 0.0
    return x, y, score


def _person_area(keypoints: Any) -> float:
    xs = [float(point[0]) for point in keypoints if float(point[0]) > 0]
    ys = [float(point[1]) for point in keypoints if float(point[1]) > 0]
    if not xs or not ys:
        return 0.0
    return (max(xs) - min(xs)) * (max(ys) - min(ys))


def extract(image_path: str, threshold: float = 0.20) -> dict[str, Any]:
    try:
        import cv2
        from rtmlib import Wholebody
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": (
                "rtmlib/onnxruntime indisponible dans l'environnement de pose "
                f"({exc}). Utilise le bouton d'installation du tool Pose."
            ),
        }
    image = cv2.imread(image_path)
    if image is None:
        return {"ok": False, "error": f"Image illisible : {image_path}"}
    height, width = image.shape[:2]
    try:
        estimator = Wholebody(
            to_openpose=False,
            mode="balanced",
            backend="onnxruntime",
            device="cpu",
        )
        keypoints, scores = estimator(image)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"Extraction impossible : {exc}"}
    if keypoints is None or len(keypoints) == 0:
        return {"ok": False, "error": "Aucune personne détectée."}
    import numpy as np

    keypoints = np.asarray(keypoints, dtype=float)
    scores = np.asarray(scores, dtype=float)
    if keypoints.ndim == 2:
        keypoints = keypoints[None, ...]
        scores = scores[None, ...]
    best_index = max(
        range(len(keypoints)),
        key=lambda index: _person_area(keypoints[index]),
    )
    person_points = keypoints[best_index]
    person_scores = scores[best_index]

    # Build COCO-18 with a synthetic neck.
    coco = [[0.0, 0.0, 0.0] for _ in range(18)]
    for target, source in COCO18_FROM_RTMW.items():
        x, y, score = _point(person_points, person_scores, source)
        if score >= threshold and (x > 0 or y > 0):
            coco[target] = [x, y, min(1.0, score)]
    left = _point(person_points, person_scores, 5)
    right = _point(person_points, person_scores, 6)
    if left[2] >= threshold and right[2] >= threshold:
        coco[1] = [
            (left[0] + right[0]) / 2.0,
            (left[1] + right[1]) / 2.0,
            min(1.0, min(left[2], right[2])),
        ]
    elif left[2] >= threshold:
        coco[1] = [left[0], left[1], left[2]]
    elif right[2] >= threshold:
        coco[1] = [right[0], right[1], right[2]]

    flat: list[float] = []
    for x, y, score in coco:
        flat.extend([round(x, 2), round(y, 2), round(score, 4)])
    return {
        "ok": True,
        "width": int(width),
        "height": int(height),
        "people": [
            {
                "pose_keypoints_2d": flat,
                "face_keypoints_2d": [],
                "hand_left_keypoints_2d": [],
                "hand_right_keypoints_2d": [],
            }
        ],
        "model": "rtmw-balanced",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--threshold", type=float, default=0.20)
    args = parser.parse_args()
    try:
        result = extract(args.image, threshold=args.threshold)
    except Exception:  # noqa: BLE001
        result = {"ok": False, "error": traceback.format_exc(limit=3)}
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
