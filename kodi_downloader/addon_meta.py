"""Shared Kodi addon metadata, settings.xml, and localization parsers."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .paths import get_addon_data_dir


@dataclass
class AddonDependency:
    addon_id: str
    version: str = ""
    optional: bool = False


@dataclass
class AddonMetadata:
    addon_id: str
    name: str
    version: str
    provider_name: str
    path: str
    summary: str = ""
    description: str = ""
    disclaimer: str = ""
    icon: str = ""
    fanart: str = ""
    addon_types: list[str] = field(default_factory=list)
    provides: list[str] = field(default_factory=list)
    entry_point: str = ""
    library_paths: list[str] = field(default_factory=list)
    dependencies: list[AddonDependency] = field(default_factory=list)

    @property
    def is_video_plugin(self) -> bool:
        if "xbmc.python.pluginsource" in self.addon_types:
            return not self.provides or "video" in self.provides
        return False

    @property
    def is_script_module(self) -> bool:
        return "xbmc.python.module" in self.addon_types


def _pick_lang_text(elements: list[ET.Element]) -> str:
    if not elements:
        return ""
    for el in elements:
        lang = (el.attrib.get("lang") or "").lower()
        if lang in ("en", "en_gb", "en_us", ""):
            if el.text and el.text.strip():
                return el.text.strip()
    for el in elements:
        if el.text and el.text.strip():
            return el.text.strip()
    return ""


def parse_addon_xml(addon_dir: Path) -> AddonMetadata:
    """Parse an addon's addon.xml into AddonMetadata."""
    xml_path = addon_dir / "addon.xml"
    if not xml_path.exists():
        raise FileNotFoundError(f"Missing addon.xml in {addon_dir}")

    tree = ET.parse(xml_path)
    root = tree.getroot()
    if root.tag != "addon":
        raise ValueError(f"Invalid addon.xml root tag '{root.tag}' in {xml_path}")

    addon_id = (root.attrib.get("id") or "").strip()
    if not addon_id:
        raise ValueError(f"Missing addon id in {xml_path}")

    name = (root.attrib.get("name") or addon_id).strip()
    version = (root.attrib.get("version") or "0.0.0").strip()
    provider_name = (root.attrib.get("provider-name") or "").strip()

    deps: list[AddonDependency] = []
    requires = root.find("requires")
    if requires is not None:
        for imp in requires.findall("import"):
            dep_id = (imp.attrib.get("addon") or "").strip()
            if dep_id:
                deps.append(
                    AddonDependency(
                        addon_id=dep_id,
                        version=(imp.attrib.get("version") or "").strip(),
                        optional=imp.attrib.get("optional", "false").lower() == "true",
                    )
                )

    addon_types: list[str] = []
    provides: list[str] = []
    entry_point = ""
    library_paths: list[str] = []
    summary = ""
    description = ""
    disclaimer = ""
    icon = ""
    fanart = ""

    for ext in root.findall("extension"):
        point = (ext.attrib.get("point") or "").strip()
        if point:
            addon_types.append(point)

        if point == "xbmc.python.pluginsource":
            lib = (ext.attrib.get("library") or "default.py").strip()
            entry_point = str((addon_dir / lib).resolve())
            prov_el = ext.find("provides")
            if prov_el is not None and prov_el.text:
                provides.extend(prov_el.text.strip().split())
        elif point == "xbmc.python.script" and not entry_point:
            lib = (ext.attrib.get("library") or "default.py").strip()
            entry_point = str((addon_dir / lib).resolve())
        elif point == "xbmc.python.module":
            lib = (ext.attrib.get("library") or "lib").strip()
            lib_dir = (addon_dir / lib).resolve()
            if lib_dir.exists():
                library_paths.append(str(lib_dir))
        elif point == "xbmc.addon.metadata":
            summary = _pick_lang_text(ext.findall("summary"))
            description = _pick_lang_text(ext.findall("description"))
            disclaimer = _pick_lang_text(ext.findall("disclaimer"))
            assets = ext.find("assets")
            if assets is not None:
                icon_el = assets.find("icon")
                fanart_el = assets.find("fanart")
                if icon_el is not None and icon_el.text:
                    icon = icon_el.text.strip()
                if fanart_el is not None and fanart_el.text:
                    fanart = fanart_el.text.strip()

    if not icon:
        for candidate in ("icon.png", "resources/icon.png"):
            if (addon_dir / candidate).exists():
                icon = candidate
                break
    if not fanart:
        for candidate in ("fanart.jpg", "fanart.png", "resources/fanart.jpg"):
            if (addon_dir / candidate).exists():
                fanart = candidate
                break

    return AddonMetadata(
        addon_id=addon_id,
        name=name,
        version=version,
        provider_name=provider_name,
        path=str(addon_dir.resolve()),
        summary=summary,
        description=description,
        disclaimer=disclaimer,
        icon=icon,
        fanart=fanart,
        addon_types=addon_types,
        provides=provides,
        entry_point=entry_point,
        library_paths=library_paths,
        dependencies=deps,
    )


def parse_settings_schema(addon_dir: Path) -> list[dict]:
    """Parse Kodi resources/settings.xml (legacy and Matrix/Nexus formats)."""
    settings_xml = addon_dir / "resources" / "settings.xml"
    if not settings_xml.exists():
        return []

    try:
        tree = ET.parse(settings_xml)
        root = tree.getroot()
    except Exception:
        return []

    items: list[dict] = []

    def _add_legacy_setting(el: ET.Element, category: str) -> None:
        sid = el.attrib.get("id")
        if not sid:
            return
        stype = el.attrib.get("type", "text")
        if stype in ("sep", "lsep", "action"):
            return
        items.append(
            {
                "id": sid,
                "label": el.attrib.get("label") or sid,
                "type": stype,
                "default": el.attrib.get("default", ""),
                "values": el.attrib.get("values", "").split("|")
                if el.attrib.get("values")
                else [],
                "lvalues": el.attrib.get("lvalues", "").split("|")
                if el.attrib.get("lvalues")
                else [],
                "category": category,
            }
        )

    # Kodi 19+ format: <settings version="1"><section><category><group><setting ...>
    if root.attrib.get("version"):
        for section in root.findall(".//section"):
            for cat in section.findall(".//category"):
                cat_name = cat.attrib.get("label") or cat.attrib.get("id") or "General"
                for setting in cat.findall(".//setting"):
                    sid = setting.attrib.get("id")
                    if not sid:
                        continue
                    stype = setting.attrib.get("type", "string")
                    default_el = setting.find("default")
                    default_val = (
                        default_el.text.strip()
                        if default_el is not None and default_el.text
                        else ""
                    )
                    options = []
                    for opt in setting.findall(".//constraints/options/option"):
                        options.append(
                            {
                                "value": opt.text.strip() if opt.text else "",
                                "label": opt.attrib.get("label")
                                or (opt.text.strip() if opt.text else ""),
                            }
                        )
                    items.append(
                        {
                            "id": sid,
                            "label": setting.attrib.get("label") or sid,
                            "type": stype,
                            "default": default_val,
                            "options": options,
                            "category": cat_name,
                        }
                    )
        return items

    # Legacy format: <settings><category label="..."><setting .../></category></settings>
    categories = root.findall("category")
    if categories:
        for cat in categories:
            cat_name = cat.attrib.get("label") or "General"
            for el in cat.findall("setting"):
                _add_legacy_setting(el, cat_name)
    else:
        for el in root.findall("setting"):
            _add_legacy_setting(el, "General")
    return items


def load_addon_settings(
    addon_id: str,
    addon_dir: Path,
    data_dir: Path | None = None,
) -> dict[str, str]:
    """Load merged default + persisted settings for an addon."""
    defaults: dict[str, str] = {}
    for field_def in parse_settings_schema(addon_dir):
        defaults[field_def["id"]] = str(field_def.get("default", ""))

    addon_data = get_addon_data_dir(addon_id, data_dir)
    json_path = addon_data / "settings.json"
    xml_path = addon_data / "settings.xml"

    stored: dict[str, str] = {}
    if xml_path.exists():
        try:
            tree = ET.parse(xml_path)
            for el in tree.getroot().findall("setting"):
                sid = el.attrib.get("id")
                if sid:
                    val = el.attrib.get("value")
                    if val is None:
                        val = el.text or ""
                    stored[sid] = str(val)
        except Exception:
            pass

    if json_path.exists():
        try:
            raw = json.loads(json_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    stored[str(k)] = str(v)
        except Exception:
            pass

    defaults.update(stored)
    return defaults


def save_addon_settings(
    addon_id: str,
    settings: dict[str, str],
    data_dir: Path | None = None,
) -> None:
    """Persist addon settings to both settings.json and Kodi-style settings.xml."""
    addon_data = get_addon_data_dir(addon_id, data_dir)
    clean = {str(k): str(v) for k, v in settings.items()}
    (addon_data / "settings.json").write_text(
        json.dumps(clean, indent=2),
        encoding="utf-8",
    )

    root = ET.Element("settings", version="2")
    for k, v in clean.items():
        el = ET.SubElement(root, "setting", id=k)
        el.text = v
    ET.ElementTree(root).write(addon_data / "settings.xml", encoding="utf-8")


_PO_MSGID_RE = re.compile(r'^msgctxt\s+"#(\d+)"\s*$')
_PO_STR_RE = re.compile(r'^"(.*)"\s*$')


def load_localized_strings(addon_dir: Path) -> dict[int, str]:
    """Load Kodi strings.po or strings.xml localized strings for an addon."""
    strings: dict[int, str] = {}
    lang_root = addon_dir / "resources" / "language"
    if not lang_root.exists():
        return strings

    po_candidates = [
        lang_root / "resource.language.en_gb" / "strings.po",
        lang_root / "resource.language.en_us" / "strings.po",
        lang_root / "English" / "strings.po",
    ]
    for po in lang_root.glob("*/strings.po"):
        if po not in po_candidates:
            po_candidates.append(po)

    for po_path in po_candidates:
        if po_path.exists():
            try:
                current_id: int | None = None
                mode: str | None = None
                msgid_parts: list[str] = []
                msgstr_parts: list[str] = []

                def _flush() -> None:
                    if current_id is not None:
                        val = "".join(msgstr_parts) or "".join(msgid_parts)
                        if val:
                            strings[current_id] = val.replace('\\"', '"').replace("\\n", "\n")

                for raw_line in po_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = raw_line.strip()
                    if not line:
                        _flush()
                        current_id = None
                        mode = None
                        msgid_parts = []
                        msgstr_parts = []
                        continue
                    m_ctx = _PO_MSGID_RE.match(line)
                    if m_ctx:
                        _flush()
                        current_id = int(m_ctx.group(1))
                        mode = None
                        msgid_parts = []
                        msgstr_parts = []
                    elif line.startswith("msgid "):
                        mode = "msgid"
                        msgid_parts.append(line[6:].strip().strip('"'))
                    elif line.startswith("msgstr "):
                        mode = "msgstr"
                        msgstr_parts.append(line[7:].strip().strip('"'))
                    else:
                        m_str = _PO_STR_RE.match(line)
                        if m_str and mode == "msgid":
                            msgid_parts.append(m_str.group(1))
                        elif m_str and mode == "msgstr":
                            msgstr_parts.append(m_str.group(1))
                _flush()
                if strings:
                    return strings
            except Exception:
                pass

    xml_candidates = [
        lang_root / "English" / "strings.xml",
        lang_root / "resource.language.en_gb" / "strings.xml",
    ]
    for xml_path in xml_candidates:
        if xml_path.exists():
            try:
                tree = ET.parse(xml_path)
                for el in tree.getroot().findall("string"):
                    sid = el.attrib.get("id")
                    if sid and sid.isdigit() and el.text:
                        strings[int(sid)] = el.text
                if strings:
                    return strings
            except Exception:
                pass

    return strings
