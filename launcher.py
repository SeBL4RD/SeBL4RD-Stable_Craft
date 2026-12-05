"""StableCraft one-click launcher.

Windows: double-click StableCraft.bat. Linux: ./StableCraft.sh. This script:

1. reads config.toml;
2. checks the required paths (PhotoCraft, ComfyUI, Python UI);
3. starts ComfyUI if its port is closed;
4. starts PhotoCraft with the control channel if port 7990 is closed;
5. starts the Tkinter UI.

Missing models are not blocking: the UI reports them and Generate opens the
model manager (Locate / Download).
"""

from __future__ import annotations

import ctypes
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import tomllib
import urllib.parse
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.toml"
USER_DIR = ROOT / "user"
MODELS_DIR = ROOT / "models"
LOG_DIR = USER_DIR / "logs"
LOG_PATH = LOG_DIR / "launcher.log"
UI_LOG_PATH = LOG_DIR / "ui.log"
LEGACY_SESSIONS = ROOT / ".runtime" / "automation" / "stablecraft" / "sessions"
LAUNCH_SCRIPT = "StableCraft.bat" if os.name == "nt" else "./StableCraft.sh"

sys.path.insert(0, str(ROOT / "prototypes"))
from platform_support import (  # noqa: E402
    comfyui_app_dir,
    comfyui_launcher,
    comfyui_manageable,
    comfyui_main,
    comfyui_python,
    desktop_builds,
    start_comfyui_process,
)

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
CREATE_NEW_CONSOLE = 0x00000010 if os.name == "nt" else 0


def log(message: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {message}"
    print(line)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def show_error(title: str, message: str) -> None:
    log(f"ERREUR: {title} — {message}")
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(title, message)
        root.destroy()
    except Exception:  # noqa: BLE001
        if os.name == "nt":
            try:
                ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
                return
            except Exception:  # noqa: BLE001
                pass
        print(f"{title}\n{message}")


def set_windows_console_icon() -> None:
    """Use the StableCraft logo for the visible launcher console."""
    if os.name != "nt":
        return
    try:
        icon = ROOT / "installer" / "logo_full.ico"
        if not icon.exists():
            icon = ROOT / "demo" / "logo_full.ico"
        if not icon.exists():
            return
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        console = kernel32.GetConsoleWindow()
        if not console:
            return
        for size, kind in ((16, 0), (32, 1)):
            handle = user32.LoadImageW(0, str(icon), 1, size, size, 0x10)
            if handle:
                user32.SendMessageW(console, 0x80, kind, handle)
    except Exception:  # noqa: BLE001 - icon polish must never block startup
        pass


def port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_port(host: str, port: int, timeout: float, label: str) -> bool:
    deadline = time.time() + timeout
    last = 0
    while time.time() < deadline:
        if port_open(host, port):
            return True
        now = int(time.time())
        if now - last >= 5:
            print(f"  ... attente de {label} ({int(deadline - time.time())}s)")
            last = now
        time.sleep(1)
    return port_open(host, port)


def as_path(value: str, base: Path = ROOT) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (base / path)


def load_config() -> dict[str, Any] | None:
    if not CONFIG_PATH.exists():
        show_error(
            "StableCraft — config.toml manquant",
            f"Fichier introuvable :\n{CONFIG_PATH}\n\n"
            "Copie config.example.toml en config.toml, ou lance installer\\install.ps1.",
        )
        return None
    try:
        with CONFIG_PATH.open("rb") as f:
            return tomllib.load(f)
    except Exception as exc:  # noqa: BLE001
        show_error(
            "StableCraft — config.toml invalide",
            f"{CONFIG_PATH}\n\n{exc}\n\nCorrige le fichier ou repart de config.example.toml.",
        )
        return None


def _photocraft_from_desktop_files() -> Path | None:
    """Resolve PhotoCraft from installed .desktop launchers."""
    home = Path.home()
    roots = (
        Path("/usr/share/applications"),
        Path("/usr/local/share/applications"),
        Path("/var/lib/snapd/desktop/applications"),
        Path("/var/lib/flatpak/exports/share/applications"),
        home / ".local" / "share" / "applications",
        home / ".local" / "share" / "flatpak" / "exports" / "share" / "applications",
    )
    for root in roots:
        if not root.exists():
            continue
        for desktop in sorted(root.glob("photocraft*.desktop")):
            try:
                lines = desktop.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                if not line.startswith("Exec="):
                    continue
                try:
                    parts = shlex.split(line[5:].strip())
                except ValueError:
                    continue
                if parts and parts[0] == "env":
                    parts = parts[1:]
                    while parts and "=" in parts[0]:
                        parts = parts[1:]
                if not parts:
                    continue
                candidate = parts[0]
                if Path(candidate).name in {
                    "flatpak",
                    "snap",
                    "sh",
                    "bash",
                    "env",
                    "gtk-launch",
                }:
                    continue
                if Path(candidate).is_absolute() and Path(candidate).exists():
                    return Path(candidate)
                found = shutil.which(candidate)
                if found:
                    return Path(found)
    return None


def find_photocraft(cfg: dict[str, Any]) -> tuple[Path | None, str | None]:
    configured = str(cfg.get("photocraft", {}).get("executable", "") or "")
    if configured:
        path = as_path(configured)
        if path.exists():
            return path, None
        return None, f"[photocraft] executable introuvable :\n{path}"

    if os.name != "nt":
        found = shutil.which("photocraft")
        if found:
            return Path(found), None
        home = Path.home()
        candidates = [
            # Debian .deb, Fedora/RHEL .rpm, Arch package and tarball.
            Path("/usr/bin/photocraft"),
            Path("/usr/local/bin/photocraft"),
            # Snap.
            Path("/snap/bin/photocraft"),
            # Flatpak (system and user).
            Path("/var/lib/flatpak/exports/bin/ai.storyteller.photocraft"),
            home
            / ".local"
            / "share"
            / "flatpak"
            / "exports"
            / "bin"
            / "ai.storyteller.photocraft",
            # Local tarball / manual install.
            home / ".local" / "bin" / "photocraft",
            home / "bin" / "photocraft",
            Path("/opt/photocraft/photocraft"),
            Path("/opt/photocraft/bin/photocraft"),
            Path("/usr/lib/photocraft/photocraft"),
        ]
        for candidate in candidates:
            if candidate.exists():
                return candidate, None
        desktop = _photocraft_from_desktop_files()
        if desktop is not None:
            return desktop, None
        for pattern in (
            "photocraft-*-linux-*.AppImage",
            "PhotoCraft*.AppImage",
            "photocraft*.AppImage",
        ):
            for base in (
                home / "Applications",
                home / "Downloads",
                home / "Desktop",
                home / "bin",
                home / ".local" / "bin",
                home,
            ):
                if not base.exists():
                    continue
                for found_path in base.glob(pattern):
                    if found_path.is_file():
                        return found_path, None
        return None, (
            "PhotoCraft introuvable.\n\n"
            "Installe le paquet Linux (AppImage, .deb, .rpm ou paquet Arch), "
            "puis renseigne [photocraft] executable dans config.toml, par exemple :\n"
            "executable = \"/usr/bin/photocraft\""
        )

    candidates = [
        Path("D:/Programmes/photocraft-0.14.0-windows-x64-portable/photocraft.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/PhotoCraft/photocraft.exe",
        Path("C:/Program Files/PhotoCraft/photocraft.exe"),
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate, None

    bases = [
        Path("D:/Programmes"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs",
        Path("C:/Program Files"),
    ]
    for base in bases:
        if not base.exists():
            continue
        for pattern in ("photocraft*/photocraft.exe", "PhotoCraft/photocraft.exe", "photocraft.exe"):
            for found in base.glob(pattern):
                if found.exists():
                    return found, None
    return None, (
        "PhotoCraft introuvable.\n\n"
        "Renseigne [photocraft] executable dans config.toml, par exemple :\n"
        "executable = \"D:/Programmes/photocraft-0.14.0-windows-x64-portable/photocraft.exe\""
    )


def find_comfyui(cfg: dict[str, Any]) -> tuple[Path | None, Path | None, Path | None, str | None]:
    section = cfg.get("comfyui", {})
    root_value = str(section.get("root", "") or "")
    start_value = str(section.get("start_command", "") or "")
    python_value = str(section.get("python", "") or "")

    root: Path | None = None
    invalid: list[str] = []
    if root_value:
        root = as_path(root_value)
        if not root.exists():
            invalid.append(f"root introuvable : {root}")
            root = None

    start = as_path(start_value) if start_value else None
    if start is not None and not start.exists():
        invalid.append(f"start_command introuvable : {start}")
        start = None
    python = as_path(python_value) if python_value else comfyui_python(root, "")
    if python_value and (python is None or not python.exists()):
        invalid.append(f"python introuvable : {python_value}")
        python = None

    if os.name == "nt":
        if start is None and root is not None:
            start = comfyui_launcher(root)
        if root is None and start is None:
            candidates = [
                Path("F:/ComfyUI_windows_portable"),
                Path("C:/ComfyUI_windows_portable"),
                Path("D:/ComfyUI_windows_portable"),
                Path("E:/ComfyUI_windows_portable"),
            ]
            for drive in ("F:/", "C:/", "D:/", "E:/"):
                base = Path(drive)
                if base.exists():
                    candidates.extend(p for p in base.glob("ComfyUI*") if p.is_dir())
            for candidate in candidates:
                if not candidate.exists():
                    continue
                candidate_start = comfyui_launcher(candidate)
                candidate_python = candidate / "python_embeded/python.exe"
                if candidate_start is not None and candidate_python.exists():
                    root = candidate
                    start = candidate_start
                    python = candidate_python
                    break
        if root is None or python is None:
            for build in desktop_builds():
                if root is None:
                    root = build["root"]
                    python = python or build["python"]
                    break
                if comfyui_app_dir(root) == build["app"]:
                    python = python or build["python"]
                    break
        if (root is None or python is None) and invalid:
            return None, None, None, (
                "Chemins ComfyUI invalides dans config.toml :\n\n"
                + "\n".join(invalid)
                + "\n\nCorrige config.toml ou relance InstallStableCraft.bat."
            )
        return start, python, root, None

    # Linux: no python_embeded and no run_nvidia_gpu.bat.
    if root is None:
        home = Path.home()
        candidates = [
            home / "ComfyUI",
            home / "comfyui",
            home / "ComfyUI-Installs",
            Path("/opt/ComfyUI"),
            Path("/usr/local/ComfyUI"),
        ]
        for candidate in candidates:
            if not candidate.exists():
                continue
            if comfyui_main(candidate) is not None:
                root = candidate
                break
            if candidate.name == "ComfyUI-Installs":
                for child in sorted(candidate.iterdir()):
                    if child.is_dir() and comfyui_main(child) is not None:
                        root = child
                        break
            if root is not None:
                break
    if python is None and root is not None:
        python = comfyui_python(root, "")
    if root is not None:
        app_dir = comfyui_app_dir(root)
        for candidate in (
            root / "start.sh",
            root / "start_comfyui.sh",
            app_dir / "start.sh" if app_dir is not None else None,
        ):
            if candidate is not None and candidate.exists():
                start = candidate
                break
    if (root is None or python is None) and invalid:
        return None, None, None, (
            "Chemins ComfyUI invalides dans config.toml :\n\n"
            + "\n".join(invalid)
            + "\n\nCorrige config.toml ou relance install.sh."
        )
    return start, python, root, None


def comfyui_launch_command(start_command: Path, cfg: dict[str, Any]) -> Path:
    """Return a ComfyUI batch with StableCraft's port and browser options.

    ComfyUI's `--windows-standalone-build` forces `--auto-launch`; only
    `--disable-auto-launch` cancels it. The user's launcher batch does not
    forward arguments, so make a temporary copy with the flags added.

    The port always comes from [comfyui] endpoint: an existing `--port` in the
    batch is rewritten in the copy, never trusted as-is. ComfyUI has no
    environment variable for it, and a batch hardcoding another port would
    silently bind somewhere the app is not watching.
    """
    if os.name != "nt":
        return start_command

    section = cfg.get("comfyui", {})
    disable_browser = bool(section.get("disable_browser", True))
    endpoint = str(section.get("endpoint", "http://127.0.0.1:8188"))
    parsed = urllib.parse.urlparse(endpoint)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8188
    is_local = host in {"127.0.0.1", "localhost", "::1"}

    if start_command.suffix.lower() not in {".bat", ".cmd"}:
        return start_command
    try:
        text = start_command.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return start_command

    lines = text.splitlines(keepends=True)
    changed = False
    for index, line in enumerate(lines):
        lowered = line.lower()
        if "main.py" not in lowered or lowered.lstrip().startswith(("rem ", "::")):
            continue
        newline = ""
        content = line
        if content.endswith("\r\n"):
            content, newline = content[:-2], "\r\n"
        elif content.endswith("\n") or content.endswith("\r"):
            content, newline = content[:-1], content[-1]

        additions: list[str] = []
        if disable_browser and "disable-auto-launch" not in lowered:
            additions.append("--disable-auto-launch")
        if is_local:
            port_match = re.search(
                r"--port(?:=|\s+)(\d+)", content, re.IGNORECASE
            )
            if port_match is None:
                additions.append(f"--port {port}")
            elif int(port_match.group(1)) != port:
                current = int(port_match.group(1))
                # config.toml wins: the batch is copied anyway, so the port is
                # rewritten instead of only reported in the log.
                content = (
                    content[: port_match.start()]
                    + f"--port {port}"
                    + content[port_match.end() :]
                )
                changed = True
                log(
                    f"ComfyUI : port {current} du lanceur remplacé par {port} "
                    f"([comfyui] endpoint)."
                )
        extra = section.get("extra_args", [])
        if isinstance(extra, str):
            extra_args = shlex.split(extra)
        elif isinstance(extra, (list, tuple)):
            extra_args = [str(value) for value in extra]
        else:
            extra_args = []
        if extra_args:
            # Windows ignored [comfyui] extra_args until 2026-11: the launch
            # wrapper only added the port. Append them to the main.py line.
            additions.append(subprocess.list2cmdline(extra_args))
            log("ComfyUI : arguments supplémentaires : " + " ".join(extra_args))
        if additions:
            lines[index] = f"{content} {' '.join(additions)}{newline}"
            changed = True
    if not changed:
        return start_command

    # Keep %~dp0-relative launchers beside the original; the common ComfyUI
    # batch uses paths relative to its working directory, so user/runtime is safe.
    if "%~dp0" in text:
        wrapper = start_command.with_name(
            f"{start_command.stem}.stablecraft{start_command.suffix}"
        )
    else:
        runtime = USER_DIR / "runtime"
        runtime.mkdir(parents=True, exist_ok=True)
        wrapper = runtime / f"comfyui-stablecraft{start_command.suffix}"
    try:
        wrapper.write_text("".join(lines), encoding="utf-8")
    except OSError:
        return start_command
    return wrapper


def find_ui_python(cfg: dict[str, Any]) -> tuple[Path | None, Path | None, str | None]:
    configured = str(cfg.get("app", {}).get("python_ui", "") or "")
    if configured:
        base_python = as_path(configured)
    elif os.name != "nt" and (ROOT / ".venv" / "bin" / "python").exists():
        base_python = ROOT / ".venv" / "bin" / "python"
    else:
        base_python = Path(sys.executable)
    if not base_python.exists():
        return None, None, f"Python UI introuvable :\n{base_python}"
    check_code = (
        "import sys, tkinter; "
        "raise SystemExit(0 if sys.version_info >= (3, 11) else 2)"
    )
    try:
        check = subprocess.run(
            [str(base_python), "-c", check_code],
            capture_output=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        if check.returncode != 0:
            if os.name == "nt":
                if "python_embeded" in str(base_python).casefold():
                    detail = (
                        "Le Python embarqué de ComfyUI n'a pas Tkinter et ne "
                        "doit pas être modifié.\n\n"
                        "Installe Python 3.11+ depuis python.org (coche "
                        "« tcl/tk and IDLE » et « Add python.exe to PATH »), "
                        "puis relance StableCraft."
                    )
                else:
                    detail = (
                        "Tkinter est absent ou Python est trop ancien "
                        f"({base_python}).\n\n"
                        "Installe Python 3.11+ depuis python.org (coche "
                        "tcl/tk et pip)."
                    )
            else:
                detail = (
                    f"Python 3.11+ avec Tkinter est requis ({base_python}).\n\n"
                    "Debian/Ubuntu : sudo apt install python3 python3-tk python3-venv\n"
                    "Fedora/RHEL   : sudo dnf install python3 python3-tkinter\n"
                    "Arch          : sudo pacman -S python tk"
                )
            return None, None, detail
    except Exception as exc:  # noqa: BLE001
        return None, None, f"Impossible de tester {base_python} :\n{exc}"
    if os.name == "nt":
        pythonw = base_python.with_name("pythonw.exe")
        return base_python, (pythonw if pythonw.exists() else base_python), None
    return base_python, base_python, None


def migrate_legacy_sessions(target: Path, log_prefix: str = "") -> int:
    """Copy old .runtime sessions into the configured sessions folder."""
    if not LEGACY_SESSIONS.exists():
        return 0
    target.mkdir(parents=True, exist_ok=True)
    copied = 0
    for source in LEGACY_SESSIONS.iterdir():
        if not source.is_dir() or not (source / "session.json").exists():
            continue
        destination = target / source.name
        if destination.exists():
            continue
        try:
            shutil.copytree(source, destination)
            copied += 1
        except OSError as exc:
            log(f"{log_prefix}Migration de {source.name} impossible : {exc}")
    if copied:
        log(f"{log_prefix}{copied} session(s) migrée(s) vers {target}")
    return copied


def is_stablecraft_recent(path: object) -> bool:
    normalized = str(path).replace("\\", "/")
    if normalized.startswith("sessions/"):
        return (
            "/generations/" in normalized
            or normalized.endswith(("/mask.png", "/base.png", "/after.png"))
        )
    return "/sessions/" in normalized and "/generations/" in normalized


def clean_photocraft_recent(host: str, port: int, token_path: Path) -> None:
    """Remove StableCraft's temporary result/mask files from Open Recent."""
    try:
        sys.path.insert(0, str(ROOT / "prototypes"))
        from control_client import ControlClient, read_token
    except Exception:  # noqa: BLE001
        return
    client = None
    try:
        client = ControlClient(host, port, read_token(token_path), timeout=10.0)
        recent = client.execute("prefs.get", {"path": "fileHandling.recentFiles"})
        if not isinstance(recent, list):
            return
        kept = [entry for entry in recent if not is_stablecraft_recent(entry)]
        if len(kept) != len(recent):
            client.execute(
                "prefs.set",
                {"path": "fileHandling.recentFiles", "value": kept},
            )
            log(f"{len(recent) - len(kept)} entrée(s) StableCraft retirée(s) des fichiers récents.")
    except Exception as exc:  # noqa: BLE001
        log(f"Nettoyage des fichiers récents ignoré : {exc}")
    finally:
        if client is not None:
            client.close_socket()


def photocraft_running_without_control(port: int) -> bool:
    if os.name != "nt":
        return False
    if port_open("127.0.0.1", port):
        return False
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq photocraft.exe"],
            capture_output=True,
            text=True,
            encoding="oem",
            errors="replace",
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        return "photocraft.exe" in result.stdout.lower()
    except Exception:  # noqa: BLE001
        return False


def configured_sessions_dir(cfg: dict[str, Any]) -> Path:
    configured = str(cfg.get("app", {}).get("sessions_dir", "") or "")
    return as_path(configured) if configured else USER_DIR / "sessions"


def configured_models_dir(cfg: dict[str, Any]) -> Path:
    configured = str(cfg.get("models", {}).get("store_dir", "") or "")
    return as_path(configured) if configured else MODELS_DIR


def migrate_control_port(cfg: dict[str, Any]) -> None:
    """Move old configs away from 7878, often in a Windows excluded range."""
    section = cfg.setdefault("photocraft", {})
    try:
        port = int(section.get("control_port", 7990))
    except (TypeError, ValueError):
        port = 7990
    if port != 7878:
        return
    section["control_port"] = 7990
    try:
        text = CONFIG_PATH.read_text(encoding="utf-8")
        updated = re.sub(
            r"(?m)^(\s*control_port\s*=\s*)7878\s*$",
            r"\g<1>7990",
            text,
            count=1,
        )
        if updated != text:
            CONFIG_PATH.write_text(updated, encoding="utf-8")
    except OSError:
        pass
    log("control_port migré de 7878 vers 7990 (plage de ports exclue par Windows).")


def _toml_path(value: Path | str) -> str:
    return str(value).replace("\\", "/")


def _same_config_path(value: object, path: Path | None) -> bool:
    text = str(value or "").strip()
    if not text:
        return path is None
    try:
        return Path(text) == path
    except (OSError, ValueError):
        return False


def write_comfyui_config(
    path: Path,
    *,
    root: Path | None,
    python: Path | None,
    start: Path | None,
    manage: bool,
) -> bool:
    """Update the [comfyui] paths in config.toml, keeping every comment."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    replacements = {
        "root": f'root = "{_toml_path(root or "")}"',
        "python": f'python = "{_toml_path(python or "")}"',
        "start_command": f'start_command = "{_toml_path(start or "")}"',
        "manage": f'manage = {"true" if manage else "false"}',
    }
    updated = text
    for key, line in replacements.items():
        pattern = rf"(?m)^\s*{re.escape(key)}\s*=.*$"
        if re.search(pattern, updated):
            updated = re.sub(pattern, lambda _m, line=line: line, updated, count=1)
        else:
            updated = re.sub(
                r"(?m)^\[comfyui\]\s*$",
                f"[comfyui]\n{line}",
                updated,
                count=1,
            )
    if updated == text:
        return False
    try:
        path.write_text(updated, encoding="utf-8")
    except OSError:
        return False
    return True


def heal_comfyui_config(
    cfg: dict[str, Any],
    start: Path | None,
    python: Path | None,
    root: Path | None,
    *,
    path: Path | None = None,
) -> None:
    """Persist detected ComfyUI paths so upgraded installs keep working.

    Portable installs are rewritten explicitly; a Desktop/venv install gets
    ``manage = false`` and an empty ``start_command`` because Desktop owns the
    process.  Existing values are kept when they already match.
    """
    if os.name != "nt" or root is None or python is None:
        return
    section = cfg.setdefault("comfyui", {})
    manage = bool(section.get("manage", True))
    if start is None:
        manage = False
    if (
        _same_config_path(section.get("root"), root)
        and _same_config_path(section.get("python"), python)
        and _same_config_path(section.get("start_command"), start)
        and bool(section.get("manage", True)) == manage
    ):
        return
    if not write_comfyui_config(
        path or CONFIG_PATH,
        root=root,
        python=python,
        start=start,
        manage=manage,
    ):
        return
    section["root"] = str(root)
    section["python"] = str(python)
    section["start_command"] = str(start or "")
    section["manage"] = manage
    mode = "portable" if start is not None else "externe (Desktop/venv)"
    log(f"config.toml mis à jour : ComfyUI {mode} -> {root}")


def main() -> int:
    set_windows_console_icon()
    USER_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log("=== StableCraft launcher ===")

    cfg = load_config()
    if cfg is None:
        return 1
    migrate_control_port(cfg)

    sessions = configured_sessions_dir(cfg)
    sessions.mkdir(parents=True, exist_ok=True)
    configured_models_dir(cfg).mkdir(parents=True, exist_ok=True)
    migrate_legacy_sessions(sessions)

    errors: list[str] = []

    photocraft, error = find_photocraft(cfg)
    if error:
        errors.append(error)

    start_command, comfy_python, comfy_root, error = find_comfyui(cfg)
    if error:
        errors.append(error)
    else:
        heal_comfyui_config(cfg, start_command, comfy_python, comfy_root)

    _ui_python, ui_pythonw, error = find_ui_python(cfg)
    if error:
        errors.append(error)

    if errors or photocraft is None or ui_pythonw is None:
        show_error(
            "StableCraft — chemins manquants",
            "StableCraft ne peut pas démarrer :\n\n" + "\n\n".join(errors) +
            f"\n\nCorrige config.toml puis relance {LAUNCH_SCRIPT}.",
        )
        return 1

    if os.name == "nt" and comfy_python is None:
        show_error(
            "StableCraft — Python ComfyUI introuvable",
            "Le bridge Windows utilise le Python de ComfyUI.\n\n"
            "Renseigne [comfyui] python dans config.toml, par exemple :\n"
            "portable : python = \"F:/ComfyUI_windows_portable/python_embeded/python.exe\"\n"
            "Desktop  : python = \"C:/Users/vous/AppData/Local/Comfy-Desktop/"
            "ComfyUI-Installs/ComfyUI/ComfyUI/.venv/Scripts/python.exe\"",
        )
        return 1

    endpoint = str(cfg.get("comfyui", {}).get("endpoint", "http://127.0.0.1:8188"))
    parsed = urllib.parse.urlparse(endpoint)
    comfy_host = parsed.hostname or "127.0.0.1"
    comfy_port = parsed.port or 8188
    is_local = comfy_host in {"127.0.0.1", "localhost", "::1"}

    if not port_open(comfy_host, comfy_port):
        if not is_local:
            show_error(
                "StableCraft — ComfyUI injoignable",
                f"Le ComfyUI distant {endpoint} ne répond pas.\n\n"
                "Démarre-le ou corrige [comfyui] endpoint dans config.toml.",
            )
            return 1
        if not comfyui_manageable(cfg):
            show_error(
                "StableCraft — ComfyUI injoignable",
                f"ComfyUI ne répond pas sur {endpoint}.\n\n"
                "[comfyui] manage = false : StableCraft ne le démarre pas lui-même.\n"
                "Démarre Comfy Desktop (ou ton installation ComfyUI), puis relance "
                f"{LAUNCH_SCRIPT}.",
            )
            return 1
        if os.name == "nt":
            if start_command is None or not start_command.exists():
                if comfy_root is not None and comfyui_app_dir(comfy_root) is not None:
                    detail = (
                        "ComfyUI semble être une installation Desktop ou un venv, "
                        "sans lanceur portable.\n\n"
                        "Mets [comfyui] manage = false, démarre Comfy Desktop "
                        f"(ou ton instance ComfyUI), puis relance {LAUNCH_SCRIPT}."
                    )
                else:
                    detail = (
                        "Aucun lanceur ComfyUI valide trouvé.\n\n"
                        "Renseigne [comfyui] root et [comfyui] start_command "
                        "dans config.toml."
                    )
                show_error("StableCraft — ComfyUI introuvable", detail)
                return 1
            launch_command = comfyui_launch_command(start_command, cfg)
            if launch_command != start_command:
                log("ComfyUI sera lancé sans ouverture du navigateur.")
            log(f"ComfyUI n'écoute pas sur {comfy_host}:{comfy_port}; démarrage…")
            try:
                subprocess.Popen(
                    ["cmd", "/c", str(launch_command)],
                    cwd=str(start_command.parent),
                    creationflags=CREATE_NEW_CONSOLE,
                )
            except Exception as exc:  # noqa: BLE001
                show_error("StableCraft — ComfyUI", f"Impossible de lancer ComfyUI :\n{exc}")
                return 1
        else:
            log(f"ComfyUI n'écoute pas sur {comfy_host}:{comfy_port}; démarrage…")
            try:
                start_comfyui_process(
                    cfg,
                    comfy_python,
                    comfy_root,
                    start_command,
                    log_path=LOG_DIR / "comfyui.log",
                )
            except Exception as exc:  # noqa: BLE001
                show_error(
                    "StableCraft — ComfyUI",
                    f"Impossible de lancer ComfyUI :\n{exc}",
                )
                return 1
        if not wait_port(comfy_host, comfy_port, 240, "ComfyUI"):
            show_error(
                "StableCraft — ComfyUI",
                "ComfyUI n'a pas démarré dans les 4 minutes.\n\n"
                f"Lance-le manuellement, puis relance {LAUNCH_SCRIPT}.\n"
                f"Détails : {LOG_PATH}",
            )
            return 1
    else:
        log("ComfyUI est déjà lancé.")

    photocraft_cfg = cfg.get("photocraft", {})
    host = str(photocraft_cfg.get("control_host", "127.0.0.1"))
    port = int(photocraft_cfg.get("control_port", 7990))
    token = as_path(
        str(photocraft_cfg.get("control_token_file", "") or str(USER_DIR / "control.token"))
    )
    automation = as_path(
        str(photocraft_cfg.get("automation_root", "") or str(USER_DIR))
    )

    if port_open(host, port) and not token.exists():
        show_error(
            "StableCraft — PhotoCraft à redémarrer",
            "PhotoCraft tourne déjà, mais avec une ancienne configuration "
            "(le fichier de contrôle n'est plus au même endroit).\n\n"
            f"Ferme complètement PhotoCraft, puis relance {LAUNCH_SCRIPT}.\n\n"
            f"Fichier attendu :\n{token}",
        )
        return 1

    if not port_open(host, port):
        if photocraft_running_without_control(port):
            show_error(
                "StableCraft — PhotoCraft déjà ouvert",
                "PhotoCraft est déjà ouvert, mais sans le control channel.\n\n"
                f"Ferme PhotoCraft complètement, puis relance {LAUNCH_SCRIPT}.",
            )
            return 1
        log(f"PhotoCraft n'écoute pas sur {host}:{port}; démarrage avec control channel…")
        token.parent.mkdir(parents=True, exist_ok=True)
        automation.mkdir(parents=True, exist_ok=True)
        args = [
            str(photocraft),
            "--control",
            str(port),
            "--control-token-file",
            str(token),
            "--automation-read-root",
            str(automation),
            "--automation-write-root",
            str(automation),
        ]
        try:
            workdir = (
                photocraft.parent if os.name == "nt" else Path.home()
            )
            subprocess.Popen(args, cwd=str(workdir))
        except Exception as exc:  # noqa: BLE001
            show_error("StableCraft — PhotoCraft", f"Impossible de lancer PhotoCraft :\n{exc}")
            return 1
        if not wait_port(host, port, 90, "PhotoCraft"):
            show_error(
                "StableCraft — PhotoCraft",
                "PhotoCraft n'a pas exposé le control channel.\n\n"
                f"Ferme PhotoCraft s'il est déjà ouvert, puis relance {LAUNCH_SCRIPT}.\n"
                f"Détails : {LOG_PATH}",
            )
            return 1
    else:
        log("PhotoCraft control channel déjà actif.")

    clean_photocraft_recent(host, port, token)

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["STABLECRAFT_USER_DIR"] = str(USER_DIR)
    if comfy_python is not None:
        env["STABLECRAFT_COMFY_PYTHON"] = str(comfy_python)
    comfy_root_for_env = comfy_root or (
        start_command.parent if start_command is not None else None
    )
    if comfy_root_for_env is not None:
        env["STABLECRAFT_COMFY_ROOT"] = str(comfy_root_for_env)

    UI_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    ui_log = UI_LOG_PATH.open("a", encoding="utf-8")
    ui_log.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] launch\n")
    ui_log.flush()
    creation = CREATE_NO_WINDOW if ui_pythonw.name.lower().startswith("pythonw") else 0
    log("Démarrage de l'UI StableCraft…")
    try:
        ui = subprocess.Popen(
            [str(ui_pythonw), str(ROOT / "prototypes/stablecraft_ui.py"), "--config", str(CONFIG_PATH)],
            cwd=str(ROOT),
            env=env,
            stdout=ui_log,
            stderr=subprocess.STDOUT,
            creationflags=creation,
        )
    except Exception as exc:  # noqa: BLE001
        show_error("StableCraft — UI", f"Impossible de lancer l'UI :\n{exc}")
        return 1

    time.sleep(2)
    if ui.poll() is not None:
        show_error(
            "StableCraft — UI",
            f"L'UI s'est fermée immédiatement.\n\n"
            f"Journal : {UI_LOG_PATH}\n\n"
            f"Lance dans un terminal pour voir l'erreur :\n"
            f"{ui_pythonw} prototypes/stablecraft_ui.py --config config.toml",
        )
        return 1

    log("StableCraft est lancé.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        show_error("StableCraft — erreur inattendue", str(exc))
        sys.exit(1)
