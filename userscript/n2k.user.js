// ==UserScript==
// @name         nhentai2komga integration
// @namespace    https://github.com/FoxeiZ/nhentai2komga
// @version      0.1.0
// @description  Show local nhentai2komga library status and actions on nhentai.net
// @match        https://nhentai.net/*
// @connect      n2k.foxeiz.dpdns.org
// @connect      100.81.12.94
// @grant        GM_xmlhttpRequest
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_registerMenuCommand
// @grant        GM_addStyle
// @run-at       document-idle
// ==/UserScript==

(function () {
  "use strict";

  const DEFAULT_SERVER_URL = "https://n2k.foxeiz.dpdns.org";
  const KEY_SERVER_URL = "n2k_server_url";
  const KEY_API_KEY = "n2k_api_key";
  const BATCH_SIZE = 100;
  const POLL_INTERVAL_MS = 2000;

  const BADGE_LABELS = {
    converted: { text: "Converted", color: "" },
    completed: { text: "Downloaded", color: "" },
    missing: { text: "Partial", color: "" },
    in_diff_lang: { text: "In diff lang", color: "#f5d742" },
    available: { text: "Available", color: "#9ee37d" },
    fuzzy: { text: "Maybe available", color: "#f5a742" },
  };

  GM_addStyle(`
    .n2k-badge {
      position: absolute;
      top: 4px;
      left: 4px;
      padding: 2px 6px;
      font-size: 12px;
      line-height: 1.3;
      background: #1f1f1f;
      color: #f0f0f0;
      border: 1px solid #555;
      pointer-events: none;
      z-index: 5;
    }
    .n2k-dimmed img {
      opacity: 0.7;
    }
    .n2k-row {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
      margin-top: 8px;
    }
    .n2k-status-text {
      font-size: 13px;
      color: #d8d8d8;
      margin-right: 4px;
    }
    .n2k-btn-danger {
      background: #8b2020 !important;
      color: #fff !important;
    }
    .n2k-modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.65);
      display: flex;
      align-items: center;
      justify-content: center;
      z-index: 99999;
    }
    .n2k-modal {
      background: #1e1e1e;
      color: #ececec;
      border: 1px solid #666;
      padding: 16px;
      width: min(420px, 92vw);
      font-family: sans-serif;
      font-size: 14px;
    }
    .n2k-modal h3 {
      margin: 0 0 12px 0;
      font-size: 16px;
    }
    .n2k-modal label {
      display: block;
      margin: 8px 0 4px 0;
    }
    .n2k-modal input {
      width: 100%;
      box-sizing: border-box;
      padding: 6px;
      background: #2b2b2b;
      color: #ececec;
      border: 1px solid #666;
    }
    .n2k-modal-actions {
      display: flex;
      gap: 8px;
      margin-top: 12px;
    }
    .n2k-modal-msg {
      margin-top: 8px;
      font-size: 13px;
    }
  `);

  function getServerUrl() {
    const raw = String(GM_getValue(KEY_SERVER_URL, DEFAULT_SERVER_URL) || DEFAULT_SERVER_URL).trim();
    return raw.replace(/\/+$/, "");
  }

  function getApiKey() {
    return String(GM_getValue(KEY_API_KEY, "") || "").trim();
  }

  function hasConfig() {
    return Boolean(getServerUrl() && getApiKey());
  }

  function gmRequest(method, path, body, overrideConfig) {
    const baseUrl = overrideConfig ? overrideConfig.serverUrl.replace(/\/+$/, "") : getServerUrl();
    const apiKey = overrideConfig ? overrideConfig.apiKey : getApiKey();
    const headers = { "X-API-Key": apiKey };
    let data;
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      data = JSON.stringify(body);
    }

    return new Promise((resolve, reject) => {
      GM_xmlhttpRequest({
        method,
        url: baseUrl + path,
        headers,
        data,
        timeout: 15000,
        onload(resp) {
          let json = null;
          try {
            json = resp.responseText ? JSON.parse(resp.responseText) : null;
          } catch (_) {
            json = null;
          }
          if (resp.status >= 200 && resp.status < 300) {
            resolve({ status: resp.status, data: json, text: resp.responseText });
          } else {
            const detail = json && json.detail ? String(json.detail) : `HTTP ${resp.status}`;
            reject(new Error(detail));
          }
        },
        onerror() {
          reject(new Error("Network error"));
        },
        ontimeout() {
          reject(new Error("Request timed out"));
        },
      });
    });
  }

  function openSettingsDialog(onSaved) {
    const existing = document.querySelector(".n2k-modal-backdrop");
    if (existing) existing.remove();

    const backdrop = document.createElement("div");
    backdrop.className = "n2k-modal-backdrop";

    const modal = document.createElement("div");
    modal.className = "n2k-modal";

    const title = document.createElement("h3");
    title.textContent = "n2k settings";

    const urlLabel = document.createElement("label");
    urlLabel.textContent = "Server URL";
    const urlInput = document.createElement("input");
    urlInput.type = "text";
    urlInput.value = getServerUrl();
    urlInput.placeholder = DEFAULT_SERVER_URL;

    const keyLabel = document.createElement("label");
    keyLabel.textContent = "API key (nh2k_...)";
    const keyInput = document.createElement("input");
    keyInput.type = "password";
    keyInput.value = getApiKey();
    keyInput.placeholder = "Paste user API key";

    const msg = document.createElement("div");
    msg.className = "n2k-modal-msg";

    const actions = document.createElement("div");
    actions.className = "n2k-modal-actions";

    const saveBtn = document.createElement("button");
    saveBtn.type = "button";
    saveBtn.textContent = "Save";
    saveBtn.className = "btn btn-primary";
    saveBtn.addEventListener("click", () => {
      GM_setValue(KEY_SERVER_URL, urlInput.value.trim().replace(/\/+$/, "") || DEFAULT_SERVER_URL);
      GM_setValue(KEY_API_KEY, keyInput.value.trim());
      backdrop.remove();
      if (onSaved) onSaved();
    });

    const testBtn = document.createElement("button");
    testBtn.type = "button";
    testBtn.textContent = "Test";
    testBtn.className = "btn btn-secondary";
    testBtn.addEventListener("click", async () => {
      const serverUrl = urlInput.value.trim().replace(/\/+$/, "");
      const apiKey = keyInput.value.trim();
      if (!serverUrl || !apiKey) {
        msg.textContent = "Enter both server URL and API key.";
        return;
      }
      msg.textContent = "Testing...";
      try {
        const res = await gmRequest("POST", "/api/v1/series/status", { items: [] }, { serverUrl, apiKey });
        const perms = Array.isArray(res.data?.permissions) ? res.data.permissions.join(", ") : "unknown";
        msg.textContent = `Connected. Permissions: ${perms}`;
      } catch (err) {
        msg.textContent = `Failed: ${err.message}`;
      }
    });

    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.textContent = "Cancel";
    cancelBtn.className = "btn btn-secondary";
    cancelBtn.addEventListener("click", () => backdrop.remove());

    actions.append(saveBtn, testBtn, cancelBtn);
    modal.append(title, urlLabel, urlInput, keyLabel, keyInput, actions, msg);
    backdrop.appendChild(modal);
    backdrop.addEventListener("click", (ev) => {
      if (ev.target === backdrop) backdrop.remove();
    });
    document.body.appendChild(backdrop);
  }

  GM_registerMenuCommand("n2k settings", () => openSettingsDialog(() => window.location.reload()));

  function isChallengePage() {
    return document.title === "Just a moment...";
  }

  function isReaderPage() {
    return /^\/g\/\d+\/\d+\/?$/.test(window.location.pathname);
  }

  function getDetailGalleryId() {
    const match = window.location.pathname.match(/^\/g\/(\d+)\/?$/);
    return match ? Number(match[1]) : null;
  }

  function detectCardLanguage(dataTags) {
    if (!dataTags) return "english";
    const tokens = String(dataTags).split(/\s+/);
    if (tokens.includes("6346")) return "japanese";
    if (tokens.includes("29963")) return "chinese";
    if (tokens.includes("12227")) return "english";
    return "english";
  }

  function formatProgress(entry) {
    const pct = Math.round(entry.progress || 0);
    if (entry.downloaded !== null && entry.total !== null) {
      return `${pct}% (${entry.downloaded}/${entry.total})`;
    }
    return `${pct}%`;
  }

  function applyCardBadge(card, entry) {
    const cover = card.querySelector("a.cover");
    if (!cover) return;

    const old = cover.querySelector(".n2k-badge");
    if (old) old.remove();
    cover.classList.remove("n2k-dimmed");

    let text = "";
    let color = "";
    if (entry.downloadStatus === "pending") {
      text = "Pending...";
    } else if (entry.downloadStatus === "downloading") {
      text = `Downloading ${formatProgress(entry)}`;
    } else {
      const meta = BADGE_LABELS[entry.fileStatus];
      if (!meta) return;
      text = meta.text;
      color = meta.color;
    }

    cover.style.position = "relative";
    cover.classList.add("n2k-dimmed");
    const badge = document.createElement("div");
    badge.className = "n2k-badge";
    badge.textContent = text;
    if (color) badge.style.color = color;
    cover.appendChild(badge);
  }

  const cardStatusCache = new Map();
  let scanTimer = null;
  let scanning = false;

  async function scanListingCards() {
    if (!hasConfig() || scanning) return;
    const cards = Array.from(document.querySelectorAll("div.gallery"));
    if (cards.length === 0) return;

    const pendingItems = [];
    const seenIds = new Set();
    const cardsById = new Map();

    for (const card of cards) {
      const cover = card.querySelector("a.cover");
      const caption = card.querySelector("div.caption");
      if (!cover || !caption) continue;
      const href = cover.getAttribute("href") || "";
      const match = href.match(/\/g\/(\d+)\/?/);
      if (!match) continue;
      const id = Number(match[1]);
      if (!cardsById.has(id)) cardsById.set(id, []);
      cardsById.get(id).push(card);

      if (cardStatusCache.has(String(id))) {
        applyCardBadge(card, cardStatusCache.get(String(id)));
        continue;
      }
      if (seenIds.has(id)) continue;
      seenIds.add(id);
      pendingItems.push({
        id,
        title: caption.textContent.trim(),
        language: detectCardLanguage(card.getAttribute("data-tags")),
      });
    }

    if (pendingItems.length === 0) return;

    scanning = true;
    try {
      for (let i = 0; i < pendingItems.length; i += BATCH_SIZE) {
        const chunk = pendingItems.slice(i, i + BATCH_SIZE);
        const res = await gmRequest("POST", "/api/v1/series/status", { items: chunk });
        const statuses = res.data?.statuses || {};
        for (const [idStr, entry] of Object.entries(statuses)) {
          cardStatusCache.set(idStr, entry);
          const matchingCards = cardsById.get(Number(idStr)) || [];
          for (const card of matchingCards) {
            applyCardBadge(card, entry);
          }
        }
      }
    } catch (err) {
      console.error("[n2k] batch status failed:", err.message);
    } finally {
      scanning = false;
    }
  }

  function scheduleListingScan() {
    if (scanTimer !== null) clearTimeout(scanTimer);
    scanTimer = setTimeout(() => {
      scanTimer = null;
      scanListingCards();
    }, 150);
  }

  function getDetailMetadata() {
    const titleEl = document.querySelector("#info h1") || document.querySelector("#info h2");
    const title = titleEl ? titleEl.textContent.trim() : "";

    let language = "english";
    const langLinks = document.querySelectorAll('#tags a[href^="/language/"]');
    for (const link of langLinks) {
      const match = (link.getAttribute("href") || "").match(/^\/language\/([^/]+)\//);
      if (match && match[1] !== "translated") {
        language = match[1].toLowerCase();
        break;
      }
    }
    return { title, language };
  }

  function makeDetailButton(label, cls, onClick) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = cls;
    btn.textContent = label;
    btn.addEventListener("click", onClick);
    return btn;
  }

  function setupDetailPage(galleryId) {
    const buttonsContainer = document.querySelector("#info .buttons");
    if (!buttonsContainer) return;

    const row = document.createElement("div");
    row.className = "n2k-row";
    buttonsContainer.insertAdjacentElement("afterend", row);

    if (!hasConfig()) {
      row.appendChild(
        makeDetailButton("Configure n2k", "btn btn-secondary", () =>
          openSettingsDialog(() => {
            row.remove();
            setupDetailPage(galleryId);
          }),
        ),
      );
      return;
    }

    let pollTimer = null;
    let canDelete = false;
    let lastEntry = null;
    const { title, language } = getDetailMetadata();

    function isActive(status) {
      return status === "pending" || status === "downloading";
    }

    function stopPolling() {
      if (pollTimer !== null) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    }

    function startPolling() {
      if (document.hidden || pollTimer !== null) return;
      pollTimer = setInterval(pollDownloadStatus, POLL_INTERVAL_MS);
    }

    function renderRow(entry) {
      lastEntry = entry;
      row.textContent = "";

      const fs = entry.fileStatus;
      const ds = entry.downloadStatus;

      if (ds === "pending") {
        const span = document.createElement("span");
        span.className = "n2k-status-text";
        span.textContent = "n2k: Pending...";
        row.appendChild(span);
        row.appendChild(makeDetailButton("Cancel", "btn btn-secondary", () => runAction("cancel")));
        return;
      }

      if (ds === "downloading") {
        const span = document.createElement("span");
        span.className = "n2k-status-text";
        span.textContent = `n2k: Downloading ${formatProgress(entry)}`;
        row.appendChild(span);
        row.appendChild(makeDetailButton("Cancel", "btn btn-secondary", () => runAction("cancel")));
        return;
      }

      if (fs === "converted" || fs === "completed") {
        const openLink = document.createElement("a");
        openLink.className = "btn btn-primary";
        openLink.href = `${getServerUrl()}/series/${galleryId}`;
        openLink.target = "_blank";
        openLink.rel = "noreferrer";
        openLink.textContent = fs === "converted" ? "Open in n2k" : "Downloaded";
        row.appendChild(openLink);
        row.appendChild(makeDetailButton("Refresh metadata", "btn btn-secondary", () => runAction("refresh")));
        if (canDelete) {
          row.appendChild(makeDetailButton("Redownload", "btn btn-secondary", () => runAction("redownload")));
          row.appendChild(makeDetailButton("Delete", "btn btn-secondary n2k-btn-danger", () => runAction("delete")));
        }
        return;
      }

      const hint = BADGE_LABELS[fs];
      if (hint) {
        const span = document.createElement("span");
        span.className = "n2k-status-text";
        span.textContent = `n2k: ${hint.text}`;
        if (hint.color) span.style.color = hint.color;
        row.appendChild(span);
      }

      const addLabel = fs === "missing" || ds === "partial" ? "Resume in n2k" : "Add to n2k";
      row.appendChild(makeDetailButton(addLabel, "btn btn-primary", () => runAction("download")));

      if (fs === "missing" && canDelete) {
        row.appendChild(makeDetailButton("Redownload", "btn btn-secondary", () => runAction("redownload")));
        row.appendChild(makeDetailButton("Delete", "btn btn-secondary n2k-btn-danger", () => runAction("delete")));
      }

      if (ds === "failed" || ds === "cancelled") {
        const errSpan = document.createElement("span");
        errSpan.className = "n2k-status-text";
        errSpan.textContent = `(${ds})`;
        row.appendChild(errSpan);
      }
    }

    async function fetchInitialStatus() {
      row.textContent = "";
      const loading = document.createElement("span");
      loading.className = "n2k-status-text";
      loading.textContent = "n2k: Checking...";
      row.appendChild(loading);

      try {
        const res = await gmRequest("POST", "/api/v1/series/status", {
          items: [{ id: galleryId, title, language }],
        });
        const perms = new Set(res.data?.permissions || []);
        canDelete = perms.has("DELETE") || perms.has("ADMIN");
        const entry = res.data?.statuses?.[String(galleryId)] || {
          fileStatus: "not_found",
          downloadStatus: null,
          downloaded: null,
          failed: 0,
          total: null,
          progress: 0,
        };
        renderRow(entry);
        if (isActive(entry.downloadStatus)) {
          startPolling();
        } else {
          stopPolling();
        }
      } catch (err) {
        row.textContent = "";
        const errSpan = document.createElement("span");
        errSpan.className = "n2k-status-text";
        errSpan.textContent = `n2k error: ${err.message}`;
        row.appendChild(errSpan);
        row.appendChild(makeDetailButton("Settings", "btn btn-secondary", () => openSettingsDialog(fetchInitialStatus)));
      }
    }

    async function pollDownloadStatus() {
      if (document.hidden) {
        stopPolling();
        return;
      }
      try {
        const res = await gmRequest("GET", `/api/v1/series/${galleryId}/download-status`);
        const data = res.data || {};
        if (isActive(data.status)) {
          renderRow({
            fileStatus: lastEntry ? lastEntry.fileStatus : "not_found",
            downloadStatus: data.status,
            downloaded: data.downloaded,
            failed: data.failed || 0,
            total: data.total,
            progress: data.progress || 0,
          });
        } else {
          stopPolling();
          await fetchInitialStatus();
        }
      } catch (_) {
        stopPolling();
      }
    }

    async function runAction(action) {
      if (action === "delete" && !window.confirm(`Delete gallery #${galleryId} from n2k?`)) return;
      if (action === "redownload" && !window.confirm(`Delete and redownload gallery #${galleryId} in n2k?`)) return;

      const path =
        action === "cancel" ? `/api/v1/downloads/${galleryId}/cancel` : `/api/v1/series/${galleryId}/${action}`;

      try {
        await gmRequest("POST", path);
        await fetchInitialStatus();
      } catch (err) {
        window.alert(`n2k ${action} failed: ${err.message}`);
      }
    }

    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        stopPolling();
      } else if (lastEntry && isActive(lastEntry.downloadStatus)) {
        pollDownloadStatus();
        startPolling();
      }
    });
    window.addEventListener("pagehide", stopPolling);

    fetchInitialStatus();
  }

  if (isChallengePage() || isReaderPage()) return;

  const detailId = getDetailGalleryId();
  if (detailId !== null) {
    setupDetailPage(detailId);
    // also scan related galleries section on detail pages
    scheduleListingScan();
  } else {
    scheduleListingScan();
    const observer = new MutationObserver(() => scheduleListingScan());
    observer.observe(document.body, { childList: true, subtree: true });
  }
})();
