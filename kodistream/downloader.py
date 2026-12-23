"""Multiplatform video downloader supporting direct HTTP(S) with resume and HLS (.m3u8)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urljoin

from .config import ConfigStore
from .paths import clean_kodi_text, get_data_dir, sanitize_filename
from .runner import PluginRunner
from .stream_url import guess_extension_from_headers, parse_kodi_stream_url
from .streaming import find_ffmpeg, open_upstream_stream


@dataclass
class DownloadTask:
    id: str
    title: str
    source_url: str
    resolved_url: str = ""
    output_path: str = ""
    status: str = "queued"  # queued, resolving, downloading, paused, completed, failed, cancelled
    progress: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    eta_seconds: float | None = None
    error: str = ""
    is_hls: bool = False
    headers: dict[str, str] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


class _DownloadPaused(Exception):
    pass


class _DownloadCancelled(Exception):
    pass


class DownloadManager:
    """Manage concurrent video downloads with persistence, pause/resume, and HLS support."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        config_store: ConfigStore | None = None,
        runner: PluginRunner | None = None,
    ) -> None:
        self.data_dir = data_dir or get_data_dir()
        self.config = config_store or ConfigStore(self.data_dir)
        self.runner = runner or PluginRunner(config_store=self.config, data_dir=self.data_dir)
        self.state_path = self.data_dir / "downloads.json"
        self._lock = threading.Lock()
        self._tasks: dict[str, DownloadTask] = {}
        self._pause_flags: dict[str, threading.Event] = {}
        self._cancel_flags: dict[str, threading.Event] = {}
        self._workers: dict[str, threading.Thread] = {}
        self._load()

    def _load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            items = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(items, list):
                for raw in items:
                    task = DownloadTask(**raw)
                    if task.status in ("queued", "resolving", "downloading"):
                        task.status = "paused"
                    self._tasks[task.id] = task
        except Exception:
            pass

    def _save(self) -> None:
        ordered = sorted(self._tasks.values(), key=lambda t: t.created_at, reverse=True)
        self.state_path.write_text(
            json.dumps([asdict(t) for t in ordered], indent=2),
            encoding="utf-8",
        )

    def list_tasks(self) -> list[dict]:
        with self._lock:
            ordered = sorted(self._tasks.values(), key=lambda t: t.created_at, reverse=True)
            return [asdict(t) for t in ordered]

    def get_task(self, task_id: str) -> dict | None:
        with self._lock:
            task = self._tasks.get(task_id)
            return asdict(task) if task else None

    def start_download(
        self,
        source_url: str,
        *,
        title: str = "",
        headers: dict[str, str] | None = None,
        output_path: str | None = None,
        inputs: list | None = None,
    ) -> dict:
        task_id = uuid.uuid4().hex[:12]
        clean_title = clean_kodi_text(title) or "video"
        task = DownloadTask(
            id=task_id,
            title=clean_title,
            source_url=source_url.strip(),
            output_path=str(output_path) if output_path else "",
            status="queued",
            headers=dict(headers or {}),
        )
        with self._lock:
            self._tasks[task_id] = task
            self._pause_flags[task_id] = threading.Event()
            self._cancel_flags[task_id] = threading.Event()
            self._save()

        self._launch_worker(task_id, inputs=inputs)
        return self.get_task(task_id)  # type: ignore[return-value]

    def pause(self, task_id: str) -> dict | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return None
            if task.status in ("queued", "resolving", "downloading"):
                self._pause_flags.setdefault(task_id, threading.Event()).set()
                task.status = "paused"
                task.speed_bps = 0.0
                task.eta_seconds = None
                task.updated_at = time.time()
                self._save()
            return asdict(task)

    def resume(self, task_id: str) -> dict | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return None
            if task.status in ("paused", "failed"):
                task.status = "queued"
                task.error = ""
                task.updated_at = time.time()
                self._save()
                should_launch = True
            else:
                should_launch = False
        if should_launch:
            self._launch_worker(task_id)
        return self.get_task(task_id)

    def cancel(self, task_id: str) -> dict | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return None
            self._cancel_flags.setdefault(task_id, threading.Event()).set()
            if task.status not in ("completed",):
                worker = self._workers.get(task_id)
                if task.output_path and not (worker and worker.is_alive()):
                    self._delete_partial(task_id, Path(task.output_path))
                task.status = "cancelled"
                task.speed_bps = 0.0
                task.eta_seconds = None
                task.updated_at = time.time()
                self._save()
            return asdict(task)

    def remove(self, task_id: str) -> bool:
        self.cancel(task_id)
        with self._lock:
            removed = self._tasks.pop(task_id, None) is not None
            self._pause_flags.pop(task_id, None)
            self._cancel_flags.pop(task_id, None)
            self._save()
            return removed

    @staticmethod
    def _delete_partial(task_id: str, output_path: Path) -> None:
        output_path.with_name(output_path.name + ".part").unlink(missing_ok=True)
        shutil.rmtree(output_path.parent / f".hls_{task_id}", ignore_errors=True)

    def _launch_worker(self, task_id: str, inputs: list | None = None) -> None:
        with self._lock:
            t = threading.Thread(
                target=self._run_task,
                args=(task_id, inputs, self._workers.get(task_id)),
                daemon=True,
                name=f"kodi-dl-{task_id}",
            )
            self._workers[task_id] = t
            t.start()

    def _stopped(self, task_id: str, status: str) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task and task.status != "queued":  # else resumed in the meantime
                task.status = status
                task.speed_bps = 0.0
                task.eta_seconds = None
                self._save()

    def _update_task(self, task_id: str, **changes) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return
            for k, v in changes.items():
                setattr(task, k, v)
            task.updated_at = time.time()
            self._save()

    def _check_control(self, task_id: str) -> None:
        cancel_ev = self._cancel_flags.get(task_id)
        if cancel_ev and cancel_ev.is_set():
            raise _DownloadCancelled()
        pause_ev = self._pause_flags.get(task_id)
        if pause_ev and pause_ev.is_set():
            raise _DownloadPaused()

    def _run_task(
        self,
        task_id: str,
        inputs: list | None = None,
        previous: threading.Thread | None = None,
    ) -> None:
        if previous:
            previous.join()  # Paused, but may still be writing to the same file
        with self._lock:
            task = self._tasks.get(task_id)
            if not task or task.status != "queued":
                return
            if previous:
                self._pause_flags[task_id] = threading.Event()
                self._cancel_flags[task_id] = threading.Event()
            source_url = task.source_url
            existing_resolved = task.resolved_url
            existing_headers = dict(task.headers)
            existing_title = task.title
            explicit_output = task.output_path

        try:
            self._check_control(task_id)

            if existing_resolved:
                parsed = parse_kodi_stream_url(existing_resolved, extra_headers=existing_headers)
            elif source_url.startswith("plugin://"):
                self._update_task(task_id, status="resolving")
                res = self.runner.resolve_stream(source_url, inputs=inputs)
                if res["status"] != "resolved":
                    raise RuntimeError(
                        f"Could not resolve plugin URL to a direct video stream (status={res['status']})."
                    )
                parsed = parse_kodi_stream_url(res["raw_url"], extra_headers=existing_headers)
                if (existing_title == "video" or not existing_title) and res.get("meta", {}).get("label"):
                    existing_title = clean_kodi_text(res["meta"]["label"])
            else:
                parsed = parse_kodi_stream_url(source_url, extra_headers=existing_headers)

            self._update_task(
                task_id,
                title=existing_title,
                resolved_url=parsed.url,
                headers=parsed.headers,
                is_hls=parsed.is_hls,
                status="downloading",
            )

            target_path = self._determine_output_path(
                task_id,
                explicit_output=explicit_output,
                title=existing_title,
                url=parsed.url,
                is_hls=parsed.is_hls,
            )

            if parsed.is_hls:
                self._download_hls(task_id, parsed.url, parsed.headers, target_path)
            else:
                self._download_direct(task_id, parsed.url, parsed.headers, target_path)

            self._update_task(
                task_id,
                status="completed",
                progress=100.0,
                speed_bps=0.0,
                eta_seconds=0.0,
            )
        except _DownloadPaused:
            self._stopped(task_id, "paused")
        except _DownloadCancelled:
            self._stopped(task_id, "cancelled")
        except Exception as exc:
            self._update_task(
                task_id,
                status="failed",
                error=str(exc),
                speed_bps=0.0,
                eta_seconds=None,
            )

    def _determine_output_path(
        self,
        task_id: str,
        *,
        explicit_output: str,
        title: str,
        url: str,
        is_hls: bool,
    ) -> Path:
        if explicit_output:
            p = Path(explicit_output).expanduser().resolve()
            p.parent.mkdir(parents=True, exist_ok=True)
            return p

        cfg = self.config.get()
        dl_dir = Path(cfg.download_dir).expanduser().resolve()
        dl_dir.mkdir(parents=True, exist_ok=True)

        ext = ".mp4" if is_hls else guess_extension_from_headers(url)
        stem = sanitize_filename(title, fallback="video")
        if stem.lower().endswith(ext.lower()):
            stem = stem[: -len(ext)]

        with self._lock:
            # Other downloads may not have written their file yet
            taken = {
                t.output_path
                for t in self._tasks.values()
                if t.id != task_id and t.status not in ("completed", "cancelled")
            }
            candidate = dl_dir / f"{stem}{ext}"
            counter = 1
            while (
                candidate.exists()
                or candidate.with_name(candidate.name + ".part").exists()
                or str(candidate) in taken
            ):
                candidate = dl_dir / f"{stem}_{counter}{ext}"
                counter += 1
            if task_id in self._tasks:
                self._tasks[task_id].output_path = str(candidate)
                self._save()
        return candidate

    def _download_direct(
        self,
        task_id: str,
        url: str,
        headers: dict[str, str],
        target_path: Path,
    ) -> None:
        cfg = self.config.get()
        part_path = target_path.with_name(target_path.name + ".part")
        existing_bytes = part_path.stat().st_size if part_path.exists() else 0

        range_hdr = f"bytes={existing_bytes}-" if existing_bytes > 0 else None
        try:
            resp = open_upstream_stream(
                url,
                headers,
                range_header=range_hdr,
                verify_ssl=cfg.verify_ssl,
                timeout=30,
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and existing_bytes > 0:
                # Already downloaded or server rejected range; restart cleanly
                existing_bytes = 0
                part_path.unlink(missing_ok=True)
                resp = open_upstream_stream(url, headers, verify_ssl=cfg.verify_ssl, timeout=30)
            else:
                raise

        with resp:
            status_code = getattr(resp, "status", 200)
            if existing_bytes > 0 and status_code != 206:
                existing_bytes = 0
                mode = "wb"
            else:
                mode = "ab" if existing_bytes > 0 else "wb"

            content_len = resp.headers.get("Content-Length")
            content_range = resp.headers.get("Content-Range")
            total_bytes = 0
            if content_range and "/" in content_range:
                try:
                    total_bytes = int(content_range.rsplit("/", 1)[1])
                except ValueError:
                    total_bytes = 0
            elif content_len and content_len.isdigit():
                total_bytes = existing_bytes + int(content_len)

            # Update extension if server returned a clearer Content-Type and file was not explicitly named
            if existing_bytes == 0 and not part_path.exists():
                ctype = resp.headers.get("Content-Type")
                guessed = guess_extension_from_headers(url, ctype)
                if guessed and target_path.suffix.lower() != guessed.lower():
                    new_target = target_path.with_suffix(guessed)
                    if not new_target.exists():
                        target_path = new_target
                        part_path = target_path.with_name(target_path.name + ".part")
                        self._update_task(task_id, output_path=str(target_path))

            downloaded = existing_bytes
            start_time = time.monotonic()
            last_report = start_time
            bytes_since_start = 0

            with open(part_path, mode) as fp:
                while True:
                    try:
                        self._check_control(task_id)
                    except _DownloadCancelled:
                        fp.close()
                        part_path.unlink(missing_ok=True)
                        raise
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    fp.write(chunk)
                    downloaded += len(chunk)
                    bytes_since_start += len(chunk)

                    now = time.monotonic()
                    if now - last_report >= 0.25:
                        elapsed = max(0.05, now - start_time)
                        speed = bytes_since_start / elapsed
                        progress = (downloaded / total_bytes * 100.0) if total_bytes > 0 else 0.0
                        eta = ((total_bytes - downloaded) / speed) if (total_bytes > 0 and speed > 0) else None
                        self._update_task(
                            task_id,
                            downloaded_bytes=downloaded,
                            total_bytes=total_bytes,
                            progress=round(min(progress, 99.9), 2),
                            speed_bps=round(speed, 1),
                            eta_seconds=round(eta, 1) if eta is not None else None,
                        )
                        last_report = now

        if downloaded < total_bytes:
            self._update_task(task_id, downloaded_bytes=downloaded, total_bytes=total_bytes)
            raise RuntimeError(
                f"The server stopped after {downloaded} of {total_bytes} bytes. "
                "Use Resume / Retry to download the rest."
            )

        shutil.move(str(part_path), str(target_path))
        final_size = target_path.stat().st_size if target_path.exists() else downloaded
        self._update_task(
            task_id,
            downloaded_bytes=final_size,
            total_bytes=final_size or total_bytes,
            progress=100.0,
        )

    def _download_hls(
        self,
        task_id: str,
        manifest_url: str,
        headers: dict[str, str],
        target_path: Path,
    ) -> None:
        cfg = self.config.get()
        media_url, segments, init_url, key_info = self._resolve_hls_segments(
            manifest_url, headers, verify_ssl=cfg.verify_ssl
        )

        if not segments:
            raise RuntimeError("No media segments found in HLS playlist.")

        if key_info and key_info.get("method", "NONE").upper() != "NONE":
            method = key_info["method"].upper()
            if method != "AES-128":
                ffmpeg = find_ffmpeg()
                if ffmpeg:
                    self._download_hls_ffmpeg(task_id, media_url, headers, target_path, ffmpeg)
                    return
                raise RuntimeError(f"Unsupported HLS encryption '{method}' without ffmpeg.")

        tmp_dir = target_path.parent / f".hls_{task_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        raw_output = target_path.with_suffix(".ts") if target_path.suffix.lower() == ".mp4" else target_path

        try:
            key_bytes = b""
            if key_info and key_info.get("method", "").upper() == "AES-128" and key_info.get("uri"):
                with open_upstream_stream(key_info["uri"], headers, verify_ssl=cfg.verify_ssl) as kr:
                    key_bytes = kr.read()

            init_bytes = b""
            if init_url:
                with open_upstream_stream(init_url, headers, verify_ssl=cfg.verify_ssl) as ir:
                    init_bytes = ir.read()

            total_segments = len(segments)
            completed_count = 0
            downloaded_bytes = 0
            start_time = time.monotonic()

            def _fetch_seg(idx: int, seg_url: str) -> tuple[int, Path, int]:
                self._check_control(task_id)
                seg_file = tmp_dir / f"seg_{idx:06d}.bin"
                if seg_file.exists() and seg_file.stat().st_size > 0:
                    return idx, seg_file, seg_file.stat().st_size
                with open_upstream_stream(seg_url, headers, verify_ssl=cfg.verify_ssl, timeout=30) as sr:
                    data = sr.read()
                if key_bytes:
                    data = self._decrypt_aes128(data, key_bytes, idx, key_info.get("iv"))
                seg_file.write_bytes(data)
                return idx, seg_file, len(data)

            max_workers = max(1, min(cfg.max_concurrent_segment_downloads, 8))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [pool.submit(_fetch_seg, i, s) for i, s in enumerate(segments)]
                for fut in as_completed(futures):
                    self._check_control(task_id)
                    _, _, sz = fut.result()
                    completed_count += 1
                    downloaded_bytes += sz
                    elapsed = max(0.05, time.monotonic() - start_time)
                    speed = downloaded_bytes / elapsed
                    progress = (completed_count / total_segments) * 100.0
                    self._update_task(
                        task_id,
                        downloaded_bytes=downloaded_bytes,
                        progress=round(min(progress, 99.0), 2),
                        speed_bps=round(speed, 1),
                    )

            ffmpeg = find_ffmpeg()
            assembled_path = raw_output
            with open(assembled_path, "wb") as out_fp:
                if init_bytes:
                    out_fp.write(init_bytes)
                for idx in range(total_segments):
                    seg_file = tmp_dir / f"seg_{idx:06d}.bin"
                    out_fp.write(seg_file.read_bytes())

            if ffmpeg and assembled_path != target_path:
                proc = subprocess.run(
                    [
                        ffmpeg,
                        "-y",
                        "-i",
                        str(assembled_path),
                        "-c",
                        "copy",
                        "-bsf:a",
                        "aac_adtstoasc",
                        str(target_path),
                    ],
                    capture_output=True,
                    text=True,
                )
                if proc.returncode == 0 and target_path.exists():
                    assembled_path.unlink(missing_ok=True)
                else:
                    # Keep the playable .ts file if remuxing failed
                    self._update_task(task_id, output_path=str(assembled_path))
            elif assembled_path != target_path:
                self._update_task(task_id, output_path=str(assembled_path))
        finally:
            if not self._pause_flags.get(task_id, threading.Event()).is_set():
                shutil.rmtree(tmp_dir, ignore_errors=True)

    def _download_hls_ffmpeg(
        self,
        task_id: str,
        media_url: str,
        headers: dict[str, str],
        target_path: Path,
        ffmpeg_bin: str,
    ) -> None:
        cmd = [ffmpeg_bin, "-y"]
        if headers:
            hdr = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
            cmd.extend(["-headers", hdr])
        cmd.extend(["-i", media_url, "-c", "copy", str(target_path)])
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        while proc.poll() is None:
            try:
                self._check_control(task_id)
            except (_DownloadPaused, _DownloadCancelled):
                proc.terminate()
                raise
            time.sleep(0.3)
        if proc.returncode != 0:
            err = proc.stderr.read() if proc.stderr else f"ffmpeg exited {proc.returncode}"
            raise RuntimeError(err)

    @staticmethod
    def _decrypt_aes128(data: bytes, key: bytes, seq_idx: int, iv_hex: str | None) -> bytes:
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            from cryptography.hazmat.primitives import padding
        except ImportError as exc:
            raise RuntimeError(
                "AES-128 encrypted HLS requires the 'cryptography' package (pip install cryptography) or ffmpeg."
            ) from exc

        if iv_hex:
            clean = iv_hex.lower().removeprefix("0x").zfill(32)
            iv = bytes.fromhex(clean)
        else:
            iv = seq_idx.to_bytes(16, "big")

        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        padded = decryptor.update(data) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        return unpadder.update(padded) + unpadder.finalize()

    @staticmethod
    def _resolve_hls_segments(
        manifest_url: str,
        headers: dict[str, str],
        *,
        verify_ssl: bool = True,
    ) -> tuple[str, list[str], str | None, dict | None]:
        with open_upstream_stream(manifest_url, headers, verify_ssl=verify_ssl, timeout=25) as resp:
            eff_url = resp.geturl()
            text = resp.read().decode("utf-8", errors="replace")

        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        # Detect master playlist and pick highest bandwidth variant
        if any(ln.startswith("#EXT-X-STREAM-INF") for ln in lines):
            best_bw = -1
            best_url = ""
            for i, ln in enumerate(lines):
                if ln.startswith("#EXT-X-STREAM-INF"):
                    m_bw = re.search(r"BANDWIDTH=(\d+)", ln)
                    bw = int(m_bw.group(1)) if m_bw else 0
                    for j in range(i + 1, len(lines)):
                        if not lines[j].startswith("#"):
                            if bw >= best_bw:
                                best_bw = bw
                                best_url = urljoin(eff_url, lines[j])
                            break
            if best_url:
                return DownloadManager._resolve_hls_segments(
                    best_url, headers, verify_ssl=verify_ssl
                )

        segments: list[str] = []
        init_url: str | None = None
        key_info: dict | None = None

        for ln in lines:
            if ln.startswith("#EXT-X-MAP:"):
                m_uri = re.search(r'URI="([^"]+)"', ln)
                if m_uri:
                    init_url = urljoin(eff_url, m_uri.group(1))
            elif ln.startswith("#EXT-X-KEY:"):
                m_method = re.search(r"METHOD=([^,]+)", ln)
                m_uri = re.search(r'URI="([^"]+)"', ln)
                m_iv = re.search(r"IV=([^,]+)", ln)
                key_info = {
                    "method": m_method.group(1).strip() if m_method else "NONE",
                    "uri": urljoin(eff_url, m_uri.group(1)) if m_uri else "",
                    "iv": m_iv.group(1).strip() if m_iv else None,
                }
            elif not ln.startswith("#"):
                segments.append(urljoin(eff_url, ln))

        return eff_url, segments, init_url, key_info
