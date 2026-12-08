"""Model manager: locate or download missing files, install Krea 2 nodes."""

from __future__ import annotations

import queue
import shutil
import threading
import time
import tkinter as tk
import urllib.parse
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable

from i18n import profile_text, tr
from platform_support import (
    comfyui_app_dir,
    comfyui_manageable,
    open_path,
    reveal_path,
)
from models_tools import (
    DownloadCancelled,
    DownloadToken,
    FOLDER_FOR_KIND,
    KIND_LABELS,
    NODE_SOURCES,
    comfyui_root,
    ensure_extra_model_paths,
    gguf_architecture,
    human_size,
    install_custom_node,
    install_krea_node,
    krea_node_status,
    latest_krea_release,
    model_family_key,
    resolve_filename,
    same_model_file,
    selected_file_custom,
    set_selected_file,
    start_comfyui,
    stop_comfyui,
    wait_for_comfyui,
)

BG = "#1b1b1f"
PANEL = "#25252b"
PANEL_2 = "#2d2d34"
FG = "#e8e8ea"
MUTED = "#9a9aa3"
ACCENT = "#3b82f6"
ACCENT_ACTIVE = "#2563eb"
GREEN = "#22c55e"
RED = "#ef4444"
YELLOW = "#eab308"
BORDER = "#3a3a44"

# Locate accepts every format ComfyUI can load for that kind. The expected
# filename in models.json is only a default: users may have another naming.
MODEL_FILE_PATTERNS = {
    "unet": "*.gguf *.safetensors *.sft",
    "lora": "*.gguf *.safetensors *.sft *.pt *.pth",
    "text_encoder": "*.safetensors *.sft *.gguf *.pt *.pth *.bin",
    "vae": "*.safetensors *.sft *.pt *.pth *.ckpt",
}
# Folders actually scanned by the loaders used by StableCraft.
MODEL_SUBDIRS = {
    "unet": ("diffusion_models", "unet"),
    "lora": ("loras",),
    "text_encoder": ("text_encoders", "clip"),
    "vae": ("vae",),
}


def _extra_model_roots(cfg: dict[str, Any], kind: str) -> list[Path]:
    """Folders from ComfyUI's extra_model_paths.yaml for one model kind."""
    app_dir = comfyui_app_dir(comfyui_root(cfg))
    if app_dir is None:
        return []
    config = app_dir / "extra_model_paths.yaml"
    try:
        lines = config.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    aliases = {
        "unet": {"unet", "diffusion_models"},
        "text_encoder": {"text_encoders", "clip"},
        "vae": {"vae"},
    }.get(kind, set())
    roots: list[Path] = []
    base: Path | None = None
    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in line:
            continue
        if not line.startswith(" ") and stripped.endswith(":"):
            base = None
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if " #" in value:
            value = value.split(" #", 1)[0].strip()
        value = value.strip('"').strip("'")
        if not value or value.startswith(("|", ">")):
            continue
        if key == "base_path":
            base = Path(value)
            continue
        if key in aliases:
            path = Path(value)
            if base is not None and not path.is_absolute():
                path = base / path
            if path not in roots:
                roots.append(path)
    return roots


def resolve_model_path(
    cfg: dict[str, Any],
    profile_key: str,
    kind: str,
    filename: str,
    store_dir: Path,
) -> Path | None:
    """Best local path for a profile model file.

    Explicit custom selections and the resolved filename win over the absolute
    path from config.toml: choosing another model must show the new file, not
    the old configured one.  Then StableCraft's model store and ComfyUI's model
    folders are tried.  The first existing candidate wins; if none exists, the
    most useful expected path is returned so the user can still open its folder.
    """
    raw = str(filename or "").replace("\\", "/").strip()
    if not raw:
        return None
    relative = Path(raw)
    name = relative.name
    if not name:
        return None
    pcfg = cfg.get("profiles", {}).get(profile_key, {})
    custom = selected_file_custom(profile_key, kind)
    candidates: list[Path] = []
    configured = str(pcfg.get(kind) or "").strip()
    if configured and not custom:
        path = Path(configured)
        if path.is_absolute() and same_model_file(path.name, name):
            candidates.append(path)
    if relative.is_absolute():
        candidates.append(relative)
    folder = FOLDER_FOR_KIND.get(kind)
    if folder:
        store = Path(store_dir) / folder
        if not relative.is_absolute():
            candidates.append(store / relative)
        candidates.append(store / name)
    app_dir = comfyui_app_dir(comfyui_root(cfg))
    if app_dir is not None:
        for subdir in MODEL_SUBDIRS.get(kind, ()):
            base = app_dir / "models" / subdir
            if not relative.is_absolute():
                candidates.append(base / relative)
            candidates.append(base / name)
    for extra_root in _extra_model_roots(cfg, kind):
        if not relative.is_absolute():
            candidates.append(extra_root / relative)
        candidates.append(extra_root / name)
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0] if candidates else None


def _human_duration(seconds: float) -> str:
    """Short remaining-time label for the download footer."""
    total = int(max(0.0, seconds))
    if total < 60:
        return f"{total} s"
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} min {sec:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


class ModelManager(tk.Toplevel):
    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.app = app
        self.cfg = app.cfg
        self.manifest = app.manifest
        self.profile_key = app.profile_key
        self.profile = self.manifest["profiles"].get(self.profile_key, {})
        self.queue: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self.busy = False
        self._cancel: DownloadToken | None = None
        self._speed_marks: list[tuple[float, int]] = []
        self._closing = False
        self.node_status: dict[str, Any] | None = None
        self._needs_restart = False
        self._rows: list[dict[str, Any]] = []
        self._last_locate_dirs: dict[str, Path] = {}
        self._pending_restart: set[tuple[str, str]] = getattr(
            app, "pending_model_restart", set()
        )
        if not hasattr(app, "pending_model_restart"):
            app.pending_model_restart = self._pending_restart

        self.title(
            tr(
                "Modèles — {profile}",
                profile=profile_text(self.profile, "label") or self.profile_key,
            )
        )
        self.geometry("760x620+560+80")
        self.minsize(640, 480)
        self.configure(bg=BG)
        self.transient(app)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build()
        self._update_node_visibility()
        self.after(80, self._poll)
        self.app._check_models()
        self.refresh()
        if self._is_krea_profile():
            threading.Thread(target=self._check_node_async, daemon=True).start()

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------

    def _build(self) -> None:
        header = tk.Frame(self, bg=BG, padx=14, pady=10)
        header.pack(fill="x")
        tk.Label(
            header,
            text=profile_text(self.profile, "label") or self.profile_key,
            bg=BG,
            fg=FG,
            font=("Segoe UI", 15, "bold"),
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            header,
            text=profile_text(self.profile, "description"),
            bg=BG,
            fg=MUTED,
            justify="left",
            wraplength=710,
            anchor="w",
            font=("Segoe UI", 9),
        ).pack(fill="x", pady=(2, 0))
        warning = profile_text(self.profile, "warning").strip()
        if warning:
            tk.Label(
                header,
                text=f"⚠ {warning}",
                bg=BG,
                fg=YELLOW,
                justify="left",
                wraplength=710,
                anchor="w",
                font=("Segoe UI", 8),
            ).pack(fill="x", pady=(3, 0))
        self.restart_label = tk.Label(
            header,
            text="",
            bg=BG,
            fg=YELLOW,
            anchor="w",
            wraplength=710,
            justify="left",
            font=("Segoe UI", 8),
        )
        self.restart_label.pack(fill="x", pady=(4, 0))

        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True, padx=12)
        self.canvas = tk.Canvas(body, bg=BG, highlightthickness=0)
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=BG)
        self.window_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind(
            "<Configure>",
            lambda _event: self.canvas.configure(scrollregion=self.canvas.bbox("all")),
        )
        self.canvas.bind(
            "<Configure>",
            lambda event: self.canvas.itemconfigure(self.window_id, width=event.width),
        )

        self.summary = tk.Label(
            self.inner,
            text="",
            bg=BG,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=700,
            font=("Segoe UI", 9),
        )
        self.summary.pack(fill="x", pady=(2, 6))

        self.current_frame = tk.Frame(self.inner, bg=BG)
        self.current_frame.pack(fill="x", pady=(0, 8))

        self.node_frame = tk.Frame(self.inner, bg=PANEL, padx=10, pady=8, highlightthickness=1, highlightbackground=BORDER)
        self.node_frame.pack(fill="x", pady=(0, 8))
        self.node_label = tk.Label(
            self.node_frame,
            text=tr("Nœud Krea 2 : vérification…"),
            bg=PANEL,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=650,
            font=("Segoe UI", 9),
        )
        self.node_label.pack(fill="x")
        node_actions = tk.Frame(self.node_frame, bg=PANEL)
        node_actions.pack(fill="x", pady=(5, 0))
        self.node_button = self._button(
            node_actions, tr("Installer / mettre à jour"), self._install_node, bg=PANEL
        )
        self.node_button.pack(side="left")
        self.node_button.config(state="disabled")
        self.node_link = tk.Label(
            node_actions,
            text="",
            bg=PANEL,
            fg=ACCENT,
            cursor="hand2",
            font=("Segoe UI", 8),
        )
        self.node_link.pack(side="left", padx=(10, 0))
        self.node_link.bind("<Button-1>", self._open_node_release)

        self.rows_frame = tk.Frame(self.inner, bg=BG)
        self.rows_frame.pack(fill="x")

        footer = tk.Frame(self, bg=BG, padx=14, pady=10)
        footer.pack(fill="x", side="bottom")
        bar_row = tk.Frame(footer, bg=BG)
        bar_row.pack(fill="x")
        self.progress = ttk.Progressbar(bar_row, mode="determinate")
        self.progress.pack(side="left", fill="x", expand=True)
        self.cancel_button = self._button(
            bar_row, tr("Annuler"), self._cancel_task
        )
        self.cancel_button.pack(side="left", padx=(8, 0))
        self.cancel_button.config(state="disabled")
        self.status = tk.Label(
            footer,
            text=tr("Prêt."),
            bg=BG,
            fg=MUTED,
            anchor="w",
            wraplength=730,
            justify="left",
            font=("Segoe UI", 8),
        )
        self.status.pack(fill="x", pady=(3, 4))
        actions = tk.Frame(footer, bg=BG)
        actions.pack(fill="x")
        self._button(actions, tr("Vérifier"), self._verify).pack(side="left")
        self._button(actions, tr("Dossier des modèles"), self._open_store).pack(
            side="left", padx=(6, 0)
        )
        self.restart_button = self._button(
            actions, tr("Redémarrer ComfyUI"), self._restart_comfyui, bg=PANEL_2
        )
        self.restart_button.pack(side="left", padx=(6, 0))
        self._button(actions, tr("Fermer"), self._on_close, bg=PANEL_2).pack(
            side="right"
        )

    def _button(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
        *,
        bg: str = PANEL_2,
    ) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            bd=0,
            padx=9,
            pady=4,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        )

    # ------------------------------------------------------------------
    # Rows
    # ------------------------------------------------------------------

    def _is_krea_profile(self) -> bool:
        return any(
            str(node).startswith("Krea2")
            for node in self.profile.get("requires_nodes", [])
        )

    def _update_node_visibility(self) -> None:
        if not hasattr(self, "node_frame"):
            return
        if self._is_krea_profile():
            if not self.node_frame.winfo_manager():
                self.node_frame.pack(fill="x", pady=(0, 8), before=self.rows_frame)
        else:
            self.node_frame.pack_forget()

    def _verify(self) -> None:
        self.status.config(text=tr("Vérification des modèles…"), fg=YELLOW)
        token = time.time()
        self._verify_token = token
        self.app._check_models()
        self.after(20000, lambda: self._verify_timeout(token))

    def _verify_timeout(self, token: float) -> None:
        if getattr(self, "_verify_token", None) != token or self.app.models_checked:
            return
        message = tr(
            "Toujours en cours. Vérifie que ComfyUI tourne, puis clique Vérifier."
        )
        self.summary.config(text=message, fg=YELLOW)
        self.status.config(text=message, fg=YELLOW)

    def refresh(self) -> None:
        if self._closing:
            return
        self.profile = self.manifest["profiles"].get(self.profile_key, {})
        self._update_node_visibility()
        for child in self.rows_frame.winfo_children():
            child.destroy()
        self._rows.clear()
        self._refresh_current_files()

        missing = list(self.app.missing_models)
        if self.app.models_checked and not self.app.models_error:
            self._pending_restart = {
                (kind, filename)
                for kind, filename in self._pending_restart
                if any(
                    str(item.get("kind")) == kind
                    and same_model_file(item.get("filename"), filename)
                    for item in missing
                )
            }
        pending = [
            item for item in missing if self._is_pending_restart(item)
        ]
        pending_ids = {id(item) for item in pending}
        missing = [item for item in missing if id(item) not in pending_ids]

        if not self.app.models_checked:
            self.summary.config(text=tr("Vérification des modèles…"), fg=YELLOW)
        elif self.app.models_error:
            self.summary.config(
                text=tr(
                    "Vérification impossible : {error}. ComfyUI doit être démarré.",
                    error=self.app.models_error,
                ),
                fg=YELLOW,
            )
        elif missing:
            self.summary.config(
                text=tr(
                    "{count} fichier(s) manquant(s). Tu peux localiser un fichier existant "
                    "ou le télécharger avec ton accord.",
                    count=len(missing),
                ),
                fg=RED,
            )
            for item in missing:
                self._add_missing_row(item)
        elif pending:
            self.summary.config(
                text=tr(
                    "{count} fichier(s) téléchargé(s). Redémarre ComfyUI pour "
                    "qu'il les voie.",
                    count=len(pending),
                ),
                fg=YELLOW,
            )
            for item in pending:
                self._add_pending_row(item)
        else:
            self.summary.config(
                text=tr("Tous les fichiers requis sont visibles par ComfyUI."),
                fg=GREEN,
            )

        self._update_restart_label()
        if hasattr(self, "restart_button"):
            if not comfyui_manageable(self.cfg):
                self.restart_button.config(
                    text=tr("ComfyUI externe"),
                    state="disabled",
                )
            else:
                self.restart_button.config(
                    text=tr("Redémarrer ComfyUI")
                    if self.app.comfy_ok
                    else tr("Démarrer ComfyUI"),
                    state="normal",
                )

    def _refresh_current_files(self) -> None:
        if not hasattr(self, "current_frame") or self._closing:
            return
        for child in self.current_frame.winfo_children():
            child.destroy()
        profile = self.manifest["profiles"].get(self.profile_key, {})
        pcfg = self.cfg.get("profiles", {}).get(self.profile_key, {})
        files = profile.get("files", {})
        cache = (
            self.app._comfy_model_files
            if self.app._comfy_model_files_key == self.profile_key
            else {}
        )
        kinds = [kind for kind in ("unet", "text_encoder", "vae") if files.get(kind)]
        if not kinds:
            return
        tk.Label(
            self.current_frame,
            text=tr("Fichiers du profil"),
            bg=BG,
            fg=MUTED,
            anchor="w",
            font=("Segoe UI", 9, "bold"),
        ).pack(fill="x", pady=(0, 3))
        if not cache:
            tk.Label(
                self.current_frame,
                text=tr(
                    "ComfyUI hors ligne : Choisir un fichier… permet de sélectionner "
                    "un fichier local."
                ),
                bg=BG,
                fg=YELLOW,
                anchor="w",
                justify="left",
                wraplength=700,
                font=("Segoe UI", 8),
            ).pack(fill="x", pady=(0, 4))
        for kind in kinds:
            spec = files.get(kind) or {}
            current = resolve_filename(self.profile_key, kind, pcfg, profile)
            choices = [str(value) for value in (cache.get(kind) or [])]
            missing_current = any(
                str(item.get("kind")) == kind
                and same_model_file(item.get("filename"), current)
                for item in self.app.missing_models
            )
            if (
                current
                and self.app.models_checked
                and not self.app.models_error
                and missing_current
            ):
                # Missing files already get their own Locate/Download row.
                # Do not duplicate them in the profile-file selector.
                continue
            if current:
                family = model_family_key(current)
                choices = [
                    value for value in choices if model_family_key(value) == family
                ]
                if not any(same_model_file(value, current) for value in choices):
                    choices.insert(0, current)
            frame = tk.Frame(
                self.current_frame,
                bg=PANEL,
                padx=10,
                pady=8,
                highlightthickness=1,
                highlightbackground=BORDER,
            )
            frame.pack(fill="x", pady=(0, 6))
            tk.Label(
                frame,
                text=KIND_LABELS.get(kind, kind),
                bg=PANEL,
                fg=FG,
                anchor="w",
                font=("Segoe UI", 9, "bold"),
            ).pack(fill="x")
            row = tk.Frame(frame, bg=PANEL)
            row.pack(fill="x", pady=(3, 0))
            variable = tk.StringVar(value=current or (choices[0] if choices else ""))
            chooser = ttk.Combobox(
                row,
                textvariable=variable,
                values=choices,
                state="readonly",
                width=48,
            )
            chooser.pack(side="left", fill="x", expand=True)
            for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                chooser.bind(sequence, lambda _event: "break")
            self._button(
                row,
                tr("Appliquer"),
                lambda k=kind, v=variable: self._apply_current_file(k, v.get()),
                bg=PANEL_2,
            ).pack(side="left", padx=(6, 0))
            item = {
                "kind": kind,
                "label": KIND_LABELS.get(kind, kind),
                "filename": current,
                "folder": str(spec.get("folder", "") or ""),
                "note": str(spec.get("note", "") or ""),
                "options": [],
            }
            self._button(
                row,
                tr("Choisir un fichier…"),
                lambda i=item: self._locate(i),
                bg=PANEL_2,
            ).pack(side="left", padx=(4, 0))
            path_label = tk.Label(
                frame,
                text="",
                bg=PANEL,
                fg=MUTED,
                anchor="w",
                justify="left",
                wraplength=670,
                font=("Segoe UI", 7),
                cursor="hand2",
            )
            path_label.pack(fill="x", pady=(3, 0))

            def update_path(
                *_args: Any,
                k: str = kind,
                v: Any = variable,
                label: Any = path_label,
            ) -> None:
                path = resolve_model_path(
                    self.cfg,
                    self.profile_key,
                    k,
                    v.get(),
                    self.app._model_store_dir(),
                )
                if path is None:
                    label.config(text=tr("Chemin introuvable"), fg=YELLOW)
                    label._model_path = None
                else:
                    label.config(
                        text=str(path),
                        fg=MUTED if path.exists() else YELLOW,
                    )
                    label._model_path = path

            variable.trace_add("write", update_path)
            update_path()
            path_label.bind(
                "<Button-1>",
                lambda _event, label=path_label: self._open_model_path(label),
            )

    def _open_model_path(self, label: tk.Label) -> None:
        path = getattr(label, "_model_path", None)
        if path is None:
            return
        try:
            reveal_path(Path(path))
        except Exception as exc:  # noqa: BLE001 - show the OS error
            messagebox.showerror(tr("Ouverture impossible"), str(exc))

    def _apply_current_file(self, kind: str, filename: str) -> None:
        if self.busy or not filename:
            return
        profile = self.manifest["profiles"].get(self.profile_key, {})
        pcfg = self.cfg.get("profiles", {}).get(self.profile_key, {})
        current = resolve_filename(self.profile_key, kind, pcfg, profile)
        if same_model_file(filename, current):
            return
        set_selected_file(self.profile_key, kind, filename, custom=True)
        self.app._populate_quantizations()
        self.status.config(
            text=tr("Modèle sélectionné : {filename}", filename=filename),
            fg=GREEN,
        )
        self.app._check_models()
        self.refresh()

    def _is_pending_restart(self, item: dict[str, Any]) -> bool:
        kind = str(item.get("kind"))
        filename = item.get("filename")
        if any(
            pending_kind == kind and same_model_file(pending_file, filename)
            for pending_kind, pending_file in self._pending_restart
        ):
            return True
        # The file may have been downloaded before this manager (or the UI) was
        # reopened. If it exists in StableCraft's model store but ComfyUI does
        # not see it yet, it is waiting for a restart, not missing.
        if not filename:
            return False
        folder = FOLDER_FOR_KIND.get(kind)
        if not folder:
            return False
        path = self.app._model_store_dir() / folder / Path(str(filename)).name
        return path.exists()

    def _add_pending_row(self, item: dict[str, Any]) -> None:
        kind = str(item.get("kind", "?"))
        filename = str(item.get("filename", "?"))
        frame = tk.Frame(
            self.rows_frame,
            bg=PANEL,
            padx=10,
            pady=8,
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        frame.pack(fill="x", pady=(0, 6))
        tk.Label(
            frame,
            text=tr(
                "{label} · {filename} — téléchargé, redémarrage requis",
                label=KIND_LABELS.get(kind, kind),
                filename=filename,
            ),
            bg=PANEL,
            fg=YELLOW,
            anchor="w",
            justify="left",
            wraplength=680,
            font=("Segoe UI", 9, "bold"),
        ).pack(fill="x")
        tk.Label(
            frame,
            text=tr(
                "Redémarre ComfyUI pour que ce fichier devienne visible."
            ),
            bg=PANEL,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=680,
            font=("Segoe UI", 8),
        ).pack(fill="x", pady=(2, 0))
        if comfyui_manageable(self.cfg):
            self._button(
                frame,
                tr("Redémarrer ComfyUI"),
                self._restart_comfyui,
                bg=PANEL_2,
            ).pack(anchor="w", pady=(5, 0))
        self._rows.append(
            {
                "item": item,
                "frame": frame,
                "option_var": None,
                "option_by_label": {},
            }
        )

    def _add_missing_row(self, item: dict[str, Any]) -> None:
        kind = str(item.get("kind", "?"))
        filename = str(item.get("filename", "?"))
        options: list[dict[str, Any]] = list(item.get("options") or [])
        label = str(item.get("label", kind))
        title = f"{label} · {filename}"
        frame = tk.Frame(
            self.rows_frame,
            bg=PANEL,
            padx=10,
            pady=8,
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        frame.pack(fill="x", pady=(0, 6))
        top = tk.Frame(frame, bg=PANEL)
        top.pack(fill="x")
        tk.Label(
            top,
            text=title,
            bg=PANEL,
            fg=FG,
            anchor="w",
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left", fill="x", expand=True)
        if item.get("note"):
            tk.Label(
                frame,
                text=str(item["note"]),
                bg=PANEL,
                fg=MUTED,
                anchor="w",
                justify="left",
                wraplength=680,
                font=("Segoe UI", 8),
            ).pack(fill="x", pady=(2, 3))
        if kind != "node":
            tk.Label(
                frame,
                text=tr(
                    "Nom libre : choisis ton fichier même s'il ne porte pas "
                    "le nom attendu."
                ),
                bg=PANEL,
                fg=MUTED,
                anchor="w",
                justify="left",
                wraplength=680,
                font=("Segoe UI", 8),
            ).pack(fill="x", pady=(0, 3))

        option_var: tk.StringVar | None = None
        option_by_label: dict[str, dict[str, Any]] = {}
        size_label: tk.Label | None = None
        if options:
            labels: list[str] = []
            for option in options:
                label = str(option.get("label", option.get("filename", "?")))
                base_label = label
                index = 2
                while label in option_by_label:
                    label = f"{base_label} ({index})"
                    index += 1
                option_by_label[label] = option
                labels.append(label)
            option_var = tk.StringVar(value=labels[0])
            chooser = ttk.Combobox(
                frame,
                textvariable=option_var,
                values=labels,
                state="readonly",
                width=18,
            )
            chooser.pack(side="left", anchor="w", pady=(3, 0))
            # A wheel over the chooser must not silently change the file to download.
            for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                chooser.bind(sequence, lambda _event: "break")

            size_label = tk.Label(
                frame,
                text="",
                bg=PANEL,
                fg=MUTED,
                anchor="w",
                font=("Segoe UI", 8),
            )
            size_label.pack(side="left", padx=(8, 0), pady=(3, 0))

            def update_size(_event: object = None) -> None:
                option = option_by_label.get(option_var.get(), {})
                if size_label is not None:
                    size_label.config(text=human_size(option.get("size")))

            chooser.bind("<<ComboboxSelected>>", update_size)
            update_size()

        actions = tk.Frame(frame, bg=PANEL)
        actions.pack(side="right", padx=(8, 0), pady=(3, 0))
        if kind == "node":
            note = str(item.get("note", "")).lower()
            if filename in NODE_SOURCES:
                self._button(
                    actions,
                    tr("Installer"),
                    lambda i=item: self._install_generic_node(i),
                    bg=ACCENT,
                ).pack(side="left", padx=(5, 0))
                node_url = str(NODE_SOURCES[filename]["url"])
            elif filename == "TextEncodeMOSSImageEdit":
                node_url = "https://github.com/comfyanonymous/ComfyUI"
            elif "gguf" in filename.lower() or "gguf" in note:
                node_url = "https://github.com/city96/ComfyUI-GGUF"
            else:
                node_url = "https://github.com/lbouaraba/comfyui-krea2edit"
            self._button(
                actions,
                tr("Page GitHub"),
                lambda url=node_url: self._open_url(url),
                bg=PANEL_2,
            ).pack(side="left", padx=(5, 0))
        else:
            self._button(
                actions,
                tr("Localiser"),
                lambda i=item: self._locate(i),
                bg=PANEL_2,
            ).pack(side="left")
            if options:
                self._button(
                    actions,
                    tr("Télécharger"),
                    lambda i=item, v=option_var, m=option_by_label: self._download(i, v, m),
                    bg=ACCENT,
                ).pack(side="left", padx=(5, 0))
            else:
                tk.Label(
                    actions,
                    text=tr("Fichier local uniquement"),
                    bg=PANEL,
                    fg=MUTED,
                    font=("Segoe UI", 8),
                ).pack(side="left", padx=(5, 0))

        self._rows.append(
            {
                "item": item,
                "frame": frame,
                "option_var": option_var,
                "option_by_label": option_by_label,
            }
        )

    # ------------------------------------------------------------------
    # Locate / download
    # ------------------------------------------------------------------

    def _comfy_models_dir(self) -> Path | None:
        configured = str(self.cfg.get("comfyui", {}).get("models_dir", "") or "")
        if configured:
            path = Path(configured)
            if path.exists():
                return path
        app_dir = comfyui_app_dir(comfyui_root(self.cfg))
        if app_dir is not None:
            path = app_dir / "models"
            if path.exists():
                return path
        return None

    def _locate_initial_dir(self, kind: str) -> str | None:
        last = self._last_locate_dirs.get(kind)
        if last is not None and last.exists():
            return str(last)
        models = self._comfy_models_dir()
        if models is not None:
            return str(models)
        store = self.app._model_store_dir()
        for path in (store / FOLDER_FOR_KIND.get(kind, "unet"), store):
            if path.exists():
                return str(path)
        return None

    @staticmethod
    def _unique_destination(destination: Path, *, force: bool = False) -> Path:
        """Avoid a name collision when another visible file uses the same name."""
        if not force and not destination.exists():
            return destination
        stem, suffix = destination.stem, destination.suffix
        for index in range(2, 1000):
            candidate = destination.with_name(f"{stem} ({index}){suffix}")
            if not candidate.exists():
                return candidate
        return destination

    def _comfy_model_roots(self, kind: str) -> list[Path]:
        roots: list[Path] = []
        models = self._comfy_models_dir()
        if models is not None:
            for sub in MODEL_SUBDIRS.get(kind, ()):
                roots.append(models / sub)
        for root in _extra_model_roots(self.cfg, kind):
            if root not in roots:
                roots.append(root)
        return roots

    def _comfy_relative_name(self, source: Path, kind: str) -> str | None:
        for root in self._comfy_model_roots(kind):
            try:
                relative = source.resolve().relative_to(root.resolve())
                return str(relative)
            except (OSError, ValueError):
                continue
        return None

    def _is_in_comfy_model_folder(self, source: Path, kind: str) -> bool:
        return self._comfy_relative_name(source, kind) is not None

    def _first_comfy_path(self, kind: str, relative_name: str) -> Path | None:
        """Path ComfyUI would actually load for a relative model name."""
        for root in self._comfy_model_roots(kind):
            candidate = root / relative_name
            if candidate.is_file():
                return candidate
        return None

    def _under_comfy_models(self, source: Path) -> bool:
        models = self._comfy_models_dir()
        if models is None:
            return False
        try:
            source.resolve().relative_to(models.resolve())
            return True
        except (OSError, ValueError):
            return False

    def _locate(self, item: dict[str, Any]) -> None:
        if self.busy:
            return
        kind = str(item.get("kind", ""))
        patterns = MODEL_FILE_PATTERNS.get(kind, "*.*")
        initialdir = self._locate_initial_dir(kind)
        dialog_options: dict[str, Any] = {
            "parent": self,
            "title": tr("Localiser {label}", label=item.get("label", kind)),
            "filetypes": [
                (tr("Modèles"), patterns),
                (tr("Tous les fichiers"), "*.*"),
            ],
        }
        if initialdir:
            dialog_options["initialdir"] = initialdir
        selected = filedialog.askopenfilename(**dialog_options)
        if not selected:
            return
        source = Path(selected)
        if not source.is_file():
            messagebox.showerror(tr("Fichier introuvable"), str(source), parent=self)
            return
        self._last_locate_dirs[kind] = source.parent
        if (
            kind == "unet"
            and source.suffix.lower() == ".gguf"
            and self.profile_key == "qwen_image_21"
        ):
            architecture = gguf_architecture(source)
            if architecture is None:
                if not messagebox.askyesno(
                    tr("GGUF sans métadonnée"),
                    tr(
                        "Ce GGUF n'annonce pas general.architecture = qwen_image. "
                        "ComfyUI ne pourra probablement pas le charger pour Qwen "
                        "Image 2.1.\n\nLes GGUF Unsloth sont concernés : utilise la "
                        "version Abiray ou un safetensors officiel.\n\n"
                        "Continuer quand même ?"
                    ),
                    parent=self,
                ):
                    return
            elif architecture != "qwen_image":
                messagebox.showerror(
                    tr("GGUF incompatible"),
                    tr(
                        "Ce GGUF annonce l'architecture « {architecture} ». "
                        "Qwen Image 2.1 attend « qwen_image ». Choisis le bon fichier.",
                        architecture=architecture,
                    ),
                    parent=self,
                )
                return

        store = self.app._model_store_dir()
        visible: list[str] = []
        if self.app.comfy_ok:
            try:
                visible = self.app._visible_model_options(kind, source.name)
            except Exception:  # noqa: BLE001
                visible = []
        source_relative = self._comfy_relative_name(source, kind)
        duplicate_name_path: Path | None = None
        if source_relative is not None:
            first_path = self._first_comfy_path(kind, source_relative)
            if first_path is not None and first_path.resolve() == source.resolve():
                self._use_local_file(
                    source,
                    kind,
                    ensure_store=False,
                    selected_name=source_relative,
                    already_visible=bool(visible),
                )
                return
            # A different file with the same relative name wins ComfyUI's
            # search order.  Selecting the bare name would load that other file.
            duplicate_name_path = first_path
        else:
            same_visible: list[str] = []
            for option in visible:
                option_path = resolve_model_path(
                    self.cfg, self.app.profile_key, kind, option, store
                )
                if (
                    option_path is not None
                    and option_path.exists()
                    and option_path.resolve() == source.resolve()
                ):
                    same_visible.append(option)
            if same_visible:
                set_selected_file(
                    self.app.profile_key, kind, same_visible[0], custom=True
                )
                self._refresh_quantizations()
                self.status.config(
                    text=tr(
                        "{filename} est déjà visible par ComfyUI.",
                        filename=same_visible[0],
                    ),
                    fg=GREEN,
                )
                self.app._check_models()
                self.refresh()
                return
        # A file with the same name is visible but it is not the file the user
        # picked.  Keep going: copy/move the chosen file and give it a unique
        # name so ComfyUI cannot resolve back to the old duplicate.
        visible_conflict = bool(visible) or duplicate_name_path is not None

        if self._under_comfy_models(source) and not self._is_in_comfy_model_folder(
            source, kind
        ):
            folders = ", ".join(MODEL_SUBDIRS.get(kind, ()))
            messagebox.showwarning(
                tr("Dossier de modèle incorrect"),
                tr(
                    "Ce fichier est dans le dossier de ComfyUI, mais pas dans un "
                    "sous-dossier utilisable pour {kind}.\n\nDéplace-le dans : "
                    "{folders}\n\npuis relance Localiser.",
                    kind=KIND_LABELS.get(kind, kind),
                    folders=folders,
                ),
                parent=self,
            )
            return

        folder = str(item.get("folder") or FOLDER_FOR_KIND.get(kind, "unet"))
        destination = store / folder / source.name
        if visible_conflict:
            destination = self._unique_destination(destination, force=True)
        source_resolved = source.resolve()
        store_resolved = store.resolve()
        try:
            under_store = source_resolved.is_relative_to(store_resolved)
        except AttributeError:  # Python < 3.9
            under_store = str(source_resolved).startswith(str(store_resolved))

        if source_resolved == destination.resolve():
            self._use_local_file(destination, kind)
            return

        if under_store:
            if destination.exists():
                if destination.stat().st_size == source.stat().st_size:
                    remove_duplicate = messagebox.askyesno(
                        tr("Doublon détecté"),
                        tr(
                            "Le fichier est déjà rangé ici :\n{destination}\n\n"
                            "La copie déjà rangée va être utilisée. Supprimer le "
                            "doublon :\n{source} ?",
                            destination=destination,
                            source=source,
                        ),
                        parent=self,
                    )
                    if remove_duplicate:
                        try:
                            source.unlink()
                        except OSError as exc:
                            messagebox.showerror(
                                tr("Suppression impossible"), str(exc), parent=self
                            )
                    self._use_local_file(destination, kind)
                    return
                if not messagebox.askyesno(
                    tr("Remplacer le fichier ?"),
                    tr(
                        "{destination} existe déjà avec une autre taille.\n\n"
                        "Le remplacer par ce fichier (déplacement, pas copie) ?",
                        destination=destination,
                    ),
                    parent=self,
                ):
                    return
            elif not messagebox.askyesno(
                tr("Déplacer le modèle ?"),
                tr(
                    "Ce fichier est déjà dans le dossier des modèles mais pas dans "
                    "le sous-dossier attendu.\n\n"
                    "Le déplacer vers :\n{destination}\n\n"
                    "Aucune copie ne sera créée.",
                    destination=destination,
                ),
                parent=self,
            ):
                return
            self._run_task(
                tr("Déplacement de {filename}…", filename=source.name),
                lambda progress: self._move_and_select(
                    source, destination, kind, progress
                ),
            )
            return

        if self._is_in_comfy_model_folder(source, kind) and duplicate_name_path is None:
            # The file is already in a folder ComfyUI scans and wins its name
            # lookup: use it in place, never duplicate a multi-GB model.
            selected_name = self._comfy_relative_name(source, kind) or source.name
            self._use_local_file(
                source,
                kind,
                ensure_store=False,
                selected_name=selected_name,
                already_visible=bool(visible),
            )
            return

        if duplicate_name_path is not None:
            title = tr("Nom de fichier déjà utilisé")
            question = tr(
                "Un autre fichier avec le même nom serait chargé par ComfyUI :\n"
                "{existing}\n\nPour utiliser le fichier que tu viens de choisir, "
                "le copier sous un nom unique dans le stockage de StableCraft :\n"
                "{destination} ?",
                existing=duplicate_name_path,
                destination=destination,
            )
        else:
            title = tr("Copier le modèle ?")
            question = tr(
                "Ce fichier n'est dans aucun dossier de modèles connu de "
                "ComfyUI.\n\nLe copier dans le stockage de StableCraft :\n"
                "{destination}\n\nPuis ajouter ce stockage aux chemins "
                "ComfyUI ?",
                destination=destination,
            )
        if not messagebox.askyesno(title, question, parent=self):
            return
        self._run_task(
            tr("Copie de {filename}…", filename=source.name),
            lambda progress: self._copy_and_select(source, destination, kind, progress),
        )

    def _refresh_quantizations(self) -> None:
        try:
            self.app._populate_quantizations()
        except Exception:  # noqa: BLE001
            pass

    def _mark_pending_restart(self, kind: str, filename: str) -> None:
        self._pending_restart.add((kind, filename))
        self._needs_restart = True

    def _use_local_file(
        self,
        path: Path,
        kind: str,
        *,
        ensure_store: bool = True,
        selected_name: str | None = None,
        already_visible: bool = False,
    ) -> None:
        if ensure_store:
            changed, error = ensure_extra_model_paths(self.cfg)
            if error:
                messagebox.showerror(tr("Chemins ComfyUI"), error, parent=self)
                return
        name = selected_name or path.name
        set_selected_file(self.app.profile_key, kind, name, custom=True)
        if not already_visible:
            self._mark_pending_restart(kind, name)
        self._refresh_quantizations()
        if already_visible:
            self.status.config(
                text=tr(
                    "{filename} est déjà visible par ComfyUI.", filename=name
                ),
                fg=GREEN,
            )
        else:
            self.status.config(
                text=tr(
                    "{filename} est sélectionné. Redémarre ComfyUI pour qu'il le voie.",
                    filename=name,
                ),
                fg=GREEN,
            )
        self._update_restart_label()
        self.refresh()
        if not already_visible:
            self.after(200, self._maybe_restart_after_change)

    def _move_and_select(
        self,
        source: Path,
        destination: Path,
        kind: str,
        progress: Callable[[int, int], None],
    ) -> str:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            destination.unlink()
        shutil.move(str(source), str(destination))
        changed, error = ensure_extra_model_paths(self.cfg)
        if error:
            raise RuntimeError(error)
        set_selected_file(
            self.app.profile_key, kind, destination.name, custom=True
        )
        self._mark_pending_restart(kind, destination.name)
        self._refresh_quantizations()
        return tr("Déplacé : {filename}", filename=destination.name)

    def _copy_and_select(
        self,
        source: Path,
        destination: Path,
        kind: str,
        progress: Callable[[int, int], None],
    ) -> str:
        from models_tools import copy_file  # noqa: PLC0415

        copy_file(source, destination, progress=progress, cancel=self._cancel)
        changed, error = ensure_extra_model_paths(self.cfg)
        if error:
            raise RuntimeError(error)
        set_selected_file(
            self.app.profile_key, kind, destination.name, custom=True
        )
        self._mark_pending_restart(kind, destination.name)
        self._refresh_quantizations()
        return tr("Copié : {filename}", filename=destination.name)

    def _download(
        self,
        item: dict[str, Any],
        option_var: tk.StringVar | None,
        option_by_label: dict[str, dict[str, Any]],
    ) -> None:
        if self.busy or option_var is None:
            return
        if not bool(self.cfg.get("models", {}).get("allow_downloads", True)):
            messagebox.showinfo(
                tr("Téléchargements désactivés"),
                tr(
                    "Les téléchargements sont désactivés dans config.toml "
                    "([models] allow_downloads = false)."
                ),
                parent=self,
            )
            return
        option = option_by_label.get(option_var.get())
        if not option or not option.get("download_url"):
            messagebox.showerror(
                tr("Téléchargement indisponible"),
                tr("Aucune URL publique pour ce fichier."),
                parent=self,
            )
            return
        filename = str(option.get("filename", "?"))
        size = human_size(option.get("size"))
        if not messagebox.askyesno(
            tr("Télécharger le modèle ?"),
            tr(
                "Télécharger {filename} ({size}) ?\n\n"
                "Source : {url}\n\n"
                "Le téléchargement ne démarre qu'après cette confirmation.",
                filename=filename,
                size=size,
                url=str(option["download_url"]),
            ),
            parent=self,
        ):
            return

        from models_tools import download_file  # noqa: PLC0415

        store = self.app._model_store_dir()
        folder = str(item.get("folder") or FOLDER_FOR_KIND.get(str(item.get("kind")), "unet"))
        destination = store / folder / filename
        if destination.exists():
            expected = int(option.get("size") or 0)
            if expected and destination.stat().st_size == expected:
                if messagebox.askyesno(
                    tr("Fichier déjà présent"),
                    tr(
                        "{filename} est déjà présent dans le dossier. "
                        "L'utiliser sans le retélécharger ?",
                        filename=filename,
                    ),
                    parent=self,
                ):
                    set_selected_file(self.app.profile_key, str(item.get("kind")), filename)
                    self._mark_pending_restart(str(item.get("kind")), filename)
                    self._refresh_quantizations()
                    changed, error = ensure_extra_model_paths(self.cfg)
                    if error:
                        messagebox.showerror(tr("Chemins ComfyUI"), error, parent=self)
                        return
                    self.refresh()
                    return
            elif not messagebox.askyesno(
                tr("Remplacer le fichier ?"),
                tr("{filename} existe déjà. Le remplacer ?", filename=filename),
                parent=self,
            ):
                return

        def work(progress: Callable[[int, int], None]) -> str:
            download_file(
                str(option["download_url"]),
                destination,
                expected_sha256=(
                    str(option.get("sha256")) if option.get("sha256") else None
                ),
                progress=progress,
                cancel=self._cancel,
            )
            changed, error = ensure_extra_model_paths(self.cfg)
            if error:
                raise RuntimeError(error)
            set_selected_file(self.app.profile_key, str(item.get("kind")), filename)
            self._mark_pending_restart(str(item.get("kind")), filename)
            self._refresh_quantizations()
            return tr("Téléchargé : {filename}", filename=filename)

        self._run_task(tr("Téléchargement de {filename}…", filename=filename), work)

    # ------------------------------------------------------------------
    # Krea 2 node
    # ------------------------------------------------------------------

    def _check_node_async(self) -> None:
        latest = latest_krea_release()
        status = krea_node_status(self.cfg, latest)
        self.queue.put(("node_status", status, latest))

    def _install_generic_node(self, item: dict[str, Any]) -> None:
        if self.busy:
            return
        name = str(item.get("filename", ""))
        if name not in NODE_SOURCES:
            return
        if not messagebox.askyesno(
            tr("Installer {name} ?", name=name),
            tr(
                "Installer le nœud ComfyUI {name} depuis GitHub ?\n\n"
                "Ses dépendances Python seront installées dans "
                "l'environnement de ComfyUI, puis un redémarrage sera nécessaire.",
                name=name,
            ),
            parent=self,
        ):
            return

        def work(progress: Callable[[int, int], None]) -> str:
            install_custom_node(
                self.cfg, name, progress=progress, cancel=self._cancel
            )
            self._needs_restart = True
            return tr(
                "Nœud {name} installé. Redémarre ComfyUI.", name=name
            )

        self._run_task(
            tr("Installation de {name}…", name=name),
            work,
        )

    def _install_node(self) -> None:
        if self.busy:
            return
        latest = latest_krea_release()
        if not latest:
            messagebox.showerror(
                tr("Nœud Krea 2"),
                tr("Impossible de contacter GitHub pour trouver la dernière version."),
                parent=self,
            )
            return
        status = krea_node_status(self.cfg, latest)
        action = tr("Mettre à jour") if status.get("installed") else tr("Installer")
        if not messagebox.askyesno(
            tr("Nœud Krea 2"),
            tr(
                "{action} comfyui-krea2edit {version} ?\n\n"
                "Le nœud sera installé dans ComfyUI/custom_nodes, puis ComfyUI "
                "devra être redémarré.",
                action=action,
                version=latest.get("version", "?"),
            ),
            parent=self,
        ):
            return

        def work(progress: Callable[[int, int], None]) -> str:
            version = install_krea_node(
                self.cfg, latest, progress=progress, cancel=self._cancel
            )
            self._needs_restart = True
            return tr("Nœud Krea 2 v{version} installé.", version=version)

        self._run_task(tr("Installation du nœud Krea 2…"), work, refresh_node=True)

    def _open_url(self, url: str) -> None:
        import webbrowser  # noqa: PLC0415

        webbrowser.open(url)

    def _open_node_release(self, _event: object = None) -> None:
        url = ""
        if self.node_status:
            latest = self.node_status.get("latest")
            if latest:
                url = f"https://github.com/lbouaraba/comfyui-krea2edit/releases/tag/v{latest}"
        if url:
            import webbrowser

            webbrowser.open(url)

    def _update_node_ui(self) -> None:
        status = self.node_status
        if not status:
            self.node_label.config(text=tr("Nœud Krea 2 : vérification…"), fg=MUTED)
            self.node_button.config(state="disabled")
            return
        if status.get("needs_install"):
            text = tr("Nœud Krea 2 : absent. Version disponible : v{version}.")
            self.node_label.config(text=text.format(version=status.get("latest") or "?"), fg=RED)
            self.node_button.config(state="normal" if not self.busy else "disabled")
        elif status.get("needs_update"):
            self.node_label.config(
                text=tr(
                    "Nœud Krea 2 : v{installed} installé, v{latest} disponible.",
                    installed=status.get("installed"),
                    latest=status.get("latest"),
                ),
                fg=YELLOW,
            )
            self.node_button.config(state="normal" if not self.busy else "disabled")
        else:
            self.node_label.config(
                text=tr("Nœud Krea 2 : v{version} installé.", version=status.get("installed") or "?"),
                fg=GREEN,
            )
            self.node_button.config(state="disabled")
        self.node_link.config(
            text=tr("Page Releases") if status.get("needs_install") or status.get("needs_update") else ""
        )
        if comfyui_manageable(self.cfg):
            self.restart_button.config(
                text=tr("Démarrer ComfyUI")
                if not self.app.comfy_ok
                else tr("Redémarrer ComfyUI"),
                state="normal",
            )
        else:
            self.restart_button.config(text=tr("ComfyUI externe"), state="disabled")

    # ------------------------------------------------------------------
    # Restart / tasks
    # ------------------------------------------------------------------

    def _update_restart_label(self) -> None:
        if self._needs_restart:
            self.restart_label.config(
                text=tr(
                    "ComfyUI est géré en externe. Redémarre-le depuis Desktop "
                    "ou son propre lanceur pour voir les nouveaux fichiers ou nœuds."
                )
                if not comfyui_manageable(self.cfg)
                else tr(
                    "ComfyUI doit être redémarré pour voir les nouveaux fichiers ou nœuds."
                )
            )
        else:
            self.restart_label.config(text="")

    def _maybe_restart_after_change(self) -> None:
        if not self._needs_restart or self.busy or self._closing:
            return
        if not comfyui_manageable(self.cfg):
            self.status.config(
                text=tr(
                    "ComfyUI est géré en externe. Redémarre-le depuis Desktop "
                    "ou son propre lanceur."
                ),
                fg=YELLOW,
            )
            return
        question = (
            tr(
                "Les fichiers sont prêts. Redémarrer ComfyUI maintenant ? "
                "Une génération en cours sera interrompue."
            )
            if self.app.comfy_ok
            else tr("Les fichiers sont prêts. Démarrer ComfyUI maintenant ?")
        )
        if messagebox.askyesno(tr("ComfyUI"), question, parent=self):
            self._restart_comfyui(confirm=False)
        else:
            self.status.config(
                text=tr(
                    "Redémarre ComfyUI plus tard pour voir les nouveaux fichiers."
                ),
                fg=YELLOW,
            )

    def _restart_comfyui(self, confirm: bool = True) -> None:
        if self.busy:
            return
        if not comfyui_manageable(self.cfg):
            self.status.config(
                text=tr(
                    "ComfyUI est géré en externe. Redémarre-le depuis Desktop "
                    "ou son propre lanceur."
                ),
                fg=YELLOW,
            )
            return
        endpoint = str(self.cfg.get("comfyui", {}).get("endpoint", ""))
        host = (urllib.parse.urlparse(endpoint).hostname or "").lower()
        if host not in {"127.0.0.1", "localhost", "::1"}:
            messagebox.showerror(
                tr("ComfyUI"),
                tr(
                    "Le redémarrage automatique n'est disponible que pour un "
                    "ComfyUI local."
                ),
                parent=self,
            )
            return
        if confirm:
            text = (
                tr("Démarrer ComfyUI ?")
                if not self.app.comfy_ok
                else tr(
                    "Redémarrer ComfyUI ? Une génération en cours sera interrompue."
                )
            )
            if not messagebox.askyesno(tr("ComfyUI"), text, parent=self):
                return

        def work(progress: Callable[[int, int], None]) -> str:
            progress(0, 0)
            stop_comfyui(self.cfg)
            start_comfyui(self.cfg)
            if not wait_for_comfyui(self.cfg, 240):
                raise RuntimeError(tr("ComfyUI n'a pas redémarré dans les 4 minutes."))
            self._needs_restart = False
            return tr("ComfyUI est prêt.")

        self._run_task(tr("Redémarrage de ComfyUI…"), work, refresh_node=True)

    def _run_task(
        self,
        label: str,
        function: Callable[[Callable[[int, int], None]], str],
        *,
        refresh_node: bool = False,
    ) -> None:
        if self.busy:
            return
        self.busy = True
        self._cancel = DownloadToken()
        self._speed_marks = []
        self.cancel_button.config(state="normal")
        self.progress.config(mode="determinate", value=0, maximum=100)
        self.status.config(text=label, fg=YELLOW)
        for row in self._rows:
            for child in row["frame"].winfo_children():
                try:
                    child.configure(state="disabled")
                except tk.TclError:
                    pass
        self.node_button.config(state="disabled")
        self.restart_button.config(state="disabled")

        def progress(done: int, total: int) -> None:
            self.queue.put(("progress", done, total))

        def worker() -> None:
            try:
                message = function(progress)
            except DownloadCancelled:
                self.queue.put(("cancelled",))
            except Exception as exc:  # noqa: BLE001
                self.queue.put(("error", str(exc)))
            else:
                self.queue.put(("done", message, refresh_node))

        threading.Thread(target=worker, daemon=True).start()

    def _cancel_task(self) -> None:
        if not self.busy or self._cancel is None:
            return
        self._cancel.set()
        self.cancel_button.config(state="disabled")
        self.status.config(text=tr("Annulation…"), fg=YELLOW)

    def _poll(self) -> None:
        if self._closing:
            return
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                if kind == "progress":
                    done, total = int(item[1]), int(item[2])
                    if total > 0:
                        now = time.monotonic()
                        self._speed_marks.append((now, done))
                        while (
                            len(self._speed_marks) > 2
                            and now - self._speed_marks[0][0] > 3.0
                        ):
                            self._speed_marks.pop(0)
                        speed = 0.0
                        if len(self._speed_marks) >= 2:
                            first_t, first_done = self._speed_marks[0]
                            elapsed = now - first_t
                            if elapsed >= 0.5:
                                speed = max(0.0, (done - first_done) / elapsed)
                        self.progress.config(
                            maximum=total, value=min(done, total)
                        )
                        text = tr(
                            "{done} / {total}",
                            done=human_size(done),
                            total=human_size(total),
                        )
                        if speed > 0:
                            text += " · " + tr(
                                "{speed}/s", speed=human_size(int(speed))
                            )
                            text += " · " + tr(
                                "reste {time}",
                                time=_human_duration((total - done) / speed),
                            )
                        self.status.config(text=text, fg=YELLOW)
                    else:
                        self.progress.config(mode="indeterminate")
                        self.progress.start(15)
                elif kind == "cancelled":
                    self.busy = False
                    self._cancel = None
                    self.cancel_button.config(state="disabled")
                    self.progress.stop()
                    self.progress.config(mode="determinate", value=0)
                    self.status.config(
                        text=tr("Téléchargement annulé."), fg=MUTED
                    )
                    self.app._log(tr("Téléchargement annulé."))
                    self.refresh()
                elif kind == "done":
                    self.busy = False
                    self._cancel = None
                    self.cancel_button.config(state="disabled")
                    self.progress.stop()
                    self.progress.config(mode="determinate", value=0)
                    self.status.config(text=str(item[1]), fg=GREEN)
                    self.app._log(str(item[1]))
                    if item[2] and self._is_krea_profile():
                        threading.Thread(target=self._check_node_async, daemon=True).start()
                    self.app._check_models()
                    self.refresh()
                    if self._needs_restart:
                        self.after(200, self._maybe_restart_after_change)
                elif kind == "error":
                    self.busy = False
                    self._cancel = None
                    self.cancel_button.config(state="disabled")
                    self.progress.stop()
                    self.progress.config(mode="determinate", value=0)
                    self.status.config(text=str(item[1]), fg=RED)
                    self.app._log(f"Modèles : {item[1]}")
                    messagebox.showerror(tr("Erreur"), str(item[1]), parent=self)
                    self.refresh()
                elif kind == "node_status":
                    self.node_status = item[1]
                    self._update_node_ui()
        except queue.Empty:
            pass
        self.after(120, self._poll)

    def _open_store(self) -> None:
        path = self.app._model_store_dir()
        path.mkdir(parents=True, exist_ok=True)
        try:
            open_path(path)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(tr("Dossier des modèles"), str(exc), parent=self)

    def _on_close(self) -> None:
        self._closing = True
        if self._cancel is not None:
            # Closing the window stops a running transfer instead of leaving a
            # 12 GB download running in the background.
            self._cancel.set()
        try:
            self.destroy()
        except Exception:  # noqa: BLE001
            pass
