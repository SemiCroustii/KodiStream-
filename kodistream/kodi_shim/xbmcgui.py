"""Kodi `xbmcgui` module compatibility shim."""

from __future__ import annotations

from _bridge import STATE

INPUT_ALPHANUM = 0
INPUT_NUMERIC = 1
INPUT_DATE = 2
INPUT_TIME = 3
INPUT_IPADDRESS = 4
INPUT_PASSWORD = 5

PASSWORD_VERIFY = 1
ALPHANUM_HIDE_INPUT = 2

NOTIFICATION_INFO = "info"
NOTIFICATION_WARNING = "warning"
NOTIFICATION_ERROR = "error"


class InfoTagVideo:
    """Kodi 20/21 InfoTagVideo compatibility stub."""

    def __init__(self, info: dict) -> None:
        self._info = info

    def setTitle(self, title: str) -> None:
        self._info["title"] = title

    def setOriginalTitle(self, originaltitle: str) -> None:
        self._info["originaltitle"] = originaltitle

    def setPlot(self, plot: str) -> None:
        self._info["plot"] = plot

    def setPlotOutline(self, plotoutline: str) -> None:
        self._info["plotoutline"] = plotoutline

    def setYear(self, year: int) -> None:
        self._info["year"] = year

    def setDuration(self, duration: int) -> None:
        self._info["duration"] = duration

    def setMediaType(self, mediatype: str) -> None:
        self._info["mediatype"] = mediatype

    def setGenres(self, genre: list[str]) -> None:
        self._info["genre"] = genre

    def setRating(self, rating: float, votes: int = 0, type: str = "", isdefault: bool = False) -> None:
        self._info["rating"] = rating

    def setTvShowTitle(self, showtitle: str) -> None:
        self._info["tvshowtitle"] = showtitle

    def setSeason(self, season: int) -> None:
        self._info["season"] = season

    def setEpisode(self, episode: int) -> None:
        self._info["episode"] = episode

    def setTagLine(self, tagline: str) -> None:
        self._info["tagline"] = tagline

    def setPremiered(self, premiered: str) -> None:
        self._info["premiered"] = premiered

    def setMpaa(self, mpaa: str) -> None:
        self._info["mpaa"] = mpaa

    def setIMDBNumber(self, imdbnumber: str) -> None:
        self._info["imdbnumber"] = imdbnumber

    def setUniqueIDs(self, values: dict, defaultuniqueid: str = "") -> None:
        self._info["uniqueid"] = values

    def setPath(self, path: str) -> None:
        self._info["path"] = path

    def addVideoStream(self, stream) -> None:
        streams = self._info.setdefault("video_streams", [])
        streams.append(
            {
                "width": getattr(stream, "width", 0),
                "height": getattr(stream, "height", 0),
                "codec": getattr(stream, "codec", ""),
            }
        )

    def addAudioStream(self, stream) -> None:
        pass

    def addSubtitleStream(self, stream) -> None:
        pass


class ListItem:
    """Kodi xbmcgui.ListItem shim."""

    def __init__(
        self,
        label: str = "",
        label2: str = "",
        path: str = "",
        offscreen: bool = False,
    ) -> None:
        self._label = label or ""
        self._label2 = label2 or ""
        self._path = path or ""
        self._art: dict[str, str] = {}
        self._info: dict[str, dict] = {}
        self._properties: dict[str, str] = {}
        self._stream_info: dict[str, dict] = {}
        self._mime_type = ""
        self._subtitles: list[str] = []
        self._context_menu: list[tuple[str, str]] = []
        self._video_tag = InfoTagVideo(self._info.setdefault("video", {}))

    def setLabel(self, label: str) -> None:
        self._label = str(label)

    def getLabel(self) -> str:
        return self._label

    def setLabel2(self, label: str) -> None:
        self._label2 = str(label)

    def getLabel2(self) -> str:
        return self._label2

    def setPath(self, path: str) -> None:
        self._path = str(path)

    def getPath(self) -> str:
        return self._path

    def setArt(self, dictionary: dict) -> None:
        if isinstance(dictionary, dict):
            for k, v in dictionary.items():
                if v:
                    self._art[str(k)] = str(v)

    def getArt(self, key: str) -> str:
        return self._art.get(key, "")

    def setInfo(self, type: str, infoLabels: dict) -> None:
        if isinstance(infoLabels, dict):
            bucket = self._info.setdefault(str(type).lower(), {})
            bucket.update(infoLabels)

    def getVideoInfoTag(self) -> InfoTagVideo:
        return self._video_tag

    def setProperty(self, key: str, value: str) -> None:
        self._properties[str(key)] = "" if value is None else str(value)

    def setProperties(self, dictionary: dict) -> None:
        if isinstance(dictionary, dict):
            for k, v in dictionary.items():
                self.setProperty(str(k), v)

    def getProperty(self, key: str) -> str:
        return self._properties.get(str(key), "")

    def addStreamInfo(self, cType: str, dictionary: dict) -> None:
        if isinstance(dictionary, dict):
            self._stream_info[str(cType)] = dict(dictionary)

    def setMimeType(self, mimetype: str) -> None:
        self._mime_type = str(mimetype or "")

    def setContentLookup(self, enable: bool) -> None:
        pass

    def setSubtitles(self, subtitleFiles: list[str]) -> None:
        if isinstance(subtitleFiles, (list, tuple)):
            self._subtitles = [str(s) for s in subtitleFiles]

    def addContextMenuItems(self, items: list, replaceItems: bool = False) -> None:
        if replaceItems:
            self._context_menu = []
        for entry in items or []:
            if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                self._context_menu.append((str(entry[0]), str(entry[1])))

    def setIsFolder(self, isFolder: bool) -> None:
        self._properties["_is_folder"] = "true" if isFolder else "false"

    def to_dict(self) -> dict:
        video_info = self._info.get("video", {})
        is_playable = self._properties.get("IsPlayable", "").lower() == "true"
        return {
            "label": self._label or str(video_info.get("title", "")),
            "label2": self._label2,
            "path": self._path,
            "art": dict(self._art),
            "info": dict(video_info),
            "properties": dict(self._properties),
            "stream_info": dict(self._stream_info),
            "mime_type": self._mime_type,
            "subtitles": list(self._subtitles),
            "is_playable": is_playable,
        }


class Dialog:
    """Kodi xbmcgui.Dialog shim with interactive Web UI prompt forwarding."""

    def notification(
        self,
        heading: str,
        message: str,
        icon: str = NOTIFICATION_INFO,
        time: int = 5000,
        sound: bool = True,
    ) -> None:
        STATE.notifications.append(
            {"heading": str(heading), "message": str(message), "icon": str(icon)}
        )

    def ok(self, heading: str, message: str = "", line2: str = "", line3: str = "") -> bool:
        combined = "\n".join(p for p in (message, line2, line3) if p)
        STATE.notifications.append(
            {"heading": str(heading), "message": combined, "icon": "info"}
        )
        return True

    def yesno(
        self,
        heading: str,
        message: str = "",
        nolabel: str = "No",
        yeslabel: str = "Yes",
        autoclose: int = 0,
        defaultbutton: int = 0,
    ) -> bool:
        has_val, value = STATE.pop_input()
        if has_val:
            return bool(value)
        STATE.request_prompt(
            {
                "type": "select",
                "heading": str(heading),
                "message": str(message),
                "options": [
                    {"index": 1, "label": str(yeslabel or "Yes")},
                    {"index": 0, "label": str(nolabel or "No")},
                ],
            }
        )
        return False

    def input(
        self,
        heading: str,
        defaultt: str = "",
        type: int = INPUT_ALPHANUM,
        option: int = 0,
        autoclose: int = 0,
    ) -> str:
        has_val, value = STATE.pop_input()
        if has_val:
            return "" if value is None else str(value)

        STATE.request_prompt(
            {
                "type": "input",
                "heading": str(heading),
                "default": str(defaultt or ""),
                "hidden": type == INPUT_PASSWORD or bool(option & ALPHANUM_HIDE_INPUT),
            }
        )
        return ""

    def numeric(self, type: int, heading: str, defaultt: str = "", bHiddenInput: bool = False) -> str:
        return self.input(heading, defaultt, option=ALPHANUM_HIDE_INPUT if bHiddenInput else 0)

    def select(
        self,
        heading: str,
        list: list,
        autoclose: int = 0,
        preselect: int = -1,
        useDetails: bool = False,
    ) -> int:
        has_val, value = STATE.pop_input()
        if has_val:
            try:
                return int(value)
            except Exception:
                return -1

        options = []
        for idx, item in enumerate(list or []):
            if hasattr(item, "getLabel"):
                options.append({"index": idx, "label": item.getLabel()})
            else:
                options.append({"index": idx, "label": str(item)})

        if not options:
            return -1
        if len(options) == 1:
            return 0

        STATE.request_prompt(
            {
                "type": "select",
                "heading": str(heading),
                "options": options,
                "preselect": preselect,
            }
        )
        return -1

    def multiselect(
        self,
        heading: str,
        options: list,
        autoclose: int = 0,
        preselect: list | None = None,
        useDetails: bool = False,
    ) -> list[int] | None:
        return list(preselect or [])

    def browse(
        self,
        type: int,
        heading: str,
        shares: str,
        mask: str = "",
        useThumbs: bool = False,
        treatAsFolder: bool = False,
        defaultt: str = "",
        enableMultiple: bool = False,
    ) -> str:
        return defaultt

    def browseSingle(
        self,
        type: int,
        heading: str,
        shares: str,
        mask: str = "",
        useThumbs: bool = False,
        treatAsFolder: bool = False,
        defaultt: str = "",
    ) -> str:
        return self.browse(
            type, heading, shares, mask=mask, useThumbs=useThumbs,
            treatAsFolder=treatAsFolder, defaultt=defaultt,
        )

    def textviewer(self, heading: str, text: str, usemono: bool = False) -> None:
        STATE.notifications.append(
            {"heading": str(heading), "message": str(text), "icon": "info"}
        )


class DialogProgress:
    """Kodi xbmcgui.DialogProgress shim shown as a progress bar in the Web UI."""

    def __init__(self) -> None:
        self._heading = ""
        self._message = ""
        self._percent = 0

    def _publish(self, active: bool, force: bool = False) -> None:
        STATE.write_progress(
            {
                "active": active,
                "heading": self._heading,
                "message": self._message,
                "percent": self._percent,
            },
            force=force,
        )

    def create(self, heading: str, message: str = "") -> None:
        self._heading = str(heading)
        self._message = str(message)
        self._percent = 0
        self._publish(True, force=True)

    def update(self, percent: int, message: str = "") -> None:
        self._percent = max(0, min(100, int(percent)))
        if message:
            self._message = str(message)
        self._publish(True)

    def close(self) -> None:
        self._publish(False, force=True)

    def iscanceled(self) -> bool:
        return STATE.progress_canceled()


class DialogProgressBG:
    """Kodi xbmcgui.DialogProgressBG stub: background progress is not shown."""

    def create(self, heading: str, message: str = "") -> None:
        pass

    def update(self, percent: int = 0, heading: str = "", message: str = "") -> None:
        pass

    def close(self) -> None:
        pass

    def isFinished(self) -> bool:
        return True

    def iscanceled(self) -> bool:
        return False


class _ControlStub:
    def __init__(self, control_id: int = 0) -> None:
        self.control_id = control_id
        self._label = ""
        self._text = ""

    def setLabel(self, label: str) -> None:
        self._label = str(label)

    def getLabel(self) -> str:
        return self._label

    def setText(self, text: str) -> None:
        self._text = str(text)

    def getText(self) -> str:
        return self._text


class Window:
    def __init__(self, existingWindowId: int = -1) -> None:
        self.window_id = existingWindowId
        self._controls: dict[int, _ControlStub] = {}
        self._properties: dict[str, str] = {}

    def getControl(self, iControlId: int) -> _ControlStub:
        if iControlId not in self._controls:
            self._controls[iControlId] = _ControlStub(iControlId)
        return self._controls[iControlId]

    def setProperty(self, key: str, value: str) -> None:
        self._properties[str(key)] = str(value)

    def getProperty(self, key: str) -> str:
        return self._properties.get(str(key), "")

    def clearProperty(self, key: str) -> None:
        self._properties.pop(str(key), None)

    def show(self) -> None:
        pass

    def close(self) -> None:
        pass

    def doModal(self) -> None:
        pass


class WindowDialog(Window):
    pass


class WindowXML(Window):
    def __init__(self, xmlFilename: str = "", scriptPath: str = "", defaultSkin: str = "Default", defaultRes: str = "720p", isMedia: bool = False) -> None:
        super().__init__()


class WindowXMLDialog(WindowXML):
    pass
