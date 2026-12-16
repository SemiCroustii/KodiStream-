"""Isolated subprocess execution engine for Kodi video plugins."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .config import ConfigStore
from .paths import get_data_dir
from .plugins import PluginManager
from .stream_url import ParsedStreamUrl, parse_kodi_stream_url


class PluginExecutionError(Exception):
    """Raised when a Kodi plugin invocation fails."""


@dataclass
class PluginRunResult:
    addon_id: str
    plugin_url: str
    succeeded: bool = True
    content: str = ""
    category: str = ""
    items: list[dict] = field(default_factory=list)
    resolved_url: dict | None = None
    notifications: list[dict] = field(default_factory=list)
    logs: list[dict] = field(default_factory=list)
    prompt: dict | None = None
    stderr: str = ""
    stdout: str = ""
    exit_code: int = 0


_BOOTSTRAP_SCRIPT = """
import os
import sys
import threading
import time

shim_dir = os.environ["KODI_SHIM_DIR"]
pkg_root = os.environ["KODI_PKG_ROOT"]
addon_dir = os.environ["KODI_SHIM_ADDON_PATH"]
fallbacks_dir = os.environ.get("KODI_FALLBACKS_DIR", "")
extra_paths = [p for p in os.environ.get("KODI_MODULE_PATHS", "").split(os.pathsep) if p]

# Ensure Kodi shims and addon paths lead sys.path, while fallbacks sit after installed modules
for p in reversed([shim_dir, addon_dir, *extra_paths, pkg_root]):
    if p in sys.path:
        sys.path.remove(p)
    sys.path.insert(0, p)
if fallbacks_dir and fallbacks_dir not in sys.path:
    sys.path.append(fallbacks_dir)

entry_point = sys.argv[1]
sys.argv = sys.argv[2:]
with open(entry_point, "rb") as fp:
    code = compile(fp.read(), entry_point, "exec")
try:
    exec(
        code,
        {
            "__name__": "__main__",
            "__file__": entry_point,
            "__package__": None,
            "__cached__": None,
        },
    )
finally:
    # Allow short-lived daemon threads (e.g. plugin thumbnail cache downloads) to finish
    deadline = time.monotonic() + 3.5
    main_t = threading.main_thread()
    for t in list(threading.enumerate()):
        if t is main_t or not t.is_alive():
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        t.join(timeout=remaining)
""".strip()


class PluginRunner:
    """Invoke Kodi `plugin://` URLs inside isolated Python subprocesses."""

    def __init__(
        self,
        plugin_manager: PluginManager | None = None,
        config_store: ConfigStore | None = None,
        data_dir: Path | None = None,
    ) -> None:
        self.data_dir = data_dir or get_data_dir()
        self.plugins = plugin_manager or PluginManager(self.data_dir)
        self.config = config_store or ConfigStore(self.data_dir)
        self.shim_dir = Path(__file__).resolve().parent / "kodi_shim"
        self.fallbacks_dir = Path(__file__).resolve().parent / "kodi_fallbacks"
        self.pkg_root = Path(__file__).resolve().parent.parent

    def run(
        self,
        plugin_url: str,
        *,
        inputs: list | None = None,
        timeout: int | None = None,
    ) -> PluginRunResult:
        """Execute a plugin:// URL and return its directory items or resolved stream."""
        parsed = urlparse(plugin_url)
        if parsed.scheme != "plugin" or not parsed.netloc:
            raise PluginExecutionError(f"Invalid Kodi plugin URL: {plugin_url}")

        addon_id = parsed.netloc
        meta = self.plugins.get_addon(addon_id)
        if not meta.entry_point or not Path(meta.entry_point).is_file():
            raise PluginExecutionError(
                f"Plugin '{addon_id}' has no valid Python entry point: {meta.entry_point}"
            )

        base_url = f"plugin://{addon_id}{parsed.path or '/'}"
        handle = "1"
        query_str = f"?{parsed.query}" if parsed.query else ""

        module_paths = self.plugins.get_module_library_paths()
        exec_timeout = timeout or self.config.get().plugin_timeout_seconds

        with tempfile.NamedTemporaryFile(
            mode="w+",
            suffix=".json",
            prefix="kodi_run_",
            delete=False,
            encoding="utf-8",
        ) as tmp:
            output_file = Path(tmp.name)

        env = os.environ.copy()
        env["KODI_SHIM_DIR"] = str(self.shim_dir)
        env["KODI_FALLBACKS_DIR"] = str(self.fallbacks_dir)
        env["KODI_PKG_ROOT"] = str(self.pkg_root)
        env["KODI_MODULE_PATHS"] = os.pathsep.join(module_paths)
        env["KODI_SHIM_OUTPUT_FILE"] = str(output_file)
        env["KODI_SHIM_ADDON_ID"] = meta.addon_id
        env["KODI_SHIM_ADDON_PATH"] = meta.path
        env["KODI_SHIM_DATA_DIR"] = str(self.data_dir)
        env["KODI_SHIM_INPUT_QUEUE"] = json.dumps(inputs or [])
        env["PYTHONIOENCODING"] = "utf-8"

        existing_pp = env.get("PYTHONPATH", "")
        pp_parts = [str(self.shim_dir), str(self.pkg_root), meta.path, *module_paths]
        if existing_pp:
            pp_parts.append(existing_pp)
        pp_parts.append(str(self.fallbacks_dir))
        env["PYTHONPATH"] = os.pathsep.join(pp_parts)

        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-W",
                    "ignore::SyntaxWarning",
                    "-c",
                    _BOOTSTRAP_SCRIPT,
                    meta.entry_point,
                    base_url,
                    handle,
                    query_str,
                ],
                cwd=meta.path,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=exec_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            output_file.unlink(missing_ok=True)
            raise PluginExecutionError(
                f"Plugin '{addon_id}' timed out after {exec_timeout}s"
            ) from exc

        try:
            raw_json = output_file.read_text(encoding="utf-8").strip() if output_file.exists() else ""
        finally:
            output_file.unlink(missing_ok=True)

        data: dict = {}
        if raw_json:
            try:
                data = json.loads(raw_json)
            except json.JSONDecodeError:
                data = {}

        result = PluginRunResult(
            addon_id=meta.addon_id,
            plugin_url=plugin_url,
            succeeded=bool(data.get("succeeded", proc.returncode == 0)),
            content=data.get("content", ""),
            category=data.get("category", ""),
            items=data.get("items", []),
            resolved_url=data.get("resolved_url"),
            notifications=data.get("notifications", []),
            logs=data.get("logs", []),
            prompt=data.get("prompt"),
            stderr=proc.stderr or "",
            stdout=proc.stdout or "",
            exit_code=proc.returncode,
        )

        # Normalize item artwork paths and playable flags
        for item in result.items:
            if not item.get("is_folder") and item.get("url") and not item["url"].startswith("plugin://"):
                item["is_playable"] = True

        if proc.returncode != 0 and not result.items and not result.resolved_url and not result.prompt:
            err_detail = (proc.stderr or proc.stdout or f"Exit code {proc.returncode}").strip()
            raise PluginExecutionError(f"Plugin '{addon_id}' failed:\n{err_detail}")

        return result

    def resolve_stream(
        self,
        target_url: str,
        *,
        inputs: list | None = None,
        max_hops: int = 3,
    ) -> dict:
        """Resolve a plugin:// or direct media URL into a playable stream dictionary."""
        current_url = target_url.strip()
        extra_headers: dict[str, str] = {}
        last_item_meta: dict = {}
        logs: list[dict] = []
        notifications: list[dict] = []

        for _ in range(max_hops):
            if not current_url.startswith("plugin://"):
                parsed: ParsedStreamUrl = parse_kodi_stream_url(current_url, extra_headers=extra_headers)
                return {
                    "status": "resolved",
                    "raw_url": parsed.raw_url,
                    "url": parsed.url,
                    "headers": parsed.headers,
                    "is_hls": parsed.is_hls,
                    "is_dash": parsed.is_dash,
                    "extension": parsed.extension,
                    "meta": last_item_meta,
                    "logs": logs,
                    "notifications": notifications,
                }

            run_res = self.run(current_url, inputs=inputs)
            logs.extend(run_res.logs)
            notifications.extend(run_res.notifications)

            if run_res.prompt:
                return {
                    "status": "prompt",
                    "prompt": run_res.prompt,
                    "plugin_url": current_url,
                    "logs": logs,
                    "notifications": notifications,
                }

            if run_res.resolved_url and (
                run_res.resolved_url.get("url") or run_res.resolved_url.get("path")
            ):
                resolved = run_res.resolved_url
                last_item_meta = resolved
                props = resolved.get("properties") or {}
                for hdr_prop in (
                    "inputstream.adaptive.stream_headers",
                    "inputstream.adaptive.manifest_headers",
                    "inputstream.adaptive.common_headers",
                ):
                    stream_headers = props.get(hdr_prop, "")
                    if stream_headers:
                        parsed_props = parse_kodi_stream_url(f"http://dummy|{stream_headers}")
                        extra_headers.update(parsed_props.headers)
                current_url = resolved.get("url") or resolved.get("path") or ""
                continue

            # Some plugins add a single direct playable URL via addDirectoryItem instead of setResolvedUrl
            playable_items = [
                it for it in run_res.items if not it.get("is_folder") and it.get("url")
            ]
            if len(playable_items) == 1:
                last_item_meta = playable_items[0]
                current_url = playable_items[0]["url"]
                continue

            if run_res.items:
                return {
                    "status": "directory",
                    "items": run_res.items,
                    "plugin_url": current_url,
                    "logs": logs,
                    "notifications": notifications,
                }

            note_text = "; ".join(
                f"{n.get('heading', '')}: {n.get('message', '')}".strip(": ")
                for n in notifications
                if n.get("message") or n.get("heading")
            )
            detail = f" ({note_text})" if note_text else ""
            raise PluginExecutionError(
                f"Plugin '{run_res.addon_id}' did not return a playable URL{detail}."
            )

        raise PluginExecutionError(f"Exceeded max plugin resolution hops ({max_hops}) for {target_url}")
