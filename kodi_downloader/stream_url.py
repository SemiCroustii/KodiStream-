"""Kodi stream URL and pipe-delimited HTTP header parser."""

from __future__ import annotations

import mimetypes
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, unquote_plus, urlparse


@dataclass
class ParsedStreamUrl:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    raw_url: str = ""
    is_hls: bool = False
    is_dash: bool = False
    extension: str = ""

    def to_kodi_url(self) -> str:
        if not self.headers:
            return self.url
        from urllib.parse import urlencode

        return f"{self.url}|{urlencode(self.headers)}"


def parse_kodi_stream_url(raw_url: str, extra_headers: dict[str, str] | None = None) -> ParsedStreamUrl:
    """Parse a Kodi media URL such as 'https://host/v.m3u8|User-Agent=...&Referer=...'."""
    raw = (raw_url or "").strip()
    if "|" in raw:
        base_url, header_part = raw.split("|", 1)
    else:
        base_url, header_part = raw, ""

    headers: dict[str, str] = {}
    if header_part:
        for k, v in parse_qsl(header_part, keep_blank_values=True):
            key = _normalize_header_name(k)
            if key:
                headers[key] = unquote_plus(v)

    if extra_headers:
        for k, v in extra_headers.items():
            key = _normalize_header_name(k)
            if key and v is not None:
                headers.setdefault(key, str(v))

    parsed = urlparse(base_url)
    path_lower = parsed.path.lower()
    ext = ""
    if "." in path_lower.rsplit("/", 1)[-1]:
        ext = "." + path_lower.rsplit(".", 1)[-1]

    is_hls = ext in (".m3u8", ".m3u") or "m3u8" in parsed.query.lower()
    is_dash = ext == ".mpd"

    return ParsedStreamUrl(
        url=base_url,
        headers=headers,
        raw_url=raw,
        is_hls=is_hls,
        is_dash=is_dash,
        extension=ext,
    )


def _normalize_header_name(name: str) -> str:
    clean = (name or "").strip()
    if not clean:
        return ""
    canonical = {
        "user-agent": "User-Agent",
        "referer": "Referer",
        "referrer": "Referer",
        "cookie": "Cookie",
        "origin": "Origin",
        "authorization": "Authorization",
        "accept": "Accept",
        "accept-language": "Accept-Language",
        "range": "Range",
        "x-forwarded-for": "X-Forwarded-For",
    }
    return canonical.get(clean.lower(), clean)


def guess_extension_from_headers(url: str, content_type: str | None = None) -> str:
    parsed = parse_kodi_stream_url(url)
    if parsed.is_hls:
        return ".mp4"
    if parsed.extension and len(parsed.extension) <= 6:
        return parsed.extension
    if content_type:
        ctype = content_type.split(";")[0].strip().lower()
        if "mpegurl" in ctype:
            return ".mp4"
        ext = mimetypes.guess_extension(ctype)
        if ext:
            return ".mp4" if ext == ".m4v" else ext
    return ".mp4"
