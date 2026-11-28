"""Kodi addon repository management, dependency resolution, and automatic updates."""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urljoin

from .addon_meta import (
    RepoDirInfo,
    is_newer_version,
    parse_addon_element,
)
from .config import ConfigStore
from .paths import get_data_dir, sanitize_filename
from .plugins import PluginManager
from .streaming import open_upstream_stream


class RepositoryError(Exception):
    """Raised when a Kodi repository operation fails."""


class RepositoryManager:
    """Manage Kodi addon repositories (`xbmc.addon.repository` and custom URLs), catalogs, and updates."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        plugin_manager: PluginManager | None = None,
        config_store: ConfigStore | None = None,
    ) -> None:
        self.data_dir = data_dir or get_data_dir()
        self.plugins = plugin_manager or PluginManager(self.data_dir)
        self.config = config_store or ConfigStore(self.data_dir)
        self.custom_repos_path = self.data_dir / "repositories.json"
        self.cache_dir = self.data_dir / "repo_cache"
        self.updates_path = self.data_dir / "updates.json"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._scheduler_thread: threading.Thread | None = None

    # ------------------------------------------------------------------ Repo registry
    def _load_custom_repos(self) -> list[dict]:
        if not self.custom_repos_path.exists():
            return []
        try:
            data = json.loads(self.custom_repos_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save_custom_repos(self, repos: list[dict]) -> None:
        self.custom_repos_path.parent.mkdir(parents=True, exist_ok=True)
        self.custom_repos_path.write_text(json.dumps(repos, indent=2), encoding="utf-8")

    def list_repositories(self) -> list[dict]:
        """Return all installed repository addons plus custom URL repositories."""
        repos: list[dict] = []
        seen_ids: set[str] = set()

        for addon in self.plugins.list_addons(include_modules=True):
            if not addon.get("is_repository"):
                continue
            dirs = addon.get("repo_dirs") or []
            if not dirs:
                continue
            rid = addon["addon_id"]
            seen_ids.add(rid)
            cached = self._load_catalog_cache(rid)
            repos.append(
                {
                    "id": rid,
                    "name": addon.get("name") or rid,
                    "version": addon.get("version") or "",
                    "source": "addon",
                    "enabled": True,
                    "dirs": dirs,
                    "addon_count": len(cached.get("addons", [])) if cached else 0,
                    "last_fetched": cached.get("last_fetched") if cached else None,
                    "last_error": cached.get("last_error", "") if cached else "",
                }
            )

        for entry in self._load_custom_repos():
            rid = entry["id"]
            if rid in seen_ids:
                continue
            cached = self._load_catalog_cache(rid)
            repos.append(
                {
                    "id": rid,
                    "name": entry.get("name") or rid,
                    "version": "",
                    "source": "custom",
                    "enabled": bool(entry.get("enabled", True)),
                    "dirs": [
                        {
                            "info_url": entry["info_url"],
                            "datadir_url": entry["datadir_url"],
                            "checksum_url": entry.get("checksum_url", ""),
                            "compressed": bool(entry.get("compressed", False)),
                            "zip_format": True,
                            "min_version": "",
                        }
                    ],
                    "addon_count": len(cached.get("addons", [])) if cached else 0,
                    "last_fetched": cached.get("last_fetched") if cached else None,
                    "last_error": cached.get("last_error", "") if cached else "",
                }
            )

        return repos

    def add_custom_repository(
        self,
        *,
        info_url: str,
        datadir_url: str,
        name: str = "",
        checksum_url: str = "",
        compressed: bool | None = None,
    ) -> dict:
        info_url = info_url.strip()
        datadir_url = datadir_url.strip()
        if not info_url.startswith(("http://", "https://")):
            raise RepositoryError("info_url must start with http:// or https://")
        if not datadir_url.startswith(("http://", "https://")):
            raise RepositoryError("datadir_url must start with http:// or https://")

        parsed = urllib.parse.urlparse(info_url)
        slug = sanitize_filename(
            f"custom.{parsed.netloc}.{abs(hash(info_url)) % 100000}", fallback="custom.repo"
        )
        is_comp = bool(compressed) if compressed is not None else info_url.lower().endswith(".gz")

        with self._lock:
            repos = self._load_custom_repos()
            for existing in repos:
                if existing.get("info_url") == info_url and existing.get("datadir_url") == datadir_url:
                    return existing
            entry = {
                "id": slug,
                "name": (name or parsed.netloc or slug).strip(),
                "info_url": info_url,
                "datadir_url": datadir_url,
                "checksum_url": checksum_url.strip(),
                "compressed": is_comp,
                "enabled": True,
                "added_at": time.time(),
            }
            repos.append(entry)
            self._save_custom_repos(repos)
        return entry

    def remove_repository(self, repo_id: str) -> bool:
        with self._lock:
            repos = self._load_custom_repos()
            remaining = [r for r in repos if r.get("id") != repo_id]
            if len(remaining) != len(repos):
                self._save_custom_repos(remaining)
                self._cache_path(repo_id).unlink(missing_ok=True)
                return True
        # Otherwise try uninstalling the repository addon
        self.plugins.remove_addon(repo_id)
        self._cache_path(repo_id).unlink(missing_ok=True)
        return True

    def install_from_zip_url(self, zip_url: str) -> list[dict]:
        """Download a Kodi .zip package from a URL and install its addon(s)."""
        url = (zip_url or "").strip()
        if not url.startswith(("http://", "https://")):
            raise RepositoryError("URL must start with http:// or https://")
        verify_ssl = self.config.get().verify_ssl
        with open_upstream_stream(url, verify_ssl=verify_ssl, timeout=45) as resp:
            raw = resp.read()
        filename = Path(urllib.parse.urlparse(url).path).name or "addon.zip"
        installed = self.plugins.install_zip_bytes(raw, filename=filename)
        return [asdict(m) for m in installed]

    # ------------------------------------------------------------------ Catalog fetching
    def _cache_path(self, repo_id: str) -> Path:
        return self.cache_dir / f"{sanitize_filename(repo_id, fallback='repo')}.json"

    def _load_catalog_cache(self, repo_id: str) -> dict | None:
        p = self._cache_path(repo_id)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _save_catalog_cache(self, repo_id: str, payload: dict) -> None:
        self._cache_path(repo_id).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get_catalog(self, repo_id: str, *, refresh: bool = False, query: str = "") -> dict:
        if refresh:
            catalog = self.refresh_repository(repo_id)
        else:
            cached = self._load_catalog_cache(repo_id)
            catalog = cached if cached is not None else self.refresh_repository(repo_id)

        addons = catalog.get("addons", [])
        if query:
            q = query.strip().lower()
            addons = [
                a
                for a in addons
                if q in a.get("name", "").lower()
                or q in a.get("addon_id", "").lower()
                or q in a.get("summary", "").lower()
            ]

        installed_versions = {
            a["addon_id"]: a["version"]
            for a in self.plugins.list_addons(include_modules=True)
        }
        enriched: list[dict] = []
        for item in addons:
            copy_item = dict(item)
            inst_ver = installed_versions.get(item["addon_id"])
            copy_item["installed_version"] = inst_ver
            copy_item["update_available"] = bool(
                inst_ver and is_newer_version(item["version"], inst_ver)
            )
            enriched.append(copy_item)

        return {
            "repo_id": repo_id,
            "last_fetched": catalog.get("last_fetched"),
            "last_error": catalog.get("last_error", ""),
            "addons": enriched,
        }

    def refresh_repository(self, repo_id: str) -> dict:
        repos = {r["id"]: r for r in self.list_repositories()}
        repo = repos.get(repo_id)
        if not repo:
            raise RepositoryError(f"Repository '{repo_id}' not found")

        verify_ssl = self.config.get().verify_ssl
        merged: dict[str, dict] = {}
        errors: list[str] = []

        for d in repo.get("dirs", []):
            try:
                entries = self._fetch_repo_dir(
                    RepoDirInfo(
                        info_url=d["info_url"],
                        datadir_url=d["datadir_url"],
                        checksum_url=d.get("checksum_url", ""),
                        compressed=bool(d.get("compressed", False)),
                        zip_format=bool(d.get("zip_format", True)),
                        min_version=d.get("min_version", ""),
                    ),
                    verify_ssl=verify_ssl,
                )
                for entry in entries:
                    aid = entry["addon_id"]
                    prev = merged.get(aid)
                    if not prev or is_newer_version(entry["version"], prev["version"]):
                        merged[aid] = entry
            except Exception as exc:
                errors.append(str(exc))

        if not merged and errors:
            err_msg = "; ".join(errors)
            payload = {
                "repo_id": repo_id,
                "last_fetched": time.time(),
                "last_error": err_msg,
                "addons": [],
            }
            self._save_catalog_cache(repo_id, payload)
            raise RepositoryError(f"Failed to refresh '{repo['name']}': {err_msg}")

        addons_list = sorted(
            merged.values(),
            key=lambda a: (not a.get("is_video_plugin"), a.get("name", "").lower()),
        )
        payload = {
            "repo_id": repo_id,
            "last_fetched": time.time(),
            "last_error": "; ".join(errors) if errors else "",
            "addons": addons_list,
        }
        self._save_catalog_cache(repo_id, payload)
        return payload

    def _fetch_repo_dir(self, dir_info: RepoDirInfo, *, verify_ssl: bool) -> list[dict]:
        with open_upstream_stream(dir_info.info_url, verify_ssl=verify_ssl, timeout=25) as resp:
            raw_bytes = resp.read()

        if dir_info.checksum_url:
            with open_upstream_stream(
                dir_info.checksum_url, verify_ssl=verify_ssl, timeout=15
            ) as cresp:
                chk_text = cresp.read().decode("utf-8", errors="replace").strip()
            m_hex = re.search(r"([0-9a-fA-F]{32})", chk_text)
            if m_hex:
                expected_md5 = m_hex.group(1).lower()
                actual_md5 = hashlib.md5(raw_bytes).hexdigest().lower()
                if actual_md5 != expected_md5:
                    raise RepositoryError(
                        f"Checksum mismatch for {dir_info.info_url}: "
                        f"expected {expected_md5}, got {actual_md5}"
                    )

        if dir_info.compressed or raw_bytes[:2] == b"\x1f\x8b":
            xml_bytes = gzip.decompress(raw_bytes)
        else:
            xml_bytes = raw_bytes

        root = ET.fromstring(xml_bytes.decode("utf-8", errors="replace"))
        if root.tag != "addons":
            raise RepositoryError(f"Unexpected addons.xml root tag '{root.tag}'")

        base_data = dir_info.datadir_url.rstrip("/") + "/"
        entries: list[dict] = []
        for addon_el in root.findall("addon"):
            try:
                meta = parse_addon_element(addon_el, addon_dir=None, source_label=dir_info.info_url)
            except Exception:
                continue

            zip_rel = f"{meta.addon_id}/{meta.addon_id}-{meta.version}.zip"
            zip_url = urljoin(base_data, zip_rel)
            icon_url = ""
            if meta.icon:
                if meta.icon.startswith(("http://", "https://")):
                    icon_url = meta.icon
                else:
                    icon_url = urljoin(base_data, f"{meta.addon_id}/{meta.icon.lstrip('/')}")

            entries.append(
                {
                    "addon_id": meta.addon_id,
                    "name": meta.name,
                    "version": meta.version,
                    "provider_name": meta.provider_name,
                    "summary": meta.summary,
                    "description": meta.description,
                    "is_video_plugin": meta.is_video_plugin,
                    "is_script_module": meta.is_script_module,
                    "is_repository": meta.is_repository,
                    "zip_url": zip_url,
                    "icon_url": icon_url,
                    "dependencies": [asdict(d) for d in meta.dependencies],
                }
            )
        return entries

    # ------------------------------------------------------------------ Install & dependency resolution
    def find_addon_in_repos(
        self,
        addon_id: str,
        *,
        repo_id: str | None = None,
        refresh_missing: bool = False,
    ) -> tuple[dict, dict] | None:
        """Find the highest-version entry for `addon_id` across repositories."""
        best_repo: dict | None = None
        best_entry: dict | None = None

        for repo in self.list_repositories():
            if not repo.get("enabled", True):
                continue
            if repo_id and repo["id"] != repo_id:
                continue
            cached = self._load_catalog_cache(repo["id"])
            if cached is None and refresh_missing:
                try:
                    cached = self.refresh_repository(repo["id"])
                except Exception:
                    cached = None
            if not cached:
                continue
            for entry in cached.get("addons", []):
                if entry.get("addon_id") == addon_id:
                    if not best_entry or is_newer_version(entry["version"], best_entry["version"]):
                        best_entry = entry
                        best_repo = repo

        if best_repo and best_entry:
            return best_repo, best_entry
        return None

    def install_from_repository(
        self,
        addon_id: str,
        *,
        repo_id: str | None = None,
        _visited: set[str] | None = None,
    ) -> dict:
        """Install an addon from a repository and recursively install missing dependencies."""
        visited = _visited if _visited is not None else set()
        if addon_id in visited:
            return {"installed": [], "skipped_dependencies": []}
        visited.add(addon_id)

        match = self.find_addon_in_repos(addon_id, repo_id=repo_id, refresh_missing=True)
        if not match:
            raise RepositoryError(f"Addon '{addon_id}' not found in configured repositories.")

        _, entry = match
        installed_metas = self.install_from_zip_url(entry["zip_url"])
        installed_list = [
            {"addon_id": m["addon_id"], "name": m["name"], "version": m["version"]}
            for m in installed_metas
        ]

        # Resolve any missing non-optional dependencies
        installed_ids = {a["addon_id"] for a in self.plugins.list_addons(include_modules=True)}
        skipped_deps: list[str] = []
        for meta in installed_metas:
            for dep in meta.get("dependencies", []):
                dep_id = dep["addon_id"]
                if (
                    dep.get("optional")
                    or dep_id.startswith(("xbmc.", "kodi."))
                    or dep_id in installed_ids
                    or dep_id in visited
                ):
                    continue
                try:
                    sub = self.install_from_repository(dep_id, repo_id=None, _visited=visited)
                    installed_list.extend(sub["installed"])
                    skipped_deps.extend(sub["skipped_dependencies"])
                    installed_ids.add(dep_id)
                except RepositoryError:
                    skipped_deps.append(dep_id)

        return {"installed": installed_list, "skipped_dependencies": skipped_deps}

    # ------------------------------------------------------------------ Updates & Scheduler
    def get_update_status(self) -> dict:
        cfg = self.config.get()
        state = self._load_updates_state()
        return {
            "auto_check_updates": cfg.auto_check_updates,
            "auto_install_updates": cfg.auto_install_updates,
            "update_check_interval_minutes": cfg.update_check_interval_minutes,
            **state,
        }

    def _load_updates_state(self) -> dict:
        default = {
            "last_check_at": None,
            "last_error": "",
            "available_updates": [],
            "recent_updates": [],
        }
        if not self.updates_path.exists():
            return default
        try:
            raw = json.loads(self.updates_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                default.update(raw)
        except Exception:
            pass
        return default

    def _save_updates_state(self, state: dict) -> None:
        self.updates_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def check_updates(self, *, refresh: bool = True, apply_auto: bool = False) -> dict:
        """Refresh repositories and compare installed addon versions against catalog."""
        errors: list[str] = []
        for repo in self.list_repositories():
            if not repo.get("enabled", True):
                continue
            if refresh or self._load_catalog_cache(repo["id"]) is None:
                try:
                    self.refresh_repository(repo["id"])
                except Exception as exc:
                    errors.append(str(exc))

        installed = self.plugins.list_addons(include_modules=True)
        available: list[dict] = []
        for addon in installed:
            aid = addon["addon_id"]
            match = self.find_addon_in_repos(aid, refresh_missing=False)
            if not match:
                continue
            repo, entry = match
            if is_newer_version(entry["version"], addon["version"]):
                available.append(
                    {
                        "addon_id": aid,
                        "name": addon.get("name") or aid,
                        "installed_version": addon["version"],
                        "available_version": entry["version"],
                        "repo_id": repo["id"],
                        "repo_name": repo["name"],
                        "zip_url": entry["zip_url"],
                    }
                )

        state = self._load_updates_state()
        state["last_check_at"] = time.time()
        state["last_error"] = "; ".join(errors) if errors else ""
        state["available_updates"] = available
        self._save_updates_state(state)

        if apply_auto and available:
            return self.apply_updates()

        return self.get_update_status()

    def apply_updates(self, addon_id: str | None = None) -> dict:
        """Install available updates for a specific addon or all addons with pending updates."""
        state = self._load_updates_state()
        pending = list(state.get("available_updates", []))
        if not pending:
            # Run a quick check without failing if none cached
            self.check_updates(refresh=False, apply_auto=False)
            state = self._load_updates_state()
            pending = list(state.get("available_updates", []))

        targets = [u for u in pending if not addon_id or u["addon_id"] == addon_id]
        recent = list(state.get("recent_updates", []))
        errors: list[str] = []
        updated_ids: set[str] = set()

        for item in targets:
            aid = item["addon_id"]
            try:
                self.install_from_repository(aid, repo_id=item.get("repo_id"))
                updated_ids.add(aid)
                recent.insert(
                    0,
                    {
                        "addon_id": aid,
                        "name": item.get("name") or aid,
                        "from_version": item["installed_version"],
                        "to_version": item["available_version"],
                        "repo_name": item.get("repo_name", ""),
                        "updated_at": time.time(),
                    },
                )
            except Exception as exc:
                errors.append(f"{aid}: {exc}")

        state["available_updates"] = [u for u in pending if u["addon_id"] not in updated_ids]
        state["recent_updates"] = recent[:50]
        if errors:
            state["last_error"] = "; ".join(errors)
        self._save_updates_state(state)
        return self.get_update_status()

    def start_scheduler(self) -> None:
        if self._scheduler_thread and self._scheduler_thread.is_alive():
            return
        self._stop_event.clear()
        self._scheduler_thread = threading.Thread(
            target=self._scheduler_loop,
            daemon=True,
            name="kodi-repo-updater",
        )
        self._scheduler_thread.start()

    def stop_scheduler(self) -> None:
        self._stop_event.set()
        if self._scheduler_thread and self._scheduler_thread.is_alive():
            self._scheduler_thread.join(timeout=2)

    def _scheduler_loop(self) -> None:
        # Short initial delay so server startup stays instantaneous
        if self._stop_event.wait(5.0):
            return

        while not self._stop_event.is_set():
            cfg = self.config.get()
            interval_sec = max(60, int(cfg.update_check_interval_minutes) * 60)
            if cfg.auto_check_updates:
                state = self._load_updates_state()
                last_chk = state.get("last_check_at") or 0.0
                if (time.time() - float(last_chk)) >= interval_sec:
                    try:
                        self.check_updates(
                            refresh=True,
                            apply_auto=bool(cfg.auto_install_updates),
                        )
                    except Exception:
                        pass
            self._stop_event.wait(min(interval_sec, 300))
