// ==UserScript==
// @name         nhentai2komga integration
// @namespace    https://github.com/FoxeiZ/nhentai2komga
// @version      0.1.12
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
  const POLL_MAX_INTERVAL_MS = 30000;
  const MAX_POLL_RETRIES = 5;
  const CARD_CACHE_TTL_MS = 60000;

  const BADGE_LABELS = {
    converted: { text: "Converted", color: "" },
    completed: { text: "Downloaded", color: "" },
    missing: { text: "Partial", color: "" },
    in_diff_lang: { text: "In diff lang", color: "" },
    available: { text: "Available", color: "" },
  };

  const LANGUAGE_ISO_MAP = {
    english: "en",
    japanese: "ja",
    chinese: "zh",
    korean: "ko",
  };

  GM_addStyle(`
    .n2k-badge {
      position: absolute;
      top: 4px;
      left: 4px;
      max-width: calc(100% - 8px);
      box-sizing: border-box;
      padding: 2px 6px;
      font-size: 12px;
      line-height: 1.3;
      background: var(--bg-raised);
      color: var(--text-bright);
      border: 1px solid var(--border-strong);
      border-radius: 3px;
      pointer-events: none;
      z-index: 5;
    }
    .n2k-badge-accent {
      background: var(--accent);
      border-color: var(--accent);
      color: white;
      font-weight: 600;
    }
    .n2k-badge-outline {
      background: var(--bg-raised);
      border-color: var(--accent);
      color: var(--text-bright);
      font-weight: 600;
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
    .n2k-status-pill {
      position: relative;
      display: inline-flex;
      align-items: center;
      box-sizing: border-box;
      max-width: 100%;
      padding: 10px 12px;
      font: inherit;
      font-size: 13px;
      line-height: 18px;
      font-weight: 600;
      background: var(--bg-elevated);
      background: color-mix(in srgb, var(--bg-elevated) 65%, transparent);
      color: var(--text-secondary);
      border: 1px solid transparent;
      border-radius: 3px;
      overflow: hidden;
      white-space: nowrap;
    }
    .n2k-status-pill-accent {
      background: var(--bg-elevated);
      background: color-mix(in srgb, var(--accent) 14%, transparent);
      border-color: var(--accent);
      border-color: color-mix(in srgb, var(--accent) 45%, transparent);
      color: var(--text-bright);
    }
    .n2k-status-pill-error {
      background: var(--bg-elevated);
      background: color-mix(in srgb, var(--error) 14%, transparent);
      color: var(--error);
      white-space: normal;
      overflow-wrap: anywhere;
    }
    .n2k-status-pill-muted {
      color: var(--text-secondary);
      opacity: 0.85;
      white-space: normal;
      overflow-wrap: anywhere;
    }
    .n2k-status-pill-bar {
      position: absolute;
      left: 0;
      bottom: 0;
      height: 3px;
      background: var(--accent);
      pointer-events: none;
    }
    .n2k-listing-notice {
      position: fixed;
      bottom: 12px;
      right: 12px;
      z-index: 99990;
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 8px 10px;
      max-width: min(360px, 92vw);
      background: var(--bg-raised);
      color: var(--text-primary);
      border: 1px solid var(--border-strong);
      border-radius: 3px;
      box-shadow: 0 6px 18px var(--shadow);
      font-size: 13px;
    }
    .n2k-btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 0.45em;
      vertical-align: middle;
      margin: 0;
      padding: 10px 12px;
      border: 1px solid transparent;
      border-radius: 3px;
      outline: 0;
      font: inherit;
      font-weight: 700;
      line-height: 18px;
      text-align: center;
      text-decoration: none;
      cursor: pointer;
      transition: background-color 0.12s, border-color 0.12s, color 0.12s;
    }
    .n2k-btn:focus-visible {
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }
    .n2k-btn:disabled {
      opacity: 0.6;
      cursor: not-allowed;
    }
    .n2k-btn-primary {
      background-color: var(--accent);
      color: white;
    }
    .n2k-btn-primary:hover {
      background-color: var(--accent-hover);
      color: white;
    }
    .n2k-btn-secondary {
      background-color: var(--bg-elevated);
      color: var(--text-bright);
    }
    .n2k-btn-secondary:hover {
      background-color: var(--bg-input);
      color: var(--text-bright);
    }
    .n2k-btn-danger {
      background-color: var(--accent-dark);
      color: white;
    }
    .n2k-btn-danger:hover {
      background-color: var(--error);
      color: white;
    }
    .n2k-modal-backdrop {
      position: fixed;
      inset: 0;
      background: var(--overlay);
      display: flex;
      align-items: center;
      justify-content: center;
      z-index: 99999;
    }
    .n2k-modal {
      background: var(--bg-raised);
      color: var(--text-primary);
      border: 1px solid var(--border-strong);
      border-radius: 3px;
      box-shadow: 0 10px 30px var(--shadow);
      padding: 16px;
      width: min(420px, 92vw);
      font-size: 14px;
    }
    .n2k-modal h3 {
      margin: 0 0 12px 0;
      font-size: 16px;
      color: var(--text-bright);
    }
    .n2k-modal label {
      display: block;
      margin: 8px 0 4px 0;
      color: var(--text-secondary);
    }
    .n2k-modal input {
      width: 100%;
      box-sizing: border-box;
      padding: 8px 10px;
      background: var(--bg-input);
      color: var(--text-bright);
      border: var(--input-border, 1px solid var(--border));
      border-radius: 3px;
    }
    .n2k-modal-actions {
      display: flex;
      gap: 8px;
      margin-top: 12px;
    }
    .n2k-modal-msg {
      margin-top: 8px;
      font-size: 13px;
      color: var(--text-secondary);
    }
  `);

  function normalizeServerUrl(raw) {
    const trimmed = String(raw || "").trim().replace(/\/+$/, "");
    if (!trimmed) return "";
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
        return "";
      }
      return parsed.origin + parsed.pathname.replace(/\/+$/, "");
    } catch (_) {
      return "";
    }
  }

  function getServerUrl() {
    const raw = String(GM_getValue(KEY_SERVER_URL, DEFAULT_SERVER_URL) || DEFAULT_SERVER_URL).trim();
    return normalizeServerUrl(raw) || DEFAULT_SERVER_URL;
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
            const err = new Error(detail);
            err.status = resp.status;
            reject(err);
          }
        },
        onerror() {
          const err = new Error("Network error");
          err.status = null;
          reject(err);
        },
        ontimeout() {
          const err = new Error("Request timed out");
          err.status = null;
          reject(err);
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
    saveBtn.className = "n2k-btn n2k-btn-primary";
    saveBtn.addEventListener("click", () => {
      const rawUrl = urlInput.value.trim();
      const serverUrl = rawUrl ? normalizeServerUrl(rawUrl) : DEFAULT_SERVER_URL;
      if (!serverUrl) {
        msg.textContent = "Server URL must start with http:// or https://.";
        return;
      }
      GM_setValue(KEY_SERVER_URL, serverUrl);
      GM_setValue(KEY_API_KEY, keyInput.value.trim());
      backdrop.remove();
      if (onSaved) onSaved();
    });

    const testBtn = document.createElement("button");
    testBtn.type = "button";
    testBtn.textContent = "Test";
    testBtn.className = "n2k-btn n2k-btn-secondary";
    testBtn.addEventListener("click", async () => {
      const serverUrl = normalizeServerUrl(urlInput.value);
      const apiKey = keyInput.value.trim();
      if (!serverUrl || !apiKey) {
        msg.textContent = "Enter a valid http(s) server URL and API key.";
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
    cancelBtn.className = "n2k-btn n2k-btn-secondary";
    cancelBtn.addEventListener("click", () => backdrop.remove());

    actions.append(saveBtn, testBtn, cancelBtn);
    modal.append(title, urlLabel, urlInput, keyLabel, keyInput, actions, msg);
    backdrop.appendChild(modal);
    backdrop.addEventListener("click", (ev) => {
      if (ev.target === backdrop) backdrop.remove();
    });
    // mount inside #app so nhentai theme css variables apply
    (document.querySelector("#app") || document.body).appendChild(backdrop);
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

  function detectCardLanguage(card) {
    if (card.classList.contains("lang-jp")) return "japanese";
    if (card.classList.contains("lang-cn")) return "chinese";
    if (card.classList.contains("lang-gb")) return "english";
    // fallback for legacy data-tags markup
    const dataTags = card.getAttribute("data-tags");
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

  function resolveSeriesMatchBadge(entry) {
    const match = entry && entry.seriesMatch;
    if (!match || !match.kind) return null;
    const langs = Array.isArray(match.localLanguages) ? match.localLanguages : [];
    const isoList = langs.map((lang) => LANGUAGE_ISO_MAP[lang] || lang).filter(Boolean).join("/");
    if (match.kind === "new_chapter") {
      if (match.sameLanguage) {
        return { text: "New chapter", color: "var(--accent)", dim: false, variant: "accent" };
      }
      return {
        text: isoList ? `New ch (have ${isoList})` : "New ch (diff lang)",
        color: "var(--text-bright)",
        dim: false,
        variant: "outline",
      };
    }
    if (match.kind === "in_series") {
      if (match.sameLanguage) {
        return { text: "In series", color: "", dim: true, variant: "" };
      }
      return { text: isoList ? `Have ${isoList}` : "In diff lang", color: "", dim: true, variant: "" };
    }
    return null;
  }

  function applyCardBadge(card, entry) {
    const cover = card.querySelector("a.cover");
    if (!cover) return;

    let text = "";
    let color = "";
    let dim = true;
    let variant = "";
    if (entry.downloadStatus === "pending") {
      text = "Pending...";
    } else if (entry.downloadStatus === "downloading") {
      text = `Downloading ${formatProgress(entry)}`;
    } else if (entry.downloadStatus === "converting") {
      text = "Converting...";
    } else if (entry.downloadStatus === "paused") {
      text = `Paused ${formatProgress(entry)}`;
    } else if (entry.downloadStatus === "failed") {
      text = "Failed";
    } else if (entry.downloadStatus === "cancelled") {
      text = "Cancelled";
    } else {
      const seriesMeta = resolveSeriesMatchBadge(entry);
      const meta = seriesMeta || BADGE_LABELS[entry.fileStatus];
      if (!meta) {
        const old = cover.querySelector(".n2k-badge");
        if (old) old.remove();
        cover.classList.remove("n2k-dimmed");
        return;
      }
      text = meta.text;
      color = meta.variant ? "" : meta.color;
      dim = meta.dim !== false;
      variant = meta.variant || "";
    }

    // skip dom mutation when badge already matches to avoid observer loops
    const existing = cover.querySelector(".n2k-badge");
    const wantDim = dim ? "1" : "0";
    if (
      existing &&
      existing.textContent === text &&
      existing.dataset.color === color &&
      existing.dataset.dim === wantDim &&
      existing.dataset.variant === variant
    ) {
      return;
    }
    if (existing) existing.remove();

    cover.style.position = "relative";
    cover.classList.toggle("n2k-dimmed", dim);
    const badge = document.createElement("div");
    badge.className = variant ? `n2k-badge n2k-badge-${variant}` : "n2k-badge";
    badge.textContent = text;
    badge.dataset.color = color;
    badge.dataset.dim = wantDim;
    badge.dataset.variant = variant;
    if (color) badge.style.color = color;
    cover.appendChild(badge);
  }

  const cardStatusCache = new Map();
  let scanTimer = null;
  let scanning = false;

  function getCachedCardStatus(idStr) {
    const record = cardStatusCache.get(idStr);
    if (!record) return null;
    if (Date.now() >= record.expiresAt) {
      cardStatusCache.delete(idStr);
      return null;
    }
    return record.entry;
  }

  function setCachedCardStatus(idStr, entry) {
    cardStatusCache.set(idStr, { entry, expiresAt: Date.now() + CARD_CACHE_TTL_MS });
  }

  function clearListingNotice() {
    const existing = document.querySelector(".n2k-listing-notice");
    if (existing) existing.remove();
  }

  function showListingNotice(message) {
    clearListingNotice();
    const notice = document.createElement("div");
    notice.className = "n2k-listing-notice";
    const text = document.createElement("span");
    text.textContent = `n2k: ${message}`;
    const btn = makeDetailButton("Settings", "n2k-btn n2k-btn-secondary", () =>
      openSettingsDialog(() => {
        cardStatusCache.clear();
        clearListingNotice();
        scheduleListingScan();
      }),
    );
    const closeBtn = makeDetailButton("Dismiss", "n2k-btn n2k-btn-secondary", clearListingNotice);
    notice.append(text, btn, closeBtn);
    (document.querySelector("#app") || document.body).appendChild(notice);
  }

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

      const cached = getCachedCardStatus(String(id));
      if (cached !== null) {
        applyCardBadge(card, cached);
        continue;
      }
      if (seenIds.has(id)) continue;
      seenIds.add(id);
      pendingItems.push({
        id,
        title: caption.textContent.trim(),
        language: detectCardLanguage(card),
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
          setCachedCardStatus(idStr, entry);
          const matchingCards = cardsById.get(Number(idStr)) || [];
          for (const card of matchingCards) {
            applyCardBadge(card, entry);
          }
        }
      }
      clearListingNotice();
    } catch (err) {
      console.error("[n2k] batch status failed:", err.message);
      showListingNotice(err.message);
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

  function makeStatusPill(text, variant, progress) {
    const pill = document.createElement("span");
    pill.className = variant ? `n2k-status-pill n2k-status-pill-${variant}` : "n2k-status-pill";
    pill.textContent = text;
    if (typeof progress === "number" && Number.isFinite(progress)) {
      const clamped = Math.max(0, Math.min(100, progress));
      const bar = document.createElement("span");
      bar.className = "n2k-status-pill-bar";
      bar.style.width = `${clamped}%`;
      pill.appendChild(bar);
    }
    return pill;
  }

  function makeDetailButton(label, cls, onClick) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = cls;
    btn.textContent = label;
    btn.addEventListener("click", onClick);
    return btn;
  }

  function isOwnMutation(mutations) {
    const isOwnNode = (node) =>
      node.nodeType === Node.ELEMENT_NODE &&
      (node.classList.contains("n2k-badge") ||
        node.classList.contains("n2k-row") ||
        node.classList.contains("n2k-modal-backdrop") ||
        node.classList.contains("n2k-listing-notice") ||
        Boolean(node.closest(".n2k-row, .n2k-modal-backdrop, .n2k-listing-notice")));

    return mutations.every((m) => {
      if (isOwnNode(m.target)) return true;
      const changed = [...m.addedNodes, ...m.removedNodes];
      return changed.length > 0 && changed.every(isOwnNode);
    });
  }

  function refreshCardBadgesForId(galleryId, entry) {
    const pattern = new RegExp(`/g/${galleryId}/?(?:\\?|#|$)`);
    for (const card of document.querySelectorAll("div.gallery")) {
      const cover = card.querySelector("a.cover");
      if (cover && pattern.test(cover.getAttribute("href") || "")) {
        applyCardBadge(card, entry);
      }
    }
  }

  function createDetailController(galleryId) {
    let row = null;
    let pollTimer = null;
    let pollRetries = 0;
    let pollGeneration = 0;
    let isPolling = false;
    let actionInFlight = false;
    let canDelete = false;
    let komgaEnabled = false;
    let komgaLookupRequested = false;
    let lastEntry = null;
    let destroyed = false;
    let fetchStarted = false;

    function isActive(status) {
      return status === "pending" || status === "downloading" || status === "converting";
    }

    function getRetryDelay(attempt) {
      return Math.min(POLL_MAX_INTERVAL_MS, POLL_INTERVAL_MS * Math.pow(2, attempt - 1));
    }

    function setRowButtonsDisabled(disabled) {
      if (!row) return;
      for (const btn of row.querySelectorAll("button")) {
        btn.disabled = disabled;
      }
    }

    function stopPolling() {
      pollGeneration += 1;
      isPolling = false;
      if (pollTimer !== null) {
        clearTimeout(pollTimer);
        pollTimer = null;
      }
    }

    function startPolling(delayMs = POLL_INTERVAL_MS) {
      if (destroyed || document.hidden || pollTimer !== null) return;
      pollTimer = setTimeout(() => {
        pollTimer = null;
        pollDownloadStatus();
      }, delayMs);
    }

    function isGalleryDomReady() {
      const idEl = document.querySelector("#gallery_id");
      if (!idEl) return true;
      const digits = (idEl.textContent || "").replace(/\D+/g, "");
      return !digits || Number(digits) === galleryId;
    }

    function mountRow() {
      if (!isGalleryDomReady()) return false;
      const buttonsContainer = document.querySelector("#info .buttons");
      if (!buttonsContainer) return false;
      if (row && row.isConnected && row.previousElementSibling === buttonsContainer) {
        return true;
      }
      if (row) row.remove();
      row = document.createElement("div");
      row.className = "n2k-row";
      row.dataset.galleryId = String(galleryId);
      buttonsContainer.insertAdjacentElement("afterend", row);
      return true;
    }

    function renderUnconfigured() {
      if (!row) return;
      row.textContent = "";
      row.appendChild(
        makeDetailButton("Configure n2k", "n2k-btn n2k-btn-secondary", () =>
          openSettingsDialog(() => {
            if (destroyed) return;
            if (!hasConfig()) {
              renderUnconfigured();
              return;
            }
            fetchStarted = true;
            fetchInitialStatus();
          }),
        ),
      );
    }

    function renderOtherLanguageLinks(entry) {
      if (!row) return false;
      const otherIds = entry && entry.otherLanguageIds;
      if (!otherIds || typeof otherIds !== "object") return false;
      let rendered = false;
      for (const [lang, id] of Object.entries(otherIds)) {
        if (!lang || !Number.isInteger(id) || id <= 0 || id === galleryId) continue;
        const iso = LANGUAGE_ISO_MAP[lang] || lang;
        const matchLink = document.createElement("a");
        matchLink.className = "n2k-btn n2k-btn-secondary";
        matchLink.href = `/g/${id}/`;
        matchLink.textContent = `Open ${iso}`;
        row.appendChild(matchLink);
        rendered = true;
      }
      return rendered;
    }

    function renderRow(entry) {
      lastEntry = entry;
      setCachedCardStatus(String(galleryId), entry);
      refreshCardBadgesForId(galleryId, entry);
      if (!row) return;
      row.textContent = "";

      const fs = entry.fileStatus;
      const ds = entry.downloadStatus;
      const errorText = typeof entry.error === "string" ? entry.error.trim() : "";

      if (ds === "pending") {
        row.appendChild(makeDetailButton("Pause", "n2k-btn n2k-btn-secondary", () => runAction("pause")));
        row.appendChild(makeDetailButton("Cancel", "n2k-btn n2k-btn-secondary", () => runAction("cancel")));
        row.appendChild(makeStatusPill("Pending...", ""));
        setRowButtonsDisabled(actionInFlight);
        return;
      }

      if (ds === "downloading") {
        row.appendChild(makeDetailButton("Pause", "n2k-btn n2k-btn-secondary", () => runAction("pause")));
        row.appendChild(makeDetailButton("Cancel", "n2k-btn n2k-btn-secondary", () => runAction("cancel")));
        row.appendChild(makeStatusPill(`Downloading ${formatProgress(entry)}`, "", entry.progress || 0));
        setRowButtonsDisabled(actionInFlight);
        return;
      }

      if (ds === "converting") {
        row.appendChild(makeDetailButton("Cancel", "n2k-btn n2k-btn-secondary", () => runAction("cancel")));
        row.appendChild(makeStatusPill("Converting...", "accent", entry.progress || 100));
        setRowButtonsDisabled(actionInFlight);
        return;
      }

      if (ds === "paused") {
        row.appendChild(makeDetailButton("Resume", "n2k-btn n2k-btn-primary", () => runAction("resume")));
        row.appendChild(makeDetailButton("Cancel", "n2k-btn n2k-btn-secondary", () => runAction("cancel")));
        row.appendChild(makeStatusPill(`Paused ${formatProgress(entry)}`, "muted", entry.progress || 0));
        if (errorText) {
          row.appendChild(makeStatusPill(errorText, "error"));
        }
        setRowButtonsDisabled(actionInFlight);
        return;
      }

      if (fs === "converted" || fs === "completed") {
        const safeBase = normalizeServerUrl(getServerUrl()) || DEFAULT_SERVER_URL;
        const openLink = document.createElement("a");
        openLink.className = "n2k-btn n2k-btn-primary";
        openLink.href = `${safeBase}/series/${galleryId}`;
        openLink.target = "_blank";
        openLink.rel = "noreferrer";
        openLink.textContent = fs === "converted" ? "Open in n2k" : "Downloaded";
        row.appendChild(openLink);

        const komgaUrl = normalizeServerUrl(entry.komgaUrl);
        if (komgaUrl) {
          const komgaLink = document.createElement("a");
          komgaLink.className = "n2k-btn n2k-btn-secondary";
          komgaLink.href = komgaUrl;
          komgaLink.target = "_blank";
          komgaLink.rel = "noreferrer";
          komgaLink.textContent = "Open in Komga";
          row.appendChild(komgaLink);
        } else if (komgaEnabled && !komgaLookupRequested) {
          komgaLookupRequested = true;
          resolveKomgaUrl();
        }

        renderOtherLanguageLinks(entry);

        row.appendChild(makeDetailButton("Refresh metadata", "n2k-btn n2k-btn-secondary", () => runAction("refresh")));
        if (canDelete) {
          row.appendChild(makeDetailButton("Redownload", "n2k-btn n2k-btn-secondary", () => runAction("redownload")));
          row.appendChild(makeDetailButton("Delete", "n2k-btn n2k-btn-danger", () => runAction("delete")));
        }
        setRowButtonsDisabled(actionInFlight);
        return;
      }

      const addLabel = fs === "missing" || ds === "partial" ? "Resume in n2k" : ds === "failed" ? "Retry in n2k" : "Add to n2k";
      row.appendChild(makeDetailButton(addLabel, "n2k-btn n2k-btn-primary", () => runAction("download")));

      const match = entry.seriesMatch;
      let renderedMatchLink = false;
      if (
        match &&
        match.kind === "in_series" &&
        match.sameLanguage &&
        match.matchedGalleryIds &&
        typeof match.matchedGalleryIds === "object"
      ) {
        const entries = Object.entries(match.matchedGalleryIds).filter(
          ([lang, id]) => Boolean(lang) && Number.isInteger(id) && id > 0 && id !== galleryId,
        );
        for (const [, id] of entries) {
          const matchLink = document.createElement("a");
          matchLink.className = "n2k-btn n2k-btn-secondary";
          matchLink.href = `/g/${id}/`;
          matchLink.textContent = "Open local";
          row.appendChild(matchLink);
          renderedMatchLink = true;
        }
      }
      if (renderOtherLanguageLinks(entry)) {
        renderedMatchLink = true;
      }

      if (!renderedMatchLink) {
        const hint = resolveSeriesMatchBadge(entry) || BADGE_LABELS[fs];
        if (hint) {
          const hintVariant = hint.variant === "accent" || hint.variant === "outline" ? "accent" : "";
          row.appendChild(makeStatusPill(hint.text, hintVariant));
        }
      }

      if (fs === "missing" && canDelete) {
        row.appendChild(makeDetailButton("Redownload", "n2k-btn n2k-btn-secondary", () => runAction("redownload")));
        row.appendChild(makeDetailButton("Delete", "n2k-btn n2k-btn-danger", () => runAction("delete")));
      }

      if (ds === "failed") {
        row.appendChild(makeStatusPill(errorText ? `Failed: ${errorText}` : "Failed", "error"));
      } else if (ds === "cancelled") {
        row.appendChild(makeStatusPill(errorText ? `Cancelled: ${errorText}` : "Cancelled", "muted"));
      } else if (errorText) {
        row.appendChild(makeStatusPill(errorText, "error"));
      }
      setRowButtonsDisabled(actionInFlight);
    }

    async function resolveKomgaUrl() {
      try {
        const res = await gmRequest("GET", `/api/v1/series/${galleryId}/komga-url`);
        if (destroyed || !lastEntry) return;
        if (lastEntry.fileStatus !== "converted" && lastEntry.fileStatus !== "completed") return;
        const validUrl = normalizeServerUrl(res.data?.url);
        if (!validUrl) return;
        renderRow({ ...lastEntry, komgaUrl: validUrl });
      } catch (_) {
        // leave button hidden when standalone komga lookup is unavailable
      }
    }

    async function fetchInitialStatus() {
      if (destroyed || !row) return;
      row.textContent = "";
      row.appendChild(makeStatusPill("Checking...", ""));

      const { title, language } = getDetailMetadata();
      try {
        const res = await gmRequest("POST", "/api/v1/series/status", {
          items: [{ id: galleryId, title, language }],
        });
        if (destroyed) return;
        const perms = new Set(res.data?.permissions || []);
        canDelete = perms.has("DELETE") || perms.has("ADMIN");
        komgaEnabled = Boolean(res.data?.komgaEnabled);
        komgaLookupRequested = false;
        const entry = res.data?.statuses?.[String(galleryId)] || {
          fileStatus: "not_found",
          downloadStatus: null,
          downloaded: null,
          failed: 0,
          total: null,
          progress: 0,
          error: null,
          komgaUrl: null,
          seriesMatch: null,
          otherLanguageIds: {},
        };
        pollRetries = 0;
        renderRow(entry);
        if (isActive(entry.downloadStatus)) {
          startPolling();
        } else {
          stopPolling();
        }
      } catch (err) {
        if (destroyed || !row) return;
        row.textContent = "";
        row.appendChild(makeStatusPill(err.message || "Request failed", "error"));
        row.appendChild(
          makeDetailButton("Settings", "n2k-btn n2k-btn-secondary", () => openSettingsDialog(fetchInitialStatus)),
        );
      }
    }

    async function pollDownloadStatus() {
      if (destroyed || document.hidden) {
        stopPolling();
        return;
      }
      if (isPolling) return;
      const reqGen = pollGeneration;
      isPolling = true;
      try {
        const res = await gmRequest("GET", `/api/v1/series/${galleryId}/download-status`);
        if (destroyed || reqGen !== pollGeneration) return;
        pollRetries = 0;
        const data = res.data || {};
        const nextError = typeof data.error === "string" && data.error.trim() ? data.error.trim() : null;
        if (isActive(data.status)) {
          renderRow({
            fileStatus: lastEntry ? lastEntry.fileStatus : "not_found",
            downloadStatus: data.status,
            downloaded: data.downloaded,
            failed: data.failed || 0,
            total: data.total,
            progress: data.progress || 0,
            error: nextError,
            komgaUrl: lastEntry ? lastEntry.komgaUrl : null,
            seriesMatch: lastEntry ? lastEntry.seriesMatch : null,
            otherLanguageIds: lastEntry ? lastEntry.otherLanguageIds : {},
          });
          if (!document.hidden) {
            startPolling();
          }
        } else if (data.status === "paused" || data.status === "failed" || data.status === "cancelled") {
          stopPolling();
          renderRow({
            fileStatus: lastEntry ? lastEntry.fileStatus : "not_found",
            downloadStatus: data.status,
            downloaded: data.downloaded,
            failed: data.failed || 0,
            total: data.total,
            progress: data.progress || 0,
            error: nextError,
            komgaUrl: lastEntry ? lastEntry.komgaUrl : null,
            seriesMatch: lastEntry ? lastEntry.seriesMatch : null,
            otherLanguageIds: lastEntry ? lastEntry.otherLanguageIds : {},
          });
        } else {
          stopPolling();
          await fetchInitialStatus();
        }
      } catch (err) {
        if (destroyed || reqGen !== pollGeneration) return;
        const statusCode = typeof err?.status === "number" ? err.status : null;
        const transient = statusCode === null || statusCode === 429 || statusCode >= 500;
        if (!transient || pollRetries >= MAX_POLL_RETRIES) {
          stopPolling();
          return;
        }
        pollRetries += 1;
        if (!document.hidden && lastEntry && isActive(lastEntry.downloadStatus)) {
          startPolling(getRetryDelay(pollRetries));
        }
      } finally {
        if (reqGen === pollGeneration) {
          isPolling = false;
        }
      }
    }

    async function runAction(action) {
      if (actionInFlight) return;
      if (action === "delete" && !window.confirm(`Delete gallery #${galleryId} from n2k?`)) return;
      if (action === "redownload" && !window.confirm(`Delete and redownload gallery #${galleryId} in n2k?`)) return;

      let path;
      if (action === "cancel") {
        path = `/api/v1/downloads/${galleryId}/cancel`;
      } else if (action === "pause") {
        path = `/api/v1/downloads/${galleryId}/pause`;
      } else if (action === "resume") {
        path = `/api/v1/downloads/${galleryId}/resume`;
      } else {
        path = `/api/v1/series/${galleryId}/${action}`;
      }

      actionInFlight = true;
      setRowButtonsDisabled(true);
      try {
        await gmRequest("POST", path);
        pollRetries = 0;
        if (!destroyed) await fetchInitialStatus();
      } catch (err) {
        window.alert(`n2k ${action} failed: ${err.message}`);
      } finally {
        actionInFlight = false;
        setRowButtonsDisabled(false);
      }
    }

    function onVisibilityChange() {
      if (destroyed) return;
      if (document.hidden) {
        stopPolling();
      } else if (lastEntry && isActive(lastEntry.downloadStatus)) {
        pollRetries = 0;
        pollDownloadStatus();
      }
    }

    document.addEventListener("visibilitychange", onVisibilityChange);
    window.addEventListener("pagehide", stopPolling);

    function ensureMounted() {
      if (destroyed) return;
      const hadRow = Boolean(row && row.isConnected);
      if (!mountRow()) return;
      if (!hasConfig()) {
        if (!hadRow) renderUnconfigured();
        return;
      }
      if (!fetchStarted) {
        fetchStarted = true;
        fetchInitialStatus();
      } else if (!hadRow && lastEntry) {
        // re-render cached state if svelte replaced #info .buttons
        renderRow(lastEntry);
      }
    }

    function destroy() {
      destroyed = true;
      stopPolling();
      document.removeEventListener("visibilitychange", onVisibilityChange);
      window.removeEventListener("pagehide", stopPolling);
      if (row) {
        row.remove();
        row = null;
      }
    }

    return { galleryId, ensureMounted, destroy };
  }

  let currentPath = "";
  let activeDetail = null;

  function teardownDetail() {
    if (activeDetail) {
      activeDetail.destroy();
      activeDetail = null;
    }
  }

  function handleRoute(force) {
    if (isChallengePage()) {
      teardownDetail();
      return;
    }
    const path = window.location.pathname;
    if (!force && path === currentPath) {
      if (activeDetail) activeDetail.ensureMounted();
      return;
    }
    currentPath = path;

    if (isReaderPage()) {
      teardownDetail();
      return;
    }

    const detailId = getDetailGalleryId();
    if (detailId !== null) {
      if (!activeDetail || activeDetail.galleryId !== detailId) {
        teardownDetail();
        activeDetail = createDetailController(detailId);
      }
      activeDetail.ensureMounted();
    } else {
      teardownDetail();
    }
    scheduleListingScan();
  }

  function hookHistoryNavigation() {
    for (const method of ["pushState", "replaceState"]) {
      const original = window.history[method];
      if (typeof original !== "function") continue;
      window.history[method] = function (...args) {
        const result = original.apply(this, args);
        setTimeout(() => handleRoute(false), 0);
        return result;
      };
    }
    window.addEventListener("popstate", () => handleRoute(false));
  }

  hookHistoryNavigation();
  handleRoute(true);

  const observer = new MutationObserver((mutations) => {
    if (isOwnMutation(mutations)) return;
    handleRoute(false);
    if (!isChallengePage() && !isReaderPage()) {
      scheduleListingScan();
    }
  });
  observer.observe(document.body, { childList: true, subtree: true });
})();
