"""HTTP stream proxy, HLS manifest rewriter, FFmpeg remuxer, and external player launcher."""

from __future__ import annotations

import base64
import os
import platform
import re
import shutil
import ssl
import subprocess
import threading
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.parse import quote, urljoin

from .stream_url import parse_kodi_stream_url


@dataclass
class StreamSession:
    token: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    title: str = "Stream"
    is_hls: bool = False
    is_dash: bool = False
    mime_type: str = ""
    subtitles: list[str] = field(default_factory=list)


class StreamRegistry:
    """Thread-safe registry mapping short tokens to resolved stream sessions."""

    def __init__(self) -> None:
        self._sessions: dict[str, StreamSession] = {}
        self._lock = threading.Lock()

    def register(
        self,
        raw_url: str,
        *,
        headers: dict[str, str] | None = None,
        title: str = "Stream",
        mime_type: str = "",
        subtitles: list[str] | None = None,
    ) -> StreamSession:
        parsed = parse_kodi_stream_url(raw_url, extra_headers=headers)
        token = uuid.uuid4().hex[:16]
        session = StreamSession(
            token=token,
            url=parsed.url,
            headers=parsed.headers,
            title=title or "Stream",
            is_hls=parsed.is_hls,
            is_dash=parsed.is_dash,
            mime_type=mime_type,
            subtitles=list(subtitles or []),
        )
        with self._lock:
            # Keep bounded memory by evicting oldest sessions above 500
            if len(self._sessions) >= 500:
                oldest = next(iter(self._sessions))
                self._sessions.pop(oldest, None)
            self._sessions[token] = session
        return session

    def get(self, token: str) -> StreamSession | None:
        with self._lock:
            return self._sessions.get(token)


def encode_target_url(url: str) -> str:
    return base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")


def decode_target_url(encoded: str) -> str:
    padded = encoded + "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")


_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')


def rewrite_m3u8_manifest(
    manifest_text: str,
    base_url: str,
    proxy_prefix: str,
) -> str:
    """Rewrite all URIs inside an HLS .m3u8 playlist to route through the local proxy."""
    out_lines: list[str] = []

    def _proxify(uri: str) -> str:
        abs_url = urljoin(base_url, uri.strip())
        return f"{proxy_prefix}?target={quote(encode_target_url(abs_url), safe='')}"

    for raw_line in manifest_text.splitlines():
        line = raw_line.strip()
        if not line:
            out_lines.append(raw_line)
            continue

        if line.startswith("#"):
            if 'URI="' in line:
                rewritten = _URI_ATTR_RE.sub(
                    lambda m: f'URI="{_proxify(m.group(1))}"',
                    raw_line,
                )
                out_lines.append(rewritten)
            else:
                out_lines.append(raw_line)
        else:
            out_lines.append(_proxify(line))

    return "\n".join(out_lines) + "\n"


def build_opener(verify_ssl: bool = True) -> urllib.request.OpenerDirector:
    handlers: list = [urllib.request.HTTPCookieProcessor(CookieJar())]
    if not verify_ssl:
        ctx = ssl._create_unverified_context()
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    return urllib.request.build_opener(*handlers)


def open_upstream_stream(
    target_url: str,
    headers: dict[str, str] | None = None,
    *,
    range_header: str | None = None,
    verify_ssl: bool = True,
    timeout: int = 25,
):
    """Open an upstream HTTP/HTTPS media or manifest URL with Kodi headers."""
    req_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) KodiStream/0.1",
        "Accept": "*/*",
    }
    if headers:
        req_headers.update(headers)
    if range_header:
        req_headers["Range"] = range_header

    req = urllib.request.Request(target_url, headers=req_headers, method="GET")
    opener = build_opener(verify_ssl=verify_ssl)
    return opener.open(req, timeout=timeout)


def find_ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def has_display() -> bool:
    """False where a window can't be shown, such as in Docker."""
    return platform.system() != "Linux" or bool(
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )


def detect_external_players() -> list[dict[str, str]]:
    """Detect installed external video players across Windows, macOS, and Linux."""
    if not has_display():
        return []
    found: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    system = platform.system()

    candidates: list[tuple[str, str, list[str]]] = [
        ("mpv", "MPV Player", ["mpv"]),
        ("vlc", "VLC Media Player", ["vlc"]),
        ("ffplay", "FFplay", ["ffplay"]),
    ]

    if system == "Windows":
        program_files = [
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        win_extra = {
            "vlc": [str(Path(p) / "VideoLAN" / "VLC" / "vlc.exe") for p in program_files if p],
            "mpv": [str(Path(p) / "mpv" / "mpv.exe") for p in program_files if p],
        }
        for key, label, bins in candidates:
            bins.extend(win_extra.get(key, []))
    elif system == "Darwin":
        mac_extra = {
            "vlc": ["/Applications/VLC.app/Contents/MacOS/VLC"],
            "mpv": ["/Applications/mpv.app/Contents/MacOS/mpv", "/opt/homebrew/bin/mpv"],
        }
        for key, label, bins in candidates:
            bins.extend(mac_extra.get(key, []))
        candidates.append(
            ("iina", "IINA", ["iina", "/Applications/IINA.app/Contents/MacOS/iina-cli"])
        )

    for pid, name, bins in candidates:
        for candidate in bins:
            resolved = shutil.which(candidate) if not Path(candidate).is_absolute() else candidate
            if resolved and Path(resolved).is_file() and resolved not in seen_paths:
                seen_paths.add(resolved)
                found.append({"id": pid, "name": name, "path": resolved})
                break

    return found


def launch_external_player(
    raw_url: str,
    *,
    player_preference: str = "auto",
    title: str = "",
    headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """Launch an external video player cross-platform with stream headers."""
    parsed = parse_kodi_stream_url(raw_url, extra_headers=headers)
    players = detect_external_players()
    chosen: dict[str, str] | None = None

    if player_preference and player_preference != "auto":
        for p in players:
            if p["id"] == player_preference or p["path"] == player_preference:
                chosen = p
                break
        if not chosen and Path(player_preference).is_file():
            chosen = {
                "id": Path(player_preference).stem.lower(),
                "name": Path(player_preference).name,
                "path": player_preference,
            }
    elif players:
        chosen = players[0]

    if not chosen:
        raise FileNotFoundError(
            "No external media player found (tried mpv, vlc, ffplay; none can be used in Docker). "
            "Use the built-in web player, or open its .m3u file in your own player."
        )

    pid = chosen["id"]
    exe = chosen["path"]
    cmd = [exe]

    if pid == "mpv":
        if title:
            cmd.append(f"--force-media-title={title}")
        if parsed.headers:
            fields = ",".join(f"{k}: {v}" for k, v in parsed.headers.items())
            cmd.append(f"--http-header-fields={fields}")
        cmd.append(parsed.url)
    elif pid == "vlc":
        if title:
            cmd.append(f"--meta-title={title}")
        if "User-Agent" in parsed.headers:
            cmd.append(f"--http-user-agent={parsed.headers['User-Agent']}")
        if "Referer" in parsed.headers:
            cmd.append(f"--http-referrer={parsed.headers['Referer']}")
        cmd.append(parsed.url)
    elif pid == "ffplay":
        if title:
            cmd.extend(["-window_title", title])
        if parsed.headers:
            hdr = "".join(f"{k}: {v}\r\n" for k, v in parsed.headers.items())
            cmd.extend(["-headers", hdr])
        cmd.append(parsed.url)
    else:
        cmd.append(parsed.url)

    popen_kwargs: dict = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if platform.system() == "Windows":
        popen_kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    threading.Thread(target=proc.wait, daemon=True).start()  # Leaves no zombie process
    return {"player": chosen["name"], "path": exe, "url": parsed.url}


def generate_m3u_playlist(session: StreamSession, proxy_url: str | None = None) -> str:
    """Build an M3U playlist string for external players."""
    lines = ["#EXTM3U", f"#EXTINF:-1,{session.title}"]
    if not proxy_url:
        if "User-Agent" in session.headers:
            lines.append(f"#EXTVLCOPT:http-user-agent={session.headers['User-Agent']}")
        if "Referer" in session.headers:
            lines.append(f"#EXTVLCOPT:http-referrer={session.headers['Referer']}")
        lines.append(session.url)
    else:
        lines.append(proxy_url)
    return "\n".join(lines) + "\n"
