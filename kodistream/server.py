"""Multiplatform local HTTP server exposing the Kodi Runner, Stream Proxy, Downloader, and Web UI."""

from __future__ import annotations

import json
import mimetypes
import os
import platform
import shutil
import subprocess
import threading
import time
import urllib.error
from collections import OrderedDict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from .config import ConfigStore
from .downloader import DownloadManager
from .paths import (
    clean_kodi_text,
    get_addon_data_dir,
    get_addons_dir,
    get_data_dir,
    get_temp_dir,
    get_userdata_dir,
)
from .plugins import AddonInstallError, PluginManager
from .repositories import RepositoryError, RepositoryManager
from .runner import PluginExecutionError, PluginRunner
from .streaming import (
    StreamRegistry,
    decode_target_url,
    detect_external_players,
    encode_target_url,
    find_ffmpeg,
    generate_m3u_playlist,
    has_display,
    launch_external_player,
    open_upstream_stream,
    rewrite_m3u8_manifest,
)
from .stream_url import parse_kodi_stream_url

WEB_DIR = Path(__file__).resolve().parent / "web"
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


class KodiAppContext:
    """Shared application state wired into the HTTP request handler."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = data_dir or get_data_dir()
        self.config = ConfigStore(self.data_dir)
        self.plugins = PluginManager(self.data_dir)
        self.runner = PluginRunner(
            plugin_manager=self.plugins,
            config_store=self.config,
            data_dir=self.data_dir,
        )
        self.plugins.on_change = self.runner.invalidate_worker
        self.downloads = DownloadManager(
            data_dir=self.data_dir,
            config_store=self.config,
            runner=self.runner,
        )
        self.repos = RepositoryManager(
            data_dir=self.data_dir,
            plugin_manager=self.plugins,
            config_store=self.config,
        )
        self.streams = StreamRegistry()
        self._img_cache: OrderedDict[str, tuple[str, bytes]] = OrderedDict()
        self._img_cache_lock = threading.Lock()
        self._http_session = self._build_http_session()

    @staticmethod
    def _build_http_session():
        try:
            import requests

            session = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=32)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            return session
        except Exception:
            return None


def _resolve_safe_subpath(base_dir: Path, relative_path: str) -> Path | None:
    if not relative_path:
        return None
    base = base_dir.resolve()
    p = Path(relative_path)
    try:
        resolved = p.resolve() if p.is_absolute() else (base / p).resolve()
        resolved.relative_to(base)
    except ValueError:
        return None
    return resolved if resolved.is_file() and resolved.stat().st_size > 0 else None


def _other_addon_art_url(path: str, data_dir: Path | None) -> str | None:
    """URL of an image inside another addon, given its resolved path."""
    cand = Path(path)
    if cand.suffix.lower() not in _IMAGE_SUFFIXES:
        return None
    for root, route in (
        (get_addons_dir(data_dir), "/api/addons/"),
        (get_userdata_dir(data_dir) / "addon_data", "/api/userdata/"),
    ):
        try:
            parts = cand.relative_to(root.resolve()).parts
        except ValueError:
            continue
        if len(parts) >= 2:
            return f"{route}{quote(parts[0])}/asset?path={quote('/'.join(parts[1:]))}"
    return None


def _normalize_art_dict(
    addon_id: str,
    addon_path: str,
    art: dict | None,
    data_dir: Path | None = None,
    *,
    _roots: tuple[Path, Path, Path] | None = None,
    _cache: dict[str, str | None] | None = None,
) -> dict:
    if not isinstance(art, dict):
        return {}
    out: dict[str, str] = {}
    if _roots is not None:
        base, userdata_base, temp_base = _roots
    else:
        base = Path(addon_path).resolve()
        userdata_base = get_addon_data_dir(addon_id, data_dir).resolve()
        temp_base = get_temp_dir(data_dir).resolve()

    base_str = str(base)
    userdata_str = str(userdata_base)
    temp_str = str(temp_base)
    addon_prefix = f"/api/addons/{quote(addon_id)}/asset?path="
    userdata_prefix = f"/api/userdata/{quote(addon_id)}/asset?path="

    for key, val in art.items():
        if not val:
            continue
        sval = str(val).strip()
        if _cache is not None and sval in _cache:
            cached_val = _cache[sval]
            if cached_val:
                out[key] = cached_val
            continue

        normalized: str | None = None
        if sval.startswith("//"):
            sval_http = "https:" + sval
            normalized = f"/api/image-proxy?u={quote(encode_target_url(sval_http), safe='')}"
        elif sval.startswith(("http://", "https://")):
            normalized = f"/api/image-proxy?u={quote(encode_target_url(sval), safe='')}"
        elif sval.startswith("data:"):
            normalized = sval
        else:
            is_abs = os.path.isabs(sval)
            # Roots are resolved, so resolve symlinks and Windows short names here too
            cand_addon = os.path.realpath(sval if is_abs else os.path.join(base_str, sval))
            try:
                rel_addon = Path(cand_addon).relative_to(base)
                if os.path.isfile(cand_addon) and os.path.getsize(cand_addon) > 0:
                    normalized = f"{addon_prefix}{quote(rel_addon.as_posix())}"
            except ValueError:
                pass

            if normalized is None and is_abs:
                for root_path, root_str, route_prefix in (
                    (userdata_base, userdata_str, userdata_prefix),
                    (temp_base, temp_str, "/api/temp-asset?path="),
                ):
                    try:
                        rel = Path(cand_addon).relative_to(root_path)
                        normalized = f"{route_prefix}{quote(rel.as_posix())}"
                        break
                    except ValueError:
                        continue

            if normalized is None and is_abs:
                normalized = _other_addon_art_url(cand_addon, data_dir)

        if _cache is not None:
            _cache[sval] = normalized
        if normalized:
            out[key] = normalized
    return out


def _open_path_in_os_explorer(target_path: Path) -> None:
    folder = target_path if target_path.is_dir() else target_path.parent
    if not has_display():
        raise FileNotFoundError(f"KodiStream can't open a folder window here. The folder is {folder}")
    system = platform.system()
    if system == "Windows":
        if target_path.is_file():
            subprocess.Popen(["explorer", "/select,", str(target_path)])
        else:
            os.startfile(str(folder))  # type: ignore[attr-defined]
    elif system == "Darwin":
        if target_path.is_file():
            subprocess.Popen(["open", "-R", str(target_path)])
        else:
            subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])


class KodiRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler for Web UI static files, REST API, and video stream proxy."""

    server_version = "KodiStream/0.1"
    protocol_version = "HTTP/1.1"

    @property
    def ctx(self) -> KodiAppContext:
        return self.server.app_ctx  # type: ignore[attr-defined]

    def log_message(self, format: str, *args) -> None:
        # Keep console output clean unless debugging
        if os.environ.get("KODISTREAM_DEBUG") or os.environ.get("KODI_DOWNLOADER_DEBUG"):
            super().log_message(format, *args)

    def _send_json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._safe_write(body)

    def _send_error_json(self, message: str, status: int = 400) -> None:
        self._send_json({"error": message}, status=status)

    def _read_body_bytes(self, max_bytes: int = 128 * 1024 * 1024) -> bytes:
        length_hdr = self.headers.get("Content-Length")
        if not length_hdr:
            return b""
        length = int(length_hdr)
        if length > max_bytes:
            raise ValueError("Request body exceeds maximum allowed size.")
        return self.rfile.read(length)

    def _read_json_body(self) -> dict:
        raw = self._read_body_bytes(max_bytes=4 * 1024 * 1024)
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Expected JSON object.")
        return data

    def _safe_write(self, data: bytes) -> bool:
        try:
            self.wfile.write(data)
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return False

    def _serve_static_file(
        self,
        path: Path,
        content_type: str | None = None,
        cache_seconds: int = 0,
    ) -> None:
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        data = path.read_bytes()
        ctype = content_type or mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if cache_seconds > 0:
            self.send_header("Cache-Control", f"public, max-age={cache_seconds}")
        self.end_headers()
        self._safe_write(data)

    # ------------------------------------------------------------------ GET
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            self._serve_static_file(WEB_DIR / "index.html", "text/html; charset=utf-8")
            return

        if path.startswith("/assets/"):
            rel = path[len("/assets/") :]
            candidate = (WEB_DIR / rel).resolve()
            try:
                candidate.relative_to(WEB_DIR.resolve())
            except ValueError:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            self._serve_static_file(candidate)
            return

        if path == "/api/system":
            cfg = self.ctx.config.get()
            self._send_json(
                {
                    "os": platform.system(),
                    "os_release": platform.release(),
                    "data_dir": str(self.ctx.data_dir),
                    "ffmpeg_available": bool(find_ffmpeg()),
                    "external_players": detect_external_players(),
                    "config": {
                        "download_dir": cfg.download_dir,
                        "external_player": cfg.external_player,
                        "plugin_timeout_seconds": cfg.plugin_timeout_seconds,
                        "max_concurrent_segment_downloads": cfg.max_concurrent_segment_downloads,
                        "verify_ssl": cfg.verify_ssl,
                        "auto_check_updates": cfg.auto_check_updates,
                        "auto_install_updates": cfg.auto_install_updates,
                        "update_check_interval_minutes": cfg.update_check_interval_minutes,
                    },
                }
            )
            return

        if path == "/api/addons":
            addons = self.ctx.plugins.list_addons(include_modules=True)
            for addon in addons:
                aid = addon["addon_id"]
                if addon.get("icon"):
                    addon["icon_url"] = (
                        f"/api/addons/{quote(aid)}/asset?path={quote(addon['icon'])}"
                    )
                if addon.get("fanart"):
                    addon["fanart_url"] = (
                        f"/api/addons/{quote(aid)}/asset?path={quote(addon['fanart'])}"
                    )
            self._send_json({"addons": addons})
            return

        if path.startswith("/api/addons/") and path.endswith("/asset"):
            parts = path.split("/")
            if len(parts) == 5:
                addon_id = unquote(parts[3])
                rel = qs.get("path", [""])[0]
                asset = self.ctx.plugins.resolve_addon_asset(addon_id, rel)
                if asset:
                    self._serve_static_file(asset)
                    return
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        if path.startswith("/api/userdata/") and path.endswith("/asset"):
            parts = path.split("/")
            if len(parts) == 5:
                addon_id = unquote(parts[3])
                rel = qs.get("path", [""])[0]
                base_dir = get_addon_data_dir(addon_id, self.ctx.data_dir)
                asset = _resolve_safe_subpath(base_dir, rel)
                if not asset:
                    # Wait briefly if a background plugin thumbnail thread is still writing it
                    deadline = time.monotonic() + 3.5
                    while time.monotonic() < deadline:
                        asset = _resolve_safe_subpath(base_dir, rel)
                        if asset:
                            break
                        time.sleep(0.05)
                if asset:
                    self._serve_static_file(asset, cache_seconds=3600)
                    return
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        if path == "/api/temp-asset":
            rel = qs.get("path", [""])[0]
            asset = _resolve_safe_subpath(get_temp_dir(self.ctx.data_dir), rel)
            if asset:
                self._serve_static_file(asset)
                return
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        if path.startswith("/api/addons/") and path.endswith("/settings"):
            parts = path.split("/")
            if len(parts) == 5:
                addon_id = unquote(parts[3])
                try:
                    self._send_json(self.ctx.plugins.get_settings(addon_id))
                except FileNotFoundError as exc:
                    self._send_error_json(str(exc), 404)
                return

        if path.startswith("/api/progress/"):
            self._send_json(self.ctx.runner.get_progress(path[len("/api/progress/") :]))
            return

        if path == "/api/downloads":
            self._send_json({"downloads": self.ctx.downloads.list_tasks()})
            return

        if path == "/api/repos":
            self._send_json({"repositories": self.ctx.repos.list_repositories()})
            return

        if path.startswith("/api/repos/") and path.endswith("/addons"):
            parts = path.split("/")
            if len(parts) == 5:
                repo_id = unquote(parts[3])
                refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                query = qs.get("q", [""])[0]
                try:
                    cat = self.ctx.repos.get_catalog(repo_id, refresh=refresh, query=query)
                    for item in cat.get("addons", []):
                        if item.get("icon_url") and item["icon_url"].startswith(("http://", "https://")):
                            item["icon_url"] = (
                                f"/api/image-proxy?u={quote(encode_target_url(item['icon_url']), safe='')}"
                            )
                    self._send_json(cat)
                except RepositoryError as exc:
                    self._send_error_json(str(exc), 400)
                return

        if path == "/api/updates":
            self._send_json(self.ctx.repos.get_update_status())
            return

        if path == "/api/image-proxy":
            encoded = qs.get("u", [""])[0]
            if not encoded:
                self.send_error(HTTPStatus.BAD_REQUEST, "Missing image URL")
                return
            self._handle_image_proxy(encoded)
            return

        if path.startswith("/api/proxy/"):
            token = unquote(path[len("/api/proxy/") :].split("/", 1)[0])
            target_b64 = qs.get("target", [""])[0]
            self._handle_stream_proxy(token, target_b64 or None)
            return

        if path.startswith("/api/transcode/"):
            token = unquote(path[len("/api/transcode/") :].split("/", 1)[0])
            self._handle_ffmpeg_transcode(token)
            return

        if path.startswith("/api/playlist/") and path.endswith(".m3u"):
            token = unquote(path[len("/api/playlist/") : -len(".m3u")])
            session = self.ctx.streams.get(token)
            if not session:
                self.send_error(HTTPStatus.NOT_FOUND, "Stream session expired")
                return
            host = self.headers.get("Host") or "127.0.0.1"
            proxy_url = f"http://{host}/api/proxy/{quote(token)}"
            m3u = generate_m3u_playlist(session, proxy_url=proxy_url).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "audio/x-mpegurl; charset=utf-8")
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{token}.m3u"',
            )
            self.send_header("Content-Length", str(len(m3u)))
            self.end_headers()
            self._safe_write(m3u)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Endpoint not found")

    # ------------------------------------------------------------------ POST
    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            if path == "/api/system/config":
                body = self._read_json_body()
                updated = self.ctx.config.update(
                    download_dir=body.get("download_dir"),
                    external_player=body.get("external_player"),
                    plugin_timeout_seconds=body.get("plugin_timeout_seconds"),
                    max_concurrent_segment_downloads=body.get("max_concurrent_segment_downloads"),
                    verify_ssl=body.get("verify_ssl"),
                    auto_check_updates=body.get("auto_check_updates"),
                    auto_install_updates=body.get("auto_install_updates"),
                    update_check_interval_minutes=body.get("update_check_interval_minutes"),
                )
                self._send_json({"config": updated.__dict__})
                return

            if path == "/api/addons/install-url":
                body = self._read_json_body()
                zip_url = (body.get("url") or "").strip()
                if not zip_url:
                    self._send_error_json("Missing 'url' in request body.")
                    return
                installed = self.ctx.repos.install_from_zip_url(zip_url)
                self.ctx.runner.invalidate_worker(None)
                self._send_json({"installed": installed})
                return

            if path == "/api/repos":
                body = self._read_json_body()
                zip_url = (body.get("zip_url") or "").strip()
                if zip_url:
                    installed = self.ctx.repos.install_from_zip_url(zip_url)
                    self._send_json({"installed": installed, "repositories": self.ctx.repos.list_repositories()})
                    return
                repo = self.ctx.repos.add_custom_repository(
                    info_url=body.get("info_url") or "",
                    datadir_url=body.get("datadir_url") or "",
                    name=body.get("name") or "",
                    checksum_url=body.get("checksum_url") or "",
                    compressed=body.get("compressed"),
                )
                self._send_json({"repository": repo, "repositories": self.ctx.repos.list_repositories()}, status=201)
                return

            if path == "/api/repos/install":
                body = self._read_json_body()
                addon_id = (body.get("addon_id") or "").strip()
                if not addon_id:
                    self._send_error_json("Missing 'addon_id'")
                    return
                result = self.ctx.repos.install_from_repository(
                    addon_id, repo_id=body.get("repo_id") or None
                )
                self.ctx.runner.invalidate_worker(None)
                self._send_json(result)
                return

            if path.startswith("/api/repos/") and path.endswith("/refresh"):
                parts = path.split("/")
                if len(parts) == 5:
                    repo_id = unquote(parts[3])
                    cat = self.ctx.repos.get_catalog(repo_id, refresh=True)
                    self._send_json(cat)
                    return

            if path == "/api/updates/check":
                body = self._read_json_body()
                status = self.ctx.repos.check_updates(
                    refresh=bool(body.get("refresh", True)),
                    apply_auto=bool(body.get("apply", False)),
                )
                self._send_json(status)
                return

            if path == "/api/updates/apply":
                body = self._read_json_body()
                status = self.ctx.repos.apply_updates(addon_id=body.get("addon_id") or None)
                self.ctx.runner.invalidate_worker(None)
                self._send_json(status)
                return

            if path == "/api/addons/install-zip":
                ctype = (self.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype:
                    body = self._read_json_body()
                    zip_path = body.get("path", "")
                    if not zip_path:
                        self._send_error_json("Missing 'path' in request body.")
                        return
                    installed = self.ctx.plugins.install_zip(Path(zip_path))
                else:
                    raw_zip = self._read_body_bytes()
                    if not raw_zip:
                        self._send_error_json("Empty zip upload.")
                        return
                    filename = self.headers.get("X-Filename", "addon.zip")
                    installed = self.ctx.plugins.install_zip_bytes(raw_zip, filename=filename)
                self.ctx.runner.invalidate_worker(None)
                self._send_json(
                    {
                        "installed": [
                            {"addon_id": m.addon_id, "name": m.name, "version": m.version}
                            for m in installed
                        ]
                    }
                )
                return

            if path == "/api/addons/install-folder":
                body = self._read_json_body()
                folder_path = body.get("path", "")
                if not folder_path:
                    self._send_error_json("Missing 'path' in request body.")
                    return
                installed = self.ctx.plugins.install_folder(Path(folder_path))
                self.ctx.runner.invalidate_worker(None)
                self._send_json(
                    {
                        "installed": [
                            {"addon_id": m.addon_id, "name": m.name, "version": m.version}
                            for m in installed
                        ]
                    }
                )
                return

            if path.startswith("/api/addons/") and path.endswith("/settings"):
                parts = path.split("/")
                if len(parts) == 5:
                    addon_id = unquote(parts[3])
                    body = self._read_json_body()
                    updated = self.ctx.plugins.update_settings(
                        addon_id, body.get("values") or {}
                    )
                    self.ctx.runner.invalidate_worker(addon_id)
                    self._send_json(updated)
                    return

            if path.startswith("/api/progress/") and path.endswith("/cancel"):
                progress_id = path[len("/api/progress/") : -len("/cancel")]
                self._send_json({"canceled": self.ctx.runner.cancel_progress(progress_id)})
                return

            if path == "/api/browse":
                body = self._read_json_body()
                plugin_url = (body.get("url") or "").strip()
                inputs = body.get("inputs") or []
                if not plugin_url.startswith("plugin://"):
                    self._send_error_json("URL must start with 'plugin://'")
                    return
                run_res = self.ctx.runner.run(
                    plugin_url,
                    inputs=inputs,
                    progress_id=str(body.get("progress_id") or ""),
                )
                meta = self.ctx.plugins.get_addon(run_res.addon_id)
                art_roots = (
                    Path(meta.path).resolve(),
                    get_addon_data_dir(meta.addon_id, self.ctx.data_dir).resolve(),
                    get_temp_dir(self.ctx.data_dir).resolve(),
                )
                art_cache: dict[str, str | None] = {}
                items = []
                for item in run_res.items:
                    copy_item = dict(item)
                    copy_item["art"] = _normalize_art_dict(
                        meta.addon_id,
                        meta.path,
                        item.get("art"),
                        data_dir=self.ctx.data_dir,
                        _roots=art_roots,
                        _cache=art_cache,
                    )
                    items.append(copy_item)
                self._send_json(
                    {
                        "addon_id": run_res.addon_id,
                        "addon_name": meta.name,
                        "plugin_url": run_res.plugin_url,
                        "succeeded": run_res.succeeded,
                        "content": run_res.content,
                        "category": run_res.category,
                        "cache_to_disc": run_res.cache_to_disc,
                        "items": items,
                        "resolved_url": run_res.resolved_url,
                        "notifications": run_res.notifications,
                        "logs": run_res.logs,
                        "prompt": run_res.prompt,
                    }
                )
                return

            if path == "/api/stream/prepare":
                body = self._read_json_body()
                target_url = (body.get("url") or "").strip()
                title = (body.get("title") or "Stream").strip()
                headers = body.get("headers") or {}
                inputs = body.get("inputs") or []
                if not target_url:
                    self._send_error_json("Missing 'url'")
                    return

                res = self.ctx.runner.resolve_stream(target_url, inputs=inputs)
                if res["status"] != "resolved":
                    self._send_json(res)
                    return

                merged_headers = dict(res.get("headers") or {})
                merged_headers.update(headers)
                meta = res.get("meta") or {}
                resolved_title = clean_kodi_text(meta.get("label") or title)
                session = self.ctx.streams.register(
                    res["url"],
                    headers=merged_headers,
                    title=resolved_title,
                    mime_type=meta.get("mime_type", ""),
                    subtitles=meta.get("subtitles", []),
                )
                self._send_json(
                    {
                        "status": "resolved",
                        "token": session.token,
                        "proxy_url": f"/api/proxy/{quote(session.token)}",
                        "transcode_url": f"/api/transcode/{quote(session.token)}",
                        "m3u_url": f"/api/playlist/{quote(session.token)}.m3u",
                        "url": session.url,
                        "raw_url": res["raw_url"],
                        "headers": session.headers,
                        "is_hls": session.is_hls,
                        "is_dash": session.is_dash,
                        "extension": res.get("extension", ""),
                        "title": session.title,
                        "meta": meta,
                        "ffmpeg_available": bool(find_ffmpeg()),
                        "logs": res.get("logs", []),
                        "notifications": res.get("notifications", []),
                    }
                )
                return

            if path == "/api/stream/external":
                body = self._read_json_body()
                target_url = (body.get("url") or "").strip()
                title = (body.get("title") or "").strip()
                player = (body.get("player") or self.ctx.config.get().external_player).strip()
                headers = body.get("headers") or {}
                inputs = body.get("inputs") or []
                if not target_url:
                    self._send_error_json("Missing 'url'")
                    return

                res = self.ctx.runner.resolve_stream(target_url, inputs=inputs)
                if res["status"] != "resolved":
                    self._send_json(res)
                    return

                merged_headers = dict(res.get("headers") or {})
                merged_headers.update(headers)
                launched = launch_external_player(
                    res["url"],
                    player_preference=player,
                    title=title or res.get("meta", {}).get("label", ""),
                    headers=merged_headers,
                )
                self._send_json({"status": "launched", **launched})
                return

            if path == "/api/downloads":
                body = self._read_json_body()
                target_url = (body.get("url") or "").strip()
                if not target_url:
                    self._send_error_json("Missing 'url'")
                    return
                task = self.ctx.downloads.start_download(
                    target_url,
                    title=body.get("title") or "",
                    headers=body.get("headers"),
                    output_path=body.get("output_path"),
                    inputs=body.get("inputs"),
                )
                self._send_json({"download": task}, status=201)
                return

            if path.startswith("/api/downloads/"):
                parts = path.strip("/").split("/")
                if len(parts) == 4:
                    _, _, task_id, action = parts
                    if action == "pause":
                        task = self.ctx.downloads.pause(task_id)
                        if task:
                            self._send_json({"download": task})
                            return
                    elif action == "resume":
                        task = self.ctx.downloads.resume(task_id)
                        if task:
                            self._send_json({"download": task})
                            return
                    elif action == "cancel":
                        task = self.ctx.downloads.cancel(task_id)
                        if task:
                            self._send_json({"download": task})
                            return
                    elif action == "open-folder":
                        task = self.ctx.downloads.get_task(task_id)
                        if task and task.get("output_path"):
                            _open_path_in_os_explorer(Path(task["output_path"]))
                            self._send_json({"ok": True})
                            return
                        cfg_dir = Path(self.ctx.config.get().download_dir)
                        _open_path_in_os_explorer(cfg_dir)
                        self._send_json({"ok": True})
                        return
                self._send_error_json("Download action not found", 404)
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Endpoint not found")

        except (AddonInstallError, PluginExecutionError, RepositoryError, ValueError, FileNotFoundError) as exc:
            self._send_error_json(str(exc), 400)
        except Exception as exc:
            self._send_error_json(f"Server error: {exc}", 500)

    # ------------------------------------------------------------------ DELETE
    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/api/addons/"):
            addon_id = unquote(path[len("/api/addons/") :])
            try:
                self.ctx.plugins.remove_addon(addon_id)
                self.ctx.runner.invalidate_worker(addon_id)
                self._send_json({"removed": addon_id})
            except FileNotFoundError as exc:
                self._send_error_json(str(exc), 404)
            return

        if path.startswith("/api/repos/"):
            repo_id = unquote(path[len("/api/repos/") :])
            try:
                self.ctx.repos.remove_repository(repo_id)
                self._send_json({"removed": repo_id})
            except FileNotFoundError as exc:
                self._send_error_json(str(exc), 404)
            return

        if path.startswith("/api/downloads/"):
            task_id = unquote(path[len("/api/downloads/") :])
            removed = self.ctx.downloads.remove(task_id)
            if removed:
                self._send_json({"removed": task_id})
            else:
                self._send_error_json("Download not found", 404)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    # ------------------------------------------------------------------ Proxy helpers
    def _handle_image_proxy(self, encoded_url: str) -> None:
        try:
            raw_url = decode_target_url(encoded_url)
            with self.ctx._img_cache_lock:
                cached = self.ctx._img_cache.get(raw_url)
                if cached is not None:
                    self.ctx._img_cache.move_to_end(raw_url)
            if cached is not None:
                ctype, data = cached
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                self._safe_write(data)
                return

            parsed = parse_kodi_stream_url(raw_url)
            if not parsed.url.startswith(("http://", "https://")):
                self.send_error(HTTPStatus.BAD_REQUEST, "Invalid image URL")
                return
            verify_ssl = self.ctx.config.get().verify_ssl
            if self.ctx._http_session is not None:
                hdrs = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) KodiStream/0.1",
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                }
                hdrs.update(parsed.headers)
                r = self.ctx._http_session.get(
                    parsed.url, headers=hdrs, verify=verify_ssl, timeout=15
                )
                if r.status_code >= 400:
                    self.send_error(r.status_code)
                    return
                ctype = r.headers.get("Content-Type", "image/jpeg")
                data = r.content[: 10 * 1024 * 1024]
            else:
                resp = open_upstream_stream(
                    parsed.url,
                    parsed.headers,
                    verify_ssl=verify_ssl,
                    timeout=15,
                )
                with resp:
                    ctype = resp.headers.get("Content-Type", "image/jpeg")
                    data = resp.read(10 * 1024 * 1024)

            if len(data) <= 2 * 1024 * 1024:
                with self.ctx._img_cache_lock:
                    self.ctx._img_cache[raw_url] = (ctype, data)
                    self.ctx._img_cache.move_to_end(raw_url)
                    while len(self.ctx._img_cache) > 300:
                        self.ctx._img_cache.popitem(last=False)

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.end_headers()
            self._safe_write(data)
        except urllib.error.HTTPError as exc:
            self.send_error(exc.code)
        except Exception:
            self.send_error(HTTPStatus.BAD_GATEWAY, "Failed to fetch image")

    def _handle_stream_proxy(self, token: str, target_b64: str | None) -> None:
        session = self.ctx.streams.get(token)
        if not session:
            self.send_error(HTTPStatus.NOT_FOUND, "Unknown or expired stream token")
            return

        target_url = decode_target_url(target_b64) if target_b64 else session.url
        range_header = self.headers.get("Range")
        verify_ssl = self.ctx.config.get().verify_ssl

        try:
            resp = open_upstream_stream(
                target_url,
                session.headers,
                range_header=range_header,
                verify_ssl=verify_ssl,
                timeout=30,
            )
        except urllib.error.HTTPError as exc:
            self._send_error_json(f"Upstream stream error: {exc}", exc.code)
            return
        except Exception as exc:
            self._send_error_json(f"Upstream stream error: {exc}", 502)
            return

        with resp:
            eff_url = resp.geturl()
            status = getattr(resp, "status", 200)
            ctype = resp.headers.get("Content-Type", "application/octet-stream")
            is_playlist = (
                "mpegurl" in ctype.lower()
                or eff_url.lower().split("?")[0].endswith((".m3u8", ".m3u"))
            )

            if is_playlist:
                raw_text = resp.read().decode("utf-8", errors="replace")
                if raw_text.lstrip().startswith("#EXTM3U"):
                    rewritten = rewrite_m3u8_manifest(
                        raw_text,
                        eff_url,
                        f"/api/proxy/{quote(token)}",
                    ).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
                    self.send_header("Content-Length", str(len(rewritten)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self._safe_write(rewritten)
                    return
                body_bytes = raw_text.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body_bytes)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self._safe_write(body_bytes)
                return

            self.send_response(status)
            self.send_header("Content-Type", ctype)
            has_length = False
            for hdr_name in ("Content-Length", "Content-Range", "Accept-Ranges"):
                val = resp.headers.get(hdr_name)
                if val:
                    if hdr_name == "Content-Length":
                        has_length = True
                    self.send_header(hdr_name, val)
            if not has_length:
                self.close_connection = True
                self.send_header("Connection", "close")
            if not resp.headers.get("Accept-Ranges"):
                self.send_header("Accept-Ranges", "bytes")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()

            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                if not self._safe_write(chunk):
                    self.close_connection = True
                    break
            if getattr(resp, "length", None):
                # Upstream stopped early: close, or the player waits forever for the rest
                self.close_connection = True

    def _handle_ffmpeg_transcode(self, token: str) -> None:
        session = self.ctx.streams.get(token)
        if not session:
            self.send_error(HTTPStatus.NOT_FOUND, "Unknown or expired stream token")
            return
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            self._send_error_json("ffmpeg is not installed on this system.", 400)
            return

        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error"]
        if session.headers:
            hdr = "".join(f"{k}: {v}\r\n" for k, v in session.headers.items())
            cmd.extend(["-headers", hdr])
        cmd.extend(
            [
                "-i",
                session.url,
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-movflags",
                "frag_keyframe+empty_moov+default_base_moof",
                "-f",
                "mp4",
                "pipe:1",
            ]
        )

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Connection", "close")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

        try:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                if not self._safe_write(chunk):
                    break
        finally:
            proc.kill()
            proc.wait()


class KodiHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        app_ctx: KodiAppContext | None = None,
    ) -> None:
        self.app_ctx = app_ctx or KodiAppContext()
        super().__init__(server_address, KodiRequestHandler)
        self.app_ctx.repos.start_scheduler()

    def server_close(self) -> None:
        self.app_ctx.repos.stop_scheduler()
        self.app_ctx.runner.shutdown_workers()
        super().server_close()


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    data_dir: Path | None = None,
) -> KodiHTTPServer:
    ctx = KodiAppContext(data_dir=data_dir)
    return KodiHTTPServer((host, port), app_ctx=ctx)
