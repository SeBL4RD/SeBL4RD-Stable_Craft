"""Metadata / PNG Info viewer for StableCraft.

Left: a folder or a dropped image.  Centre: the image.  Below: the generation
data, split into a summary, one card per ComfyUI sampler (pass), every text
found in the graph, and the raw chunks.
"""

from __future__ import annotations

import os
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

from i18n import tr
from image_meta import (
    IMAGE_SUFFIXES,
    ImageMetadata,
    format_text,
    load_metadata,
    quick_list_info,
    summary_for,
)
from image_preview import make_preview_box
from platform_support import open_path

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
LAST_FOLDER_FILE = ROOT / "user" / "cache" / "metadata_last_folder.txt"


def _human_size(value: float) -> str:
    for unit in ("o", "Ko", "Mo", "Go"):
        if value < 1024 or unit == "Go":
            return f"{value:.0f} {unit}" if unit == "o" else f"{value:.1f} {unit}"
        value /= 1024
    return ""


def _mtime(path: Path) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(path.stat().st_mtime))
    except OSError:
        return ""


def _short_model(value: str) -> str:
    text = str(value or "").replace("/", "\\")
    if "\\" in text:
        text = text.rsplit("\\", 1)[-1]
    return text if len(text) <= 38 else text[:35].rstrip() + "…"


class MetadataWindow(tk.Toplevel):
    """Browse images and read their generation metadata."""

    def __init__(self, app: Any, initial_paths: list[str] | None = None) -> None:
        super().__init__(app)
        self.app = app
        self._photos: list[tk.PhotoImage] = []
        self._all_paths: list[Path] = []
        self._row_paths: dict[str, Path] = {}
        self._path_info: dict[Path, dict[str, str]] = {}
        self._path_row: dict[Path, str] = {}
        self._scan_token = 0
        self._scan_queue: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self._scan_busy = False
        self._selected: Path | None = None
        self._meta: ImageMetadata | None = None
        self._fit_mode = True
        self._image_full: tk.PhotoImage | None = None
        self._drop_queue: queue.Queue[str] = queue.Queue()
        self._drop_proc_ref: Any = None
        self._old_wndproc: Any = None
        self._drop_hwnd: int | None = None
        self._drop_enabled = False
        self._closing = False
        self._filter_after: str | None = None
        self._resize_after: str | None = None
        self._image_size = (0, 0)
        self._text_values: dict[str, str] = {}

        self.title(tr("StableCraft — Métadonnées"))
        self.geometry("1380x860+300+50")
        self.minsize(1040, 680)
        self.configure(bg=BG)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build()
        self.after(80, self._poll_scan)
        self.after(120, self._poll_drop)
        self.after(200, self._enable_windows_drop)

        if initial_paths:
            self._open_paths([Path(item) for item in initial_paths])
        else:
            folder = self._last_folder()
            if folder:
                self._load_folder(folder, recursive=False)
        self.after(250, self._focus_filter)

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------

    def _build(self) -> None:
        self._style()
        main = tk.Frame(self, bg=BG)
        main.pack(fill="both", expand=True)

        paned = tk.PanedWindow(
            main,
            orient="horizontal",
            bg=BG,
            sashwidth=6,
            sashrelief="flat",
            bd=0,
        )
        paned.pack(fill="both", expand=True, padx=10, pady=10)

        left = tk.Frame(paned, bg=BG, width=640)
        right = tk.Frame(paned, bg=BG)
        paned.add(left, minsize=420, width=640)
        paned.add(right, minsize=520)

        self._build_left(left)
        self._build_right(right)

    def _style(self) -> None:
        style = ttk.Style(self)
        style.configure(
            "Meta.Treeview",
            background=DARK,
            fieldbackground=DARK,
            foreground=FG,
            rowheight=24,
            borderwidth=0,
        )
        style.configure(
            "Meta.Treeview.Heading",
            background=PANEL_2,
            foreground=FG,
            borderwidth=0,
            padding=(4, 4),
        )
        style.map(
            "Meta.Treeview",
            background=[("selected", ACCENT)],
            foreground=[("selected", "white")],
        )
        style.configure("Meta.TNotebook", background=BG, borderwidth=0)
        style.configure(
            "Meta.TNotebook.Tab",
            background=PANEL,
            foreground=MUTED,
            padding=(12, 6),
            borderwidth=0,
        )
        style.map(
            "Meta.TNotebook.Tab",
            background=[("selected", PANEL_2)],
            foreground=[("selected", FG)],
        )

    def _build_left(self, parent: tk.Frame) -> None:
        title = tk.Frame(parent, bg=BG)
        title.pack(fill="x")
        tk.Label(
            title,
            text=tr("Métadonnées"),
            bg=BG,
            fg=FG,
            font=("Segoe UI", 16, "bold"),
            anchor="w",
        ).pack(side="left")
        tk.Label(
            title,
            text=tr("PNG Info · A1111 · Forge · ComfyUI"),
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 8),
            anchor="e",
        ).pack(side="right")

        folder_row = tk.Frame(parent, bg=BG)
        folder_row.pack(fill="x", pady=(8, 4))
        self.folder_var = tk.StringVar(value="")
        self.folder_entry = tk.Entry(
            folder_row,
            textvariable=self.folder_var,
            bg=PANEL,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            bd=0,
            font=("Segoe UI", 9),
        )
        self.folder_entry.pack(side="left", fill="x", expand=True, ipady=4)
        self.folder_entry.bind("<Return>", lambda _e: self._load_folder_entry())
        tk.Button(
            folder_row,
            text=tr("Parcourir"),
            command=self._browse_folder,
            bg=PANEL_2,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            bd=0,
            padx=10,
            pady=3,
            font=("Segoe UI", 8),
        ).pack(side="left", padx=(6, 0))
        tk.Button(
            folder_row,
            text=tr("Fichiers…"),
            command=self._browse_files,
            bg=PANEL_2,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            bd=0,
            padx=10,
            pady=3,
            font=("Segoe UI", 8),
        ).pack(side="left", padx=(6, 0))

        options = tk.Frame(parent, bg=BG)
        options.pack(fill="x", pady=(0, 6))
        self.recursive_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            options,
            text=tr("Sous-dossiers"),
            variable=self.recursive_var,
            command=self._reload_folder,
            bg=BG,
            fg=MUTED,
            selectcolor=PANEL_2,
            activebackground=BG,
            activeforeground=FG,
            font=("Segoe UI", 8),
        ).pack(side="left")
        tk.Label(
            options,
            text=tr("Glisse une image ou un dossier ici"),
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 8),
        ).pack(side="right")

        filter_row = tk.Frame(parent, bg=BG)
        filter_row.pack(fill="x", pady=(0, 4))
        tk.Label(
            filter_row,
            text=tr("Filtre"),
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 8),
        ).pack(side="left")
        self.filter_var = tk.StringVar()
        self.filter_entry = tk.Entry(
            filter_row,
            textvariable=self.filter_var,
            bg=PANEL,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            bd=0,
            font=("Segoe UI", 9),
        )
        self.filter_entry.pack(side="left", fill="x", expand=True, padx=(6, 0), ipady=3)
        self.filter_var.trace_add("write", self._filter_changed)

        tree_frame = tk.Frame(parent, bg=BG)
        tree_frame.pack(fill="both", expand=True)
        columns = ("model", "seed", "size")
        self.tree = ttk.Treeview(
            tree_frame,
            columns=columns,
            show="tree headings",
            style="Meta.Treeview",
            selectmode="browse",
        )
        self.tree.heading("#0", text=tr("Fichier"), anchor="w")
        self.tree.column("#0", width=280, minwidth=160, stretch=True)
        for key, label, width in (
            ("model", tr("Modèle"), 170),
            ("seed", tr("Seed"), 110),
            ("size", tr("Taille"), 90),
        ):
            self.tree.heading(key, text=label, anchor="w")
            self.tree.column(key, width=width, minwidth=60, stretch=False)
        tree_scroll = ttk.Scrollbar(
            tree_frame, orient="vertical", command=self.tree.yview
        )
        self.tree.configure(yscrollcommand=tree_scroll.set)
        tree_scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", lambda _e: self._open_selected())
        self.tree.bind("<Button-3>", self._tree_menu)
        self.tree.bind("<MouseWheel>", self._tree_wheel)

        self.left_status = tk.Label(
            parent,
            text="",
            bg=BG,
            fg=MUTED,
            anchor="w",
            font=("Segoe UI", 8),
        )
        self.left_status.pack(fill="x", pady=(4, 0))

    def _build_right(self, parent: tk.Frame) -> None:
        image_bar = tk.Frame(parent, bg=BG)
        image_bar.pack(fill="x")
        self.image_title = tk.Label(
            image_bar,
            text=tr("Aucune image"),
            bg=BG,
            fg=FG,
            anchor="w",
            font=("Segoe UI", 10, "bold"),
        )
        self.image_title.pack(side="left", fill="x", expand=True)
        for text, command in (
            (tr("Ajuster"), lambda: self._set_fit(True)),
            (tr("100 %"), lambda: self._set_fit(False)),
            (tr("Ouvrir"), self._open_selected),
            (tr("Dossier"), self._reveal_selected),
        ):
            tk.Button(
                image_bar,
                text=text,
                command=command,
                bg=PANEL_2,
                fg=FG,
                activebackground=BORDER,
                activeforeground=FG,
                relief="flat",
                bd=0,
                padx=9,
                pady=2,
                font=("Segoe UI", 8),
            ).pack(side="left", padx=(4, 0))

        image_frame = tk.Frame(parent, bg=DARK, height=340)
        image_frame.pack(fill="x", pady=(4, 6))
        image_frame.pack_propagate(False)
        self.image_canvas = tk.Canvas(
            image_frame,
            bg=DARK,
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        xscroll = ttk.Scrollbar(
            image_frame, orient="horizontal", command=self.image_canvas.xview
        )
        yscroll = ttk.Scrollbar(
            image_frame, orient="vertical", command=self.image_canvas.yview
        )
        self.image_canvas.configure(
            xscrollcommand=xscroll.set, yscrollcommand=yscroll.set
        )
        xscroll.pack(side="bottom", fill="x")
        yscroll.pack(side="right", fill="y")
        self.image_canvas.pack(side="left", fill="both", expand=True)
        self.image_canvas.bind("<Configure>", self._canvas_resized)

        self.notebook = ttk.Notebook(parent, style="Meta.TNotebook")
        self.notebook.pack(fill="both", expand=True)
        self.summary_tab = self._make_scroll_tab(tr("Résumé"))
        self.passes_tab = self._make_scroll_tab(tr("Passes"))
        self.texts_tab = self._build_texts_tab()
        self.raw_tab = self._build_raw_tab()
        self.notebook.add(self.summary_tab, text=tr("Résumé"))
        self.notebook.add(self.passes_tab, text=tr("Passes"))
        self.notebook.add(self.texts_tab, text=tr("Textes"))
        self.notebook.add(self.raw_tab, text=tr("Brut"))

        self.right_status = tk.Label(
            parent,
            text="",
            bg=BG,
            fg=MUTED,
            anchor="w",
            font=("Segoe UI", 8),
        )
        self.right_status.pack(fill="x", pady=(2, 0))
        self._show_empty_summary()

    def _make_scroll_tab(self, _title: str) -> tk.Frame:
        tab = tk.Frame(self.notebook, bg=BG)
        canvas = tk.Canvas(tab, bg=BG, highlightthickness=0)
        scroll = ttk.Scrollbar(tab, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(canvas, bg=BG)
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind(
            "<Configure>",
            lambda _e: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.bind(
            "<Configure>",
            lambda event: canvas.itemconfigure(window, width=event.width),
        )
        wheel = lambda event: canvas.yview_scroll(int(-event.delta / 120), "units")
        canvas.bind("<MouseWheel>", wheel)
        inner.bind("<MouseWheel>", wheel)
        tab._canvas = canvas  # type: ignore[attr-defined]
        tab._inner = inner  # type: ignore[attr-defined]
        return tab

    def _build_texts_tab(self) -> tk.Frame:
        tab = tk.Frame(self.notebook, bg=BG)
        top = tk.Frame(tab, bg=BG)
        top.pack(fill="both", expand=True)
        self.texts_tree = ttk.Treeview(
            top,
            columns=("preview",),
            show="tree headings",
            style="Meta.Treeview",
            selectmode="browse",
            height=6,
        )
        self.texts_tree.heading("#0", text=tr("Source"), anchor="w")
        self.texts_tree.heading("preview", text=tr("Texte"), anchor="w")
        self.texts_tree.column("#0", width=230, stretch=False)
        self.texts_tree.column("preview", width=500, stretch=True)
        texts_scroll = ttk.Scrollbar(
            top, orient="vertical", command=self.texts_tree.yview
        )
        self.texts_tree.configure(yscrollcommand=texts_scroll.set)
        texts_scroll.pack(side="right", fill="y")
        self.texts_tree.pack(side="left", fill="both", expand=True)
        self.texts_tree.bind("<<TreeviewSelect>>", self._on_text_select)
        self.texts_text = tk.Text(
            tab,
            height=7,
            bg=DARK,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            bd=0,
            wrap="word",
            font=("Consolas", 9),
        )
        self.texts_text.pack(fill="both", expand=False, pady=(4, 0))
        self.texts_text.configure(state="disabled")
        return tab

    def _build_raw_tab(self) -> tk.Frame:
        tab = tk.Frame(self.notebook, bg=BG)
        top = tk.Frame(tab, bg=BG)
        top.pack(fill="x")
        tk.Label(
            top,
            text=tr("Chunk"),
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 8),
        ).pack(side="left")
        self.chunk_var = tk.StringVar()
        self.chunk_combo = ttk.Combobox(
            top,
            textvariable=self.chunk_var,
            state="readonly",
            width=30,
        )
        self.chunk_combo.pack(side="left", padx=(6, 0))
        self.chunk_combo.bind("<<ComboboxSelected>>", self._on_chunk_select)
        tk.Button(
            top,
            text=tr("Copier le chunk"),
            command=self._copy_chunk,
            bg=PANEL_2,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            bd=0,
            padx=10,
            pady=2,
            font=("Segoe UI", 8),
        ).pack(side="left", padx=(6, 0))
        self.raw_text = tk.Text(
            tab,
            bg=DARK,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            bd=0,
            wrap="none",
            font=("Consolas", 9),
        )
        raw_scroll = ttk.Scrollbar(tab, orient="vertical", command=self.raw_text.yview)
        raw_scroll.pack(side="right", fill="y")
        self.raw_text.configure(yscrollcommand=raw_scroll.set)
        self.raw_text.pack(side="left", fill="both", expand=True)
        self.raw_text.configure(state="disabled")
        return tab

    # ------------------------------------------------------------------
    # Folder / files
    # ------------------------------------------------------------------

    def _last_folder(self) -> Path | None:
        try:
            value = LAST_FOLDER_FILE.read_text(encoding="utf-8").strip()
            if value and Path(value).is_dir():
                return Path(value)
        except OSError:
            pass
        cfg = getattr(self.app, "cfg", {}) or {}
        root = str((cfg.get("comfyui") or {}).get("root") or "")
        if root:
            for candidate in (Path(root) / "ComfyUI" / "output", Path(root) / "output"):
                if candidate.is_dir():
                    return candidate
        home = Path.home() / "Pictures"
        return home if home.is_dir() else ROOT

    def _remember_folder(self, folder: Path) -> None:
        try:
            LAST_FOLDER_FILE.parent.mkdir(parents=True, exist_ok=True)
            LAST_FOLDER_FILE.write_text(str(folder), encoding="utf-8")
        except OSError:
            pass

    def _browse_folder(self) -> None:
        initial = self.folder_var.get() or str(self._last_folder() or "")
        folder = filedialog.askdirectory(
            title=tr("Choisir un dossier d'images"),
            initialdir=initial,
        )
        if folder:
            self._load_folder(Path(folder), recursive=self.recursive_var.get())

    def _browse_files(self) -> None:
        initial = self.folder_var.get() or str(self._last_folder() or "")
        files = filedialog.askopenfilenames(
            title=tr("Choisir des images"),
            initialdir=initial,
            filetypes=[
                (tr("Images"), "*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff"),
                (tr("Tous les fichiers"), "*.*"),
            ],
        )
        if files:
            self._open_paths([Path(item) for item in files])

    def _load_folder_entry(self) -> None:
        value = self.folder_var.get().strip().strip('"')
        if value and Path(value).is_dir():
            self._load_folder(Path(value), recursive=self.recursive_var.get())

    def _reload_folder(self) -> None:
        value = self.folder_var.get().strip()
        if value and Path(value).is_dir():
            self._load_folder(Path(value), recursive=self.recursive_var.get())

    def _load_folder(self, folder: Path, *, recursive: bool) -> None:
        folder = Path(folder).expanduser()
        if not folder.is_dir():
            messagebox.showerror(tr("Dossier introuvable"), str(folder))
            return
        self.folder_var.set(str(folder))
        self._remember_folder(folder)
        self._scan_token += 1
        token = self._scan_token
        self._scan_busy = True
        self._selected = None
        self._meta = None
        self._show_empty_summary()
        self._all_paths = []
        self._row_paths.clear()
        self._path_info.clear()
        self._path_row.clear()
        self.tree.delete(*self.tree.get_children())
        self.left_status.configure(text=tr("Analyse du dossier…"))
        thread = threading.Thread(
            target=self._scan_worker, args=(token, folder, recursive), daemon=True
        )
        thread.start()

    def _scan_worker(self, token: int, folder: Path, recursive: bool) -> None:
        paths: list[Path] = []
        try:
            iterator = folder.rglob("*") if recursive else folder.iterdir()
            for entry in iterator:
                if token != self._scan_token:
                    return
                try:
                    if entry.is_file() and entry.suffix.lower() in IMAGE_SUFFIXES:
                        paths.append(entry)
                except OSError:
                    continue
        except OSError as exc:
            self._scan_queue.put(("error", token, str(exc)))
            return
        paths.sort(key=lambda item: _safe_mtime(item), reverse=True)
        self._scan_queue.put(("files", token, paths))
        total = len(paths)
        work: queue.Queue[tuple[int, Path]] = queue.Queue()
        for index, path in enumerate(paths, 1):
            work.put((index, path))

        def info_worker() -> None:
            while token == self._scan_token:
                try:
                    index, path = work.get_nowait()
                except queue.Empty:
                    return
                try:
                    info = quick_list_info(path)
                except Exception:  # noqa: BLE001
                    info = {}
                self._scan_queue.put(("info", token, path, info, index, total))

        workers = [
            threading.Thread(target=info_worker, daemon=True) for _ in range(4)
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        if token == self._scan_token:
            self._scan_queue.put(("done", token, total))

    def _poll_scan(self) -> None:
        if self._closing:
            return
        rebuild = False
        auto_select = False
        for _ in range(120):
            try:
                item = self._scan_queue.get_nowait()
            except queue.Empty:
                break
            kind = item[0]
            token = int(item[1])
            if token != self._scan_token:
                continue
            if kind == "error":
                self.left_status.configure(text=tr("Erreur : {error}", error=item[2]))
            elif kind == "files":
                self._all_paths = list(item[2])
                self._fill_tree()
                rebuild = True
                auto_select = True
                self.left_status.configure(
                    text=tr("{count} image(s) — analyse des métadonnées…", count=len(self._all_paths))
                )
            elif kind == "info":
                path = Path(item[2])
                info = item[3] if isinstance(item[3], dict) else {}
                self._path_info[path] = info
                row = self._path_row.get(path)
                if row:
                    self.tree.set(row, "model", _short_model(info.get("model", "")))
                    self.tree.set(row, "seed", info.get("seed", ""))
                    self.tree.set(row, "size", info.get("size", ""))
                if int(item[4]) % 250 == 0:
                    self.left_status.configure(
                        text=tr(
                            "{done}/{total} analysées…",
                            done=item[4],
                            total=item[5],
                        )
                    )
            elif kind == "done":
                self._scan_busy = False
                rebuild = True
                auto_select = True
                self.left_status.configure(
                    text=tr("{count} image(s) dans {folder}", count=item[2], folder=self.folder_var.get())
                )
        if rebuild:
            self._apply_filter()
        if auto_select and self._selected is None:
            children = self.tree.get_children()
            if children:
                self.tree.selection_set(children[0])
                self.tree.see(children[0])
        self.after(80, self._poll_scan)

    def _fill_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self._row_paths.clear()
        self._path_row.clear()
        query = self.filter_var.get().strip().lower()
        for path in self._all_paths:
            if query and query not in path.name.lower():
                continue
            iid = self.tree.insert(
                "",
                "end",
                text=path.name,
                values=("", "", ""),
            )
            self._row_paths[iid] = path
            self._path_row[path] = iid
            info = self._path_info.get(path)
            if info:
                self.tree.set(iid, "model", _short_model(info.get("model", "")))
                self.tree.set(iid, "seed", info.get("seed", ""))
                self.tree.set(iid, "size", info.get("size", ""))

    def _filter_changed(self, *_args: Any) -> None:
        if self._filter_after is not None:
            try:
                self.after_cancel(self._filter_after)
            except Exception:  # noqa: BLE001
                pass
        self._filter_after = self.after(180, self._apply_filter)

    def _apply_filter(self) -> None:
        self._filter_after = None
        if self._closing:
            return
        query = self.filter_var.get().strip().lower()
        selected = self._selected
        self.tree.delete(*self.tree.get_children())
        self._row_paths.clear()
        self._path_row.clear()
        for path in self._all_paths:
            info = self._path_info.get(path, {})
            haystack = f"{path.name} {info.get('model', '')} {info.get('seed', '')}".lower()
            if query and query not in haystack:
                continue
            iid = self.tree.insert(
                "",
                "end",
                text=path.name,
                values=(
                    _short_model(info.get("model", "")),
                    info.get("seed", ""),
                    info.get("size", ""),
                ),
            )
            self._row_paths[iid] = path
            self._path_row[path] = iid
        if selected and selected in self._path_row:
            iid = self._path_row[selected]
            self.tree.selection_set(iid)
            self.tree.see(iid)

    def _open_paths(self, paths: list[Path]) -> None:
        paths = [Path(item) for item in paths if Path(item).exists()]
        if not paths:
            return
        folders = [item for item in paths if item.is_dir()]
        files = [item for item in paths if item.is_file() and item.suffix.lower() in IMAGE_SUFFIXES]
        if folders:
            self._load_folder(folders[0], recursive=False)
            return
        if not files:
            return
        self._scan_token += 1
        self._scan_busy = False
        self._all_paths = files
        self._path_info.clear()
        for path in files[:200]:
            try:
                self._path_info[path] = quick_list_info(path)
            except Exception:  # noqa: BLE001
                pass
        self._fill_tree()
        folder = files[0].parent
        self.folder_var.set(str(folder))
        self._remember_folder(folder)
        self.left_status.configure(text=tr("{count} image(s)", count=len(files)))
        iid = self._path_row.get(files[0])
        if iid:
            self.tree.selection_set(iid)
            self.tree.see(iid)
            self._load_selected(files[0])

    # ------------------------------------------------------------------
    # Selection / display
    # ------------------------------------------------------------------

    def _on_select(self, _event: Any = None) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        path = self._row_paths.get(selection[0])
        if path and not (path == self._selected and self._meta is not None):
            self._load_selected(path)

    def _load_selected(self, path: Path) -> None:
        if self._closing:
            return
        self._selected = path
        try:
            size_text = _human_size(path.stat().st_size)
        except OSError:
            size_text = ""
        self.image_title.configure(text=f"{path.name}  ·  {size_text}")
        python, error = self._comfy_python()
        if self._fit_mode:
            canvas_w = self.image_canvas.winfo_width()
            canvas_h = self.image_canvas.winfo_height()
            draw_w = max(240, canvas_w - 20) if canvas_w > 1 else 1200
            draw_h = max(160, canvas_h - 20) if canvas_h > 1 else 700
            preview, width, height, preview_error = make_preview_box(
                python, path, draw_w, draw_h, allow_upscale=True
            )
        else:
            preview, width, height, preview_error = make_preview_box(
                python, path, 2400, 2400, allow_upscale=False
            )
        self._image_size = (width, height)
        if preview is None:
            self._show_image_error(preview_error or error or tr("Aperçu indisponible."))
        else:
            self._display_image(preview)
        try:
            meta = load_metadata(path)
        except Exception as exc:  # noqa: BLE001
            self.right_status.configure(text=tr("Erreur de lecture : {error}", error=exc))
            self._show_empty_summary()
            return
        self._meta = meta
        self._render_meta(meta)

    def _comfy_python(self) -> tuple[str | None, str | None]:
        getter = getattr(self.app, "_comfy_python", None)
        if callable(getter):
            try:
                return getter()
            except Exception:  # noqa: BLE001
                return None, None
        return None, None

    def _display_image(self, preview: Path) -> None:
        try:
            photo = tk.PhotoImage(file=str(preview))
        except Exception as exc:  # noqa: BLE001
            self._show_image_error(tr("Aperçu impossible : {error}", error=exc))
            return
        self._image_full = photo
        self._photos = [photo]
        self._set_fit(self._fit_mode, redraw=True)

    def _show_image_error(self, message: str) -> None:
        self._image_full = None
        self.image_canvas.delete("all")
        self.image_canvas.create_text(
            20,
            20,
            text=message,
            fill=MUTED,
            anchor="nw",
            width=max(200, self.image_canvas.winfo_width() - 40),
            font=("Segoe UI", 9),
        )
        self.image_canvas.configure(scrollregion=(0, 0, 0, 0))

    def _set_fit(self, fit: bool, *, redraw: bool = False) -> None:
        self._fit_mode = fit
        if redraw or self._image_full is not None:
            self._redraw_image()

    def _redraw_image(self) -> None:
        if self._closing:
            return
        photo = self._image_full
        if photo is None:
            return
        self.image_canvas.delete("all")
        width = max(1, self.image_canvas.winfo_width())
        height = max(1, self.image_canvas.winfo_height())
        if self._fit_mode:
            factor = max(
                1,
                (photo.width() + width - 1) // width,
                (photo.height() + height - 1) // height,
            )
            shown = photo.subsample(factor, factor) if factor > 1 else photo
        else:
            shown = photo
        self._photos = [photo, shown]
        x = max(0, (width - shown.width()) // 2)
        y = max(0, (height - shown.height()) // 2)
        self.image_canvas.create_image(x, y, anchor="nw", image=shown)
        self.image_canvas.configure(
            scrollregion=(0, 0, max(width, shown.width()), max(height, shown.height()))
        )

    def _canvas_resized(self, _event: Any) -> None:
        if self._resize_after is not None:
            try:
                self.after_cancel(self._resize_after)
            except Exception:  # noqa: BLE001
                pass
        self._resize_after = self.after(120, self._redraw_image)

    def _focus_filter(self) -> None:
        try:
            self.filter_entry.focus_set()
        except Exception:  # noqa: BLE001
            pass

    def _open_selected(self) -> None:
        if self._selected:
            try:
                open_path(self._selected)
            except Exception:  # noqa: BLE001
                pass

    def _reveal_selected(self) -> None:
        path = self._selected or (Path(self.folder_var.get()) if self.folder_var.get() else None)
        if not path:
            return
        try:
            if os.name == "nt" and path.is_file():
                os.system(f'explorer /select,"{path}"')
            else:
                open_path(path if path.is_dir() else path.parent)
        except Exception:  # noqa: BLE001
            pass

    def _tree_menu(self, event: Any) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        self.tree.selection_set(iid)
        path = self._row_paths.get(iid)
        menu = tk.Menu(self, tearoff=0, bg=PANEL, fg=FG, activebackground=ACCENT)
        menu.add_command(label=tr("Ouvrir"), command=self._open_selected)
        menu.add_command(label=tr("Voir dans le dossier"), command=self._reveal_selected)
        menu.add_command(
            label=tr("Copier le chemin"),
            command=lambda: self._copy(str(path) if path else ""),
        )
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _tree_wheel(self, event: Any) -> str:
        self.tree.yview_scroll(int(-event.delta / 120), "units")
        return "break"

    # ------------------------------------------------------------------
    # Metadata rendering
    # ------------------------------------------------------------------

    def _clear_frame(self, frame: tk.Frame) -> None:
        for child in frame.winfo_children():
            child.destroy()

    def _show_empty_summary(self) -> None:
        inner = self.summary_tab._inner  # type: ignore[attr-defined]
        self._clear_frame(inner)
        tk.Label(
            inner,
            text=tr("Sélectionne une image pour afficher ses métadonnées."),
            bg=BG,
            fg=MUTED,
            anchor="w",
            font=("Segoe UI", 10),
        ).pack(fill="x", padx=10, pady=12)
        self._meta = None
        self.image_title.configure(text=tr("Aucune image"))
        self.right_status.configure(text="")

    def _render_meta(self, meta: ImageMetadata) -> None:
        summary = summary_for(meta)
        inner = self.summary_tab._inner  # type: ignore[attr-defined]
        self._clear_frame(inner)

        header = tk.Frame(inner, bg=PANEL, padx=10, pady=8)
        header.pack(fill="x", pady=(0, 8))
        tk.Label(
            header,
            text=meta.path.name,
            bg=PANEL,
            fg=FG,
            anchor="w",
            font=("Segoe UI", 11, "bold"),
        ).pack(fill="x")
        tk.Label(
            header,
            text=(
                f"{meta.tool} · {meta.width}×{meta.height} · "
                + tr("Passe(s) : {count}", count=len(meta.passes))
            ),
            bg=PANEL,
            fg=ACCENT,
            anchor="w",
            font=("Segoe UI", 8, "bold"),
        ).pack(fill="x")

        grid = tk.Frame(inner, bg=BG)
        grid.pack(fill="x")
        row = 0
        for key, value in summary.items():
            if key in ("Prompt", "Negative"):
                continue
            if value in (None, ""):
                continue
            tk.Label(
                grid,
                text=tr(f"{key}"),
                bg=BG,
                fg=MUTED,
                anchor="nw",
                width=17,
                font=("Segoe UI", 9),
            ).grid(row=row, column=0, sticky="nw", pady=2)
            tk.Label(
                grid,
                text=str(value),
                bg=BG,
                fg=FG,
                anchor="w",
                justify="left",
                wraplength=780,
                font=("Segoe UI", 9),
            ).grid(row=row, column=1, sticky="w", pady=2)
            row += 1

        for key, text in (("Prompt", summary.get("Prompt", "")), ("Negative", summary.get("Negative", ""))):
            if not text:
                continue
            self._text_block(inner, key, str(text), copy=True, height=5)

        buttons = tk.Frame(inner, bg=BG)
        buttons.pack(fill="x", pady=(8, 0))
        for label, value in (
            (tr("Copier le prompt"), str(summary.get("Prompt", ""))),
            (tr("Copier le négatif"), str(summary.get("Negative", ""))),
            (tr("Copier le rapport"), format_text(meta)),
        ):
            tk.Button(
                buttons,
                text=label,
                command=lambda v=value: self._copy(v),
                bg=PANEL_2,
                fg=FG,
                activebackground=BORDER,
                activeforeground=FG,
                relief="flat",
                bd=0,
                padx=10,
                pady=3,
                font=("Segoe UI", 8),
            ).pack(side="left", padx=(0, 6))

        if meta.errors:
            tk.Label(
                inner,
                text="\n".join(meta.errors),
                bg=BG,
                fg="#e0a0a0",
                anchor="w",
                justify="left",
                wraplength=820,
                font=("Segoe UI", 8),
            ).pack(fill="x", pady=(8, 0))

        self._render_passes(meta)
        self._render_texts(meta)
        self._render_raw(meta)
        self.right_status.configure(
            text=tr(
                "{passes} passe(s) · {texts} texte(s) · {chunks} chunk(s)",
                passes=len(meta.passes),
                texts=len(meta.all_texts),
                chunks=len(meta.chunks),
            )
        )

    def _text_block(
        self,
        parent: tk.Frame,
        title: str,
        value: str,
        *,
        copy: bool = False,
        height: int = 4,
    ) -> None:
        head = tk.Frame(parent, bg=BG)
        head.pack(fill="x", pady=(8, 2))
        tk.Label(
            head,
            text=title,
            bg=BG,
            fg=FG,
            anchor="w",
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left")
        if copy:
            tk.Button(
                head,
                text=tr("Copier"),
                command=lambda: self._copy(value),
                bg=PANEL_2,
                fg=MUTED,
                activebackground=BORDER,
                activeforeground=FG,
                relief="flat",
                bd=0,
                padx=8,
                pady=1,
                font=("Segoe UI", 7),
            ).pack(side="right")
        text = tk.Text(
            parent,
            height=height,
            bg=DARK,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            bd=0,
            wrap="word",
            font=("Consolas", 9),
        )
        text.insert("1.0", value)
        text.configure(state="disabled")
        text.pack(fill="x")

    def _render_passes(self, meta: ImageMetadata) -> None:
        inner = self.passes_tab._inner  # type: ignore[attr-defined]
        self._clear_frame(inner)
        if not meta.passes:
            tk.Label(
                inner,
                text=tr(
                    "Aucun sampler ComfyUI détecté. Regarde l'onglet Textes et Brut."
                ),
                bg=BG,
                fg=MUTED,
                anchor="w",
                font=("Segoe UI", 9),
            ).pack(fill="x", padx=10, pady=12)
            return
        for pass_ in meta.passes:
            card = tk.Frame(inner, bg=PANEL, padx=10, pady=8)
            card.pack(fill="x", pady=(0, 8))
            head = tk.Frame(card, bg=PANEL)
            head.pack(fill="x")
            tk.Label(
                head,
                text=pass_.label,
                bg=PANEL,
                fg=FG,
                anchor="w",
                font=("Segoe UI", 10, "bold"),
            ).pack(side="left", fill="x", expand=True)
            tk.Button(
                head,
                text=tr("Copier"),
                command=lambda p=pass_: self._copy(self._pass_text(p)),
                bg=PANEL_2,
                fg=MUTED,
                activebackground=BORDER,
                activeforeground=FG,
                relief="flat",
                bd=0,
                padx=8,
                pady=1,
                font=("Segoe UI", 7),
            ).pack(side="right")
            if pass_.notes:
                tk.Label(
                    card,
                    text=pass_.notes,
                    bg=PANEL,
                    fg="#e0b080",
                    anchor="w",
                    justify="left",
                    wraplength=820,
                    font=("Segoe UI", 8),
                ).pack(fill="x")
            settings = pass_.settings
            bits = []
            for key, label in (
                ("seed", "Seed"),
                ("noise_seed", "Seed"),
                ("steps", "Steps"),
                ("cfg", "CFG"),
                ("sampler_name", "Sampler"),
                ("scheduler", "Scheduler"),
                ("denoise", "Denoise"),
                ("width", "W"),
                ("height", "H"),
            ):
                value = settings.get(key)
                if value not in (None, ""):
                    bits.append(f"{label}={value}")
            if bits:
                tk.Label(
                    card,
                    text=" · ".join(bits),
                    bg=PANEL,
                    fg=ACCENT,
                    anchor="w",
                    font=("Segoe UI", 8, "bold"),
                ).pack(fill="x", pady=(3, 0))
            model_bits = []
            if pass_.model:
                model_bits.append(f"{tr('Modèle')} : {pass_.model}")
            if pass_.vae:
                model_bits.append(f"VAE : {pass_.vae}")
            if pass_.text_encoder:
                model_bits.append(f"TE : {pass_.text_encoder}")
            if pass_.loras:
                model_bits.append(tr("LoRA") + " : " + ", ".join(pass_.loras))
            if pass_.outputs:
                model_bits.append(tr("Sortie") + " : " + ", ".join(pass_.outputs))
            if model_bits:
                tk.Label(
                    card,
                    text="\n".join(model_bits),
                    bg=PANEL,
                    fg=MUTED,
                    anchor="w",
                    justify="left",
                    wraplength=820,
                    font=("Segoe UI", 8),
                ).pack(fill="x", pady=(2, 0))
            if pass_.prompt:
                self._text_block(card, tr("Prompt"), pass_.prompt, height=3)
            if pass_.negative:
                self._text_block(card, tr("Negative"), pass_.negative, height=2)
            if pass_.prompt_parts:
                tk.Label(
                    card,
                    text=tr("Sources : {sources}", sources=", ".join(label for _text, label in pass_.prompt_parts)),
                    bg=PANEL,
                    fg=MUTED,
                    anchor="w",
                    justify="left",
                    wraplength=820,
                    font=("Segoe UI", 7),
                ).pack(fill="x", pady=(2, 0))

    def _render_texts(self, meta: ImageMetadata) -> None:
        self.texts_tree.delete(*self.texts_tree.get_children())
        self._text_values: dict[str, str] = {}
        for index, (label, value, _node) in enumerate(meta.all_texts):
            iid = self.texts_tree.insert(
                "",
                "end",
                text=label,
                values=(value.replace("\n", " ")[:160],),
            )
            self._text_values[iid] = value
        if meta.all_texts:
            first = self.texts_tree.get_children()[0]
            self.texts_tree.selection_set(first)
            self._show_text_value(self._text_values.get(first, ""))
        else:
            self._show_text_value("")

    def _on_text_select(self, _event: Any = None) -> None:
        selection = self.texts_tree.selection()
        if selection:
            self._show_text_value(self._text_values.get(selection[0], ""))

    def _show_text_value(self, value: str) -> None:
        self.texts_text.configure(state="normal")
        self.texts_text.delete("1.0", "end")
        self.texts_text.insert("1.0", value)
        self.texts_text.configure(state="disabled")

    def _render_raw(self, meta: ImageMetadata) -> None:
        keys = list(meta.chunks.keys())
        self.chunk_combo.configure(values=keys)
        if keys:
            self.chunk_var.set(keys[0])
            self._show_chunk(meta, keys[0])
        else:
            self.chunk_var.set("")
            self._show_chunk(meta, "")

    def _on_chunk_select(self, _event: Any = None) -> None:
        if self._meta is not None:
            self._show_chunk(self._meta, self.chunk_var.get())

    def _show_chunk(self, meta: ImageMetadata, key: str) -> None:
        value = meta.chunks.get(key, "")
        if key in ("prompt", "workflow") and value:
            try:
                import json

                value = json.dumps(json.loads(value), indent=2, ensure_ascii=False)
            except Exception:  # noqa: BLE001
                pass
        self.raw_text.configure(state="normal")
        self.raw_text.delete("1.0", "end")
        self.raw_text.insert("1.0", value[:2_000_000])
        self.raw_text.configure(state="disabled")

    def _copy_chunk(self) -> None:
        if self._meta is None:
            return
        self._copy(self._meta.chunks.get(self.chunk_var.get(), ""))

    def _pass_text(self, pass_: Any) -> str:
        lines = [pass_.label]
        if pass_.settings:
            lines.append(
                ", ".join(f"{key}={value}" for key, value in pass_.settings.items())
            )
        if pass_.model:
            lines.append(f"Model: {pass_.model}")
        if pass_.vae:
            lines.append(f"VAE: {pass_.vae}")
        if pass_.loras:
            lines.append("LoRA: " + ", ".join(pass_.loras))
        if pass_.prompt:
            lines.append("")
            lines.append(pass_.prompt)
        if pass_.negative:
            lines.append(f"Negative prompt: {pass_.negative}")
        return "\n".join(lines)

    def _copy(self, value: str) -> None:
        if not value:
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(value)
        except tk.TclError:
            pass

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
        if paths:
            self._open_paths(paths)
        self.after(120, self._poll_drop)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def set_app_busy(self, _running: bool) -> None:
        # Reading metadata does not need ComfyUI, so keep the window usable
        # while StableCraft generates.
        return

    def _on_close(self) -> None:
        self._closing = True
        self._scan_token += 1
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
        callback = getattr(self.app, "_on_metadata_closed", None)
        if callable(callback):
            try:
                callback(self)
            except Exception:  # noqa: BLE001
                pass
        self.destroy()


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0
