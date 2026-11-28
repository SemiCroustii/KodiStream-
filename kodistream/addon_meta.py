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
class RepoDirInfo:
    info_url: str
    datadir_url: str
    checksum_url: str = ""
    compressed: bool = False
    zip_format: bool = True
    min_version: str = ""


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
    repo_dirs: list[RepoDirInfo] = field(default_factory=list)

    @property
    def is_video_plugin(self) -> bool:
        if "xbmc.python.pluginsource" in self.addon_types:
            return not self.provides or "video" in self.provides
        return False

    @property
    def is_script_module(self) -> bool:
        return "xbmc.python.module" in self.addon_types

    @property
    def is_repository(self) -> bool:
        return "xbmc.addon.repository" in self.addon_types


def _tokenize_version(ver: str) -> list[tuple[int, object]]:
    """Split a Kodi version string into comparable tokens (handling ~ pre-release)."""
    clean = (ver or "0").strip()
    tokens: list[tuple[int, object]] = []
    for part in re.findall(r"~|[0-9]+|[a-zA-Z]+", clean):
        if part == "~":
            tokens.append((-1, ""))
        elif part.isdigit():
            tokens.append((1, int(part)))
        else:
            tokens.append((0, part.lower()))
    return tokens or [(1, 0)]


def compare_versions(a: str, b: str) -> int:
    """Compare two Kodi version strings; return 1 if a > b, -1 if a < b, 0 if equal."""
    ta = _tokenize_version(a)
    tb = _tokenize_version(b)
    common = min(len(ta), len(tb))
    for i in range(common):
        va, vb = ta[i], tb[i]
        if va == vb:
            continue
        if va[0] != vb[0]:
            return 1 if va[0] > vb[0] else -1
        return 1 if va[1] > vb[1] else -1  # type: ignore[operator]

    if len(ta) == len(tb):
        return 0

    rem = ta[common:] if len(ta) > len(tb) else tb[common:]
    sign = 1 if len(ta) > len(tb) else -1
    if rem[0][0] == -1:  # '~' pre-release suffix is lower than release
        return -sign
    if all(t == (1, 0) for t in rem):
        return 0
    return sign


def is_newer_version(candidate: str, current: str) -> bool:
    return compare_versions(candidate, current) > 0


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


def _parse_repo_dir_element(el: ET.Element) -> RepoDirInfo | None:
    info_el = el.find("info")
    datadir_el = el.find("datadir")
    checksum_el = el.find("checksum")
    if info_el is None or not (info_el.text and info_el.text.strip()):
        return None
    if datadir_el is None or not (datadir_el.text and datadir_el.text.strip()):
        return None
    info_url = info_el.text.strip()
    compressed_attr = (info_el.attrib.get("compressed") or "").lower() == "true"
    compressed = compressed_attr or info_url.lower().endswith(".gz")
    return RepoDirInfo(
        info_url=info_url,
        datadir_url=datadir_el.text.strip(),
        checksum_url=checksum_el.text.strip()
        if checksum_el is not None and checksum_el.text
        else "",
        compressed=compressed,
        zip_format=(datadir_el.attrib.get("zip", "true").lower() != "false"),
        min_version=(el.attrib.get("minversion") or "").strip(),
    )


def parse_addon_element(
    root: ET.Element,
    addon_dir: Path | None = None,
    source_label: str = "addon.xml",
) -> AddonMetadata:
    """Parse an `<addon>` XML element from a local addon.xml or remote addons.xml."""
    if root.tag != "addon":
        raise ValueError(f"Invalid addon XML root tag '{root.tag}' in {source_label}")

    addon_id = (root.attrib.get("id") or "").strip()
    if not addon_id:
        raise ValueError(f"Missing addon id in {source_label}")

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
    repo_dirs: list[RepoDirInfo] = []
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
            entry_point = str((addon_dir / lib).resolve()) if addon_dir else lib
            prov_el = ext.find("provides")
            if prov_el is not None and prov_el.text:
                provides.extend(prov_el.text.strip().split())
        elif point == "xbmc.python.script" and not entry_point:
            lib = (ext.attrib.get("library") or "default.py").strip()
            entry_point = str((addon_dir / lib).resolve()) if addon_dir else lib
        elif point == "xbmc.python.module":
            lib = (ext.attrib.get("library") or "lib").strip()
            if addon_dir:
                lib_dir = (addon_dir / lib).resolve()
                if lib_dir.exists():
                    library_paths.append(str(lib_dir))
        elif point == "xbmc.addon.repository":
            dir_els = ext.findall("dir")
            if dir_els:
                for d_el in dir_els:
                    parsed_dir = _parse_repo_dir_element(d_el)
                    if parsed_dir:
                        repo_dirs.append(parsed_dir)
            else:
                parsed_dir = _parse_repo_dir_element(ext)
                if parsed_dir:
                    repo_dirs.append(parsed_dir)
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

    if addon_dir:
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
        path=str(addon_dir.resolve()) if addon_dir else "",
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
        repo_dirs=repo_dirs,
    )


def parse_addon_xml(addon_dir: Path) -> AddonMetadata:
    """Parse an addon's addon.xml into AddonMetadata."""
    xml_path = addon_dir / "addon.xml"
    if not xml_path.exists():
        raise FileNotFoundError(f"Missing addon.xml in {addon_dir}")

    tree = ET.parse(xml_path)
    return parse_addon_element(tree.getroot(), addon_dir=addon_dir, source_label=str(xml_path))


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
