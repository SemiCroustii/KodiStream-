"""Kodi addon installation, discovery, settings, and dependency management."""

from __future__ import annotations

import importlib.util
import shutil
import tempfile
import zipfile
from dataclasses import asdict
from pathlib import Path

from .addon_meta import (
    AddonMetadata,
    load_addon_settings,
    parse_addon_xml,
    parse_settings_schema,
    save_addon_settings,
)
from .paths import get_addons_dir, get_data_dir


# Dependencies KodiStream replaces itself (kodi_shim, kodi_fallbacks)
_BUNDLED_MODULES = {
    "script.common.plugin.cache",
    "script.module.inputstreamhelper",
    "script.module.kodi-six",
    "script.module.six",
}
# Dependencies that are Python packages (requirements.txt)
_PYTHON_PACKAGES = {
    "script.module.beautifulsoup4": "bs4",
    "script.module.requests": "requests",
    "script.module.urllib3": "urllib3",
}


def _is_provided(addon_id: str) -> bool:
    package = _PYTHON_PACKAGES.get(addon_id)
    return addon_id in _BUNDLED_MODULES or bool(package and importlib.util.find_spec(package))


class AddonInstallError(Exception):
    """Raised when an addon package or folder cannot be installed."""


class PluginManager:
    """Manage installed Kodi video plugins and script modules."""

    def __init__(self, data_dir: Path | None = None, on_change=None) -> None:
        self.data_dir = data_dir or get_data_dir()
        self.addons_dir = get_addons_dir(self.data_dir)
        self.on_change = on_change

    def list_addons(self, include_modules: bool = True) -> list[dict]:
        """Return metadata dictionaries for all installed addons."""
        addons_by_id: dict[str, AddonMetadata] = {}
        for child in sorted(self.addons_dir.iterdir()):
            if not child.is_dir() or not (child / "addon.xml").exists():
                continue
            try:
                meta = parse_addon_xml(child)
                addons_by_id[meta.addon_id] = meta
            except Exception:
                continue

        installed_ids = set(addons_by_id.keys())
        results: list[dict] = []
        for meta in addons_by_id.values():
            if not include_modules and not meta.is_video_plugin:
                continue
            missing_deps = [
                d.addon_id
                for d in meta.dependencies
                if not d.optional
                and not d.addon_id.startswith("xbmc.python")
                and d.addon_id not in installed_ids
                and not _is_provided(d.addon_id)
            ]
            data = asdict(meta)
            data["is_video_plugin"] = meta.is_video_plugin
            data["is_script_module"] = meta.is_script_module
            data["is_repository"] = meta.is_repository
            data["missing_dependencies"] = missing_deps
            data["has_settings"] = (Path(meta.path) / "resources" / "settings.xml").exists()
            results.append(data)

        results.sort(key=lambda a: (not a["is_video_plugin"], a["name"].lower()))
        return results

    def get_addon(self, addon_id: str) -> AddonMetadata:
        addon_dir = self.addons_dir / addon_id
        if not addon_dir.is_dir() or not (addon_dir / "addon.xml").exists():
            # Fallback scan in case folder name differs from addon id
            for child in self.addons_dir.iterdir():
                if child.is_dir() and (child / "addon.xml").exists():
                    try:
                        meta = parse_addon_xml(child)
                        if meta.addon_id == addon_id:
                            return meta
                    except Exception:
                        continue
            raise FileNotFoundError(f"Addon '{addon_id}' is not installed")
        return parse_addon_xml(addon_dir)

    def get_module_library_paths(self) -> list[str]:
        """Return library sys.path entries from all installed script.module addons."""
        paths: list[str] = []
        for child in sorted(self.addons_dir.iterdir()):
            if not child.is_dir() or not (child / "addon.xml").exists():
                continue
            try:
                meta = parse_addon_xml(child)
                for lib_path in meta.library_paths:
                    if lib_path not in paths:
                        paths.append(lib_path)
            except Exception:
                continue
        return paths

    def install_zip(self, zip_path: Path) -> list[AddonMetadata]:
        """Install one or more Kodi addons from a .zip file."""
        zip_path = Path(zip_path).expanduser().resolve()
        if not zip_path.is_file():
            raise AddonInstallError(f"Zip file not found: {zip_path}")

        with tempfile.TemporaryDirectory(prefix="kodi_zip_") as tmp:
            tmp_dir = Path(tmp)
            try:
                with zipfile.ZipFile(zip_path, "r") as zf:
                    self._safe_extract_zip(zf, tmp_dir)
            except zipfile.BadZipFile as exc:
                raise AddonInstallError(f"Invalid zip archive: {exc}") from exc

            addon_dirs = self._find_addon_roots(tmp_dir)
            if not addon_dirs:
                raise AddonInstallError(
                    "No valid Kodi addon (missing addon.xml) found inside zip archive."
                )

            installed: list[AddonMetadata] = []
            for src_dir in addon_dirs:
                installed.append(self._install_extracted_dir(src_dir))
            return installed

    def install_zip_bytes(self, content: bytes, filename: str = "addon.zip") -> list[AddonMetadata]:
        """Install addons from raw zip bytes (e.g. HTTP upload)."""
        with tempfile.TemporaryDirectory(prefix="kodi_upload_") as tmp:
            tmp_zip = Path(tmp) / Path(filename).name
            tmp_zip.write_bytes(content)
            return self.install_zip(tmp_zip)

    def install_folder(self, folder_path: Path) -> list[AddonMetadata]:
        """Install a Kodi addon from a local folder (or parent folder containing addons)."""
        folder_path = Path(folder_path).expanduser().resolve()
        if not folder_path.is_dir():
            raise AddonInstallError(f"Folder not found: {folder_path}")

        addon_dirs = self._find_addon_roots(folder_path)
        if not addon_dirs:
            raise AddonInstallError(f"No addon.xml found in {folder_path}")

        return [self._install_extracted_dir(src_dir) for src_dir in addon_dirs]

    def remove_addon(self, addon_id: str) -> bool:
        """Uninstall an addon from the addons directory."""
        if self.on_change:
            self.on_change(addon_id)
        meta = self.get_addon(addon_id)
        shutil.rmtree(meta.path)
        return True

    def get_settings(self, addon_id: str) -> dict:
        meta = self.get_addon(addon_id)
        addon_dir = Path(meta.path)
        return {
            "addon_id": meta.addon_id,
            "name": meta.name,
            "schema": parse_settings_schema(addon_dir),
            "values": load_addon_settings(meta.addon_id, addon_dir, self.data_dir),
        }

    def update_settings(self, addon_id: str, values: dict[str, str]) -> dict:
        meta = self.get_addon(addon_id)
        addon_dir = Path(meta.path)
        current = load_addon_settings(meta.addon_id, addon_dir, self.data_dir)
        for k, v in values.items():
            current[str(k)] = str(v)
        save_addon_settings(meta.addon_id, current, self.data_dir)
        if self.on_change:
            self.on_change(meta.addon_id)
        return self.get_settings(addon_id)

    def resolve_addon_asset(self, addon_id: str, relative_path: str) -> Path | None:
        """Safely resolve an asset path (icon/fanart) inside an addon directory."""
        if not relative_path:
            return None
        try:
            meta = self.get_addon(addon_id)
        except FileNotFoundError:
            return None

        base = Path(meta.path).resolve()
        candidate = Path(relative_path)
        if not candidate.is_absolute():
            candidate = (base / candidate).resolve()
        else:
            candidate = candidate.resolve()

        try:
            candidate.relative_to(base)
        except ValueError:
            return None

        return candidate if candidate.is_file() else None

    def _install_extracted_dir(self, src_dir: Path) -> AddonMetadata:
        meta = parse_addon_xml(src_dir)
        if self.on_change:
            self.on_change(None)
        dest_dir = self.addons_dir / meta.addon_id
        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        shutil.copytree(src_dir, dest_dir)
        return parse_addon_xml(dest_dir)

    @staticmethod
    def _find_addon_roots(root: Path) -> list[Path]:
        if (root / "addon.xml").is_file():
            return [root]
        found: list[Path] = []
        for xml_file in sorted(root.rglob("addon.xml")):
            # Ignore nested addon.xml inside an already-matched addon
            parent = xml_file.parent
            if any(parent != prev and prev in parent.parents for prev in found):
                continue
            found.append(parent)
        return found

    @staticmethod
    def _safe_extract_zip(zf: zipfile.ZipFile, dest: Path) -> None:
        dest_resolved = dest.resolve()
        for member in zf.infolist():
            member_path = (dest_resolved / member.filename).resolve()
            try:
                member_path.relative_to(dest_resolved)
            except ValueError as exc:
                raise AddonInstallError(
                    f"Unsafe zip entry path detected: {member.filename}"
                ) from exc
        zf.extractall(dest_resolved)
