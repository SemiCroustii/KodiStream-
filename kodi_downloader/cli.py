"""Cross-platform CLI for Kodi Downloader."""

from __future__ import annotations

import argparse
import json
import sys
import time
import webbrowser
from pathlib import Path

from .downloader import DownloadManager
from .plugins import PluginManager
from .repositories import RepositoryManager
from .runner import PluginRunner
from .server import create_server


def _cmd_serve(args: argparse.Namespace) -> int:
    server = create_server(host=args.host, port=args.port)
    actual_host, actual_port = server.server_address[:2]
    url = f"http://{actual_host}:{actual_port}/"
    print(f"Kodi Downloader Web UI running at {url}")
    print(f"Data directory: {server.app_ctx.data_dir}")
    print("Press Ctrl+C to stop.")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.shutdown()
    return 0


def _cmd_install(args: argparse.Namespace) -> int:
    src = args.source
    if src.startswith(("http://", "https://")):
        rm = RepositoryManager()
        installed = rm.install_from_zip_url(src)
        for m in installed:
            print(f"Installed {m['addon_id']} ({m['name']} v{m['version']})")
        return 0
    pm = PluginManager()
    target = Path(src).expanduser().resolve()
    if target.is_dir():
        installed = pm.install_folder(target)
    else:
        installed = pm.install_zip(target)
    for m in installed:
        print(f"Installed {m.addon_id} ({m.name} v{m.version})")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    pm = PluginManager()
    addons = pm.list_addons(include_modules=not args.plugins_only)
    if args.json:
        print(json.dumps(addons, indent=2))
        return 0
    if not addons:
        print("No Kodi addons installed.")
        return 0
    for a in addons:
        kind = "video" if a["is_video_plugin"] else ("repo" if a.get("is_repository") else "module")
        print(f"- {a['addon_id']} [{kind}] v{a['version']} — {a['name']}")
        if a["missing_dependencies"]:
            print(f"    missing deps: {', '.join(a['missing_dependencies'])}")
    return 0


def _cmd_remove(args: argparse.Namespace) -> int:
    pm = PluginManager()
    pm.remove_addon(args.addon_id)
    print(f"Removed {args.addon_id}")
    return 0


def _cmd_browse(args: argparse.Namespace) -> int:
    runner = PluginRunner()
    url = args.target if args.target.startswith("plugin://") else f"plugin://{args.target}/"
    res = runner.run(url, inputs=args.input or [])
    if args.json:
        print(json.dumps(res.__dict__, indent=2, default=str))
        return 0
    if res.prompt:
        print(f"Prompt required ({res.prompt['type']}): {res.prompt['heading']}")
        return 2
    for idx, item in enumerate(res.items, 1):
        tag = "DIR " if item.get("is_folder") else "PLAY"
        print(f"{idx:2d}. [{tag}] {item.get('label')} -> {item.get('url')}")
    return 0


def _cmd_resolve(args: argparse.Namespace) -> int:
    runner = PluginRunner()
    res = runner.resolve_stream(args.url, inputs=args.input or [])
    print(json.dumps(res, indent=2, default=str))
    return 0


def _cmd_download(args: argparse.Namespace) -> int:
    dm = DownloadManager()
    task = dm.start_download(
        args.url,
        title=args.title or "",
        output_path=args.output,
        inputs=args.input or [],
    )
    task_id = task["id"]
    print(f"Started download {task_id}...")
    while True:
        current = dm.get_task(task_id)
        if not current:
            return 1
        status = current["status"]
        pct = current["progress"]
        print(f"\r[{status}] {pct:5.1f}% -> {current.get('output_path') or ''}", end="", flush=True)
        if status in ("completed", "failed", "cancelled"):
            print()
            if status == "completed":
                print(f"Saved to: {current['output_path']}")
                return 0
            print(f"Error: {current.get('error') or status}", file=sys.stderr)
            return 1
        time.sleep(0.4)


def _cmd_repo(args: argparse.Namespace) -> int:
    rm = RepositoryManager()
    action = args.repo_action
    if action == "list":
        repos = rm.list_repositories()
        if not repos:
            print("No repositories configured.")
            return 0
        for r in repos:
            print(f"- {r['id']} ({r['name']}) [{r['source']}] addons={r['addon_count']}")
        return 0
    if action == "add":
        if args.datadir_url:
            repo = rm.add_custom_repository(
                info_url=args.target,
                datadir_url=args.datadir_url,
                name=args.name or "",
                checksum_url=args.checksum_url or "",
            )
            print(f"Added repository: {repo['id']} ({repo['name']})")
        else:
            installed = rm.install_from_zip_url(args.target)
            for m in installed:
                print(f"Installed {m['addon_id']} ({m['name']} v{m['version']})")
        return 0
    if action == "browse":
        cat = rm.get_catalog(args.repo_id, refresh=args.refresh, query=args.query or "")
        for a in cat["addons"]:
            inst = f" [installed {a['installed_version']}]" if a.get("installed_version") else ""
            upd = " (UPDATE AVAILABLE)" if a.get("update_available") else ""
            print(f"- {a['addon_id']} v{a['version']} — {a['name']}{inst}{upd}")
        return 0
    if action == "install":
        res = rm.install_from_repository(args.addon_id, repo_id=args.repo)
        for m in res["installed"]:
            print(f"Installed {m['addon_id']} ({m['name']} v{m['version']})")
        if res["skipped_dependencies"]:
            print(f"Missing dependencies not found in repos: {', '.join(res['skipped_dependencies'])}")
        return 0
    if action == "remove":
        rm.remove_repository(args.repo_id)
        print(f"Removed repository {args.repo_id}")
        return 0
    return 1


def _cmd_updates(args: argparse.Namespace) -> int:
    rm = RepositoryManager()
    if args.updates_action == "check":
        status = rm.check_updates(refresh=True, apply_auto=args.apply)
        avail = status.get("available_updates", [])
        if not avail:
            print("All installed addons are up to date.")
        else:
            for u in avail:
                print(
                    f"- {u['addon_id']}: {u['installed_version']} -> {u['available_version']} (from {u['repo_name']})"
                )
        return 0
    if args.updates_action == "apply":
        status = rm.apply_updates(addon_id=args.addon_id)
        for r in status.get("recent_updates", [])[:10]:
            print(f"Updated {r['addon_id']}: {r['from_version']} -> {r['to_version']}")
        return 0
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kodi-downloader",
        description="Multiplatform Kodi plugin runner, direct video streamer, and downloader.",
    )
    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="Start the local Web UI server")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    p_serve.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    p_serve.set_defaults(func=_cmd_serve)

    p_install = sub.add_parser("install", help="Install a Kodi plugin from .zip, folder, or .zip URL")
    p_install.add_argument("source", help="Path to .zip file, addon directory, or http(s) .zip URL")
    p_install.set_defaults(func=_cmd_install)

    p_list = sub.add_parser("list", help="List installed Kodi plugins, modules, and repositories")
    p_list.add_argument("--plugins-only", action="store_true")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=_cmd_list)

    p_remove = sub.add_parser("remove", help="Uninstall an addon")
    p_remove.add_argument("addon_id", help="Addon ID (e.g. plugin.video.example)")
    p_remove.set_defaults(func=_cmd_remove)

    p_browse = sub.add_parser("browse", help="Browse a Kodi plugin directory")
    p_browse.add_argument("target", help="Addon ID or plugin:// URL")
    p_browse.add_argument("--input", action="append", help="Pre-supply input for keyboard/dialog prompts")
    p_browse.add_argument("--json", action="store_true")
    p_browse.set_defaults(func=_cmd_browse)

    p_resolve = sub.add_parser("resolve", help="Resolve a plugin:// URL to a playable stream")
    p_resolve.add_argument("url", help="plugin:// or media URL")
    p_resolve.add_argument("--input", action="append", help="Pre-supply input for prompts")
    p_resolve.set_defaults(func=_cmd_resolve)

    p_dl = sub.add_parser("download", help="Download a video from a plugin:// or direct URL")
    p_dl.add_argument("url", help="plugin:// or direct media URL")
    p_dl.add_argument("-o", "--output", help="Output file path")
    p_dl.add_argument("-t", "--title", help="Custom file title")
    p_dl.add_argument("--input", action="append", help="Pre-supply input for prompts")
    p_dl.set_defaults(func=_cmd_download)

    p_repo = sub.add_parser("repo", help="Manage Kodi addon repositories")
    repo_sub = p_repo.add_subparsers(dest="repo_action", required=True)
    repo_sub.add_parser("list", help="List configured repositories")

    p_radd = repo_sub.add_parser("add", help="Add a repository from .zip URL or addons.xml + datadir")
    p_radd.add_argument("target", help=".zip URL or addons.xml URL")
    p_radd.add_argument("--datadir", dest="datadir_url", help="Datadir URL when adding addons.xml directly")
    p_radd.add_argument("--checksum", dest="checksum_url", help="Optional MD5 checksum URL")
    p_radd.add_argument("--name", help="Display name")

    p_rbrowse = repo_sub.add_parser("browse", help="Browse addons in a repository")
    p_rbrowse.add_argument("repo_id", help="Repository ID")
    p_rbrowse.add_argument("--refresh", action="store_true")
    p_rbrowse.add_argument("--query", "-q", help="Filter addons")

    p_rinst = repo_sub.add_parser("install", help="Install an addon (and its deps) from repositories")
    p_rinst.add_argument("addon_id", help="Addon ID to install")
    p_rinst.add_argument("--repo", help="Optional specific repository ID")

    p_rrem = repo_sub.add_parser("remove", help="Remove a repository")
    p_rrem.add_argument("repo_id", help="Repository ID")
    p_repo.set_defaults(func=_cmd_repo)

    p_upd = sub.add_parser("updates", help="Check and apply automatic addon updates")
    upd_sub = p_upd.add_subparsers(dest="updates_action", required=True)
    p_uchk = upd_sub.add_parser("check", help="Check repositories for addon updates")
    p_uchk.add_argument("--apply", action="store_true", help="Apply updates immediately")
    p_uapp = upd_sub.add_parser("apply", help="Apply available addon updates")
    p_uapp.add_argument("addon_id", nargs="?", help="Optional specific addon ID")
    p_upd.set_defaults(func=_cmd_updates)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        # Default action: start the Web UI server
        args = parser.parse_args(["serve"])
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
