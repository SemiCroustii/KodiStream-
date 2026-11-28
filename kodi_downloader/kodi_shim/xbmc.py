"""Kodi `xbmc` module compatibility shim."""

from __future__ import annotations

import json
import os
import platform
import time
from pathlib import Path

from kodi_downloader.paths import translate_special_path as _translate_special_path
from _bridge import STATE

LOGDEBUG = 0
LOGINFO = 1
LOGNOTICE = 1  # legacy alias
LOGWARNING = 2
LOGERROR = 3
LOGSEVERE = 4
LOGFATAL = 4
LOGNONE = 5

_LEVEL_NAMES = {
    LOGDEBUG: "DEBUG",
    LOGINFO: "INFO",
    LOGWARNING: "WARNING",
    LOGERROR: "ERROR",
    LOGFATAL: "FATAL",
    LOGNONE: "NONE",
}

PLAYER_CORE_AUTO = 0
PLAYER_CORE_MPLAYER = 1
PLAYER_CORE_DVDPLAYER = 2
PLAYER_CORE_PAPLAYER = 3
PLAYER_CORE_VIDEOPLAYER = 2

PLAYLIST_MUSIC = 0
PLAYLIST_VIDEO = 1

ISO_639_1 = 0
ISO_639_2 = 1
ENGLISH_NAME = 2


def log(msg: str, level: int = LOGDEBUG) -> None:
    STATE.log(_LEVEL_NAMES.get(level, "INFO"), str(msg))


def sleep(timemillis: int) -> None:
    time.sleep(max(0.0, float(timemillis) / 1000.0))


def translatePath(path: str) -> str:
    data_dir = Path(STATE.data_dir) if STATE.data_dir else None
    return _translate_special_path(
        str(path),
        data_dir=data_dir,
        addon_id=STATE.addon_id or None,
    )


def getCondVisibility(condition: str) -> bool:
    cond = (condition or "").lower()
    system = platform.system().lower()
    if "system.platform.windows" in cond:
        return system == "windows"
    if "system.platform.osx" in cond or "system.platform.macos" in cond:
        return system == "darwin"
    if "system.platform.linux" in cond:
        return system == "linux"
    if cond.startswith("system.hasaddon("):
        target = cond[len("system.hasaddon(") : -1].strip().strip("'\"")
        addons_root = Path(translatePath("special://addons"))
        return (addons_root / target).exists()
    return False


def getInfoLabel(infotag: str) -> str:
    tag = (infotag or "").strip()
    if tag == "System.BuildVersion":
        return "21.0 (21.0.0) Git:kodi-downloader"
    if tag == "System.BuildVersionShort":
        return "21.0"
    if tag == "System.OSVersionInfo":
        return f"{platform.system()} {platform.release()}"
    if tag == "System.Language":
        return "English"
    return ""


def getInfoImage(infotag: str) -> str:
    return ""


def getSkinDir() -> str:
    return "skin.estuary"


class VideoStreamDetail:
    """Kodi 20/21 VideoStreamDetail container."""

    def __init__(
        self,
        width: int = 0,
        height: int = 0,
        aspect: float = 0.0,
        duration: int = 0,
        codec: str = "",
        stereoMode: str = "",
        language: str = "",
        hdrType: str = "",
    ) -> None:
        self.width = width
        self.height = height
        self.aspect = aspect
        self.duration = duration
        self.codec = codec
        self.stereoMode = stereoMode
        self.language = language
        self.hdrType = hdrType


class AudioStreamDetail:
    def __init__(self, channels: int = 2, codec: str = "", language: str = "") -> None:
        self.channels = channels
        self.codec = codec
        self.language = language


class SubtitleStreamDetail:
    def __init__(self, language: str = "") -> None:
        self.language = language


def getLanguage(format: int = ENGLISH_NAME, region: bool = False) -> str:
    if format == ISO_639_1:
        return "en-US" if region else "en"
    if format == ISO_639_2:
        return "eng"
    return "English"


def getRegion(id: str) -> str:
    mapping = {
        "dateshort": "%Y-%m-%d",
        "datelong": "%B %d, %Y",
        "time": "%H:%M:%S",
        "tempunit": "C",
        "speedunit": "kmh",
    }
    return mapping.get((id or "").lower(), "")


def getSupportedMedia(mediaType: str) -> str:
    m = (mediaType or "").lower()
    if m == "video":
        return ".mp4|.mkv|.webm|.m3u8|.mpd|.avi|.mov|.flv|.ts|.m4v|.mpg|.mpeg"
    if m == "music":
        return ".mp3|.flac|.aac|.ogg|.wav|.m4a|.opus"
    if m == "picture":
        return ".jpg|.jpeg|.png|.gif|.webp|.bmp"
    return ""


def executebuiltin(function: str, wait: bool = False) -> None:
    log(f"executebuiltin ignored: {function}", LOGDEBUG)


def executeJSONRPC(jsonrpccommand: str) -> str:
    try:
        req = json.loads(jsonrpccommand)
        rid = req.get("id", 1)
    except Exception:
        rid = 1
    return json.dumps({"id": rid, "jsonrpc": "2.0", "result": {}})


def getUserAgent() -> str:
    return "Kodi/21.0 (X11; Linux x86_64) KodiDownloader/0.1"


class Keyboard:
    """Kodi xbmc.Keyboard shim integrating with interactive UI input."""

    def __init__(self, default: str = "", heading: str = "", hidden: bool = False) -> None:
        self._text = default or ""
        self._heading = heading or "Input"
        self._hidden = bool(hidden)
        self._confirmed = False

    def setDefault(self, default: str = "") -> None:
        self._text = default or ""

    def setHeading(self, heading: str) -> None:
        self._heading = heading or "Input"

    def setHiddenInput(self, hidden: bool = False) -> None:
        self._hidden = bool(hidden)

    def doModal(self, autoclose: int = 0) -> None:
        has_val, value = STATE.pop_input()
        if has_val:
            if value is None:
                self._confirmed = False
            else:
                self._text = str(value)
                self._confirmed = True
            return

        STATE.request_prompt(
            {
                "type": "input",
                "heading": self._heading,
                "default": self._text,
                "hidden": self._hidden,
            }
        )

    def isConfirmed(self) -> bool:
        return self._confirmed

    def getText(self) -> str:
        return self._text


class PlayList:
    def __init__(self, playList: int) -> None:
        self.playlist_id = playList
        self._items: list[tuple[str, object]] = []

    def add(self, url: str, listitem: object = None, index: int = -1) -> None:
        if index < 0 or index >= len(self._items):
            self._items.append((url, listitem))
        else:
            self._items.insert(index, (url, listitem))

    def clear(self) -> None:
        self._items.clear()

    def size(self) -> int:
        return len(self._items)


class Player:
    """Kodi xbmc.Player shim capturing direct play() calls."""

    def __init__(self, core: int = PLAYER_CORE_AUTO) -> None:
        self._playing = False

    def play(
        self,
        item: str = "",
        listitem: object = None,
        windowed: bool = False,
        startpos: int = -1,
    ) -> None:
        url = item if isinstance(item, str) else ""
        if not url and listitem is not None and hasattr(listitem, "getPath"):
            url = listitem.getPath()
        meta = listitem.to_dict() if listitem is not None and hasattr(listitem, "to_dict") else {}
        if url:
            meta["url"] = url
            STATE.resolved_url = meta
            STATE.succeeded = True
        self._playing = bool(url)

    def stop(self) -> None:
        self._playing = False

    def isPlaying(self) -> bool:
        return self._playing

    def isPlayingVideo(self) -> bool:
        return self._playing


class Monitor:
    def __init__(self) -> None:
        pass

    def abortRequested(self) -> bool:
        return STATE.abort_requested

    def waitForAbort(self, timeout: float = 0.0) -> bool:
        if timeout > 0:
            time.sleep(min(float(timeout), 0.1))
        return STATE.abort_requested

    def onSettingsChanged(self) -> None:
        pass
