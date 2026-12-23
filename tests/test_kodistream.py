"""Automated test suite for kodistream."""

from __future__ import annotations

import gzip
import hashlib
import http.client
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from kodistream.addon_meta import compare_versions, is_newer_version, parse_addon_xml
from kodistream.config import ConfigStore
from kodistream.downloader import DownloadManager
from kodistream.paths import sanitize_filename, translate_special_path
from kodistream.plugins import AddonInstallError, PluginManager
from kodistream.repositories import RepositoryError, RepositoryManager
from kodistream.runner import PluginRunner
from kodistream.server import create_server


class _MockMediaHandler(BaseHTTPRequestHandler):
    expected_ua = "KodiTestAgent/9.0"
    expected_referer = "https://hqporner.com/"
    mp4_payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ" * 1024  # ~36 KB
    thumb_bytes = b"\xff\xd8\xff\xe0MOCKJPEGDATA\xff\xd9"
    seg1 = b"SEGMENT_ONE_DATA_" * 64
    seg2 = b"SEGMENT_TWO_DATA_" * 64

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        ua = self.headers.get("User-Agent", "")
        if self.path == "/thumb.jpg":
            if ua != self.expected_ua or self.headers.get("Referer", "") != self.expected_referer:
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(self.thumb_bytes)))
            self.end_headers()
            self.wfile.write(self.thumb_bytes)
            return

        if self.path == "/embed/123":
            html = (
                b'<html><body><script>$("#jw").html("<video>'
                b'<source src=\\"//127.0.0.1/low.mp4\\" type=\\"video/mp4\\" />'
                b'<source src=\\"/protected.mp4\\" title=\\"1080p\\" type=\\"video/mp4\\" />'
                b'");</script></body></html>'
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/protected.mp4":
            if ua != self.expected_ua:
                self.send_response(403)
                self.end_headers()
                return
            range_hdr = self.headers.get("Range")
            total = len(self.mp4_payload)
            if range_hdr and range_hdr.startswith("bytes="):
                spec = range_hdr[len("bytes=") :]
                start_s, end_s = spec.split("-", 1)
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else total - 1
                end = min(end, total - 1)
                chunk = self.mp4_payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return

            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(total))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(self.mp4_payload)
            return

        if self.path == "/master.m3u8":
            body = (
                "#EXTM3U\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=1200000\n"
                "/media/playlist.m3u8\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/media/playlist.m3u8":
            body = (
                "#EXTM3U\n"
                "#EXT-X-VERSION:3\n"
                "#EXT-X-TARGETDURATION:4\n"
                "#EXTINF:4.0,\n"
                "seg1.ts\n"
                "#EXTINF:4.0,\n"
                "seg2.ts\n"
                "#EXT-X-ENDLIST\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/media/seg1.ts":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Content-Length", str(len(self.seg1)))
            self.end_headers()
            self.wfile.write(self.seg1)
            return

        if self.path == "/media/seg2.ts":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Content-Length", str(len(self.seg2)))
            self.end_headers()
            self.wfile.write(self.seg2)
            return

        self.send_response(404)
        self.end_headers()


class KodiStreamTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name) / "appdata"
        self.dl_dir = Path(self._tmp.name) / "downloads"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.dl_dir.mkdir(parents=True, exist_ok=True)

        self.media_server = ThreadingHTTPServer(("127.0.0.1", 0), _MockMediaHandler)
        self.media_port = self.media_server.server_address[1]
        self.media_thread = threading.Thread(target=self.media_server.serve_forever, daemon=True)
        self.media_thread.start()

    def tearDown(self) -> None:
        self.media_server.shutdown()
        self.media_server.server_close()

    def _create_test_plugin_and_module(self) -> tuple[Path, Path]:
        # Create a script.module helper zip
        mod_dir = Path(self._tmp.name) / "src_mod" / "script.module.testhelper"
        (mod_dir / "lib").mkdir(parents=True)
        (mod_dir / "addon.xml").write_text(
            """<?xml version="1.0" encoding="UTF-8"?>
<addon id="script.module.testhelper" name="Test Helper" version="1.0.0" provider-name="Test">
  <extension point="xbmc.python.module" library="lib"/>
</addon>""",
            encoding="utf-8",
        )
        (mod_dir / "lib" / "testhelper_mod.py").write_text(
            "def greet(name):\n    return f'Hello {name}'\n",
            encoding="utf-8",
        )
        mod_zip = Path(self._tmp.name) / "script.module.testhelper.zip"
        with zipfile.ZipFile(mod_zip, "w") as zf:
            for p in mod_dir.rglob("*"):
                if p.is_file():
                    zf.write(p, f"script.module.testhelper/{p.relative_to(mod_dir)}")

        # Create a video plugin zip using Kodi APIs + testhelper_mod + local mock media server
        plug_dir = Path(self._tmp.name) / "src_plug" / "plugin.video.tester"
        (plug_dir / "resources").mkdir(parents=True)
        (plug_dir / "addon.xml").write_text(
            """<?xml version="1.0" encoding="UTF-8"?>
<addon id="plugin.video.tester" name="Tester Video" version="2.1.0" provider-name="QA">
  <requires>
    <import addon="xbmc.python" version="3.0.0"/>
    <import addon="script.module.testhelper" version="1.0.0"/>
  </requires>
  <extension point="xbmc.python.pluginsource" library="default.py">
    <provides>video</provides>
  </extension>
  <extension point="xbmc.addon.metadata">
    <summary lang="en">Test summary</summary>
  </extension>
</addon>""",
            encoding="utf-8",
        )
        (plug_dir / "resources" / "settings.xml").write_text(
            """<settings><category label="General">
  <setting id="ua" type="text" label="UA" default="KodiTestAgent/9.0"/>
</category></settings>""",
            encoding="utf-8",
        )
        (plug_dir / "default.py").write_text(
            f"""import sys
from urllib.parse import parse_qsl
import xbmc, xbmcaddon, xbmcgui, xbmcplugin, xbmcvfs
import resolveurl
import testhelper_mod

addon = xbmcaddon.Addon()
handle = int(sys.argv[1])
params = dict(parse_qsl(sys.argv[2].lstrip("?")))
action = params.get("action")

if action == "search":
    kb = xbmc.Keyboard("", "Enter search term")
    kb.doModal()
    if kb.isConfirmed():
        q = kb.getText()
        li = xbmcgui.ListItem(label=testhelper_mod.greet(q))
        li.setProperty("IsPlayable", "true")
        xbmcplugin.addDirectoryItem(handle, "plugin://plugin.video.tester/?action=play_mp4", li, isFolder=False)
    xbmcplugin.endOfDirectory(handle)
elif action == "choose":
    idx = xbmcgui.Dialog().select("Pick Quality", ["720p MP4", "HLS Stream"])
    if idx == 1:
        li = xbmcgui.ListItem(path="http://127.0.0.1:{self.media_port}/master.m3u8")
        xbmcplugin.setResolvedUrl(handle, True, li)
    elif idx == 0:
        ua = addon.getSetting("ua")
        li = xbmcgui.ListItem(path=f"http://127.0.0.1:{self.media_port}/protected.mp4|User-Agent={{ua}}")
        xbmcplugin.setResolvedUrl(handle, True, li)
elif action == "play_resolveurl":
    link = resolveurl.HostedMediaFile("http://127.0.0.1:{self.media_port}/embed/123").resolve()
    base_link = link.split("|", 1)[0]
    ua = addon.getSetting("ua")
    li = xbmcgui.ListItem(label="Resolved Video", path=f"{{base_link}}|User-Agent={{ua}}")
    xbmcplugin.setResolvedUrl(handle, True, li)
elif action == "play_mp4":
    ua = addon.getSetting("ua")
    with xbmcvfs.File("special://profile/last.txt", "w") as f:
        f.write("played")
    li = xbmcgui.ListItem(label="Protected MP4", path=f"http://127.0.0.1:{self.media_port}/protected.mp4|User-Agent={{ua}}")
    xbmcplugin.setResolvedUrl(handle, True, li)
else:
    from pathlib import Path
    import threading
    import xbmcvfs as _vfs

    def _cache_thumb():
        thumb_dir = Path(_vfs.translatePath("special://profile/thumbnails/test"))
        thumb_dir.mkdir(parents=True, exist_ok=True)
        (thumb_dir / "cached.jpg").write_bytes({repr(_MockMediaHandler.thumb_bytes)})

    _t = threading.Thread(target=_cache_thumb, daemon=True)
    _t.start()

    li1 = xbmcgui.ListItem(label="Protected MP4")
    li1.setArt({{"thumb": "http://127.0.0.1:{self.media_port}/thumb.jpg|Referer=https://hqporner.com/&User-Agent=KodiTestAgent/9.0"}})
    li1.setProperty("IsPlayable", "true")
    xbmcplugin.addDirectoryItem(handle, "plugin://plugin.video.tester/?action=play_mp4", li1, isFolder=False)

    li2 = xbmcgui.ListItem(label="Search Folder")
    li2.setArt({{"thumb": _vfs.translatePath("special://profile/thumbnails/test/cached.jpg")}})
    xbmcplugin.addDirectoryItem(handle, "plugin://plugin.video.tester/?action=search", li2, isFolder=True)

    li3 = xbmcgui.ListItem(label="Choose Quality")
    li3.setProperty("IsPlayable", "true")
    xbmcplugin.addDirectoryItem(handle, "plugin://plugin.video.tester/?action=choose", li3, isFolder=False)

    li4 = xbmcgui.ListItem(label="ResolveURL Embed")
    li4.setProperty("IsPlayable", "true")
    xbmcplugin.addDirectoryItem(handle, "plugin://plugin.video.tester/?action=play_resolveurl", li4, isFolder=False)
    xbmcplugin.endOfDirectory(handle)
""",
            encoding="utf-8",
        )

        plug_zip = Path(self._tmp.name) / "plugin.video.tester.zip"
        with zipfile.ZipFile(plug_zip, "w") as zf:
            for p in plug_dir.rglob("*"):
                if p.is_file():
                    zf.write(p, f"plugin.video.tester/{p.relative_to(plug_dir)}")
        return mod_zip, plug_zip

    def test_paths_and_sanitization(self) -> None:
        self.assertEqual(sanitize_filename('A<b>C:D/E\\F|G?H*I'), "A_b_C_D_E_F_G_H_I")
        self.assertEqual(sanitize_filename("CON"), "_CON")
        resolved = translate_special_path("special://profile/cache.json", data_dir=self.data_dir, addon_id="plugin.video.x")
        self.assertTrue(resolved.endswith(str(Path("addon_data") / "plugin.video.x" / "cache.json")))

    def test_zip_slip_blocked(self) -> None:
        bad_zip = Path(self._tmp.name) / "bad.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../../evil.txt", "boom")
        pm = PluginManager(self.data_dir)
        with self.assertRaises(AddonInstallError):
            pm.install_zip(bad_zip)

    def test_plugin_install_browse_prompts_and_resolve(self) -> None:
        mod_zip, plug_zip = self._create_test_plugin_and_module()
        pm = PluginManager(self.data_dir)
        pm.install_zip(plug_zip)

        # Missing dependency reported before module is installed
        addons_before = {a["addon_id"]: a for a in pm.list_addons()}
        self.assertIn("script.module.testhelper", addons_before["plugin.video.tester"]["missing_dependencies"])

        pm.install_zip(mod_zip)
        addons_after = {a["addon_id"]: a for a in pm.list_addons()}
        self.assertEqual(addons_after["plugin.video.tester"]["missing_dependencies"], [])

        runner = PluginRunner(plugin_manager=pm, data_dir=self.data_dir)
        self.addCleanup(runner.shutdown_workers)
        root = runner.run("plugin://plugin.video.tester/")
        self.assertEqual(len(root.items), 4)
        self.assertEqual(root.items[0]["label"], "Protected MP4")

        # Keyboard prompt flow
        prompt_res = runner.run("plugin://plugin.video.tester/?action=search")
        self.assertIsNotNone(prompt_res.prompt)
        self.assertEqual(prompt_res.prompt["type"], "input")

        searched = runner.run("plugin://plugin.video.tester/?action=search", inputs=["Kodi"])
        self.assertEqual(searched.items[0]["label"], "Hello Kodi")

        # Select prompt + stream resolve
        sel_prompt = runner.resolve_stream("plugin://plugin.video.tester/?action=choose")
        self.assertEqual(sel_prompt["status"], "prompt")
        self.assertEqual(sel_prompt["prompt"]["type"], "select")

        sel_hls = runner.resolve_stream("plugin://plugin.video.tester/?action=choose", inputs=[1])
        self.assertEqual(sel_hls["status"], "resolved")
        self.assertTrue(sel_hls["is_hls"])

        # xbmcvfs File write + pipe header resolution
        mp4_res = runner.resolve_stream("plugin://plugin.video.tester/?action=play_mp4")
        self.assertEqual(mp4_res["headers"]["User-Agent"], "KodiTestAgent/9.0")
        self.assertTrue((self.data_dir / "userdata" / "addon_data" / "plugin.video.tester" / "last.txt").exists())

    def test_progress_dialog_cancel_and_art_of_other_addon(self) -> None:
        for addon_id, code in (
            (
                "plugin.video.slow",
                """import sys, time
import xbmcaddon, xbmcgui, xbmcplugin
dlg = xbmcgui.DialogProgress()
dlg.create('Searching', 'start')
for i in range(100):
    if dlg.iscanceled():
        break
    dlg.update(i, 'Site {}'.format(i))
    time.sleep(0.1)
dlg.close()
other = xbmcaddon.Addon('plugin.video.other').getAddonInfo('path')
item = xbmcgui.ListItem('stopped at {}'.format(i))
item.setArt({'thumb': other + '/pic one.png', 'fanart': other + '/default.py', 'poster': '/etc/passwd.png'})
xbmcplugin.addDirectoryItem(1, 'https://example.com/v.mp4', item)
""",
            ),
            ("plugin.video.other", "pass\n"),
        ):
            folder = Path(self._tmp.name) / "src_progress" / addon_id
            folder.mkdir(parents=True)
            (folder / "addon.xml").write_text(
                f'<addon id="{addon_id}" name="{addon_id}" version="1.0.0" provider-name="Test">'
                '<extension point="xbmc.python.pluginsource" library="default.py"/></addon>',
                encoding="utf-8",
            )
            (folder / "default.py").write_text(code, encoding="utf-8")
            (folder / "pic one.png").write_bytes(b"image-bytes")

        server = create_server("127.0.0.1", 0, data_dir=self.data_dir)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.app_ctx.runner.shutdown_workers)
        self.addCleanup(server.shutdown)
        server.app_ctx.plugins.install_folder(Path(self._tmp.name) / "src_progress")

        def call(path: str, body: dict | None = None) -> dict:
            data = None if body is None else json.dumps(body).encode()
            with urllib.request.urlopen(urllib.request.Request(base + path, data=data), timeout=30) as resp:
                return json.loads(resp.read())

        results: list[dict] = []
        browse = threading.Thread(
            target=lambda: results.append(
                call("/api/browse", {"url": "plugin://plugin.video.slow/", "progress_id": "abcdef123456"})
            )
        )
        browse.start()
        deadline = time.monotonic() + 15
        progress: dict = {}
        while time.monotonic() < deadline and not progress.get("percent"):
            progress = call("/api/progress/abcdef123456")
            time.sleep(0.05)
        self.assertTrue(progress["active"])
        self.assertEqual(progress["heading"], "Searching")
        self.assertTrue(progress["message"].startswith("Site "))
        self.assertTrue(call("/api/progress/abcdef123456/cancel", {})["canceled"])
        browse.join(timeout=15)

        item = results[0]["items"][0]
        self.assertNotEqual(item["label"], "stopped at 99")
        self.assertEqual(list(item["art"]), ["thumb"])
        with urllib.request.urlopen(base + item["art"]["thumb"]) as resp:
            self.assertEqual(resp.read(), b"image-bytes")

        # Finished and malformed requests have no progress left behind
        self.assertEqual(call("/api/progress/abcdef123456"), {"active": False})
        self.assertFalse(call("/api/progress/abcdef123456/cancel", {})["canceled"])
        self.assertEqual(call("/api/progress/..%2F..%2Fabcdefgh"), {"active": False})

    def test_confirmation_numeric_and_listing_details(self) -> None:
        folder = Path(self._tmp.name) / "src_dialogs" / "plugin.video.dialogs"
        folder.mkdir(parents=True)
        (folder / "addon.xml").write_text(
            '<addon id="plugin.video.dialogs" name="Dialogs" version="1.0.0" provider-name="Test">'
            '<requires><import addon="script.module.kodi-six"/><import addon="script.module.nothere"/></requires>'
            '<extension point="xbmc.python.pluginsource" library="default.py"/></addon>',
            encoding="utf-8",
        )
        (folder / "default.py").write_text(
            """import sys
import xbmcgui, xbmcplugin
dlg = xbmcgui.Dialog()
if 'numeric' in sys.argv[2]:
    answer = dlg.numeric(0, 'Page')
else:
    answer = dlg.yesno('Warning', 'Delete everything?')
xbmcplugin.setPluginCategory(1, 'Answered')
xbmcplugin.addDirectoryItem(1, 'https://example.com/v.mp4', xbmcgui.ListItem(repr(answer)))
xbmcplugin.endOfDirectory(1, cacheToDisc=False)
""",
            encoding="utf-8",
        )
        pm = PluginManager(self.data_dir)
        pm.install_folder(folder)
        self.assertEqual(pm.list_addons()[0]["missing_dependencies"], ["script.module.nothere"])
        runner = PluginRunner(plugin_manager=pm, data_dir=self.data_dir)
        self.addCleanup(runner.shutdown_workers)

        url = "plugin://plugin.video.dialogs/"
        asked = runner.run(url)
        self.assertEqual(asked.items, [])
        self.assertEqual(asked.prompt["message"], "Delete everything?")
        self.assertEqual([o["index"] for o in asked.prompt["options"]], [1, 0])
        self.assertEqual(runner.run(url, inputs=[0]).items[0]["label"], "False")
        yes = runner.run(url, inputs=[1])
        self.assertEqual(yes.items[0]["label"], "True")
        self.assertEqual((yes.category, yes.cache_to_disc), ("Answered", False))
        self.assertEqual(runner.run(url + "?numeric", inputs=["12"]).items[0]["label"], "'12'")

    def test_settings_limits(self) -> None:
        store = ConfigStore(self.data_dir)
        cfg = store.update(plugin_timeout_seconds=1, max_concurrent_segment_downloads=99)
        self.assertEqual((cfg.plugin_timeout_seconds, cfg.max_concurrent_segment_downloads), (5, 12))
        with self.assertRaises(ValueError):
            store.update(download_dir="")
        self.assertEqual(store.get().download_dir, cfg.download_dir)

    def test_interrupted_streams_and_downloads(self) -> None:
        payload = bytes(range(256)) * 4096  # 1 MB
        cut = threading.Event()
        cut.set()

        class Flaky(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def do_GET(self):
                if self.path == "/error.mp4":
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                start = int((self.headers.get("Range") or "bytes=0-")[6:].split("-")[0])
                self.send_response(206 if start else 200)
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}")
                self.send_header("Content-Length", str(len(payload) - start))
                self.end_headers()
                if self.path == "/cut.mp4" and cut.is_set():
                    self.wfile.write(payload[start : start + 300_000])
                    self.close_connection = True
                    return
                try:
                    for pos in range(start, len(payload), 32768):
                        self.wfile.write(payload[pos : pos + 32768])
                        if self.path == "/slow.mp4":
                            time.sleep(0.03)
                except OSError:
                    self.close_connection = True

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Flaky)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        base = f"http://127.0.0.1:{upstream.server_address[1]}"

        # The proxy answers completely or closes the connection, so that players don't wait forever
        server = create_server("127.0.0.1", 0, data_dir=self.data_dir)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        for name, status in (("error", 503), ("cut", 200)):
            token = server.app_ctx.streams.register(f"{base}/{name}.mp4").token
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            self.addCleanup(conn.close)
            conn.request("GET", f"/api/proxy/{token}")
            resp = conn.getresponse()
            self.assertEqual(resp.status, status)
            if status == 200:
                with self.assertRaises(http.client.IncompleteRead):
                    resp.read()
            else:
                resp.read()

        dm = DownloadManager(data_dir=self.data_dir)
        self.addCleanup(dm.runner.shutdown_workers)
        dm.config.update(download_dir=str(self.dl_dir))

        # A partial file is not a completed download, and can be resumed
        task = dm.start_download(f"{base}/cut.mp4", title="[COLOR red]Cut[/COLOR]")
        final = self._wait_download(dm, task["id"])
        self.assertEqual((final["title"], final["status"]), ("Cut", "failed"))
        cut.clear()
        dm.resume(task["id"])
        final = self._wait_download(dm, task["id"])
        self.assertEqual(final["status"], "completed", final["error"])
        self.assertEqual(Path(final["output_path"]).read_bytes(), payload)

        # Same title at the same time, paused and resumed at once, and cancelled
        first = dm.start_download(f"{base}/slow.mp4", title="Slow")
        second = dm.start_download(f"{base}/slow.mp4", title="Slow")
        time.sleep(0.3)
        dm.pause(first["id"])
        dm.resume(first["id"])
        dm.cancel(second["id"])
        final = self._wait_download(dm, first["id"])
        self.assertEqual(final["status"], "completed", final["error"])
        self.assertEqual(Path(final["output_path"]).read_bytes(), payload)
        dm._workers[second["id"]].join(timeout=5)
        self.assertEqual(dm.get_task(second["id"])["status"], "cancelled")
        self.assertEqual(sorted(p.name for p in self.dl_dir.iterdir()), ["Cut.mp4", Path(final["output_path"]).name])

    def test_kodi_builtin_addons_window_and_fallbacks(self) -> None:
        plug_dir = Path(self._tmp.name) / "src_compat" / "plugin.video.compat"
        plug_dir.mkdir(parents=True)
        (plug_dir / "addon.xml").write_text(
            """<?xml version="1.0" encoding="UTF-8"?>
<addon id="plugin.video.compat" name="Compat Test" version="1.0.0" provider-name="QA">
  <extension point="xbmc.python.pluginsource" library="default.py">
    <provides>video</provides>
  </extension>
</addon>""",
            encoding="utf-8",
        )
        (plug_dir / "default.py").write_text(
            """import sys
import six
from six.moves import urllib_parse
import StorageServer
import resolveurl
import xbmc, xbmcaddon, xbmcgui, xbmcplugin

kodiver = float(xbmcaddon.Addon("xbmc.addon").getAddonInfo("version")[:4])
assert kodiver >= 20.0
assert xbmc.getSkinDir() == "skin.estuary"

win = xbmcgui.Window(10147)
win.getControl(1).setLabel("Title")
assert win.getControl(1).getLabel() == "Title"

resolveurl.add_plugin_dirs("special://home/addons")
sources = resolveurl.scrape_supported('<iframe src="https://example.com/embed/abc.mp4"></iframe>')
assert len(sources) == 1 and sources[0].resolve() == "https://example.com/embed/abc.mp4"
try:
    resolveurl.HostedMediaFile("").resolve()
    raise AssertionError("Expected ResolverError")
except resolveurl.resolver.ResolverError:
    pass

cache = StorageServer.StorageServer("compat_test", 1)
val = cache.cacheFunction(lambda x: x + "!", urllib_parse.unquote("ok"))

li = xbmcgui.ListItem(label=f"{val}-{int(kodiver)}")
tag = li.getVideoInfoTag()
tag.addVideoStream(xbmc.VideoStreamDetail(width=1920, height=1080, codec="h264"))
xbmcplugin.addDirectoryItem(int(sys.argv[1]), "http://example.com/v.mp4", li, isFolder=False)
xbmcplugin.endOfDirectory(int(sys.argv[1]))
""",
            encoding="utf-8",
        )
        pm = PluginManager(self.data_dir)
        pm.install_folder(plug_dir)
        runner = PluginRunner(plugin_manager=pm, data_dir=self.data_dir)
        self.addCleanup(runner.shutdown_workers)
        res = runner.run("plugin://plugin.video.compat/")
        self.assertEqual(len(res.items), 1)
        self.assertEqual(res.items[0]["label"], "ok!-21")

    def test_sample_plugin_folder_install(self) -> None:
        sample_dir = Path(__file__).resolve().parent.parent / "examples" / "plugin.video.sample"
        meta = parse_addon_xml(sample_dir)
        self.assertEqual(meta.addon_id, "plugin.video.sample")

        pm = PluginManager(self.data_dir)
        pm.install_folder(sample_dir)
        runner = PluginRunner(plugin_manager=pm, data_dir=self.data_dir)
        self.addCleanup(runner.shutdown_workers)
        root = runner.run("plugin://plugin.video.sample/")
        self.assertEqual(len(root.items), 3)
        self.assertEqual(root.items[0]["label"], "Open Movies")
        self.assertTrue(root.items[0]["url"].startswith("plugin://plugin.video.sample/"))

        movies = runner.run(root.items[0]["url"])
        self.assertGreaterEqual(len(movies.items), 2)
        self.assertTrue(movies.items[0]["url"].startswith("plugin://plugin.video.sample/"))

    def test_server_proxy_range_and_hls_rewriting(self) -> None:
        mod_zip, plug_zip = self._create_test_plugin_and_module()
        server = create_server("127.0.0.1", 0, data_dir=self.data_dir)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        try:
            server.app_ctx.plugins.install_zip(mod_zip)
            server.app_ctx.plugins.install_zip(plug_zip)
            server.app_ctx.config.update(download_dir=str(self.dl_dir))

            # Verify Web UI serves loading indicators & URL hash routing
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
                html = resp.read().decode()
            self.assertIn("browse-loading", html)
            self.assertIn("global-loading", html)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/assets/app.js") as resp:
                js = resp.read().decode()
            self.assertIn("updateUrlHash", js)
            self.assertIn("restoreFromHash", js)

            # Browse plugin and verify preview image with |Referer=...&User-Agent=... loads via /api/image-proxy
            req_browse = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/browse",
                data=json.dumps({"url": "plugin://plugin.video.tester/"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_browse) as resp:
                browse_data = json.loads(resp.read().decode())
            thumb_proxy = browse_data["items"][0]["art"]["thumb"]
            self.assertTrue(thumb_proxy.startswith("/api/image-proxy?u="))
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{thumb_proxy}") as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), _MockMediaHandler.thumb_bytes)

            # Verify async daemon-thread cached thumbnail in special://profile is served via /api/userdata/
            cached_thumb = browse_data["items"][1]["art"]["thumb"]
            self.assertTrue(cached_thumb.startswith("/api/userdata/plugin.video.tester/asset?path="))
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{cached_thumb}") as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), _MockMediaHandler.thumb_bytes)

            # Prepare ResolveURL embed stream through API
            req_rurl = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/stream/prepare",
                data=json.dumps({"url": "plugin://plugin.video.tester/?action=play_resolveurl"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_rurl) as resp:
                prep_rurl = json.loads(resp.read().decode())
            self.assertEqual(prep_rurl["status"], "resolved")
            self.assertTrue(prep_rurl["url"].endswith("/protected.mp4"))

            # Prepare MP4 stream through API
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/stream/prepare",
                data=json.dumps({"url": "plugin://plugin.video.tester/?action=play_mp4"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                prep = json.loads(resp.read().decode())
            self.assertEqual(prep["status"], "resolved")

            # Fetch byte range via proxy (verifies server injects User-Agent header and returns 206)
            range_req = urllib.request.Request(
                f"http://127.0.0.1:{port}{prep['proxy_url']}",
                headers={"Range": "bytes=10-29"},
            )
            with urllib.request.urlopen(range_req) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.read(), _MockMediaHandler.mp4_payload[10:30])

            # Prepare HLS stream and verify manifest URI rewriting
            req_hls = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/stream/prepare",
                data=json.dumps({"url": f"http://127.0.0.1:{self.media_port}/master.m3u8"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_hls) as resp:
                prep_hls = json.loads(resp.read().decode())
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{prep_hls['proxy_url']}") as resp:
                master_text = resp.read().decode()
            self.assertIn(f"/api/proxy/{prep_hls['token']}?target=", master_text)
        finally:
            server.shutdown()
            server.server_close()

    def test_direct_and_hls_downloads(self) -> None:
        mod_zip, plug_zip = self._create_test_plugin_and_module()
        pm = PluginManager(self.data_dir)
        pm.install_zip(mod_zip)
        pm.install_zip(plug_zip)

        dm = DownloadManager(data_dir=self.data_dir)
        self.addCleanup(dm.runner.shutdown_workers)
        dm.config.update(download_dir=str(self.dl_dir))

        # 1. Direct MP4 resolved from plugin:// with custom User-Agent
        t1 = dm.start_download("plugin://plugin.video.tester/?action=play_mp4", title="Protected Video")
        final1 = self._wait_download(dm, t1["id"])
        self.assertEqual(final1["status"], "completed")
        self.assertEqual(Path(final1["output_path"]).read_bytes(), _MockMediaHandler.mp4_payload)

        # 2. HLS download assembled from segments
        t2 = dm.start_download(f"http://127.0.0.1:{self.media_port}/master.m3u8", title="HLS Test")
        final2 = self._wait_download(dm, t2["id"])
        self.assertEqual(final2["status"], "completed")
        self.assertEqual(
            Path(final2["output_path"]).read_bytes(),
            _MockMediaHandler.seg1 + _MockMediaHandler.seg2,
        )

    def test_version_comparison(self) -> None:
        self.assertEqual(compare_versions("1.1.209", "1.1.99"), 1)
        self.assertEqual(compare_versions("2.0.0", "2.0.0~alpha1"), 1)
        self.assertEqual(compare_versions("5.1.140+matrix.1", "5.1.140"), 1)
        self.assertEqual(compare_versions("1.0.0", "1.0.0"), 0)
        self.assertTrue(is_newer_version("1.2.0", "1.0.9"))
        self.assertFalse(is_newer_version("1.0.9", "1.2.0"))

    def test_repository_install_dependencies_and_auto_updates(self) -> None:
        def _build_zip(files: dict[str, str]) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                for rel, content in files.items():
                    zf.writestr(rel, content)
            return buf.getvalue()

        server_holder: dict = {"port": 0, "plugin_version": "1.0.0", "bad_md5": False}

        def _make_addons_xml(plugin_ver: str) -> bytes:
            xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<addons>
  <addon id="script.module.repodep" name="Repo Dep" version="1.0.0" provider-name="QA">
    <extension point="xbmc.python.module" library="lib"/>
  </addon>
  <addon id="plugin.video.repotest" name="Repo Video Test" version="{plugin_ver}" provider-name="QA">
    <requires>
      <import addon="xbmc.python" version="3.0.0"/>
      <import addon="script.module.repodep" version="1.0.0"/>
    </requires>
    <extension point="xbmc.python.pluginsource" library="default.py">
      <provides>video</provides>
    </extension>
    <extension point="xbmc.addon.metadata">
      <summary lang="en">Repo test plugin v{plugin_ver}</summary>
    </extension>
  </addon>
</addons>"""
            return gzip.compress(xml.encode("utf-8"), mtime=0)

        dep_zip = _build_zip(
            {
                "script.module.repodep/addon.xml": (
                    '<addon id="script.module.repodep" name="Repo Dep" version="1.0.0" provider-name="QA">'
                    '<extension point="xbmc.python.module" library="lib"/></addon>'
                ),
                "script.module.repodep/lib/repodep.py": "VALUE = 'from_repo_dep'\n",
            }
        )
        plug_v1_zip = _build_zip(
            {
                "plugin.video.repotest/addon.xml": (
                    '<addon id="plugin.video.repotest" name="Repo Video Test" version="1.0.0" provider-name="QA">'
                    '<requires><import addon="script.module.repodep" version="1.0.0"/></requires>'
                    '<extension point="xbmc.python.pluginsource" library="default.py"><provides>video</provides></extension>'
                    "</addon>"
                ),
                "plugin.video.repotest/default.py": (
                    "import sys, xbmcgui, xbmcplugin, repodep\n"
                    "li = xbmcgui.ListItem(label=f'v1:{repodep.VALUE}')\n"
                    "xbmcplugin.addDirectoryItem(int(sys.argv[1]), 'http://example.com/v1.mp4', li, isFolder=False)\n"
                    "xbmcplugin.endOfDirectory(int(sys.argv[1]))\n"
                ),
            }
        )
        plug_v2_zip = _build_zip(
            {
                "plugin.video.repotest/addon.xml": (
                    '<addon id="plugin.video.repotest" name="Repo Video Test" version="1.2.0" provider-name="QA">'
                    '<requires><import addon="script.module.repodep" version="1.0.0"/></requires>'
                    '<extension point="xbmc.python.pluginsource" library="default.py"><provides>video</provides></extension>'
                    "</addon>"
                ),
                "plugin.video.repotest/default.py": (
                    "import sys, xbmcgui, xbmcplugin, repodep\n"
                    "li = xbmcgui.ListItem(label=f'v2:{repodep.VALUE}')\n"
                    "xbmcplugin.addDirectoryItem(int(sys.argv[1]), 'http://example.com/v2.mp4', li, isFolder=False)\n"
                    "xbmcplugin.endOfDirectory(int(sys.argv[1]))\n"
                ),
            }
        )

        class _MockRepoHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                port = server_holder["port"]
                if self.path == "/repo/zips/repository.mock/repository.mock-1.0.0.zip":
                    repo_zip = _build_zip(
                        {
                            "repository.mock/addon.xml": f"""<?xml version="1.0" encoding="UTF-8"?>
<addon id="repository.mock" name="Mock Repo" version="1.0.0" provider-name="QA">
  <extension point="xbmc.addon.repository" name="Mock Repo">
    <dir>
      <info compressed="true">http://127.0.0.1:{port}/repo/addons.xml.gz</info>
      <checksum>http://127.0.0.1:{port}/repo/addons.xml.gz.md5</checksum>
      <datadir zip="true">http://127.0.0.1:{port}/repo/zips/</datadir>
    </dir>
  </extension>
</addon>"""
                        }
                    )
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(repo_zip)))
                    self.end_headers()
                    self.wfile.write(repo_zip)
                    return

                if self.path == "/repo/addons.xml.gz":
                    payload = _make_addons_xml(server_holder["plugin_version"])
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                if self.path == "/repo/addons.xml.gz.md5":
                    payload = _make_addons_xml(server_holder["plugin_version"])
                    digest = (
                        "0" * 32
                        if server_holder["bad_md5"]
                        else hashlib.md5(payload).hexdigest()
                    ).encode("ascii")
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(digest)))
                    self.end_headers()
                    self.wfile.write(digest)
                    return

                zips = {
                    "/repo/zips/script.module.repodep/script.module.repodep-1.0.0.zip": dep_zip,
                    "/repo/zips/plugin.video.repotest/plugin.video.repotest-1.0.0.zip": plug_v1_zip,
                    "/repo/zips/plugin.video.repotest/plugin.video.repotest-1.2.0.zip": plug_v2_zip,
                }
                if self.path in zips:
                    blob = zips[self.path]
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(blob)))
                    self.end_headers()
                    self.wfile.write(blob)
                    return

                self.send_response(404)
                self.end_headers()

        repo_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockRepoHandler)
        server_holder["port"] = repo_srv.server_address[1]
        repo_thread = threading.Thread(target=repo_srv.serve_forever, daemon=True)
        repo_thread.start()

        app_srv = create_server("127.0.0.1", 0, data_dir=self.data_dir)
        app_port = app_srv.server_address[1]
        app_thread = threading.Thread(target=app_srv.serve_forever, daemon=True)
        app_thread.start()

        try:
            # 1. Install repository .zip from URL
            req = urllib.request.Request(
                f"http://127.0.0.1:{app_port}/api/repos",
                data=json.dumps(
                    {
                        "zip_url": f"http://127.0.0.1:{server_holder['port']}/repo/zips/repository.mock/repository.mock-1.0.0.zip"
                    }
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                added = json.loads(resp.read().decode())
            self.assertEqual(added["repositories"][0]["id"], "repository.mock")

            # 2. Browse repo catalog (gzip + MD5 check)
            with urllib.request.urlopen(
                f"http://127.0.0.1:{app_port}/api/repos/repository.mock/addons?refresh=1"
            ) as resp:
                cat = json.loads(resp.read().decode())
            self.assertEqual(len(cat["addons"]), 2)

            # 3. Install plugin from repo -> automatically installs script.module.repodep dependency
            req_inst = urllib.request.Request(
                f"http://127.0.0.1:{app_port}/api/repos/install",
                data=json.dumps({"addon_id": "plugin.video.repotest", "repo_id": "repository.mock"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_inst) as resp:
                inst_res = json.loads(resp.read().decode())
            installed_ids = {i["addon_id"] for i in inst_res["installed"]}
            self.assertEqual(installed_ids, {"plugin.video.repotest", "script.module.repodep"})

            # Persist a user setting on v1.0.0 to ensure updates preserve settings
            app_srv.app_ctx.plugins.update_settings("plugin.video.repotest", {"user_pref": "keep_me"})

            # Verify v1 runs and imports repodep
            v1_run = app_srv.app_ctx.runner.run("plugin://plugin.video.repotest/")
            self.assertEqual(v1_run.items[0]["label"], "v1:from_repo_dep")

            # 4. Verify MD5 mismatch protection
            server_holder["bad_md5"] = True
            with self.assertRaises(RepositoryError):
                app_srv.app_ctx.repos.refresh_repository("repository.mock")
            server_holder["bad_md5"] = False

            # 5. Bump remote version to 1.2.0 and test update detection + auto-apply
            server_holder["plugin_version"] = "1.2.0"
            req_chk = urllib.request.Request(
                f"http://127.0.0.1:{app_port}/api/updates/check",
                data=json.dumps({"refresh": True, "apply": False}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_chk) as resp:
                chk = json.loads(resp.read().decode())
            self.assertEqual(len(chk["available_updates"]), 1)
            self.assertEqual(chk["available_updates"][0]["available_version"], "1.2.0")

            # Auto-apply update
            req_apply = urllib.request.Request(
                f"http://127.0.0.1:{app_port}/api/updates/check",
                data=json.dumps({"refresh": True, "apply": True}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_apply) as resp:
                applied = json.loads(resp.read().decode())
            self.assertEqual(applied["available_updates"], [])
            self.assertEqual(applied["recent_updates"][0]["to_version"], "1.2.0")

            # Confirm v1.2.0 runs and preserved user setting
            v2_run = app_srv.app_ctx.runner.run("plugin://plugin.video.repotest/")
            self.assertEqual(v2_run.items[0]["label"], "v2:from_repo_dep")
            self.assertEqual(
                app_srv.app_ctx.plugins.get_settings("plugin.video.repotest")["values"]["user_pref"],
                "keep_me",
            )
        finally:
            app_srv.shutdown()
            app_srv.server_close()
            repo_srv.shutdown()
            repo_srv.server_close()

    @staticmethod
    def _wait_download(dm: DownloadManager, task_id: str, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = dm.get_task(task_id)
            if task and task["status"] in ("completed", "failed", "cancelled"):
                return task
            time.sleep(0.1)
        raise AssertionError(f"Download {task_id} did not finish within {timeout}s")


if __name__ == "__main__":
    unittest.main()
