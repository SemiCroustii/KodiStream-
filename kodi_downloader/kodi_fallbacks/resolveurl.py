"""Fallback `resolveurl` (script.module.resolveurl) compatibility shim."""

from __future__ import annotations

import re
import sys
import types
import urllib.parse
import urllib.request

import xbmcgui

__path__ = []
_PLUGIN_DIRS: list[str] = []


class ResolverError(Exception):
    """Raised when a URL cannot be resolved."""


resolver = types.ModuleType("resolveurl.resolver")
resolver.ResolverError = ResolverError
sys.modules[__name__ + ".resolver"] = resolver

_MEDIA_EXT_RE = re.compile(
    r"\.(?:mp4|m3u8|mpd|webm|mkv|mov|flv|ts|m4v|avi)(?:$|[?#])",
    re.IGNORECASE,
)
_HTML_VIDEO_PATTERNS = [
    re.compile(r'<source[^>]+src=\\?["\']([^"\'\\]+)\\?["\']', re.IGNORECASE),
    re.compile(r'<video[^>]+src=\\?["\']([^"\'\\]+)\\?["\']', re.IGNORECASE),
    re.compile(r'(?:file|src|url)\s*:\s*\\?["\']((?:https?:)?//[^"\'\\]+\.(?:mp4|m3u8|webm)[^"\'\\]*)\\?["\']', re.IGNORECASE),
    re.compile(r'((?:https?:)?//[^\s"\'<>\\]+\.(?:mp4|m3u8|webm)(?:\?[^\s"\'<>\\]*)?)', re.IGNORECASE),
]


class HostedMediaFile:
    """Minimal compatible HostedMediaFile implementation."""

    def __init__(
        self,
        url: str = "",
        host: str = "",
        media_id: str = "",
        title: str = "",
        include_disabled: bool = False,
        include_universal: bool = True,
    ) -> None:
        self._url = (url or "").strip()
        parsed = urllib.parse.urlparse(self._url.split("|", 1)[0])
        self._domain = host or parsed.netloc or ""
        self.media_id = media_id
        self.title = title or (self._domain.split(".")[0] if self._domain else self._url)
        self.include_disabled = include_disabled
        self.include_universal = include_universal

    def __bool__(self) -> bool:
        return bool(self._url)

    __nonzero__ = __bool__

    def valid_url(self) -> bool:
        return bool(self._url and self._url.startswith(("http://", "https://")))

    def get_url(self) -> str:
        return self._url

    def get_host(self) -> str:
        return self._domain

    def get_media_id(self) -> str:
        return self.media_id

    def resolve(self) -> str:
        if not self._url:
            raise ResolverError("Empty URL")

        base_url = self._url.split("|", 1)[0]
        if _MEDIA_EXT_RE.search(base_url):
            return self._url

        # Attempt lightweight direct HTML5 <video>/<source> extraction
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) KodiDownloader/0.1",
            "Referer": base_url,
        }
        try:
            req = urllib.request.Request(base_url, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if any(t in ctype for t in ("video/", "mpegurl", "octet-stream")):
                    return self._url
                html = resp.read(512 * 1024).decode("utf-8", errors="replace")
        except Exception as exc:
            raise ResolverError(f"Failed to fetch host page: {exc}") from exc

        candidates: list[str] = []
        for pat in _HTML_VIDEO_PATTERNS:
            for match in pat.findall(html):
                raw = (match[0] if isinstance(match, tuple) else match).strip()
                if not raw:
                    continue
                raw = raw.replace("\\/", "/")
                resolved = urllib.parse.urljoin(base_url, raw)
                if resolved.startswith(("http://", "https://")) and resolved not in candidates:
                    candidates.append(resolved)

        if candidates:
            # Prefer highest numeric quality indicator (e.g. 1080.mp4 over 360.mp4), keeping last match as tie-breaker
            def _quality_score(item: tuple[int, str]) -> tuple[int, int, int]:
                idx, u = item
                nums = re.findall(r"(?:^|[/_\-])(\d{3,4})(?:p)?(?:\.mp4|\.m3u8|\.webm|$)", u, re.IGNORECASE)
                q = int(nums[-1]) if nums else 0
                is_media = 1 if _MEDIA_EXT_RE.search(u.split("|", 1)[0]) else 0
                return (is_media, q, idx)

            _, best = max(enumerate(candidates), key=_quality_score)
            return f"{best}|Referer={urllib.parse.quote(base_url, safe='')}"

        raise ResolverError(
            f"No direct media URL found for '{self._domain}'. "
            "Install script.module.resolveurl for full hoster support."
        )


def add_plugin_dirs(dirs) -> None:
    if isinstance(dirs, str):
        if dirs not in _PLUGIN_DIRS:
            _PLUGIN_DIRS.append(dirs)
    elif isinstance(dirs, (list, tuple)):
        for d in dirs:
            if d not in _PLUGIN_DIRS:
                _PLUGIN_DIRS.append(str(d))


def scrape_supported(html: str, regex: str = r'''(?:src|SRC|href|HREF)=\s*["']([^'"]+)''') -> list[HostedMediaFile]:
    if not html:
        return []
    matches = re.findall(regex, html, re.DOTALL | re.IGNORECASE)
    results: list[HostedMediaFile] = []
    seen: set[str] = set()
    for raw in matches:
        url = raw[0] if isinstance(raw, tuple) else raw
        url = (url or "").strip()
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        results.append(HostedMediaFile(url=url))
    return results


def choose_source(sources: list[HostedMediaFile]) -> HostedMediaFile | None:
    if not sources:
        return None
    if len(sources) == 1:
        return sources[0]
    labels = [s.title or s._domain or s._url for s in sources]
    idx = xbmcgui.Dialog().select("Select Source", labels)
    if idx < 0 or idx >= len(sources):
        return None
    return sources[idx]


def resolve(url: str) -> str:
    return HostedMediaFile(url=url).resolve()


def display_settings() -> None:
    xbmcgui.Dialog().notification(
        "ResolveURL",
        "Using built-in ResolveURL fallback. Install script.module.resolveurl for additional hosters.",
    )
