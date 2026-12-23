"""Cross-platform path helpers and Kodi special:// protocol translation."""

from __future__ import annotations

import os
import platform
import re
from pathlib import Path

APP_NAME = "KodiStream"


def get_data_dir() -> Path:
    """Return the cross-platform application data directory."""
    override = os.environ.get("KODISTREAM_HOME") or os.environ.get("KODI_DOWNLOADER_HOME")
    if override:
        path = Path(override).expanduser().resolve()
    else:
        system = platform.system()
        if system == "Windows":
            base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
            path = base / APP_NAME
        elif system == "Darwin":
            path = Path.home() / "Library" / "Application Support" / APP_NAME
        else:
            base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
            path = base / "kodistream"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_addons_dir(data_dir: Path | None = None) -> Path:
    path = (data_dir or get_data_dir()) / "addons"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_userdata_dir(data_dir: Path | None = None) -> Path:
    path = (data_dir or get_data_dir()) / "userdata"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_addon_data_dir(addon_id: str, data_dir: Path | None = None) -> Path:
    safe_id = sanitize_filename(addon_id, fallback="addon")
    path = get_userdata_dir(data_dir) / "addon_data" / safe_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_temp_dir(data_dir: Path | None = None) -> Path:
    path = (data_dir or get_data_dir()) / "temp"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_default_downloads_dir(data_dir: Path | None = None) -> Path:
    """Return the default downloads directory, falling back inside data_dir if ~/Downloads is inaccessible."""
    env_dir = os.environ.get("KODISTREAM_DOWNLOAD_DIR") or os.environ.get("KODI_DOWNLOADER_DOWNLOAD_DIR")
    if env_dir:
        custom = Path(env_dir).expanduser().resolve()
        custom.mkdir(parents=True, exist_ok=True)
        return custom
    preferred = Path.home() / "Downloads" / APP_NAME
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        return preferred
    except OSError:
        fallback = (data_dir or get_data_dir()) / "downloads"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def translate_special_path(
    path: str,
    *,
    data_dir: Path | None = None,
    addon_id: str | None = None,
) -> str:
    """Translate Kodi special:// URLs to local filesystem paths."""
    if not path:
        return path
    if not path.startswith("special://"):
        return path

    base_data = data_dir or get_data_dir()
    userdata = get_userdata_dir(base_data)
    temp_dir = get_temp_dir(base_data)
    addons_dir = get_addons_dir(base_data)
    profile_dir = get_addon_data_dir(addon_id, base_data) if addon_id else userdata

    rest = path[len("special://") :]
    parts = rest.split("/", 1)
    root = parts[0].lower()
    sub = parts[1] if len(parts) > 1 else ""

    mapping = {
        "home": base_data,
        "xbmc": base_data,
        "userdata": userdata,
        "masterprofile": userdata,
        "profile": profile_dir,
        "temp": temp_dir,
        "addons": addons_dir,
        "logpath": base_data / "logs",
    }
    target = mapping.get(root, base_data / root)
    if sub:
        target = target / Path(sub)
    return str(target)


_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def clean_kodi_text(text: str) -> str:
    """Remove Kodi formatting such as [COLOR red] from a label."""
    text = re.sub(r"\[CR\]", " ", text or "", flags=re.IGNORECASE)
    return re.sub(
        r"\[/?(?:COLOR|B|I|LIGHT|UPPERCASE|LOWERCASE|CAPITALIZE)(?:\s+[^\]]+)?\]",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()


def sanitize_filename(name: str, fallback: str = "video") -> str:
    """Return a cross-platform safe filename."""
    cleaned = _INVALID_FILENAME_CHARS.sub("_", (name or "").strip())
    cleaned = cleaned.strip(". ")
    if not cleaned:
        return fallback
    # Avoid Windows reserved device names
    stem = cleaned.split(".")[0].upper()
    if stem in {
        "CON", "PRN", "AUX", "NUL",
        "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
        "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
    }:
        cleaned = f"_{cleaned}"
    return cleaned[:180]
