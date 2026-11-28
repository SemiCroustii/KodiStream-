"""Kodi `xbmcaddon` module compatibility shim."""

from __future__ import annotations

from pathlib import Path

from kodi_downloader.addon_meta import (
    AddonMetadata,
    load_addon_settings,
    load_localized_strings,
    parse_addon_xml,
    save_addon_settings,
)
from kodi_downloader.paths import get_addon_data_dir, get_addons_dir
from _bridge import STATE


_BUILTIN_ADDONS = {
    "xbmc.addon": {"name": "Kodi Addon System", "version": "21.0.0", "type": "xbmc.addon"},
    "xbmc.python": {"name": "Python", "version": "3.0.1", "type": "xbmc.python"},
    "xbmc.core": {"name": "Kodi Core", "version": "21.0.0", "type": "xbmc.core"},
    "xbmc.gui": {"name": "Kodi GUI", "version": "5.17.0", "type": "xbmc.gui"},
    "xbmc.json": {"name": "Kodi JSON-RPC", "version": "13.5.0", "type": "xbmc.json"},
    "xbmc.metadata": {"name": "Kodi Metadata", "version": "2.1.0", "type": "xbmc.metadata"},
}


class Addon:
    """Kodi xbmcaddon.Addon shim."""

    def __init__(self, id: str = "") -> None:
        target_id = (id or STATE.addon_id or "").strip()
        self._data_dir = Path(STATE.data_dir) if STATE.data_dir else None

        addon_dir: Path | None = None
        if target_id == STATE.addon_id and STATE.addon_path:
            addon_dir = Path(STATE.addon_path)
        elif target_id:
            candidate = get_addons_dir(self._data_dir) / target_id
            if candidate.exists():
                addon_dir = candidate

        self._id = target_id
        self._dir = addon_dir
        self._meta: AddonMetadata | None = None
        self._builtin = _BUILTIN_ADDONS.get(target_id)
        if addon_dir and (addon_dir / "addon.xml").exists():
            try:
                self._meta = parse_addon_xml(addon_dir)
                self._id = self._meta.addon_id
            except Exception:
                pass

        self._profile = (
            get_addon_data_dir(self._id or "addon", self._data_dir)
            if not self._builtin
            else None
        )
        self._settings = (
            load_addon_settings(self._id, self._dir, self._data_dir)
            if self._dir
            else {}
        )
        self._strings = load_localized_strings(self._dir) if self._dir else {}

    def getAddonInfo(self, id: str) -> str:
        key = (id or "").lower()
        if key == "id":
            return self._meta.addon_id if self._meta else self._id
        if key == "name":
            if self._meta:
                return self._meta.name
            if self._builtin:
                return self._builtin["name"]
            return self._id
        if key == "version":
            if self._meta:
                return self._meta.version
            if self._builtin:
                return self._builtin["version"]
            return "21.0.0"
        if key == "path":
            return str(self._dir) if self._dir else ""
        if key == "profile":
            return "special://profile/"
        if key == "author":
            return self._meta.provider_name if self._meta else ""
        if key == "summary":
            return self._meta.summary if self._meta else ""
        if key == "description":
            return self._meta.description if self._meta else ""
        if key == "disclaimer":
            return self._meta.disclaimer if self._meta else ""
        if key == "icon":
            if self._meta and self._meta.icon and self._dir:
                return str(self._dir / self._meta.icon)
            return ""
        if key == "fanart":
            if self._meta and self._meta.fanart and self._dir:
                return str(self._dir / self._meta.fanart)
            return ""
        if key == "type":
            if self._meta and self._meta.addon_types:
                return self._meta.addon_types[0]
            if self._builtin:
                return self._builtin["type"]
            return "xbmc.python.pluginsource"
        return ""

    def getSetting(self, id: str) -> str:
        return str(self._settings.get(str(id), ""))

    def getSettingBool(self, id: str) -> bool:
        val = self.getSetting(id).strip().lower()
        if val in ("true", "1", "yes", "on"):
            return True
        if val in ("false", "0", "no", "off", ""):
            return False
        raise ValueError(f"Invalid boolean setting '{id}': {val}")

    def getSettingInt(self, id: str) -> int:
        val = self.getSetting(id).strip()
        return int(float(val)) if val else 0

    def getSettingNumber(self, id: str) -> float:
        val = self.getSetting(id).strip()
        return float(val) if val else 0.0

    def getSettingString(self, id: str) -> str:
        return self.getSetting(id)

    def setSetting(self, id: str, value: str) -> None:
        self._settings[str(id)] = str(value)
        if self._id:
            save_addon_settings(self._id, self._settings, self._data_dir)

    def setSettingBool(self, id: str, value: bool) -> bool:
        self.setSetting(id, "true" if value else "false")
        return True

    def setSettingInt(self, id: str, value: int) -> bool:
        self.setSetting(id, str(int(value)))
        return True

    def setSettingNumber(self, id: str, value: float) -> bool:
        self.setSetting(id, str(float(value)))
        return True

    def setSettingString(self, id: str, value: str) -> bool:
        self.setSetting(id, str(value))
        return True

    def getLocalizedString(self, id: int) -> str:
        return self._strings.get(int(id), "")

    def openSettings(self) -> None:
        pass
