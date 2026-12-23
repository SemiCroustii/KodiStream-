"""Application configuration management."""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

from .paths import get_data_dir, get_default_downloads_dir


@dataclass
class AppConfig:
    download_dir: str
    external_player: str = "auto"  # auto, vlc, mpv, ffplay, or custom path
    plugin_timeout_seconds: int = 45
    max_concurrent_segment_downloads: int = 4
    verify_ssl: bool = True
    auto_check_updates: bool = True
    auto_install_updates: bool = True
    update_check_interval_minutes: int = 360

    @classmethod
    def default(cls, data_dir: Path | None = None) -> "AppConfig":
        return cls(download_dir=str(get_default_downloads_dir(data_dir)))


# Same limits as the settings page
_LIMITS = {
    "plugin_timeout_seconds": (5, 300),
    "max_concurrent_segment_downloads": (1, 12),
    "update_check_interval_minutes": (5, 10080),
}


class ConfigStore:
    """Thread-safe JSON configuration store."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = data_dir or get_data_dir()
        self.config_path = self.data_dir / "config.json"
        self._lock = threading.Lock()
        self._config = self._load()

    def _load(self) -> AppConfig:
        if self.config_path.exists():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                default = AppConfig.default(self.data_dir)
                return AppConfig(
                    download_dir=raw.get("download_dir") or default.download_dir,
                    external_player=raw.get("external_player", default.external_player),
                    plugin_timeout_seconds=int(
                        raw.get("plugin_timeout_seconds", default.plugin_timeout_seconds)
                    ),
                    max_concurrent_segment_downloads=int(
                        raw.get(
                            "max_concurrent_segment_downloads",
                            default.max_concurrent_segment_downloads,
                        )
                    ),
                    verify_ssl=bool(raw.get("verify_ssl", default.verify_ssl)),
                    auto_check_updates=bool(
                        raw.get("auto_check_updates", default.auto_check_updates)
                    ),
                    auto_install_updates=bool(
                        raw.get("auto_install_updates", default.auto_install_updates)
                    ),
                    update_check_interval_minutes=int(
                        raw.get(
                            "update_check_interval_minutes",
                            default.update_check_interval_minutes,
                        )
                    ),
                )
            except Exception:
                pass
        cfg = AppConfig.default(self.data_dir)
        self._save(cfg)
        return cfg

    def _save(self, cfg: AppConfig) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(
            json.dumps(asdict(cfg), indent=2),
            encoding="utf-8",
        )

    def get(self) -> AppConfig:
        with self._lock:
            return AppConfig(**asdict(self._config))

    def update(self, **kwargs) -> AppConfig:
        with self._lock:
            data = asdict(self._config)
            for key, value in kwargs.items():
                if key in data and value is not None:
                    if key in _LIMITS:
                        low, high = _LIMITS[key]
                        value = max(low, min(high, int(value)))
                    data[key] = value
            if not str(data["download_dir"]).strip():
                raise ValueError("The download folder is required.")
            if kwargs.get("download_dir"):
                Path(data["download_dir"]).expanduser().mkdir(parents=True, exist_ok=True)
                data["download_dir"] = str(Path(data["download_dir"]).expanduser().resolve())
            self._config = AppConfig(**data)
            self._save(self._config)
            return AppConfig(**asdict(self._config))
