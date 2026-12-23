"""Runtime bridge connecting Kodi shim calls inside a plugin subprocess to JSON output."""

from __future__ import annotations

import atexit
import json
import os
import time
from pathlib import Path


class PromptRequiredExit(SystemExit):
    """Raised internally when a plugin awaits interactive user input."""


class _RuntimeState:
    def __init__(self) -> None:
        self.output_file = os.environ.get("KODI_SHIM_OUTPUT_FILE", "")
        self.addon_id = os.environ.get("KODI_SHIM_ADDON_ID", "")
        self.addon_path = os.environ.get("KODI_SHIM_ADDON_PATH", "")
        self.data_dir = os.environ.get("KODI_SHIM_DATA_DIR", "")
        self.abort_requested = False

        raw_inputs = os.environ.get("KODI_SHIM_INPUT_QUEUE", "[]")
        try:
            initial_inputs = json.loads(raw_inputs)
            if not isinstance(initial_inputs, list):
                initial_inputs = []
        except Exception:
            initial_inputs = []

        self.input_queue: list = []
        self.items: list[dict] = []
        self.resolved_url: dict | None = None
        self.succeeded: bool = True
        self.content: str = ""
        self.category: str = ""
        self.notifications: list[dict] = []
        self.logs: list[dict] = []
        self.prompt: dict | None = None
        self._flushed = False
        self.reset(inputs=initial_inputs)

    def reset(self, *, inputs: list | None = None, progress_dir: str = "") -> None:
        self.progress_dir = progress_dir
        self._progress_written = 0.0
        self._progress_pending: dict | None = None
        self.abort_requested = False
        self.input_queue = list(inputs) if isinstance(inputs, list) else []
        self.items = []
        self.resolved_url = None
        self.succeeded = True
        self.content = ""
        self.category = ""
        self.cache_to_disc = True
        self.notifications = []
        self.logs = []
        self.prompt = None
        self._flushed = False

    def pop_input(self) -> tuple[bool, object]:
        if self.input_queue:
            return True, self.input_queue.pop(0)
        return False, None

    def request_prompt(self, prompt_data: dict) -> None:
        self.prompt = prompt_data
        self.flush()
        raise PromptRequiredExit(0)

    def write_progress(self, data: dict, *, force: bool = False) -> None:
        """Publish the progress dialog to the Web UI, which polls it while the plugin runs."""
        now = time.monotonic()
        if not self.progress_dir:
            return
        if not force and now - self._progress_written < 0.2:
            self._progress_pending = data
            return
        self._progress_pending = None
        self._progress_written = now
        target = Path(self.progress_dir) / "state.json"
        partial = target.with_suffix(".tmp")
        try:
            partial.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(partial, target)
        except OSError:
            pass  # Request already finished, or file being read (Windows)

    def progress_canceled(self) -> bool:
        # Plugins poll this while waiting: publish the last update if it came too soon after another
        if self._progress_pending is not None:
            self.write_progress(self._progress_pending)
        return bool(self.progress_dir) and os.path.exists(os.path.join(self.progress_dir, "cancel"))

    def log(self, level: str, message: str) -> None:
        self.logs.append({"level": level, "message": str(message)})

    def to_dict(self) -> dict:
        return {
            "addon_id": self.addon_id,
            "succeeded": self.succeeded,
            "content": self.content,
            "category": self.category,
            "cache_to_disc": self.cache_to_disc,
            "items": self.items,
            "resolved_url": self.resolved_url,
            "notifications": self.notifications,
            "logs": self.logs,
            "prompt": self.prompt,
        }

    def flush(self) -> None:
        if not self.output_file:
            return
        Path(self.output_file).write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self._flushed = True


STATE = _RuntimeState()
atexit.register(STATE.flush)
