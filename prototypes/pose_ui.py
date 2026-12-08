"""2D OpenPose skeleton editor for StableCraft.

Open a photo, extract a COCO-18 skeleton (optional rtmlib environment), drag
the joints, and export a black-background pose map + OpenPose JSON.  No 3D and
no external image library: the renderer is pure Python.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Any

from i18n import tr
from image_preview import make_preview, make_preview_box
from pose_png import (
    BODY_EDGES,
    JOINT_NAMES,
    TK_COLORS,
    default_pose,
    parse_openpose_json,
    save_openpose_json,
    save_pose_png,
)

BG = "#1b1b1f"
PANEL = "#25252b"
PANEL_2 = "#2d2d34"
FG = "#e8e8ea"
MUTED = "#9a9aa3"
ACCENT = "#3b82f6"
ACCENT_ACTIVE = "#2563eb"
BORDER = "#3a3a44"
DARK = "#111114"

ROOT = Path(__file__).resolve().parents[1]
POSE_DIR = ROOT / "user" / "poses"
VENV_DIR = ROOT / "user" / "runtime" / "pose-venv"
ENGINE = ROOT / "prototypes" / "pose_engine.py"


def _venv_python() -> Path:
    if os.name == "nt":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def _creation_flags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


class PoseWindow(tk.Toplevel):
    """Interactive 2D OpenPose editor."""

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.app = app
        self.points = default_pose()
        self.selected_joint: int | None = None
        self._dragging = False
        self._photo_path: Path | None = None
        self._preview_path: Path | None = None
        self._photo_image: tk.PhotoImage | None = None
        self._shown_image: tk.PhotoImage | None = None
        self._original_size = (0, 0)
        self._preview_box = (0, 0)
        self._map = (0.0, 0.0, 1.0, 1.0)
        self._resize_after: str | None = None
        self._busy = False
        self._jobs: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._drop_queue: queue.Queue[str] = queue.Queue()
        self._drop_proc_ref: Any = None
        self._old_wndproc: Any = None
        self._drop_hwnd: int | None = None
        self._drop_enabled = False
        self._closing = False
        self._last_output: Path | None = None

        self.title(tr("StableCraft — Pose 2D"))
        self.geometry("1180x820+400+70")
        self.minsize(940, 640)
        self.configure(bg=BG)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build()
        self.after(80, self._poll_jobs)
        self.after(120, self._poll_drop)
        self.after(200, self._enable_windows_drop)
        self._use_selection_size()
        self.after(200, self._draw)
        # The canvas size is only final after the window manager has mapped
        # the Toplevel; refresh a late preview once more at that point.
        self.after(700, self._refresh_preview_after_resize)

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------

    def _build(self) -> None:
        header = tk.Frame(self, bg=BG, padx=14, pady=10)
        header.pack(fill="x")
        tk.Label(
            header,
            text=tr("Pose 2D"),
            bg=BG,
            fg=FG,
            font=("Segoe UI", 17, "bold"),
        ).pack(side="left")
        tk.Label(
            header,
            text=tr(
                "Extrait un squelette OpenPose d'une photo, déplace les points, "
                "exporte le PNG de contrôle."
            ),
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 8),
        ).pack(side="left", padx=(12, 0))

        toolbar = tk.Frame(self, bg=BG, padx=14)
        toolbar.pack(fill="x", pady=(0, 8))
        self._button(toolbar, tr("Ouvrir une photo"), self._open_photo, accent=True)
        self._button(toolbar, tr("Extraire la pose"), self._extract)
        self._button(toolbar, tr("Squelette vierge"), self._reset_pose)
        self._button(toolbar, tr("Charger JSON"), self._load_json)
        self._button(toolbar, tr("Exporter PNG"), self._export_png)
        self._button(toolbar, tr("Exporter JSON"), self._export_json)
        self._button(toolbar, tr("Envoyer comme pose"), self._send_reference)

        body = tk.PanedWindow(
            self,
            orient="horizontal",
            bg=BG,
            sashwidth=6,
            sashrelief="flat",
            bd=0,
        )
        body.pack(fill="both", expand=True, padx=12, pady=(0, 8))

        canvas_frame = tk.Frame(body, bg=DARK)
        side = tk.Frame(body, bg=BG, width=280)
        body.add(canvas_frame, minsize=520, stretch="always")
        body.add(side, minsize=260, width=300, stretch="never")

        self.canvas = tk.Canvas(
            canvas_frame,
            bg=DARK,
            highlightthickness=0,
            cursor="crosshair",
        )
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self._canvas_resized)
        self.canvas.bind("<Button-1>", self._mouse_down)
        self.canvas.bind("<B1-Motion>", self._mouse_drag)
        self.canvas.bind("<ButtonRelease-1>", self._mouse_up)
        self.canvas.bind("<Double-Button-1>", self._toggle_joint)
        self.canvas.bind("<MouseWheel>", self._wheel)

        self._build_side(side)

        self.status = tk.Label(
            self,
            text=tr("Prêt."),
            bg=BG,
            fg=MUTED,
            anchor="w",
            padx=14,
            pady=4,
            font=("Segoe UI", 8),
        )
        self.status.pack(fill="x")

    def _button(
        self,
        parent: tk.Misc,
        text: str,
        command: Any,
        *,
        accent: bool = False,
        side: str = "left",
    ) -> tk.Button:
        button = tk.Button(
            parent,
            text=text,
            command=command,
            bg=ACCENT if accent else PANEL_2,
            fg="white" if accent else FG,
            activebackground=ACCENT_ACTIVE if accent else BORDER,
            activeforeground="white" if accent else FG,
            relief="flat",
            bd=0,
            padx=10,
            pady=4,
            font=("Segoe UI", 8),
        )
        if side == "top":
            button.pack(fill="x", pady=(0, 4))
        else:
            button.pack(side="left", padx=(0, 5))
        return button

    def _build_side(self, parent: tk.Frame) -> None:
        content = tk.Frame(parent, bg=BG, padx=8, pady=8)
        content.pack(fill="both", expand=True)

        tk.Label(
            content,
            text=tr("Photo source"),
            bg=BG,
            fg=FG,
            anchor="w",
            font=("Segoe UI", 10, "bold"),
        ).pack(fill="x")
        self.photo_label = tk.Label(
            content,
            text=tr("Aucune photo (squelette vierge)"),
            bg=BG,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=250,
            font=("Segoe UI", 8),
        )
        self.photo_label.pack(fill="x", pady=(2, 6))

        tk.Label(
            content,
            text=tr("Extraction (optionnelle)"),
            bg=BG,
            fg=FG,
            anchor="w",
            font=("Segoe UI", 10, "bold"),
        ).pack(fill="x", pady=(6, 0))
        self.engine_label = tk.Label(
            content,
            text="",
            bg=BG,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=250,
            font=("Segoe UI", 8),
        )
        self.engine_label.pack(fill="x", pady=(2, 4))
        threshold_row = tk.Frame(content, bg=BG)
        threshold_row.pack(fill="x", pady=(0, 4))
        tk.Label(
            threshold_row,
            text=tr("Seuil"),
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 8),
        ).pack(side="left")
        self.threshold_var = tk.StringVar(value="0.30")
        tk.Entry(
            threshold_row,
            textvariable=self.threshold_var,
            width=5,
            bg=PANEL,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            bd=0,
            font=("Segoe UI", 8),
        ).pack(side="left", padx=(6, 4), ipady=2)
        tk.Label(
            threshold_row,
            text=tr("confiance des points"),
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 7),
        ).pack(side="left")
        self.install_button = self._button(
            content,
            tr("Installer rtmlib"),
            self._install_engine,
            side="top",
        )

        tk.Label(
            content,
            text=tr("Sortie"),
            bg=BG,
            fg=FG,
            anchor="w",
            font=("Segoe UI", 10, "bold"),
        ).pack(fill="x", pady=(12, 2))
        size_row = tk.Frame(content, bg=BG)
        size_row.pack(fill="x")
        self.width_var = tk.StringVar(value="768")
        self.height_var = tk.StringVar(value="768")
        for label, var in ((tr("L"), self.width_var), (tr("H"), self.height_var)):
            tk.Label(
                size_row,
                text=label,
                bg=BG,
                fg=MUTED,
                font=("Segoe UI", 8),
            ).pack(side="left")
            tk.Entry(
                size_row,
                textvariable=var,
                width=6,
                bg=PANEL,
                fg=FG,
                insertbackground=FG,
                relief="flat",
                bd=0,
                font=("Segoe UI", 9),
            ).pack(side="left", padx=(4, 8), ipady=2)
        self._button(
            content,
            tr("Taille de la sélection"),
            self._use_selection_size,
            side="top",
        )
        self._button(
            content,
            tr("Taille de la photo"),
            self._use_photo_size,
            side="top",
        )

        self.show_photo_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            content,
            text=tr("Afficher la photo"),
            variable=self.show_photo_var,
            command=self._draw,
            bg=BG,
            fg=MUTED,
            selectcolor=PANEL_2,
            activebackground=BG,
            activeforeground=FG,
            font=("Segoe UI", 8),
        ).pack(fill="x", pady=(8, 0))

        tk.Label(
            content,
            text=tr("Articulations"),
            bg=BG,
            fg=FG,
            anchor="w",
            font=("Segoe UI", 10, "bold"),
        ).pack(fill="x", pady=(10, 2))
        self.joint_list = tk.Listbox(
            content,
            height=12,
            bg=DARK,
            fg=FG,
            selectbackground=ACCENT,
            selectforeground="white",
            relief="flat",
            bd=0,
            font=("Segoe UI", 8),
            exportselection=False,
        )
        self.joint_list.pack(fill="both", expand=True)
        for index, name in enumerate(JOINT_NAMES):
            self.joint_list.insert("end", f"{index:2d}  {name}")
        self.joint_list.bind("<<ListboxSelect>>", self._joint_selected)
        self.joint_list.bind("<Double-Button-1>", self._toggle_list_joint)
        self.joint_list.bind("<Delete>", self._toggle_list_joint)
        self.joint_list.bind("<BackSpace>", self._toggle_list_joint)
        self.joint_toggle_button = tk.Button(
            content,
            text=tr("Masquer le point"),
            command=self._toggle_selected_joint,
            bg=PANEL_2,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            bd=0,
            padx=8,
            pady=3,
            font=("Segoe UI", 8),
            cursor="hand2",
        )
        self.joint_toggle_button.pack(fill="x", pady=(6, 0))

        actions = tk.Frame(content, bg=BG)
        actions.pack(fill="x", pady=(8, 0))
        for text, command in (
            (tr("Miroir"), self._mirror),
            (tr("Centrer"), self._center),
            (tr("Ajuster"), self._fit_frame),
            (tr("Reset"), self._reset_pose),
        ):
            tk.Button(
                actions,
                text=text,
                command=command,
                bg=PANEL_2,
                fg=FG,
                activebackground=BORDER,
                activeforeground=FG,
                relief="flat",
                bd=0,
                padx=8,
                pady=3,
                font=("Segoe UI", 8),
            ).pack(side="left", padx=(0, 4))

        tk.Label(
            content,
            text=tr(
                "Glisse un point pour le déplacer. Double-clic sur le canvas ou "
                "la liste : masquer/afficher. Un membre hors champ peut être "
                "masqué ou placé en dehors de la photo. Le PNG exporté a un "
                "fond noir."
            ),
            bg=BG,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=250,
            font=("Segoe UI", 7),
        ).pack(fill="x", pady=(10, 0))
        tk.Label(
            content,
            text=tr(
                "Dans ComfyUI : charge le PNG dans un ControlNet OpenPose "
                "(préprocesseur : none)."
            ),
            bg=BG,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=250,
            font=("Segoe UI", 7),
        ).pack(fill="x", pady=(4, 0))
        self._refresh_joint_list()
        self._refresh_engine_ui()

    # ------------------------------------------------------------------
    # Image and canvas
    # ------------------------------------------------------------------

    def _comfy_python(self) -> tuple[str | None, str | None]:
        getter = getattr(self.app, "_comfy_python", None)
        if callable(getter):
            try:
                return getter()
            except Exception:  # noqa: BLE001
                return None, None
        return None, None

    def _open_photo(self) -> None:
        if self._busy:
            return
        files = filedialog.askopenfilenames(
            title=tr("Choisir une photo"),
            filetypes=[
                (tr("Images"), "*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff"),
                (tr("Tous les fichiers"), "*.*"),
            ],
        )
        if files:
            self._set_photo(Path(files[0]))

    def _set_photo(self, path: Path, *, preserve_size: bool = False) -> None:
        python, error = self._comfy_python()
        # Match the editor viewport so Tk can show the preview 1:1 instead of
        # throwing away pixels with an integer subsample.  The box preserves
        # the source aspect ratio, so a landscape photo fills a wide canvas.
        canvas_w = self.canvas.winfo_width()
        canvas_h = self.canvas.winfo_height()
        draw_w = max(320, canvas_w - 32) if canvas_w > 1 else 960
        draw_h = max(240, canvas_h - 32) if canvas_h > 1 else 640
        preview, width, height, preview_error = make_preview_box(
            python, path, draw_w, draw_h, allow_upscale=True
        )
        self._preview_box = (draw_w, draw_h)
        if preview is None:
            messagebox.showerror(
                tr("Photo"),
                preview_error or error or tr("Aperçu impossible."),
            )
            return
        try:
            image = tk.PhotoImage(file=str(preview))
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(tr("Photo"), tr("Aperçu impossible : {error}", error=exc))
            return
        self._photo_path = path
        self._preview_path = preview
        self._photo_image = image
        self._original_size = (width, height)
        self.photo_label.configure(text=f"{path.name}\n{width} × {height}")
        selection = getattr(self.app, "current_selection", None)
        if not preserve_size:
            base_w, base_h = width, height
            if isinstance(selection, (list, tuple)) and len(selection) >= 4:
                try:
                    base_w, base_h = int(selection[2]), int(selection[3])
                except (TypeError, ValueError):
                    pass
            out_w, out_h = self._fit_long_side(base_w, base_h, 768)
            self.width_var.set(str(out_w))
            self.height_var.set(str(out_h))
        self.status.configure(text=tr("Photo chargée : {name}", name=path.name))
        self._draw()
        if not preserve_size:
            self.after(250, self._refresh_preview_after_resize)

    def _use_photo_size(self) -> None:
        if self._original_size[0] and self._original_size[1]:
            self.width_var.set(str(self._original_size[0]))
            self.height_var.set(str(self._original_size[1]))

    def _use_selection_size(self) -> None:
        selection = getattr(self.app, "current_selection", None)
        if isinstance(selection, (list, tuple)) and len(selection) >= 4:
            try:
                width = int(selection[2])
                height = int(selection[3])
            except (TypeError, ValueError):
                return
            if width > 0 and height > 0:
                self.width_var.set(str(width))
                self.height_var.set(str(height))
                self.status.configure(
                    text=tr("Taille de sortie = sélection ({width}×{height})", width=width, height=height)
                )

    def _canvas_resized(self, _event: Any = None) -> None:
        if self._closing:
            return
        self._draw()
        if self._photo_path is None:
            return
        if self._resize_after is not None:
            try:
                self.after_cancel(self._resize_after)
            except Exception:  # noqa: BLE001
                pass
        self._resize_after = self.after(400, self._refresh_preview_after_resize)

    def _refresh_preview_after_resize(self) -> None:
        self._resize_after = None
        if self._closing or self._busy or self._photo_path is None:
            return
        canvas_w = self.canvas.winfo_width()
        canvas_h = self.canvas.winfo_height()
        if canvas_w <= 1 or canvas_h <= 1:
            return
        new_box = (max(320, canvas_w - 32), max(240, canvas_h - 32))
        old_box = self._preview_box
        if abs(new_box[0] - old_box[0]) < 32 and abs(new_box[1] - old_box[1]) < 32:
            return
        self._set_photo(self._photo_path, preserve_size=True)

    def _draw(self) -> None:
        if self._closing:
            return
        self.canvas.delete("all")
        width = max(1, self.canvas.winfo_width())
        height = max(1, self.canvas.winfo_height())
        margin = 16
        draw_w = max(1, width - margin * 2)
        draw_h = max(1, height - margin * 2)

        photo = self._photo_image
        if photo is not None and self.show_photo_var.get():
            factor = max(
                1,
                (photo.width() + draw_w - 1) // draw_w,
                (photo.height() + draw_h - 1) // draw_h,
            )
            shown = photo.subsample(factor, factor) if factor > 1 else photo
            self._shown_image = shown
            x = (width - shown.width()) // 2
            y = (height - shown.height()) // 2
            self.canvas.create_image(x, y, anchor="nw", image=shown)
            scale_x, scale_y = shown.width(), shown.height()
            offset_x, offset_y = x, y
        else:
            self._shown_image = None
            pad = margin
            scale_x = draw_w
            scale_y = draw_h
            offset_x, offset_y = pad, pad
            self.canvas.create_rectangle(
                offset_x,
                offset_y,
                offset_x + scale_x,
                offset_y + scale_y,
                outline=BORDER,
                fill="#0b0b0d",
            )
        self._map = (offset_x, offset_y, scale_x, scale_y)
        self._draw_skeleton()

    def _norm_to_canvas(self, point: list[float]) -> tuple[float, float]:
        offset_x, offset_y, scale_x, scale_y = self._map
        return offset_x + float(point[0]) * scale_x, offset_y + float(point[1]) * scale_y

    def _canvas_to_norm(self, x: float, y: float) -> tuple[float, float]:
        offset_x, offset_y, scale_x, scale_y = self._map
        if scale_x <= 0 or scale_y <= 0:
            return 0.0, 0.0
        # Keep joints that leave the photo (limbs out of frame).  The canvas
        # itself bounds the drag; the wide clamp only protects against odd
        # values from a malformed JSON.
        return (
            max(-2.0, min(3.0, (x - offset_x) / scale_x)),
            max(-2.0, min(3.0, (y - offset_y) / scale_y)),
        )

    def _draw_skeleton(self) -> None:
        coords = [self._norm_to_canvas(point) for point in self.points]
        offset_x, offset_y, scale_x, scale_y = self._map
        for start, end, color_index in BODY_EDGES:
            if start >= len(coords) or end >= len(coords):
                continue
            if self.points[start][2] <= 0 or self.points[end][2] <= 0:
                continue
            x1, y1 = coords[start]
            x2, y2 = coords[end]
            self.canvas.create_line(
                x1,
                y1,
                x2,
                y2,
                fill=TK_COLORS[color_index % len(TK_COLORS)],
                width=5,
                capstyle="round",
            )
        for index, (x, y) in enumerate(coords):
            if self.points[index][2] <= 0:
                continue
            radius = 7 if index == self.selected_joint else 5
            inside = (
                offset_x <= x <= offset_x + scale_x
                and offset_y <= y <= offset_y + scale_y
            )
            if inside:
                self.canvas.create_oval(
                    x - radius,
                    y - radius,
                    x + radius,
                    y + radius,
                    fill=TK_COLORS[index % len(TK_COLORS)],
                    outline="white" if index == self.selected_joint else "",
                    width=2 if index == self.selected_joint else 1,
                )
            else:
                # Joint outside the photo: show a diamond on the nearest edge
                # so it can still be selected and hidden.
                cx = max(offset_x, min(offset_x + scale_x, x))
                cy = max(offset_y, min(offset_y + scale_y, y))
                color = TK_COLORS[index % len(TK_COLORS)]
                self.canvas.create_polygon(
                    cx,
                    cy - radius - 2,
                    cx + radius + 2,
                    cy,
                    cx,
                    cy + radius + 2,
                    cx - radius - 2,
                    cy,
                    fill=color,
                    outline="white" if index == self.selected_joint else "",
                    width=2 if index == self.selected_joint else 1,
                )
                if (
                    0 <= x <= self.canvas.winfo_width()
                    and 0 <= y <= self.canvas.winfo_height()
                ):
                    self.canvas.create_line(
                        cx,
                        cy,
                        x,
                        y,
                        fill=color,
                        width=1,
                        dash=(3, 2),
                    )
        self._update_joint_controls()

    # ------------------------------------------------------------------
    # Editing
    # ------------------------------------------------------------------

    def _nearest_joint(self, x: float, y: float) -> int | None:
        best: int | None = None
        best_distance = 18.0
        offset_x, offset_y, scale_x, scale_y = self._map
        for index, point in enumerate(self.points):
            if point[2] <= 0:
                continue
            px, py = self._norm_to_canvas(point)
            # Off-photo joints are drawn as diamonds on the frame edge.
            px = max(offset_x, min(offset_x + scale_x, px))
            py = max(offset_y, min(offset_y + scale_y, py))
            distance = ((px - x) ** 2 + (py - y) ** 2) ** 0.5
            if distance < best_distance:
                best = index
                best_distance = distance
        return best

    def _mouse_down(self, event: Any) -> None:
        joint = self._nearest_joint(event.x, event.y)
        if joint is None:
            return
        self.selected_joint = joint
        self._dragging = True
        self._select_list(joint)
        self._draw()

    def _mouse_drag(self, event: Any) -> None:
        if not self._dragging or self.selected_joint is None:
            return
        nx, ny = self._canvas_to_norm(event.x, event.y)
        point = self.points[self.selected_joint]
        point[0] = nx
        point[1] = ny
        point[2] = 1.0
        self.status.configure(
            text=tr(
                "{name} : x={x:.3f} y={y:.3f}",
                name=JOINT_NAMES[self.selected_joint],
                x=nx,
                y=ny,
            )
        )
        self._draw()

    def _mouse_up(self, _event: Any) -> None:
        self._dragging = False

    def _toggle_joint(self, event: Any) -> None:
        joint = self._nearest_joint(event.x, event.y)
        if joint is None:
            return
        self.points[joint][2] = 0.0 if self.points[joint][2] > 0 else 1.0
        self.selected_joint = joint
        self._select_list(joint)
        self._refresh_joint_list()
        self._draw()

    def _wheel(self, event: Any) -> None:
        # Fine movement of the selected joint with the mouse wheel.
        if self.selected_joint is None:
            return
        step = 0.002 * (1 if event.delta > 0 else -1)
        self.points[self.selected_joint][0] = max(
            -2.0, min(3.0, self.points[self.selected_joint][0] + step)
        )
        self._draw()

    def _refresh_joint_list(self) -> None:
        if not hasattr(self, "joint_list"):
            return
        selected = self.selected_joint
        self.joint_list.delete(0, "end")
        for index, name in enumerate(JOINT_NAMES):
            visible = index < len(self.points) and self.points[index][2] > 0
            marker = "●" if visible else "○"
            self.joint_list.insert("end", f"{marker} {index:2d}  {name}")
            self.joint_list.itemconfigure(
                index, foreground=FG if visible else MUTED
            )
        if selected is not None and 0 <= selected < len(JOINT_NAMES):
            self.joint_list.selection_set(selected)
            self.joint_list.see(selected)

    def _update_joint_controls(self) -> None:
        if not hasattr(self, "joint_toggle_button"):
            return
        if self.selected_joint is None or self.selected_joint >= len(self.points):
            self.joint_toggle_button.config(
                text=tr("Masquer le point"), state="disabled"
            )
            return
        visible = self.points[self.selected_joint][2] > 0
        self.joint_toggle_button.config(
            text=tr("Masquer le point") if visible else tr("Afficher le point"),
            state="normal",
        )

    def _toggle_joint_visibility(self, index: int) -> None:
        if index < 0 or index >= len(self.points):
            return
        point = self.points[index]
        point[2] = 0.0 if point[2] > 0 else 1.0
        self.selected_joint = index
        self._select_list(index)
        self._refresh_joint_list()
        self._draw()
        key = "Point masqué : {name}" if point[2] <= 0 else "Point affiché : {name}"
        self.status.configure(
            text=tr(key, name=JOINT_NAMES[index])
        )

    def _toggle_selected_joint(self) -> None:
        if self.selected_joint is None:
            return
        self._toggle_joint_visibility(self.selected_joint)

    def _toggle_list_joint(self, _event: Any = None) -> str:
        selection = self.joint_list.curselection()
        if selection:
            self._toggle_joint_visibility(int(selection[0]))
        return "break"

    def _joint_selected(self, _event: Any = None) -> None:
        selection = self.joint_list.curselection()
        if not selection:
            return
        self.selected_joint = int(selection[0])
        point = self.points[self.selected_joint]
        state = tr("masqué") if point[2] <= 0 else tr("visible")
        self.status.configure(
            text=tr(
                "{name} : x={x:.3f} y={y:.3f} · {state}",
                name=JOINT_NAMES[self.selected_joint],
                x=point[0],
                y=point[1],
                state=state,
            )
        )
        self._draw()

    def _select_list(self, index: int) -> None:
        try:
            self.joint_list.selection_clear(0, "end")
            self.joint_list.selection_set(index)
            self.joint_list.see(index)
        except tk.TclError:
            pass

    def _mirror(self) -> None:
        swaps = [(2, 5), (3, 6), (4, 7), (8, 11), (9, 12), (10, 13), (14, 15), (16, 17)]
        for left, right in swaps:
            self.points[left], self.points[right] = self.points[right], self.points[left]
        for point in self.points:
            point[0] = 1.0 - float(point[0])
        self._draw()

    def _fit_frame(self) -> None:
        visible = [point for point in self.points if point[2] > 0]
        if not visible:
            return
        min_x = min(point[0] for point in visible)
        max_x = max(point[0] for point in visible)
        min_y = min(point[1] for point in visible)
        max_y = max(point[1] for point in visible)
        width = max(1e-6, max_x - min_x)
        height = max(1e-6, max_y - min_y)
        margin = 0.06
        scale = min((1.0 - 2 * margin) / width, (1.0 - 2 * margin) / height)
        scale = min(1.0, scale)
        cx = (min_x + max_x) / 2.0
        cy = (min_y + max_y) / 2.0
        for point in self.points:
            point[0] = max(0.0, min(1.0, 0.5 + (point[0] - cx) * scale))
            point[1] = max(0.0, min(1.0, 0.5 + (point[1] - cy) * scale))
        self._draw()
        self.status.configure(text=tr("Squelette ajusté dans le cadre."))

    def _center(self) -> None:
        visible = [point for point in self.points if point[2] > 0]
        if not visible:
            return
        min_x = min(point[0] for point in visible)
        max_x = max(point[0] for point in visible)
        min_y = min(point[1] for point in visible)
        max_y = max(point[1] for point in visible)
        cx = (min_x + max_x) / 2
        cy = (min_y + max_y) / 2
        for point in visible:
            point[0] = max(0.0, min(1.0, point[0] + (0.5 - cx)))
            point[1] = max(0.0, min(1.0, point[1] + (0.5 - cy)))
        self._draw()

    def _reset_pose(self) -> None:
        self.points = default_pose()
        self.selected_joint = None
        self.joint_list.selection_clear(0, "end")
        self._refresh_joint_list()
        self._draw()
        self.status.configure(text=tr("Squelette réinitialisé."))

    def _load_json(self) -> None:
        files = filedialog.askopenfilenames(
            title=tr("Charger un JSON OpenPose"),
            filetypes=[("JSON", "*.json"), (tr("Tous les fichiers"), "*.*")],
        )
        if not files:
            return
        try:
            self.points = parse_openpose_json(Path(files[0]))
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(tr("JSON OpenPose"), str(exc))
            return
        self._refresh_joint_list()
        self._draw()
        self.status.configure(text=tr("JSON chargé : {name}", name=Path(files[0]).name))

    # ------------------------------------------------------------------
    # Extraction engine
    # ------------------------------------------------------------------

    def _engine_status(self, ok: bool | None = None) -> str:
        python = _venv_python()
        if ok is None:
            ok = python.exists() and self._has_rtmlib(python)
        if ok:
            return tr("Environnement : {path}", path=str(python))
        return tr(
            "rtmlib n'est pas installé. Tu peux quand même dessiner le squelette "
            "à la main, ou installer l'environnement de pose."
        )

    def _refresh_engine_ui(self) -> None:
        python = _venv_python()
        ok = python.exists() and self._has_rtmlib(python)
        self.engine_label.configure(text=self._engine_status(ok=ok))
        try:
            if ok:
                self.install_button.configure(
                    text=tr("rtmlib installé"),
                    state="disabled",
                    bg=PANEL,
                    fg=MUTED,
                )
            else:
                self.install_button.configure(
                    text=tr("Installer rtmlib"),
                    state="normal",
                    bg=PANEL_2,
                    fg=FG,
                )
        except tk.TclError:
            pass

    def _has_rtmlib(self, python: Path) -> bool:
        try:
            result = subprocess.run(
                [str(python), "-c", "import rtmlib"],
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=_creation_flags(),
            )
        except Exception:  # noqa: BLE001
            return False
        return result.returncode == 0

    def _install_engine(self) -> None:
        if self._busy:
            return
        python = _venv_python()
        if python.exists() and self._has_rtmlib(python):
            self._refresh_engine_ui()
            self.status.configure(text=tr("Environnement de pose prêt."))
            return
        answer = messagebox.askyesno(
            tr("Installer rtmlib"),
            tr(
                "Créer un environnement Python séparé dans user/runtime/pose-venv "
                "et installer rtmlib + onnxruntime ?\n\n"
                "Téléchargement d'environ 150 Mo, puis ~300 Mo de modèles au "
                "premier usage. Cela ne touche pas à ComfyUI."
            ),
        )
        if not answer:
            return
        self._busy = True
        self.status.configure(text=tr("Installation de rtmlib…"))
        thread = threading.Thread(target=self._install_worker, daemon=True)
        thread.start()

    def _install_worker(self) -> None:
        try:
            VENV_DIR.parent.mkdir(parents=True, exist_ok=True)
            python = _venv_python()
            commands = []
            if not python.exists():
                commands.append([sys.executable, "-m", "venv", str(VENV_DIR)])
            commands.extend(
                [
                    [str(python), "-m", "pip", "install", "--upgrade", "pip"],
                    [str(python), "-m", "pip", "install", "rtmlib"],
                ]
            )
            output: list[str] = []
            for command in commands:
                self._jobs.put(("log", " ".join(str(part) for part in command)))
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=900,
                    creationflags=_creation_flags(),
                )
                text = (result.stdout or "") + "\n" + (result.stderr or "")
                output.append(text)
                if result.returncode != 0:
                    tail = "\n".join(text.strip().splitlines()[-8:])
                    self._jobs.put(("error", tail or f"code {result.returncode}"))
                    return
            self._jobs.put(("installed", "\n".join(output)))
        except Exception as exc:  # noqa: BLE001
            self._jobs.put(("error", str(exc)))

    def _check_engine(self, python: Path) -> None:
        try:
            result = subprocess.run(
                [str(python), "-c", "import rtmlib"],
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=_creation_flags(),
            )
        except Exception:  # noqa: BLE001
            return
        if result.returncode != 0:
            self._jobs.put(
                (
                    "error",
                    tr("Environnement incomplet : {error}", error=(result.stderr or "").strip()[-500:]),
                )
            )
        else:
            self._refresh_engine_ui()
            self.status.configure(text=tr("Environnement de pose prêt."))

    def _extract(self) -> None:
        if self._busy:
            return
        if self._preview_path is None:
            messagebox.showinfo(
                tr("Pose"),
                tr("Ouvre d'abord une photo, ou dessine le squelette à la main."),
            )
            return
        python = _venv_python()
        if not python.exists() or not self._has_rtmlib(python):
            self._install_engine()
            return
        if not ENGINE.exists():
            messagebox.showerror(tr("Pose"), tr("pose_engine.py introuvable."))
            return
        out = ROOT / "user" / "cache" / "pose_last.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            out.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
        # Detect on a larger image than the editor viewport for better hands
        # and small joints; the cache keeps it cheap after the first run.
        image_for_extract = self._preview_path
        if self._photo_path is not None:
            preview_python, _error = self._comfy_python()
            larger, _w, _h, _err = make_preview(
                preview_python, self._photo_path, 1800
            )
            if larger is not None:
                image_for_extract = larger
        if image_for_extract is None:
            messagebox.showerror(tr("Pose"), tr("Aperçu de la photo introuvable."))
            return
        self._busy = True
        self.status.configure(
            text=tr(
                "Extraction de la pose… (le premier lancement télécharge les modèles)"
            )
        )
        thread = threading.Thread(
            target=self._extract_worker,
            args=(python, image_for_extract, out, self._threshold()),
            daemon=True,
        )
        thread.start()

    def _threshold(self) -> float:
        try:
            value = float(self.threshold_var.get().replace(",", "."))
        except (AttributeError, TypeError, ValueError):
            value = 0.30
        return max(0.05, min(0.9, value))

    def _extract_worker(
        self, python: Path, image: Path, out: Path, threshold: float
    ) -> None:
        try:
            result = subprocess.run(
                [
                    str(python),
                    str(ENGINE),
                    "--image",
                    str(image),
                    "--out",
                    str(out),
                    "--threshold",
                    str(threshold),
                ],
                capture_output=True,
                text=True,
                timeout=900,
                creationflags=_creation_flags(),
            )
            if not out.exists():
                tail = (result.stderr or result.stdout or "").strip().splitlines()
                self._jobs.put(
                    ("error", tail[-1] if tail else f"code {result.returncode}")
                )
                return
            data = json.loads(out.read_text(encoding="utf-8"))
            if not data.get("ok"):
                self._jobs.put(("error", str(data.get("error") or "Extraction échouée.")))
                return
            self._jobs.put(("pose", data))
        except Exception as exc:  # noqa: BLE001
            self._jobs.put(("error", str(exc)))

    def _poll_jobs(self) -> None:
        if self._closing:
            return
        try:
            while True:
                kind, payload = self._jobs.get_nowait()
                if kind == "log":
                    self.status.configure(text=str(payload)[-240:])
                elif kind == "error":
                    self._busy = False
                    self.status.configure(text=tr("Erreur : {error}", error=str(payload)[-500:]))
                    messagebox.showerror(tr("Pose"), str(payload))
                elif kind == "installed":
                    self._busy = False
                    self._refresh_engine_ui()
                    self.status.configure(text=tr("rtmlib installé. Tu peux extraire la pose."))
                elif kind == "pose":
                    self._busy = False
                    self._apply_extracted(payload)
        except queue.Empty:
            pass
        self.after(120, self._poll_jobs)

    def _apply_extracted(self, data: dict[str, Any]) -> None:
        try:
            self.points = parse_openpose_json(data)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(tr("Pose"), str(exc))
            return
        self.selected_joint = None
        try:
            self.joint_list.selection_clear(0, "end")
        except tk.TclError:
            pass
        self._refresh_joint_list()
        self._draw()
        visible = sum(1 for point in self.points if point[2] > 0)
        self.status.configure(
            text=tr("Pose extraite : {visible}/18 points visibles.", visible=visible)
        )

    # ------------------------------------------------------------------
    # Export / integration
    # ------------------------------------------------------------------

    def _fit_long_side(self, width: int, height: int, long_side: int = 768) -> tuple[int, int]:
        width = max(1, int(width))
        height = max(1, int(height))
        if width >= height:
            new_w = long_side
            new_h = max(64, round(height * long_side / width))
        else:
            new_h = long_side
            new_w = max(64, round(width * long_side / height))
        # Keep the values even; the control node tolerates odd sizes but the
        # latent patch grid is happier with multiples of 8.
        new_w = max(64, (new_w // 8) * 8)
        new_h = max(64, (new_h // 8) * 8)
        return new_w, new_h

    def _output_size(self) -> tuple[int, int]:
        try:
            width = int(float(self.width_var.get()))
            height = int(float(self.height_var.get()))
        except ValueError:
            width = height = 1024
        width = max(64, min(4096, width))
        height = max(64, min(4096, height))
        return width, height

    def _maybe_fit_for_export(self) -> None:
        edge = [
            point
            for point in self.points
            if point[2] > 0
            and 0.0 <= point[0] <= 1.0
            and 0.0 <= point[1] <= 1.0
            and (
                point[0] < 0.02
                or point[0] > 0.98
                or point[1] < 0.02
                or point[1] > 0.98
            )
        ]
        if not edge:
            return
        if messagebox.askyesno(
            tr("Squelette coupé"),
            tr(
                "Des articulations touchent le bord du cadre : le ControlNet "
                "peut produire des membres coupés ou une anatomie étrange.\n\n"
                "Ajuster automatiquement le squelette dans le cadre ?"
            ),
        ):
            self._fit_frame()

    def _export_png(self) -> Path | None:
        self._maybe_fit_for_export()
        width, height = self._output_size()
        POSE_DIR.mkdir(parents=True, exist_ok=True)
        initial = POSE_DIR / time.strftime("pose_%Y%m%d_%H%M%S.png")
        path = filedialog.asksaveasfilename(
            title=tr("Exporter le PNG de pose"),
            initialdir=str(POSE_DIR),
            initialfile=initial.name,
            defaultextension=".png",
            filetypes=[("PNG", "*.png")],
        )
        if not path:
            return None
        try:
            save_pose_png(path, width, height, self.points)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(tr("Export PNG"), str(exc))
            return None
        self._last_output = Path(path)
        self.status.configure(
            text=tr("PNG exporté : {path} ({width}×{height})", path=path, width=width, height=height)
        )
        return Path(path)

    def _export_json(self) -> Path | None:
        width, height = self._output_size()
        POSE_DIR.mkdir(parents=True, exist_ok=True)
        initial = POSE_DIR / time.strftime("pose_%Y%m%d_%H%M%S.json")
        path = filedialog.asksaveasfilename(
            title=tr("Exporter le JSON OpenPose"),
            initialdir=str(POSE_DIR),
            initialfile=initial.name,
            defaultextension=".json",
            filetypes=[("JSON", "*.json")],
        )
        if not path:
            return None
        try:
            save_openpose_json(path, width, height, self.points)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(tr("Export JSON"), str(exc))
            return None
        self.status.configure(text=tr("JSON exporté : {path}", path=path))
        return Path(path)

    def _send_reference(self) -> None:
        self._maybe_fit_for_export()
        width, height = self._output_size()
        POSE_DIR.mkdir(parents=True, exist_ok=True)
        path = POSE_DIR / "pose_reference.png"
        try:
            save_pose_png(path, width, height, self.points)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(tr("Export PNG"), str(exc))
            return
        self._last_output = path
        pose_ok = getattr(self.app, "_pose_available", None)
        if callable(pose_ok) and pose_ok():
            setter = getattr(self.app, "_set_pose_from_source", None)
            if callable(setter):
                try:
                    setter(path, "Pose OpenPose")
                except Exception as exc:  # noqa: BLE001
                    messagebox.showerror(tr("Pose"), str(exc))
                    return
                self.status.configure(text=tr("Pose envoyée dans le slot de pose."))
                return
        setter = getattr(self.app, "_set_reference_from_source", None)
        if not callable(setter):
            messagebox.showinfo(
                tr("Référence"),
                tr(
                    "PNG exporté. Ce profil ne permet pas d'envoyer une pose "
                    "depuis cet outil."
                ),
            )
            return
        try:
            setter(path, "Pose OpenPose")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(tr("Référence"), str(exc))
            return
        self.status.configure(
            text=tr(
                "Profil sans contrôle de pose : le squelette a été envoyé comme "
                "image de référence."
            )
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Windows drag & drop
    # ------------------------------------------------------------------

    def _enable_windows_drop(self) -> None:
        if os.name != "nt" or self._closing or self._drop_enabled:
            return
        import ctypes
        from ctypes import wintypes

        hwnd: int | None = None
        try:
            user32 = ctypes.windll.user32
            shell32 = ctypes.windll.shell32
            hwnd = int(self.winfo_id())
            parent = int(user32.GetParent(hwnd))
            if parent:
                hwnd = parent
            self._drop_hwnd = hwnd
            shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
            shell32.DragAcceptFiles(hwnd, True)
            shell32.DragQueryFileW.argtypes = [
                wintypes.HANDLE,
                wintypes.UINT,
                wintypes.LPWSTR,
                wintypes.UINT,
            ]
            shell32.DragQueryFileW.restype = wintypes.UINT
            shell32.DragFinish.argtypes = [wintypes.HANDLE]
            user32.SetWindowLongPtrW.restype = ctypes.c_void_p
            user32.SetWindowLongPtrW.argtypes = [
                wintypes.HWND,
                ctypes.c_int,
                ctypes.c_void_p,
            ]
            user32.CallWindowProcW.restype = ctypes.c_ssize_t
            user32.CallWindowProcW.argtypes = [
                ctypes.c_void_p,
                wintypes.HWND,
                ctypes.c_uint,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            wndproc_type = ctypes.WINFUNCTYPE(
                ctypes.c_ssize_t,
                wintypes.HWND,
                ctypes.c_uint,
                wintypes.WPARAM,
                wintypes.LPARAM,
            )

            def handler(hwnd_value: int, message: int, wparam: int, lparam: int) -> int:
                if message == 0x0233:  # WM_DROPFILES
                    try:
                        count = shell32.DragQueryFileW(
                            wintypes.HANDLE(wparam), 0xFFFFFFFF, None, 0
                        )
                        for index in range(count):
                            buffer = ctypes.create_unicode_buffer(32768)
                            if shell32.DragQueryFileW(
                                wintypes.HANDLE(wparam),
                                index,
                                buffer,
                                len(buffer),
                            ):
                                self._drop_queue.put(buffer.value)
                    finally:
                        shell32.DragFinish(wintypes.HANDLE(wparam))
                    return 0
                return user32.CallWindowProcW(
                    self._old_wndproc,
                    hwnd_value,
                    message,
                    wparam,
                    lparam,
                )

            callback = wndproc_type(handler)
            old = user32.SetWindowLongPtrW(
                hwnd, -4, ctypes.cast(callback, ctypes.c_void_p)
            )
            if not old:
                raise OSError("SetWindowLongPtrW a échoué")
            self._drop_proc_ref = callback
            self._old_wndproc = old
            self._drop_enabled = True
        except Exception:  # noqa: BLE001
            if hwnd is not None:
                try:
                    ctypes.windll.shell32.DragAcceptFiles(hwnd, False)
                except Exception:  # noqa: BLE001
                    pass

    def _poll_drop(self) -> None:
        if self._closing:
            return
        paths: list[Path] = []
        while True:
            try:
                paths.append(Path(self._drop_queue.get_nowait()))
            except queue.Empty:
                break
        if paths and not self._busy:
            first = paths[0]
            if first.is_dir():
                for candidate in first.iterdir():
                    if candidate.is_file() and candidate.suffix.lower() in (
                        ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"
                    ):
                        first = candidate
                        break
            if first.is_file() and first.suffix.lower() in (
                ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"
            ):
                self._set_photo(first)
        self.after(120, self._poll_drop)

    def set_app_busy(self, _running: bool) -> None:
        return

    def _on_close(self) -> None:
        self._closing = True
        if self._resize_after is not None:
            try:
                self.after_cancel(self._resize_after)
            except Exception:  # noqa: BLE001
                pass
            self._resize_after = None
        if self._drop_enabled and self._drop_hwnd is not None:
            try:
                import ctypes

                ctypes.windll.shell32.DragAcceptFiles(self._drop_hwnd, False)
                if self._old_wndproc:
                    ctypes.windll.user32.SetWindowLongPtrW(
                        self._drop_hwnd, -4, self._old_wndproc
                    )
            except Exception:  # noqa: BLE001
                pass
        callback = getattr(self.app, "_on_pose_closed", None)
        if callable(callback):
            try:
                callback(self)
            except Exception:  # noqa: BLE001
                pass
        self.destroy()
