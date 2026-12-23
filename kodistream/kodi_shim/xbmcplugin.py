"""Kodi `xbmcplugin` module compatibility shim."""

from __future__ import annotations

from _bridge import STATE

SORT_METHOD_NONE = 0
SORT_METHOD_LABEL = 1
SORT_METHOD_LABEL_IGNORE_THE = 2
SORT_METHOD_DATE = 3
SORT_METHOD_SIZE = 4
SORT_METHOD_FILE = 5
SORT_METHOD_DRIVE_TYPE = 6
SORT_METHOD_TRACKNUM = 7
SORT_METHOD_DURATION = 8
SORT_METHOD_TITLE = 9
SORT_METHOD_TITLE_IGNORE_THE = 10
SORT_METHOD_ARTIST = 11
SORT_METHOD_ALBUM = 13
SORT_METHOD_GENRE = 16
SORT_METHOD_VIDEO_YEAR = 17
SORT_METHOD_VIDEO_RATING = 18
SORT_METHOD_VIDEO_RUNTIME = 25
SORT_METHOD_EPISODE = 24
SORT_METHOD_UNSORTED = 40


def addDirectoryItem(
    handle: int,
    url: str,
    listitem,
    isFolder: bool = False,
    totalItems: int = 0,
) -> bool:
    item_data = listitem.to_dict() if hasattr(listitem, "to_dict") else {"label": str(listitem)}
    item_data["url"] = str(url or "")
    item_data["is_folder"] = bool(isFolder)
    if not item_data.get("is_playable") and not isFolder:
        # Non-folder items without explicit IsPlayable may still be playable streams or plugin actions
        item_data["is_playable"] = item_data.get("properties", {}).get("IsPlayable", "").lower() == "true"
    STATE.items.append(item_data)
    return True


def addDirectoryItems(handle: int, items: list, totalItems: int = 0) -> bool:
    for entry in items or []:
        if len(entry) >= 3:
            url, listitem, is_folder = entry[0], entry[1], bool(entry[2])
        elif len(entry) == 2:
            url, listitem = entry[0], entry[1]
            is_folder = False
        else:
            continue
        addDirectoryItem(handle, url, listitem, isFolder=is_folder, totalItems=totalItems)
    return True


def endOfDirectory(
    handle: int,
    succeeded: bool = True,
    updateListing: bool = False,
    cacheToDisc: bool = True,
) -> None:
    STATE.succeeded = bool(succeeded)
    STATE.cache_to_disc = bool(cacheToDisc)


def setResolvedUrl(handle: int, succeeded: bool, listitem) -> None:
    STATE.succeeded = bool(succeeded)
    if succeeded and listitem is not None:
        item_data = listitem.to_dict() if hasattr(listitem, "to_dict") else {"path": str(listitem)}
        item_data["url"] = item_data.get("path") or ""
        STATE.resolved_url = item_data


def setContent(handle: int, content: str) -> None:
    STATE.content = str(content or "")


def addSortMethod(handle: int, sortMethod: int, label2Mask: str = "") -> None:
    pass


def setPluginCategory(handle: int, category: str) -> None:
    STATE.category = str(category or "")


def setPluginFanart(
    handle: int,
    image: str = "",
    color1: str = "",
    color2: str = "",
    color3: str = "",
) -> None:
    pass
