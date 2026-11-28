"""Sample Kodi video plugin using standard Kodi APIs."""

import sys
from urllib.parse import parse_qsl, urlencode

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin

ADDON = xbmcaddon.Addon()
BASE_URL = sys.argv[0]
HANDLE = int(sys.argv[1])
PARAMS = dict(parse_qsl(sys.argv[2].lstrip("?")))

CATALOG = [
    {
        "id": "bbb",
        "title": "Big Buck Bunny (MP4)",
        "category": "movies",
        "plot": "Blender Foundation open movie in MP4 format.",
        "year": 2008,
        "thumb": "https://upload.wikimedia.org/wikipedia/commons/c/c5/Big_buck_bunny_poster_big.jpg",
        "url": "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/BigBuckBunny.mp4",
    },
    {
        "id": "ed",
        "title": "Elephants Dream (MP4)",
        "category": "movies",
        "plot": "First Blender Foundation open movie.",
        "year": 2006,
        "thumb": "https://upload.wikimedia.org/wikipedia/commons/e/e8/Elephants_Dream_s5_both.jpg",
        "url": "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ElephantsDream.mp4",
    },
    {
        "id": "mux_hls",
        "title": "Big Buck Bunny (HLS Adaptive)",
        "category": "hls",
        "plot": "Adaptive bitrate HLS (.m3u8) test stream.",
        "year": 2008,
        "thumb": "https://upload.wikimedia.org/wikipedia/commons/c/c5/Big_buck_bunny_poster_big.jpg",
        "url": "https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8",
    },
]


def build_url(query: dict) -> str:
    return f"{BASE_URL}?{urlencode(query)}"


def show_root() -> None:
    xbmcplugin.setPluginCategory(HANDLE, "Home")
    items = [
        (ADDON.getLocalizedString(30001) or "Open Movies", {"action": "list", "cat": "movies"}),
        (ADDON.getLocalizedString(30002) or "HLS Test Streams", {"action": "list", "cat": "hls"}),
        (ADDON.getLocalizedString(30003) or "Search Catalog", {"action": "search"}),
    ]
    for label, q in items:
        li = xbmcgui.ListItem(label=label)
        xbmcplugin.addDirectoryItem(HANDLE, build_url(q), li, isFolder=True)
    xbmcplugin.endOfDirectory(HANDLE)


def show_videos(cat: str | None = None, query_text: str | None = None) -> None:
    xbmcplugin.setContent(HANDLE, "movies")
    for entry in CATALOG:
        if cat and entry["category"] != cat:
            continue
        if query_text and query_text.lower() not in entry["title"].lower():
            continue
        li = xbmcgui.ListItem(label=entry["title"])
        li.setArt({"thumb": entry["thumb"], "poster": entry["thumb"]})
        tag = li.getVideoInfoTag()
        tag.setTitle(entry["title"])
        tag.setPlot(entry["plot"])
        tag.setYear(entry["year"])
        li.setProperty("IsPlayable", "true")
        xbmcplugin.addDirectoryItem(
            HANDLE,
            build_url({"action": "play", "id": entry["id"]}),
            li,
            isFolder=False,
        )
    xbmcplugin.endOfDirectory(HANDLE)


def do_search() -> None:
    kb = xbmc.Keyboard("", "Search Open Sample Videos")
    kb.doModal()
    if kb.isConfirmed():
        show_videos(query_text=kb.getText())
    else:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)


def resolve_play(video_id: str) -> None:
    ua = ADDON.getSetting("user_agent") or "KodiSamplePlugin/1.0"
    for entry in CATALOG:
        if entry["id"] == video_id:
            stream_url = f"{entry['url']}|User-Agent={ua}"
            li = xbmcgui.ListItem(label=entry["title"], path=stream_url)
            xbmcplugin.setResolvedUrl(HANDLE, True, li)
            return
    xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())


def router() -> None:
    action = PARAMS.get("action")
    if action == "list":
        show_videos(cat=PARAMS.get("cat"))
    elif action == "search":
        do_search()
    elif action == "play":
        resolve_play(PARAMS.get("id", ""))
    else:
        show_root()


if __name__ == "__main__":
    router()
