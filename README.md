# KodiStream

A multiplatform (Windows, macOS, Linux) application that installs and runs **Kodi video plugins** (`plugin.video.*`, `script.module.*` dependencies, and `xbmc.addon.repository` repositories), lets you **stream videos directly** in a built-in Web UI player or external player (`mpv` / `vlc` / `ffplay`), and **download videos** (direct MP4/MKV with resume and HLS `.m3u8` streams).

## Features

- **Multiplatform**: Works on Windows, macOS, and Linux with Python 3.10+ (zero mandatory third-party dependencies for the core runner, Web UI, proxy, and downloader).
- **Kodi Python API Shim** (`kodistream/kodi_shim/`): Implements `xbmc`, `xbmcgui`, `xbmcplugin`, `xbmcaddon`, `xbmcvfs`, and `kodi_six` inside isolated subprocesses.
  - Supports `addon.xml`, `resources/settings.xml` (legacy and Matrix/Nexus formats), `strings.po` / `strings.xml`, `special://` paths, `InfoTagVideo`, `xbmc.Keyboard`, `Dialog.input`, and `Dialog.select` interactive prompts, plus `DialogProgress` as a cancelable progress bar while browsing.
- **Install & Update Kodi Addons**: Drag & drop `.zip` packages, install from local folders or `.zip` URLs, browse Kodi repositories (`addons.xml` / `addons.xml.gz`), resolve dependencies automatically, and check/apply updates automatically in the background.
- **Direct Streaming & Proxy**:
  - Built-in HTML5 + `hls.js` player with HTTP `Range` seeking support.
  - Automatic injection of Kodi pipe-delimited HTTP headers (`url|User-Agent=...&Referer=...&Cookie=...`) on both video streams and preview images, plus on-the-fly `.m3u8` manifest rewriting.
  - Optional FFmpeg live remuxing (`/api/transcode/<token>`) for MKV/TS/AVI streams, plus one-click external player launching (`mpv`, `vlc`, `ffplay`) and `.m3u` playlist export.
- **Video Downloader**:
  - Direct HTTP(S) downloads with byte-range pause/resume.
  - Built-in multi-threaded HLS (`.m3u8`) segment downloader (works with or without `ffmpeg`; supports AES-128 when `cryptography` or `ffmpeg` is installed).
- **Web UI + Full CLI**.

## Quick Start

### 1. Run the Web UI

From the project root (or after `pip install -e .`):

```bash
python -m kodistream
```

This starts the local server at `http://127.0.0.1:8765/` and opens your browser.

### 2. Optional Dependencies for Third-Party Kodi Plugins

Many community Kodi plugins import `requests`, `beautifulsoup4`, `six`, or `lxml` (unless provided by `script.module.*` zips):

```bash
pip install -r requirements.txt
```

Optional system tools:
- `ffmpeg` on `PATH` for live MKV/TS remuxing in the browser and `.ts` -> `.mp4` HLS muxing.
- `vlc` or `mpv` for launching streams in a native desktop player.

### 3. Try the Included Sample Plugin

You can install the included open-licensed sample plugin from `examples/plugin.video.sample` in the Web UI (**+ Install Kodi Plugin** -> paste path to `examples/plugin.video.sample`) or via CLI:

```bash
python -m kodistream install examples/plugin.video.sample
```

## CLI Usage

```bash
# Start Web UI on custom port
python -m kodistream serve --port 9000 --no-browser

# Install plugin from .zip, folder, or .zip URL
python -m kodistream install /path/to/plugin.video.example.zip

# List installed plugins, modules, and repositories
python -m kodistream list

# Browse plugin directory
python -m kodistream browse plugin.video.sample
python -m kodistream browse "plugin://plugin.video.sample/?action=search" --input "Bunny"

# Resolve a plugin:// URL to a direct stream URL + headers
python -m kodistream resolve "plugin://plugin.video.sample/?action=play&id=bbb"

# Download a video directly from a plugin:// or media URL
python -m kodistream download "plugin://plugin.video.sample/?action=play&id=bbb" -t "Big Buck Bunny"

# Add a Kodi repository (.zip URL or custom addons.xml + datadir), browse, install with deps, and update
python -m kodistream repo add https://example.com/repository.example-1.0.0.zip
python -m kodistream repo browse repository.example --refresh
python -m kodistream repo install plugin.video.example
python -m kodistream updates check --apply
```

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## Docker Compose

Build and start the container (includes `ffmpeg` and all optional plugin dependencies):

```bash
docker compose up -d --build
```

Then open `http://localhost:8765/`.
- Installed plugins, settings, and download history persist in `./docker-data`.
- Downloaded videos are saved to `./downloads`.
- Override the exposed port with `KODISTREAM_PORT=9000 docker compose up -d`.
