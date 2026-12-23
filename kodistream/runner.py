"""Persistent warm worker and isolated execution engine for Kodi video plugins."""

from __future__ import annotations

import atexit
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .config import ConfigStore
from .paths import get_addon_data_dir, get_data_dir
from .plugins import PluginManager
from .stream_url import ParsedStreamUrl, parse_kodi_stream_url


# Same condition as HAS_FORK in _WORKER_SCRIPT
_HAS_FORK = hasattr(os, "fork") and sys.platform != "darwin"
_PROGRESS_ID = re.compile(r"[A-Za-z0-9]{8,64}")


class PluginExecutionError(Exception):
    """Raised when a Kodi plugin invocation fails."""


@dataclass
class PluginRunResult:
    addon_id: str
    plugin_url: str
    succeeded: bool = True
    content: str = ""
    category: str = ""
    cache_to_disc: bool = True
    items: list[dict] = field(default_factory=list)
    resolved_url: dict | None = None
    notifications: list[dict] = field(default_factory=list)
    logs: list[dict] = field(default_factory=list)
    prompt: dict | None = None
    stderr: str = ""
    stdout: str = ""
    exit_code: int = 0


_WORKER_SCRIPT = """
import ast
import io
import json
import os
import sys
import tempfile
import threading
import time
import traceback

shim_dir = os.environ["KODI_SHIM_DIR"]
pkg_root = os.environ["KODI_PKG_ROOT"]
addon_id = os.environ["KODI_SHIM_ADDON_ID"]
addon_dir = os.environ["KODI_SHIM_ADDON_PATH"]
fallbacks_dir = os.environ.get("KODI_FALLBACKS_DIR", "")
extra_paths = [p for p in os.environ.get("KODI_MODULE_PATHS", "").split(os.pathsep) if p]
idle_dir = tempfile.gettempdir()

# Ensure Kodi shims and addon paths lead sys.path, while fallbacks sit after installed modules
for p in reversed([shim_dir, addon_dir, *extra_paths, pkg_root]):
    if p in sys.path:
        sys.path.remove(p)
    sys.path.insert(0, p)
if fallbacks_dir and fallbacks_dir not in sys.path:
    sys.path.append(fallbacks_dir)

entry_point = sys.argv[1]
from _bridge import STATE, PromptRequiredExit

with open(entry_point, "rb") as fp:
    source_bytes = fp.read()
source_text = source_bytes.decode("utf-8", errors="replace")
compiled_code = compile(source_bytes, entry_point, "exec")

# macOS system libraries can crash in a forked child, e.g. when urllib reads the proxy
# settings, so macOS runs requests in-process like Windows.
HAS_FORK = hasattr(os, "fork") and sys.platform != "darwin"

# With fork (Linux/Docker), pre-import leading top-level imports once in the parent
# so each forked request runs with warm sys.modules and zero shared-state side effects.
if HAS_FORK:
    try:
        tree = ast.parse(source_text, filename=entry_point)
        import_nodes = []
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                import_nodes.append(node)
            elif isinstance(node, ast.Expr) and isinstance(getattr(node, "value", None), ast.Constant):
                continue
            else:
                break
        if import_nodes:
            sys.argv = [f"plugin://{addon_id}/", "1", ""]
            os.chdir(addon_dir)
            preload_mod = ast.Module(body=import_nodes, type_ignores=[])
            preload_code = compile(preload_mod, entry_point, "exec")
            try:
                exec(preload_code, {"__name__": "__preload__", "__file__": entry_point})
            except Exception:
                pass
            finally:
                STATE.reset()
                try:
                    os.chdir(idle_dir)
                except Exception:
                    pass
    except Exception:
        pass

ipc_out = sys.stdout
ipc_in = sys.stdin


def _execute_in_current_process(req):
    STATE.reset(inputs=req.get("inputs") or [], progress_dir=req.get("progress_dir") or "")
    sys.argv = [req["base_url"], req["handle"], req["query_str"]]
    os.chdir(addon_dir)

    buf_out = io.StringIO()
    old_stdout = sys.stdout
    sys.stdout = buf_out
    exit_code = 0
    err_text = ""

    try:
        exec(
            compiled_code,
            {
                "__name__": "__main__",
                "__file__": entry_point,
                "__package__": None,
                "__cached__": None,
            },
        )
    except PromptRequiredExit:
        exit_code = 0
    except SystemExit as exc:
        code_val = exc.code
        exit_code = int(code_val) if isinstance(code_val, int) else (0 if code_val is None else 1)
    except Exception:
        exit_code = 1
        err_text = traceback.format_exc()
    finally:
        sys.stdout = old_stdout
        try:
            os.chdir(idle_dir)
        except Exception:
            pass

    return {
        "exit_code": exit_code,
        "error": err_text,
        "stdout": buf_out.getvalue(),
        "state": STATE.to_dict(),
    }


def _wait_background_threads():
    deadline = time.monotonic() + 4.0
    main_t = threading.main_thread()
    for t in list(threading.enumerate()):
        if t is main_t or not t.is_alive():
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        t.join(timeout=remaining)


while True:
    raw_line = ipc_in.readline()
    if not raw_line:
        break
    line = raw_line.strip()
    if not line:
        continue

    req = json.loads(line)

    if HAS_FORK:
        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(read_fd)
            try:
                resp = _execute_in_current_process(req)
                payload = (json.dumps(resp, ensure_ascii=False) + "\\n").encode("utf-8")
                view = memoryview(payload)
                written = 0
                while written < len(payload):
                    written += os.write(write_fd, view[written:])
            finally:
                try:
                    os.close(write_fd)
                except Exception:
                    pass
                _wait_background_threads()
                os._exit(0)
        else:
            os.close(write_fd)
            chunks = []
            try:
                while True:
                    chunk = os.read(read_fd, 65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            finally:
                os.close(read_fd)
                threading.Thread(target=os.waitpid, args=(pid, 0), daemon=True).start()
            raw_resp = b"".join(chunks).decode("utf-8", errors="replace").strip()
            if not raw_resp:
                raw_resp = json.dumps({
                    "exit_code": 1,
                    "error": "Forked addon worker produced no response.",
                    "stdout": "",
                    "state": {},
                })
            ipc_out.write(raw_resp + "\\n")
            ipc_out.flush()
    else:
        resp = _execute_in_current_process(req)
        ipc_out.write(json.dumps(resp, ensure_ascii=False) + "\\n")
        ipc_out.flush()
""".strip()


class _AddonWorker:
    """Long-lived Python subprocess for one Kodi addon so imports stay warm in RAM."""

    def __init__(
        self,
        *,
        addon_id: str,
        addon_path: str,
        entry_point: str,
        module_paths: list[str],
        shim_dir: Path,
        fallbacks_dir: Path,
        pkg_root: Path,
        data_dir: Path,
        fingerprint: tuple[float, float],
    ) -> None:
        self.addon_id = addon_id
        self.addon_path = addon_path
        self.entry_point = entry_point
        self.module_paths = tuple(module_paths)
        self.fingerprint = fingerprint
        self.invocations = 0
        self._lock = threading.Lock()
        self._resp_queue: queue.Queue[str | None] = queue.Queue(maxsize=1)
        self._stderr_chunks: list[str] = []

        env = os.environ.copy()
        env["KODI_SHIM_DIR"] = str(shim_dir)
        env["KODI_FALLBACKS_DIR"] = str(fallbacks_dir)
        env["KODI_PKG_ROOT"] = str(pkg_root)
        env["KODI_MODULE_PATHS"] = os.pathsep.join(module_paths)
        env["KODI_SHIM_ADDON_ID"] = addon_id
        env["KODI_SHIM_ADDON_PATH"] = addon_path
        env["KODI_SHIM_DATA_DIR"] = str(data_dir)
        env["PYTHONIOENCODING"] = "utf-8"

        existing_pp = env.get("PYTHONPATH", "")
        pp_parts = [str(shim_dir), str(pkg_root), addon_path, *module_paths]
        if existing_pp:
            pp_parts.append(existing_pp)
        pp_parts.append(str(fallbacks_dir))
        env["PYTHONPATH"] = os.pathsep.join(pp_parts)

        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-u",
                "-W",
                "ignore::SyntaxWarning",
                "-c",
                _WORKER_SCRIPT,
                entry_point,
            ],
            cwd=None,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )

        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self._resp_queue.put(line)
        finally:
            try:
                self._resp_queue.put_nowait(None)
            except queue.Full:
                pass

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        try:
            for line in self.proc.stderr:
                self._stderr_chunks.append(line)
                if len(self._stderr_chunks) > 200:
                    self._stderr_chunks = self._stderr_chunks[-100:]
        except Exception:
            pass

    def is_alive(self) -> bool:
        return self.proc.poll() is None

    def execute(
        self,
        *,
        base_url: str,
        handle: str,
        query_str: str,
        inputs: list,
        timeout: int,
        progress_dir: str = "",
    ) -> dict:
        with self._lock:
            if not self.is_alive():
                raise EOFError("Addon worker exited")
            assert self.proc.stdin is not None
            while not self._resp_queue.empty():
                self._resp_queue.get_nowait()

            payload = json.dumps(
                {
                    "base_url": base_url,
                    "handle": handle,
                    "query_str": query_str,
                    "inputs": inputs,
                    "progress_dir": progress_dir,
                },
                ensure_ascii=False,
            )
            self.proc.stdin.write(payload + "\n")
            self.proc.stdin.flush()

            try:
                raw_line = self._resp_queue.get(timeout=timeout)
            except queue.Empty as exc:
                self.close()
                raise TimeoutError(f"Timed out after {timeout}s") from exc

            if raw_line is None:
                stderr_tail = "".join(self._stderr_chunks).strip()
                self.close()
                raise EOFError(stderr_tail or "Addon worker terminated unexpectedly")

            self.invocations += 1
            resp = json.loads(raw_line)
            if not resp.get("error") and self._stderr_chunks:
                resp["stderr"] = "".join(self._stderr_chunks)
                self._stderr_chunks.clear()
            else:
                resp["stderr"] = resp.get("error") or "".join(self._stderr_chunks)
                self._stderr_chunks.clear()
            return resp

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=2)
                except Exception:
                    pass
        for pipe in (self.proc.stdout, self.proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except Exception:
                pass


class PluginRunner:
    """Invoke Kodi `plugin://` URLs inside warm per-addon Python subprocesses."""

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
        self._workers: dict[str, _AddonWorker] = {}
        self._pool_lock = threading.Lock()
        self._progress_root = Path(tempfile.mkdtemp(prefix="kodistream_progress_"))
        atexit.register(shutil.rmtree, self._progress_root, ignore_errors=True)
        atexit.register(self.shutdown_workers)

    def _addon_fingerprint(self, addon_id: str, addon_path: str) -> tuple[float, float]:
        xml_p = Path(addon_path) / "addon.xml"
        settings_p = get_addon_data_dir(addon_id, self.data_dir) / "settings.json"
        m1 = xml_p.stat().st_mtime if xml_p.exists() else 0.0
        m2 = settings_p.stat().st_mtime if settings_p.exists() else 0.0
        return (m1, m2)

    def _get_worker(
        self,
        *,
        addon_id: str,
        addon_path: str,
        entry_point: str,
        module_paths: list[str],
    ) -> _AddonWorker:
        fp = self._addon_fingerprint(addon_id, addon_path)
        mod_tuple = tuple(module_paths)
        with self._pool_lock:
            existing = self._workers.get(addon_id)
            if (
                existing
                and existing.is_alive()
                and existing.entry_point == entry_point
                and existing.module_paths == mod_tuple
                and existing.fingerprint == fp
            ):
                return existing

            if existing:
                existing.close()
                self._workers.pop(addon_id, None)

            if len(self._workers) >= 6:
                oldest_id = next(iter(self._workers))
                old_w = self._workers.pop(oldest_id)
                old_w.close()

            worker = _AddonWorker(
                addon_id=addon_id,
                addon_path=addon_path,
                entry_point=entry_point,
                module_paths=module_paths,
                shim_dir=self.shim_dir,
                fallbacks_dir=self.fallbacks_dir,
                pkg_root=self.pkg_root,
                data_dir=self.data_dir,
                fingerprint=fp,
            )
            self._workers[addon_id] = worker
            return worker

    def invalidate_worker(self, addon_id: str | None = None) -> None:
        """Stop a specific addon's warm worker (or all workers when addon_id is None)."""
        with self._pool_lock:
            if addon_id:
                w = self._workers.pop(addon_id, None)
                if w:
                    w.close()
            else:
                for w in self._workers.values():
                    w.close()
                self._workers.clear()

    def shutdown_workers(self) -> None:
        self.invalidate_worker(None)

    def _progress_dir(self, progress_id: str) -> Path | None:
        """Folder shared with the plugin for one request. The ID comes from the client."""
        if not _PROGRESS_ID.fullmatch(progress_id or ""):
            return None
        return self._progress_root / progress_id

    def get_progress(self, progress_id: str) -> dict:
        """Return the progress dialog a running request is showing."""
        folder = self._progress_dir(progress_id)
        if folder:
            try:
                return json.loads((folder / "state.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        return {"active": False}

    def cancel_progress(self, progress_id: str) -> bool:
        """Report the progress dialog of a running request as canceled to its plugin."""
        folder = self._progress_dir(progress_id)
        if not folder or not folder.is_dir():
            return False
        try:
            (folder / "cancel").touch()
        except OSError:
            return False
        return True

    def run(
        self,
        plugin_url: str,
        *,
        inputs: list | None = None,
        timeout: int | None = None,
        progress_id: str = "",
    ) -> PluginRunResult:
        """Execute a plugin:// URL and return its directory items or resolved stream."""
        progress_dir = self._progress_dir(progress_id)
        if progress_dir is None:
            return self._run(plugin_url, inputs=inputs, timeout=timeout)
        progress_dir.mkdir(parents=True, exist_ok=True)
        try:
            return self._run(
                plugin_url, inputs=inputs, timeout=timeout, progress_dir=str(progress_dir)
            )
        finally:
            shutil.rmtree(progress_dir, ignore_errors=True)

    def _run(
        self,
        plugin_url: str,
        *,
        inputs: list | None = None,
        timeout: int | None = None,
        progress_dir: str = "",
    ) -> PluginRunResult:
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

        resp: dict | None = None
        for attempt in range(2):
            worker = self._get_worker(
                addon_id=meta.addon_id,
                addon_path=meta.path,
                entry_point=meta.entry_point,
                module_paths=module_paths,
            )
            was_warm_reused = worker.invocations > 0 and not _HAS_FORK
            try:
                resp = worker.execute(
                    base_url=base_url,
                    handle=handle,
                    query_str=query_str,
                    inputs=inputs or [],
                    timeout=exec_timeout,
                    progress_dir=progress_dir,
                )
                # Without fork (Windows, macOS), if an already-warm in-process worker fails due to
                # module-level state (e.g. duplicate decorator registration), retry cleanly once.
                if was_warm_reused and int(resp.get("exit_code", 0)) != 0 and attempt == 0:
                    self.invalidate_worker(meta.addon_id)
                    continue
                break
            except TimeoutError as exc:
                self.invalidate_worker(meta.addon_id)
                raise PluginExecutionError(
                    f"Plugin '{addon_id}' timed out after {exec_timeout}s"
                ) from exc
            except EOFError as exc:
                self.invalidate_worker(meta.addon_id)
                if attempt == 0:
                    continue
                raise PluginExecutionError(f"Plugin '{addon_id}' failed:\n{exc}") from exc

        assert resp is not None
        data = resp.get("state") or {}
        exit_code = int(resp.get("exit_code", 0))
        stderr_txt = resp.get("stderr") or ""

        result = PluginRunResult(
            addon_id=meta.addon_id,
            plugin_url=plugin_url,
            succeeded=bool(data.get("succeeded", exit_code == 0)),
            content=data.get("content", ""),
            category=data.get("category", ""),
            cache_to_disc=bool(data.get("cache_to_disc", True)),
            items=data.get("items", []),
            resolved_url=data.get("resolved_url"),
            notifications=data.get("notifications", []),
            logs=data.get("logs", []),
            prompt=data.get("prompt"),
            stderr=stderr_txt,
            stdout=resp.get("stdout") or "",
            exit_code=exit_code,
        )

        for item in result.items:
            if not item.get("is_folder") and item.get("url") and not item["url"].startswith("plugin://"):
                item["is_playable"] = True

        if exit_code != 0 and not result.items and not result.resolved_url and not result.prompt:
            err_detail = (stderr_txt or result.stdout or f"Exit code {exit_code}").strip()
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
