(() => {
  const state = {
    system: null,
    addons: [],
    repositories: [],
    activeRepoId: null,
    activeRepoCatalog: [],
    updates: null,
    currentAddonId: null,
    history: [], // [{ url, label, inputs }]
    currentDir: null,
    hlsInstance: null,
    activeStream: null,
    downloadsTimer: null,
    pendingPromptAction: null,
    browseRun: 0,
    abandonBrowse: null,
    activeSettingsAddonId: null,
    activeSettingsSchema: [],
  };

  // Listings a plugin allows to keep, so that going back does not run it again
  const listingCache = new Map();

  const $ = (sel) => document.querySelector(sel);

  function toast(message, kind = "info") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = cleanKodiText(message);
    $("#toast-container").appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `Request failed (${res.status})`);
    }
    return data;
  }

  function switchView(viewName, syncHash = true) {
    document.querySelectorAll(".nav-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === viewName);
    });
    document.querySelectorAll(".view").forEach((v) => {
      v.classList.toggle("active", v.id === `view-${viewName}`);
    });
    if (viewName === "downloads") {
      loadDownloads();
    } else if (viewName === "repos") {
      loadRepositories();
      loadUpdates();
    }
    if (syncHash) {
      updateUrlHash(viewName);
    }
  }

  function setBrowseLoading(active, message = "Loading plugin…") {
    $("#browse-loading-text").textContent = message;
    $("#browse-loading").classList.toggle("hidden", !active);
    $("#browse-content").classList.toggle("is-loading", active);
  }

  // Shows the progress dialog of the plugin while it runs. Returns a function that stops it.
  function watchBrowseProgress(progressId) {
    const url = `/api/progress/${progressId}`;
    const bar = $("#browse-progress");
    const cancelBtn = $("#btn-browse-cancel");
    let stopped = false;
    let timer = null;

    const show = (visible) => {
      bar.classList.toggle("hidden", !visible);
      cancelBtn.classList.toggle("hidden", !visible);
    };
    const poll = async () => {
      const data = await api(url).catch(() => null);
      if (stopped) return;
      if (data) {
        show(Boolean(data.active));
        if (data.active) {
          bar.value = data.percent;
          const text = [data.heading, data.message].filter(Boolean).join(" • ").replaceAll("[CR]", " • ");
          $("#browse-loading-text").textContent = cleanKodiText(text);
        }
      }
      timer = setTimeout(poll, 500);
    };

    cancelBtn.disabled = false;
    cancelBtn.onclick = () => {
      cancelBtn.disabled = true;
      api(`${url}/cancel`, { method: "POST" }).catch((err) => toast(err.message, "error"));
    };
    timer = setTimeout(poll, 500);

    return () => {
      stopped = true;
      clearTimeout(timer);
      show(false);
    };
  }

  function setGlobalLoading(active, message = "Working…") {
    $("#global-loading-text").textContent = message;
    $("#global-loading").classList.toggle("hidden", !active);
  }

  function updateUrlHash(viewName, extra = {}) {
    const params = new URLSearchParams();
    if (viewName === "browse" && (extra.url || state.currentDir?.url)) {
      const addonId = extra.addonId ?? state.currentAddonId;
      const pluginUrl = extra.url ?? state.currentDir?.url;
      const label = extra.label ?? state.currentDir?.label;
      if (addonId) params.set("addon", addonId);
      if (pluginUrl) params.set("url", pluginUrl);
      if (label) params.set("label", label);
    } else if (viewName === "repos" && (extra.repoId || state.activeRepoId)) {
      params.set("repo", extra.repoId ?? state.activeRepoId);
    }
    const qs = params.toString();
    const nextHash = `#/${viewName}${qs ? `?${qs}` : ""}`;
    // The breadcrumbs, for the browser's back button and for reloading the page
    const saved = viewName === "browse" && state.currentDir
      ? { history: state.history.map(withoutSecrets), inputs: withoutSecrets(state.currentDir).inputs }
      : null;
    if (window.location.hash !== nextHash) {
      window.history.pushState(saved, "", nextHash);
    } else {
      window.history.replaceState(saved, "", nextHash);
    }
  }

  function withoutSecrets(dir) {
    return { url: dir.url, label: dir.label, inputs: dir.secret ? [] : dir.inputs };
  }

  async function restoreFromHash() {
    $("#prompt-modal").classList.add("hidden");
    const saved = window.history.state;
    const raw = (window.location.hash || "#/browse").replace(/^#\/?/, "");
    const [routePart, queryPart] = raw.split("?", 2);
    const viewName = ["browse", "repos", "direct", "downloads", "settings"].includes(routePart)
      ? routePart
      : "browse";
    const params = new URLSearchParams(queryPart || "");

    switchView(viewName, false);
    if (viewName === "browse") {
      const pluginUrl = params.get("url");
      const addonId = params.get("addon");
      const label = params.get("label") || addonId || "Plugin";
      if (pluginUrl && pluginUrl.startsWith("plugin://")) {
        state.currentAddonId = addonId || pluginUrl.slice("plugin://".length).split("/")[0];
        renderAddons();
        await browseUrl(pluginUrl, label, saved?.inputs || [], {
          history: saved?.history || [],
          syncHash: false,
          useCache: true,
        });
      }
    } else if (viewName === "repos") {
      const repoId = params.get("repo");
      if (repoId) {
        await openRepositoryCatalog(repoId, false);
      }
    }
  }

  // ---- System & Config ----
  async function loadSystem() {
    const data = await api("/api/system");
    state.system = data;
    const players = data.external_players.map((p) => p.name).join(", ") || "None detected";
    $("#sys-summary").textContent = `${data.os} • Players: ${players} • FFmpeg: ${data.ffmpeg_available ? "Yes" : "No"}`;

    $("#cfg-download-dir").value = data.config.download_dir;
    $("#cfg-external-player").value = data.config.external_player || "auto";
    $("#cfg-timeout").value = data.config.plugin_timeout_seconds;
    $("#cfg-segments").value = data.config.max_concurrent_segment_downloads;
    $("#cfg-verify-ssl").checked = Boolean(data.config.verify_ssl);
    $("#cfg-auto-check-updates").checked = Boolean(data.config.auto_check_updates);
    $("#cfg-auto-install-updates").checked = Boolean(data.config.auto_install_updates);
    $("#cfg-update-interval").value = data.config.update_check_interval_minutes || 360;

    $("#env-details").innerHTML = `
      <div><strong>OS:</strong> ${escapeHtml(data.os)} ${escapeHtml(data.os_release)}</div>
      <div><strong>Data directory:</strong> <code>${escapeHtml(data.data_dir)}</code></div>
      <div><strong>FFmpeg:</strong> ${data.ffmpeg_available ? "Available" : "Not found (built-in Python HLS downloader & browser proxy active)"}</div>
      <div><strong>External players:</strong> ${escapeHtml(players)}</div>
    `;
  }

  async function saveConfig() {
    await api("/api/system/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        download_dir: $("#cfg-download-dir").value.trim(),
        external_player: $("#cfg-external-player").value,
        plugin_timeout_seconds: Number($("#cfg-timeout").value) || 45,
        max_concurrent_segment_downloads: Number($("#cfg-segments").value) || 4,
        verify_ssl: $("#cfg-verify-ssl").checked,
        auto_check_updates: $("#cfg-auto-check-updates").checked,
        auto_install_updates: $("#cfg-auto-install-updates").checked,
        update_check_interval_minutes: Number($("#cfg-update-interval").value) || 360,
      }),
    });
    toast("Settings saved", "success");
    await loadSystem();
  }

  // ---- Addons ----
  async function loadAddons() {
    const data = await api("/api/addons");
    state.addons = (data.addons || []).map((a) => ({ ...a, name: cleanKodiText(a.name) }));
    listingCache.clear();
    renderAddons();
  }

  function renderAddons() {
    const plugins = state.addons.filter((a) => a.is_video_plugin);
    const modules = state.addons.filter((a) => !a.is_video_plugin);

    const pluginList = $("#plugin-list");
    pluginList.innerHTML = "";
    if (!plugins.length) {
      pluginList.innerHTML = `<div class="muted" style="font-size:12px;">No video plugins installed yet.</div>`;
    } else {
      plugins.forEach((a) => pluginList.appendChild(createAddonRow(a, true)));
    }

    const moduleList = $("#module-list");
    moduleList.innerHTML = "";
    if (!modules.length) {
      moduleList.innerHTML = `<div class="muted" style="font-size:12px;">No script modules installed.</div>`;
    } else {
      modules.forEach((a) => moduleList.appendChild(createAddonRow(a, false)));
    }
  }

  function createAddonRow(addon, clickable) {
    const row = document.createElement("div");
    row.className = "addon-item" + (state.currentAddonId === addon.addon_id ? " active" : "");

    const icon = addon.icon_url
      ? `<img class="addon-icon" src="${addon.icon_url}" alt="" />`
      : `<div class="addon-icon">${escapeHtml((addon.name || "K")[0].toUpperCase())}</div>`;

    const missing = addon.missing_dependencies?.length
      ? ` • missing ${addon.missing_dependencies.length} dep(s)`
      : "";

    row.innerHTML = `
      ${icon}
      <div class="addon-meta">
        <div class="addon-name" title="${escapeHtml(addon.addon_id)}">${escapeHtml(addon.name)}</div>
        <div class="addon-ver">v${escapeHtml(addon.version)}${escapeHtml(missing)}</div>
      </div>
      <div class="addon-actions">
        ${addon.has_settings ? `<button class="icon-btn btn-addon-cfg" title="Plugin settings">⚙</button>` : ""}
        <button class="icon-btn btn-addon-del" title="Uninstall">🗑</button>
      </div>
    `;

    if (clickable) {
      row.addEventListener("click", (e) => {
        if (e.target.closest(".addon-actions")) return;
        openPluginRoot(addon);
      });
    }

    const cfgBtn = row.querySelector(".btn-addon-cfg");
    if (cfgBtn) {
      cfgBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        openAddonSettings(addon.addon_id);
      });
    }

    row.querySelector(".btn-addon-del").addEventListener("click", async (e) => {
      e.stopPropagation();
      if (!confirm(`Uninstall "${addon.name}" (${addon.addon_id})?`)) return;
      await api(`/api/addons/${encodeURIComponent(addon.addon_id)}`, { method: "DELETE" });
      toast(`Removed ${addon.name}`, "success");
      if (state.currentAddonId === addon.addon_id) {
        state.currentAddonId = null;
        state.currentDir = null;
        state.history = [];
        $("#browse-content").innerHTML = `<div class="empty-state"><p>Plugin removed.</p></div>`;
      }
      await loadAddons();
    });

    return row;
  }

  // ---- Plugin Browsing ----
  function openPluginRoot(addon) {
    switchView("browse", false);
    state.currentAddonId = addon.addon_id;
    renderAddons();
    browseUrl(`plugin://${addon.addon_id}/`, addon.name, [], { history: [] });
  }

  // history: the directories above this one, by default those of the current one plus itself
  async function browseUrl(pluginUrl, label, inputs = [], options = {}) {
    const { history = null, syncHash = true, useCache = false, secret = false } = options;
    // Only the last request may change the page. An earlier one, like a long search, is cancelled.
    const run = ++state.browseRun;
    state.abandonBrowse?.();
    state.abandonBrowse = null;
    $("#prompt-modal").classList.add("hidden");

    const show = (data) => {
      // What was typed may lead to a page with its own name, such as the search keyword
      const cleanLabel = cleanKodiText(
        (inputs.length && data.category) || label || data.category || data.addon_name
      );
      const above = state.currentDir ? [...state.history, state.currentDir] : state.history;
      // A plugin may answer a prompt with the page it was opened from, such as its menu
      const samePage = inputs.length && state.currentDir?.label === cleanLabel;
      state.history = history || (samePage ? state.history : above);
      state.currentDir = { url: pluginUrl, label: cleanLabel, inputs, secret };
      if (syncHash && $("#view-browse").classList.contains("active")) {
        updateUrlHash("browse", {
          addonId: data.addon_id || state.currentAddonId,
          url: pluginUrl,
          label: cleanLabel,
        });
      }
      renderBrowseResult(data);
    };

    const cacheKey = JSON.stringify([pluginUrl, inputs]);
    if (useCache && listingCache.has(cacheKey)) {
      setBrowseLoading(false);
      show(listingCache.get(cacheKey));
      return;
    }

    setBrowseLoading(true, `Loading ${cleanKodiText(label || "directory")}…`);
    // crypto.randomUUID is missing when the UI is opened over plain HTTP from another device
    const progressId = Array.from({ length: 3 }, () => Math.random().toString(36).slice(2, 10).padEnd(8, "0")).join("");
    const stopProgress = watchBrowseProgress(progressId);
    state.abandonBrowse = () => {
      stopProgress();
      fetch(`/api/progress/${progressId}/cancel`, { method: "POST" }).catch(() => {});
    };
    try {
      const data = await api("/api/browse", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: pluginUrl, inputs, progress_id: progressId }),
      });

      if (run !== state.browseRun) return;

      if (data.prompt) {
        openPromptModal(data.prompt, (answer) => {
          browseUrl(pluginUrl, label, [...inputs, answer], {
            history,
            syncHash,
            secret: secret || Boolean(data.prompt.hidden),
          });
        });
        return;
      }

      listingCache.delete(cacheKey);
      if (data.cache_to_disc && data.succeeded && data.items?.length) {
        listingCache.set(cacheKey, data);
        if (listingCache.size > 10) listingCache.delete(listingCache.keys().next().value);
      }
      show(data);
    } catch (err) {
      if (run === state.browseRun) toast(err.message, "error");
    } finally {
      if (run === state.browseRun) {
        state.abandonBrowse = null;
        stopProgress();
        setBrowseLoading(false);
      }
    }
  }

  function openHistory(crumbs, idx) {
    const { url, label, inputs, secret } = crumbs[idx];
    browseUrl(url, label, inputs || [], { history: crumbs.slice(0, idx), useCache: true, secret });
  }

  function renderBrowseResult(data) {
    $("#btn-back").disabled = state.history.length === 0;
    $("#btn-reload-dir").disabled = !state.currentDir;

    // Breadcrumbs
    const crumbs = [...state.history, state.currentDir].filter(Boolean);
    const bcEl = $("#breadcrumbs");
    bcEl.innerHTML = "";
    crumbs.forEach((c, idx) => {
      const btn = document.createElement("button");
      btn.className = "crumb-btn";
      btn.textContent = c.label;
      btn.addEventListener("click", () => {
        if (idx === crumbs.length - 1) return;
        openHistory(crumbs, idx);
      });
      bcEl.appendChild(btn);
      if (idx < crumbs.length - 1) {
        const sep = document.createElement("span");
        sep.textContent = "›";
        bcEl.appendChild(sep);
      }
    });

    // Notifications banner
    const banner = $("#plugin-banner");
    if (data.notifications?.length) {
      banner.textContent = data.notifications
        .map((n) => cleanKodiText(`${n.heading}: ${n.message}`))
        .join(" | ");
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }

    // Logs
    const logsBtn = $("#btn-toggle-logs");
    const logsPanel = $("#logs-panel");
    if (data.logs?.length) {
      logsBtn.classList.remove("hidden");
      logsPanel.textContent = data.logs.map((l) => `[${l.level}] ${l.message}`).join("\n");
    } else {
      logsBtn.classList.add("hidden");
      logsPanel.classList.add("hidden");
    }

    const grid = $("#browse-content");
    grid.innerHTML = "";
    const items = data.items || [];
    if (!items.length) {
      grid.innerHTML = `<div class="empty-state"><p>This directory returned no items.</p></div>`;
      return;
    }

    items.forEach((item) => {
      const card = document.createElement("div");
      card.className = "media-card";

      const thumbUrl = item.art?.thumb || item.art?.poster || item.art?.icon || item.art?.fanart || "";
      const isFolder = Boolean(item.is_folder);
      const isPlayable = Boolean(item.is_playable) || (!isFolder && item.url && !item.url.startsWith("plugin://"));
      const cleanLabel = cleanKodiText(item.label);
      const plot = cleanKodiText(item.info?.plot || item.info?.plotoutline || item.label2 || "");
      const year = item.info?.year ? ` (${item.info.year})` : "";

      card.innerHTML = `
        <div class="media-thumb">
          ${thumbUrl ? `<img src="${escapeHtml(thumbUrl)}" alt="" loading="lazy" />` : `<div class="media-placeholder">${isFolder ? "📁" : "🎬"}</div>`}
          <span class="type-pill">${isFolder ? "Folder" : "Video"}</span>
        </div>
        <div class="media-body">
          <div class="media-title" title="${escapeHtml(cleanLabel)}">${escapeHtml(cleanLabel)}${escapeHtml(year)}</div>
          ${plot ? `<div class="media-plot">${escapeHtml(plot)}</div>` : ""}
          <div class="media-actions"></div>
        </div>
      `;

      const actions = card.querySelector(".media-actions");
      if (isFolder && !isPlayable) {
        const openBtn = document.createElement("button");
        openBtn.className = "btn btn-secondary btn-sm";
        openBtn.textContent = "Open Folder";
        openBtn.addEventListener("click", () => browseUrl(item.url, cleanLabel));
        actions.appendChild(openBtn);
        card.querySelector(".media-thumb").addEventListener("click", () => {
          browseUrl(item.url, cleanLabel);
        });
      } else {
        const streamBtn = document.createElement("button");
        streamBtn.className = "btn btn-primary btn-sm";
        streamBtn.textContent = "▶ Stream";
        streamBtn.addEventListener("click", () => prepareAndPlay(item.url, cleanLabel));

        const dlBtn = document.createElement("button");
        dlBtn.className = "btn btn-accent btn-sm";
        dlBtn.textContent = "⬇ Download";
        dlBtn.addEventListener("click", () => startDownload(item.url, cleanLabel));

        actions.appendChild(streamBtn);
        actions.appendChild(dlBtn);

        if (state.system?.external_players?.length) {
          const extBtn = document.createElement("button");
          extBtn.className = "btn btn-ghost btn-sm";
          extBtn.title = "Open in external player (VLC / mpv)";
          extBtn.textContent = "↗ Player";
          extBtn.addEventListener("click", () => openExternal(item.url, cleanLabel));
          actions.appendChild(extBtn);
        }

        card.querySelector(".media-thumb").addEventListener("click", () => {
          prepareAndPlay(item.url, cleanLabel);
        });
      }

      grid.appendChild(card);
    });
  }

  // ---- Streaming ----
  async function prepareAndPlay(url, title, inputs = []) {
    setGlobalLoading(true, `Resolving stream: ${cleanKodiText(title || "Video")}…`);
    try {
      const data = await api("/api/stream/prepare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url, title, inputs }),
      });

      if (data.status === "prompt") {
        openPromptModal(data.prompt, (answer) => {
          prepareAndPlay(url, title, [...inputs, answer]);
        });
        return;
      }

      if (data.status === "directory") {
        switchView("browse", false);
        renderBrowseResult({ ...data, addon_name: title });
        return;
      }

      openPlayerModal(data);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      setGlobalLoading(false);
    }
  }

  function openPlayerModal(streamData) {
    state.activeStream = streamData;
    $("#player-title").textContent = streamData.title || "Now Playing";
    $("#player-meta").textContent = JSON.stringify(
      { url: streamData.url, headers: streamData.headers, is_hls: streamData.is_hls },
      null,
      2
    );
    $("#btn-player-m3u").href = streamData.m3u_url;
    $("#btn-player-transcode").classList.toggle("hidden", !streamData.ffmpeg_available);
    $("#btn-player-external").classList.toggle(
      "hidden",
      !(state.system?.external_players?.length > 0)
    );
    $("#player-modal").classList.remove("hidden");

    attachStreamToVideo(streamData.proxy_url, streamData.is_hls);
    $("#btn-player-proxy").classList.add("active-mode");
    $("#btn-player-transcode").classList.remove("active-mode");
  }

  function attachStreamToVideo(srcUrl, isHls) {
    const video = $("#video-el");
    const notice = $("#player-notice");
    notice.classList.add("hidden");

    if (state.hlsInstance) {
      state.hlsInstance.destroy();
      state.hlsInstance = null;
    }

    if (isHls) {
      if (video.canPlayType("application/vnd.apple.mpegurl")) {
        video.src = srcUrl;
      } else if (window.Hls && window.Hls.isSupported()) {
        const hls = new window.Hls();
        hls.loadSource(srcUrl);
        hls.attachMedia(video);
        hls.on(window.Hls.Events.ERROR, (_, errData) => {
          if (errData.fatal) {
            notice.textContent =
              "Playback error in browser HLS player. Try 'Open External Player', 'FFmpeg Remux', or 'Download Video'.";
            notice.classList.remove("hidden");
          }
        });
        state.hlsInstance = hls;
      } else {
        notice.textContent =
          "Browser does not natively support HLS and hls.js is unavailable (offline). Use 'Open External Player', download the .m3u, or Download Video.";
        notice.classList.remove("hidden");
      }
    } else {
      video.src = srcUrl;
    }

    video.onerror = () => {
      notice.textContent =
        "Browser could not decode this stream format directly. Try 'FFmpeg Remux', 'Open External Player', or 'Download Video'.";
      notice.classList.remove("hidden");
    };
  }

  function closePlayerModal() {
    const video = $("#video-el");
    video.pause();
    video.removeAttribute("src");
    video.load();
    if (state.hlsInstance) {
      state.hlsInstance.destroy();
      state.hlsInstance = null;
    }
    state.activeStream = null;
    $("#player-modal").classList.add("hidden");
  }

  async function openExternal(url, title, inputs = []) {
    try {
      const res = await api("/api/stream/external", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url, title, inputs }),
      });
      if (res.status === "prompt") {
        openPromptModal(res.prompt, (answer) => {
          openExternal(url, title, [...inputs, answer]);
        });
        return;
      }
      toast(`Launched in ${res.player}`, "success");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // ---- Downloads ----
  async function startDownload(url, title, inputs = []) {
    setGlobalLoading(true, `Preparing download: ${cleanKodiText(title || "Video")}…`);
    try {
      let downloadUrl = url;
      let downloadTitle = cleanKodiText(title);
      let headers = {};

      if (url.startsWith("plugin://")) {
        const prep = await api("/api/stream/prepare", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url, title: downloadTitle, inputs }),
        });

        if (prep.status === "prompt") {
          setGlobalLoading(false);
          openPromptModal(prep.prompt, (answer) => {
            startDownload(url, title, [...inputs, answer]);
          });
          return;
        }
        if (prep.status === "directory") {
          switchView("browse", false);
          renderBrowseResult({ ...prep, addon_name: downloadTitle });
          return;
        }
        downloadUrl = prep.raw_url || prep.url;
        downloadTitle = prep.title || downloadTitle;
        headers = prep.headers || {};
      }

      const data = await api("/api/downloads", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: downloadUrl, title: downloadTitle, headers, inputs }),
      });
      toast(`Download queued: ${data.download.title}`, "success");
      loadDownloads();
    } catch (err) {
      toast(err.message, "error");
    } finally {
      setGlobalLoading(false);
    }
  }

  async function loadDownloads() {
    const data = await api("/api/downloads");
    const tasks = data.downloads || [];
    const activeCount = tasks.filter((t) =>
      ["queued", "resolving", "downloading"].includes(t.status)
    ).length;

    const badge = $("#dl-badge");
    badge.textContent = String(activeCount);
    badge.classList.toggle("hidden", activeCount === 0);

    renderDownloads(tasks);

    if (activeCount > 0 && !state.downloadsTimer) {
      state.downloadsTimer = setInterval(loadDownloads, 1000);
    } else if (activeCount === 0 && state.downloadsTimer) {
      clearInterval(state.downloadsTimer);
      state.downloadsTimer = null;
    }
  }

  function renderDownloads(tasks) {
    const container = $("#downloads-list");
    container.innerHTML = "";
    if (!tasks.length) {
      container.innerHTML = `<div class="empty-state"><p>No downloads yet.</p></div>`;
      return;
    }

    tasks.forEach((t) => {
      const card = document.createElement("div");
      card.className = "dl-card";

      const mbDown = (t.downloaded_bytes / 1048576).toFixed(2);
      const mbTot = t.total_bytes ? ` / ${(t.total_bytes / 1048576).toFixed(2)} MB` : " MB";
      const speed = t.speed_bps ? ` • ${(t.speed_bps / 1048576).toFixed(2)} MB/s` : "";
      const eta = t.eta_seconds != null && t.status === "downloading" ? ` • ETA ${Math.ceil(t.eta_seconds)}s` : "";

      card.innerHTML = `
        <div class="dl-top">
          <div class="dl-title">${escapeHtml(cleanKodiText(t.title))}</div>
          <span class="status-pill status-${escapeHtml(t.status)}">${escapeHtml(t.status)}</span>
        </div>
        <div class="progress-track"><div class="progress-fill" style="width:${t.progress || 0}%"></div></div>
        <div class="dl-meta">
          <span>${t.progress?.toFixed(1) || "0.0"}% (${mbDown}${mbTot}${speed}${eta})</span>
          <span>${escapeHtml(t.output_path || "")}</span>
        </div>
        ${t.error ? `<div class="muted" style="color:#fca5a5;">${escapeHtml(t.error)}</div>` : ""}
        <div class="btn-row"></div>
      `;

      const row = card.querySelector(".btn-row");
      if (["queued", "resolving", "downloading"].includes(t.status)) {
        row.appendChild(actionBtn("Pause", "btn-secondary", () => dlAction(t.id, "pause")));
        row.appendChild(actionBtn("Cancel", "btn-danger", () => dlAction(t.id, "cancel")));
      } else if (["paused", "failed"].includes(t.status)) {
        row.appendChild(actionBtn("Resume / Retry", "btn-primary", () => dlAction(t.id, "resume")));
      }
      if (t.output_path) {
        row.appendChild(actionBtn("Open Folder", "btn-ghost", () => dlAction(t.id, "open-folder")));
      }
      row.appendChild(
        actionBtn("Remove", "btn-ghost", async () => {
          await api(`/api/downloads/${encodeURIComponent(t.id)}`, { method: "DELETE" });
          loadDownloads();
        })
      );

      container.appendChild(card);
    });
  }

  function actionBtn(label, cls, onClick) {
    const btn = document.createElement("button");
    btn.className = `btn btn-sm ${cls}`;
    btn.textContent = label;
    btn.addEventListener("click", onClick);
    return btn;
  }

  async function dlAction(id, action) {
    await api(`/api/downloads/${encodeURIComponent(id)}/${action}`, { method: "POST" });
    loadDownloads();
  }

  // ---- Install Modal ----
  async function uploadZipFile(file) {
    try {
      const buf = await file.arrayBuffer();
      const data = await api("/api/addons/install-zip", {
        method: "POST",
        headers: {
          "Content-Type": "application/octet-stream",
          "X-Filename": file.name,
        },
        body: buf,
      });
      const names = data.installed.map((i) => `${i.name} (${i.version})`).join(", ");
      toast(`Installed: ${names}`, "success");
      $("#install-modal").classList.add("hidden");
      await loadAddons();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function installFromLocalPath() {
    const p = $("#install-local-path").value.trim();
    if (!p) return;
    const isHttp = /^https?:\/\//i.test(p);
    const endpoint = isHttp
      ? "/api/addons/install-url"
      : p.toLowerCase().endsWith(".zip")
      ? "/api/addons/install-zip"
      : "/api/addons/install-folder";
    const body = isHttp ? { url: p } : { path: p };
    setGlobalLoading(true, "Installing addon…");
    try {
      const data = await api(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const names = data.installed.map((i) => i.name).join(", ");
      toast(`Installed: ${names}`, "success");
      $("#install-modal").classList.add("hidden");
      $("#install-local-path").value = "";
      await Promise.all([loadAddons(), loadRepositories()]);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      setGlobalLoading(false);
    }
  }

  // ---- Repositories & Updates ----
  async function loadRepositories() {
    const data = await api("/api/repos");
    state.repositories = (data.repositories || []).map((r) => ({ ...r, name: cleanKodiText(r.name) }));
    renderRepositories();
  }

  function renderRepositories() {
    const list = $("#repos-list");
    list.innerHTML = "";
    if (!state.repositories.length) {
      list.innerHTML = `<div class="muted">No repositories configured yet. Install a repository <code>.zip</code> or add a custom <code>addons.xml</code> URL.</div>`;
      return;
    }

    state.repositories.forEach((repo) => {
      const row = document.createElement("div");
      row.className = "repo-row" + (state.activeRepoId === repo.id ? " active" : "");
      const sub = repo.addon_count
        ? `${repo.addon_count} addon(s)`
        : "Catalog not fetched yet";
      const err = repo.last_error ? ` • Error: ${repo.last_error}` : "";

      row.innerHTML = `
        <div>
          <div style="font-weight:600;">${escapeHtml(repo.name)} <span class="muted">(${escapeHtml(repo.source)})</span></div>
          <div class="muted" style="font-size:12px;">${escapeHtml(repo.id)} • ${escapeHtml(sub)}${escapeHtml(err)}</div>
        </div>
        <div class="btn-row">
          <button class="btn btn-primary btn-sm btn-repo-browse">Browse</button>
          <button class="btn btn-ghost btn-sm btn-repo-refresh">↻</button>
          <button class="btn btn-danger btn-sm btn-repo-del">Remove</button>
        </div>
      `;

      row.querySelector(".btn-repo-browse").addEventListener("click", () => {
        openRepositoryCatalog(repo.id, false);
      });
      row.querySelector(".btn-repo-refresh").addEventListener("click", () => {
        openRepositoryCatalog(repo.id, true);
      });
      row.querySelector(".btn-repo-del").addEventListener("click", async () => {
        if (!confirm(`Remove repository "${repo.name}"?`)) return;
        await api(`/api/repos/${encodeURIComponent(repo.id)}`, { method: "DELETE" });
        if (state.activeRepoId === repo.id) {
          state.activeRepoId = null;
          $("#repo-catalog-card").classList.add("hidden");
        }
        toast(`Removed repository ${repo.name}`, "success");
        await Promise.all([loadRepositories(), loadAddons()]);
      });
      list.appendChild(row);
    });
  }

  async function openRepositoryCatalog(repoId, refresh = false) {
    state.activeRepoId = repoId;
    renderRepositories();
    updateUrlHash("repos", { repoId });
    setGlobalLoading(true, refresh ? "Refreshing repository catalog…" : "Loading repository catalog…");
    try {
      const data = await api(
        `/api/repos/${encodeURIComponent(repoId)}/addons?refresh=${refresh ? "1" : "0"}`
      );
      state.activeRepoCatalog = data.addons || [];
      const repoObj = state.repositories.find((r) => r.id === repoId);
      $("#repo-catalog-title").textContent = `${repoObj?.name || repoId} (${state.activeRepoCatalog.length})`;
      $("#repo-catalog-card").classList.remove("hidden");
      renderRepoCatalog();
      await loadRepositories();
    } catch (err) {
      toast(err.message, "error");
    } finally {
      setGlobalLoading(false);
    }
  }

  function renderRepoCatalog() {
    const q = ($("#repo-catalog-search").value || "").trim().toLowerCase();
    const list = $("#repo-catalog-list");
    list.innerHTML = "";
    const items = state.activeRepoCatalog.filter(
      (a) =>
        !q ||
        (a.name || "").toLowerCase().includes(q) ||
        (a.addon_id || "").toLowerCase().includes(q) ||
        (a.summary || "").toLowerCase().includes(q)
    );
    if (!items.length) {
      list.innerHTML = `<div class="empty-state"><p>No addons match your filter.</p></div>`;
      return;
    }

    items.forEach((a) => {
      const card = document.createElement("div");
      card.className = "media-card";
      const kind = a.is_video_plugin ? "Video Plugin" : a.is_repository ? "Repository" : "Module";
      const statusTxt = a.update_available
        ? `Update: ${a.installed_version} → ${a.version}`
        : a.installed_version
        ? `Installed v${a.installed_version}`
        : `v${a.version}`;

      card.innerHTML = `
        <div class="media-thumb" style="height:110px;">
          ${a.icon_url ? `<img src="${escapeHtml(a.icon_url)}" alt="" loading="lazy" />` : `<div class="media-placeholder">📦</div>`}
          <span class="type-pill">${kind}</span>
        </div>
        <div class="media-body">
          <div class="media-title">${escapeHtml(cleanKodiText(a.name))}</div>
          <div class="muted" style="font-size:12px;">${escapeHtml(a.addon_id)} • ${escapeHtml(statusTxt)}</div>
          ${a.summary ? `<div class="media-plot">${escapeHtml(cleanKodiText(a.summary))}</div>` : ""}
          <div class="media-actions"></div>
        </div>
      `;

      const actions = card.querySelector(".media-actions");
      const btn = document.createElement("button");
      if (a.update_available) {
        btn.className = "btn btn-accent btn-sm";
        btn.textContent = `⬆ Update to ${a.version}`;
      } else if (a.installed_version) {
        btn.className = "btn btn-ghost btn-sm";
        btn.textContent = "Reinstall";
      } else {
        btn.className = "btn btn-primary btn-sm";
        btn.textContent = "⬇ Install";
      }
      btn.addEventListener("click", () => installAddonFromRepo(a.addon_id, state.activeRepoId));
      actions.appendChild(btn);
      list.appendChild(card);
    });
  }

  async function installAddonFromRepo(addonId, repoId) {
    setGlobalLoading(true, `Installing ${addonId} & dependencies…`);
    try {
      const res = await api("/api/repos/install", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ addon_id: addonId, repo_id: repoId }),
      });
      const count = res.installed?.length || 1;
      toast(`Installed ${addonId} (${count} package(s) total)`, "success");
      if (res.skipped_dependencies?.length) {
        toast(`Unresolved optional/external deps: ${res.skipped_dependencies.join(", ")}`, "info");
      }
      await Promise.all([loadAddons(), loadUpdates()]);
      if (state.activeRepoId) {
        await openRepositoryCatalog(state.activeRepoId, false);
      }
    } catch (err) {
      toast(err.message, "error");
    } finally {
      setGlobalLoading(false);
    }
  }

  async function loadUpdates() {
    const data = await api("/api/updates");
    state.updates = data;
    const avail = data.available_updates || [];
    const recent = data.recent_updates || [];

    const badge = $("#upd-badge");
    badge.textContent = String(avail.length);
    badge.classList.toggle("hidden", avail.length === 0);
    $("#btn-apply-all-updates").classList.toggle("hidden", avail.length === 0);

    const lastStr = data.last_check_at
      ? `Last checked: ${new Date(data.last_check_at * 1000).toLocaleString()}`
      : "Not checked yet";
    const autoStr = data.auto_check_updates
      ? data.auto_install_updates
        ? " • Auto-update ON"
        : " • Auto-check ON"
      : " • Auto-check OFF";
    $("#updates-meta").textContent = `${lastStr}${autoStr}`;

    const box = $("#updates-list");
    box.innerHTML = "";
    if (data.last_error) {
      const errEl = document.createElement("div");
      errEl.className = "muted";
      errEl.style.color = "#fca5a5";
      errEl.textContent = `Last error: ${data.last_error}`;
      box.appendChild(errEl);
    }

    if (!avail.length && !recent.length) {
      const empty = document.createElement("div");
      empty.className = "muted";
      empty.textContent = "All installed addons are up to date.";
      box.appendChild(empty);
      return;
    }

    avail.forEach((u) => {
      const row = document.createElement("div");
      row.className = "repo-row";
      row.innerHTML = `
        <div>
          <strong>${escapeHtml(cleanKodiText(u.name))}</strong>
          <div class="muted" style="font-size:12px;">${escapeHtml(u.addon_id)}: ${escapeHtml(u.installed_version)} → <strong>${escapeHtml(u.available_version)}</strong> (${escapeHtml(cleanKodiText(u.repo_name))})</div>
        </div>
        <button class="btn btn-accent btn-sm">⬆ Update</button>
      `;
      row.querySelector("button").addEventListener("click", async () => {
        setGlobalLoading(true, `Updating ${u.addon_id}…`);
        try {
          await api("/api/updates/apply", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ addon_id: u.addon_id }),
          });
          toast(`Updated ${u.name} to ${u.available_version}`, "success");
          await Promise.all([loadAddons(), loadUpdates()]);
          if (state.activeRepoId) await openRepositoryCatalog(state.activeRepoId, false);
        } catch (err) {
          toast(err.message, "error");
        } finally {
          setGlobalLoading(false);
        }
      });
      box.appendChild(row);
    });

    if (recent.length) {
      const hdr = document.createElement("div");
      hdr.className = "muted";
      hdr.style.fontSize = "12px";
      hdr.style.marginTop = "6px";
      hdr.textContent = "Recent automatic / applied updates:";
      box.appendChild(hdr);
      recent.slice(0, 5).forEach((r) => {
        const row = document.createElement("div");
        row.className = "muted";
        row.style.fontSize = "12px";
        row.textContent = `✓ ${r.addon_id}: ${r.from_version} → ${r.to_version} (${new Date(r.updated_at * 1000).toLocaleString()})`;
        box.appendChild(row);
      });
    }
  }

  // ---- Interactive Prompt Modal ----
  function openPromptModal(prompt, onSubmit) {
    state.pendingPromptAction = onSubmit;
    $("#prompt-heading").textContent = cleanKodiText(prompt.heading) || "Input Required";
    $("#prompt-message").textContent = cleanKodiText(prompt.message);
    $("#prompt-message").classList.toggle("hidden", !prompt.message);
    const body = $("#prompt-body");
    body.innerHTML = "";

    if (prompt.type === "select") {
      (prompt.options || []).forEach((opt) => {
        const btn = document.createElement("button");
        btn.className = "select-option";
        btn.textContent = cleanKodiText(opt.label);
        btn.addEventListener("click", () => {
          $("#prompt-modal").classList.add("hidden");
          onSubmit(opt.index);
        });
        body.appendChild(btn);
      });
      $("#btn-submit-prompt").classList.add("hidden");
    } else {
      $("#btn-submit-prompt").classList.remove("hidden");
      const input = document.createElement("input");
      input.id = "prompt-text-input";
      input.type = prompt.hidden ? "password" : "text";
      input.value = prompt.default || "";
      input.placeholder = "Type here…";
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter") submitTextPrompt();
      });
      body.appendChild(input);
      setTimeout(() => input.focus(), 40);
    }

    $("#prompt-modal").classList.remove("hidden");
  }

  function submitTextPrompt() {
    const inp = $("#prompt-text-input");
    const val = inp ? inp.value : "";
    const cb = state.pendingPromptAction;
    $("#prompt-modal").classList.add("hidden");
    if (cb) cb(val);
  }

  // ---- Addon Settings Modal ----
  async function openAddonSettings(addonId) {
    const data = await api(`/api/addons/${encodeURIComponent(addonId)}/settings`);
    state.activeSettingsAddonId = addonId;
    state.activeSettingsSchema = data.schema || [];
    $("#addon-settings-title").textContent = `${cleanKodiText(data.name)} — Settings`;

    const body = $("#addon-settings-body");
    body.innerHTML = "";
    if (!state.activeSettingsSchema.length) {
      body.innerHTML = `<div class="muted">No configurable settings declared in settings.xml.</div>`;
    } else {
      state.activeSettingsSchema.forEach((f) => {
        const wrap = document.createElement("div");
        wrap.className = "field";
        const val = data.values[f.id] ?? f.default ?? "";
        const label = document.createElement("label");
        label.textContent = f.label || f.id;
        wrap.appendChild(label);

        if (f.type === "bool" || f.type === "boolean") {
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.dataset.sid = f.id;
          cb.checked = String(val).toLowerCase() === "true";
          wrap.appendChild(cb);
        } else if (f.options?.length || f.values?.length) {
          const sel = document.createElement("select");
          sel.dataset.sid = f.id;
          const opts = f.options?.length
            ? f.options
            : f.values.map((v) => ({ value: v, label: v }));
          opts.forEach((o) => {
            const op = document.createElement("option");
            op.value = o.value;
            op.textContent = o.label;
            if (String(o.value) === String(val)) op.selected = true;
            sel.appendChild(op);
          });
          wrap.appendChild(sel);
        } else {
          const inp = document.createElement("input");
          inp.type = f.type === "number" || f.type === "integer" ? "number" : "text";
          inp.dataset.sid = f.id;
          inp.value = val;
          wrap.appendChild(inp);
        }
        body.appendChild(wrap);
      });
    }
    $("#addon-settings-modal").classList.remove("hidden");
  }

  async function saveAddonSettings() {
    if (!state.activeSettingsAddonId) return;
    const values = {};
    $("#addon-settings-body")
      .querySelectorAll("[data-sid]")
      .forEach((el) => {
        values[el.dataset.sid] = el.type === "checkbox" ? (el.checked ? "true" : "false") : el.value;
      });
    await api(`/api/addons/${encodeURIComponent(state.activeSettingsAddonId)}/settings`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ values }),
    });
    toast("Addon settings saved", "success");
    $("#addon-settings-modal").classList.add("hidden");
  }

  function cleanKodiText(str) {
    return String(str ?? "")
      .replace(/\[CR\]/gi, "\n")
      .replace(/\[\/?(?:COLOR|B|I|LIGHT|UPPERCASE|LOWERCASE|CAPITALIZE)(?:\s+[^\]]+)?\]/gi, "")
      .trim();
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // ---- Bind Events ----
  window.addEventListener("unhandledrejection", (e) => {
    toast(e.reason?.message || "Request failed", "error");
  });

  document.addEventListener("DOMContentLoaded", async () => {
    document.querySelectorAll(".nav-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    $("#btn-refresh-addons").addEventListener("click", loadAddons);
    $("#btn-refresh-downloads").addEventListener("click", loadDownloads);
    $("#btn-save-config").addEventListener("click", saveConfig);

    $("#btn-back").addEventListener("click", () => {
      if (state.history.length) openHistory(state.history, state.history.length - 1);
    });
    $("#btn-reload-dir").addEventListener("click", () => {
      if (state.currentDir) {
        const { url, label, inputs, secret } = state.currentDir;
        browseUrl(url, label, inputs || [], { history: state.history, secret });
      }
    });
    $("#btn-toggle-logs").addEventListener("click", () => {
      $("#logs-panel").classList.toggle("hidden");
    });

    // Direct URL actions
    $("#btn-direct-stream").addEventListener("click", () => {
      const u = $("#direct-url").value.trim();
      if (u) prepareAndPlay(u, $("#direct-title").value.trim() || "Direct Stream");
    });
    $("#btn-direct-external").addEventListener("click", () => {
      const u = $("#direct-url").value.trim();
      if (u) openExternal(u, $("#direct-title").value.trim() || "Direct Stream");
    });
    $("#btn-direct-download").addEventListener("click", () => {
      const u = $("#direct-url").value.trim();
      if (u) startDownload(u, $("#direct-title").value.trim() || "video");
    });

    // Player modal
    $("#btn-close-player").addEventListener("click", closePlayerModal);
    $("#btn-player-proxy").addEventListener("click", () => {
      if (!state.activeStream) return;
      $("#btn-player-proxy").classList.add("active-mode");
      $("#btn-player-transcode").classList.remove("active-mode");
      attachStreamToVideo(state.activeStream.proxy_url, state.activeStream.is_hls);
    });
    $("#btn-player-transcode").addEventListener("click", () => {
      if (!state.activeStream) return;
      $("#btn-player-transcode").classList.add("active-mode");
      $("#btn-player-proxy").classList.remove("active-mode");
      attachStreamToVideo(state.activeStream.transcode_url, false);
    });
    $("#btn-player-external").addEventListener("click", () => {
      if (!state.activeStream) return;
      openExternal(state.activeStream.raw_url || state.activeStream.url, state.activeStream.title);
    });
    $("#btn-player-download").addEventListener("click", () => {
      if (!state.activeStream) return;
      startDownload(state.activeStream.raw_url || state.activeStream.url, state.activeStream.title);
    });

    // Install modal
    $("#btn-open-install").addEventListener("click", () => {
      $("#install-modal").classList.remove("hidden");
    });
    $("#btn-close-install").addEventListener("click", () => {
      $("#install-modal").classList.add("hidden");
    });
    $("#zip-file-input").addEventListener("change", (e) => {
      if (e.target.files?.[0]) uploadZipFile(e.target.files[0]);
      e.target.value = "";
    });
    $("#btn-install-path").addEventListener("click", installFromLocalPath);

    const dz = $("#dropzone");
    dz.addEventListener("dragover", (e) => {
      e.preventDefault();
      dz.classList.add("dragover");
    });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
      const file = e.dataTransfer?.files?.[0];
      if (file) uploadZipFile(file);
    });

    // Prompt modal
    $("#btn-close-prompt").addEventListener("click", () => $("#prompt-modal").classList.add("hidden"));
    $("#btn-cancel-prompt").addEventListener("click", () => $("#prompt-modal").classList.add("hidden"));
    $("#btn-submit-prompt").addEventListener("click", submitTextPrompt);

    // Addon settings modal
    $("#btn-close-addon-settings").addEventListener("click", () =>
      $("#addon-settings-modal").classList.add("hidden")
    );
    $("#btn-save-addon-settings").addEventListener("click", saveAddonSettings);

    window.addEventListener("popstate", () => {
      restoreFromHash();
    });

    // Repositories & Updates events
    $("#btn-refresh-repos").addEventListener("click", loadRepositories);
    $("#btn-add-repo-zip").addEventListener("click", async () => {
      const zipUrl = $("#repo-zip-url").value.trim();
      if (!zipUrl) return;
      setGlobalLoading(true, "Installing repository .zip…");
      try {
        const res = await api("/api/repos", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ zip_url: zipUrl }),
        });
        const names = (res.installed || []).map((i) => i.name).join(", ");
        toast(`Installed: ${names}`, "success");
        $("#repo-zip-url").value = "";
        await Promise.all([loadRepositories(), loadAddons()]);
      } catch (err) {
        toast(err.message, "error");
      } finally {
        setGlobalLoading(false);
      }
    });
    $("#btn-add-repo-custom").addEventListener("click", async () => {
      const infoUrl = $("#repo-custom-info").value.trim();
      const datadirUrl = $("#repo-custom-datadir").value.trim();
      if (!infoUrl || !datadirUrl) {
        toast("Both addons.xml URL and datadir URL are required", "error");
        return;
      }
      setGlobalLoading(true, "Adding custom repository…");
      try {
        const res = await api("/api/repos", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            name: $("#repo-custom-name").value.trim(),
            info_url: infoUrl,
            datadir_url: datadirUrl,
            checksum_url: $("#repo-custom-checksum").value.trim(),
          }),
        });
        toast(`Added repository: ${res.repository.name}`, "success");
        $("#repo-custom-name").value = "";
        $("#repo-custom-info").value = "";
        $("#repo-custom-datadir").value = "";
        $("#repo-custom-checksum").value = "";
        await loadRepositories();
        await openRepositoryCatalog(res.repository.id, true);
      } catch (err) {
        toast(err.message, "error");
      } finally {
        setGlobalLoading(false);
      }
    });
    $("#btn-refresh-catalog").addEventListener("click", () => {
      if (state.activeRepoId) openRepositoryCatalog(state.activeRepoId, true);
    });
    $("#repo-catalog-search").addEventListener("input", renderRepoCatalog);
    $("#btn-check-updates").addEventListener("click", async () => {
      setGlobalLoading(true, "Checking repositories for updates…");
      try {
        const st = await api("/api/updates/check", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ refresh: true, apply: false }),
        });
        const count = st.available_updates?.length || 0;
        toast(
          count ? `${count} update(s) available` : "All addons are up to date",
          count ? "info" : "success"
        );
        await loadUpdates();
      } catch (err) {
        toast(err.message, "error");
      } finally {
        setGlobalLoading(false);
      }
    });
    $("#btn-apply-all-updates").addEventListener("click", async () => {
      setGlobalLoading(true, "Installing all addon updates…");
      try {
        await api("/api/updates/apply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        toast("Updates applied", "success");
        await Promise.all([loadAddons(), loadUpdates()]);
        if (state.activeRepoId) await openRepositoryCatalog(state.activeRepoId, false);
      } catch (err) {
        toast(err.message, "error");
      } finally {
        setGlobalLoading(false);
      }
    });

    await Promise.all([loadSystem(), loadAddons(), loadDownloads(), loadRepositories(), loadUpdates()]);
    await restoreFromHash();
  });
})();
