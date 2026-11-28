"""Runtime bridge connecting Kodi shim calls inside a plugin subprocess to JSON output."""

from __future__ import annotations

import atexit
import json
import os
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
            self.input_queue: list = json.loads(raw_inputs)
            if not isinstance(self.input_queue, list):
                self.input_queue = []
        except Exception:
            self.input_queue = []

        self.items: list[dict] = []
        self.resolved_url: dict | None = None
        self.succeeded: bool = True
        self.content: str = ""
        self.category: str = ""
        self.notifications: list[dict] = []
        self.logs: list[dict] = []
        self.prompt: dict | None = None
        self._flushed = False

    def pop_input(self) -> tuple[bool, object]:
        if self.input_queue:
            return True, self.input_queue.pop(0)
        return False, None

    def request_prompt(self, prompt_data: dict) -> None:
        self.prompt = prompt_data
        self.flush()
        raise PromptRequiredExit(0)

    def log(self, level: str, message: str) -> None:
        self.logs.append({"level": level, "message": str(message)})

    def flush(self) -> None:
        if not self.output_file:
            return
        payload = {
            "addon_id": self.addon_id,
            "succeeded": self.succeeded,
            "content": self.content,
            "category": self.category,
            "items": self.items,
            "resolved_url": self.resolved_url,
            "notifications": self.notifications,
            "logs": self.logs,
            "prompt": self.prompt,
        }
        Path(self.output_file).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self._flushed = True


STATE = _RuntimeState()
atexit.register(STATE.flush)
