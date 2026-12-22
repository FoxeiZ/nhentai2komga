from __future__ import annotations

_ADMIN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>nhentai2komga - Users</title>
<style>
  :root {
    --bg: #f6f7f8;
    --card: #ffffff;
    --border: #d8dce0;
    --text: #1f2328;
    --muted: #5f6770;
    --accent: #0969da;
    --accent-hover: #0550ae;
    --danger: #b42318;
    --ok-bg: #eef7f0;
    --ok-border: #b7dfc0;
    --ok-text: #1c5b2a;
    --err-bg: #fdf1f0;
    --err-border: #f0c2be;
    --err-text: #8c1d18;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #141414;
      --card: #1d1d1f;
      --border: #323236;
      --text: #e6e6e8;
      --muted: #9a9aa2;
      --accent: #4c9aff;
      --accent-hover: #73b0ff;
      --danger: #f07178;
      --ok-bg: #172b1c;
      --ok-border: #2c5c37;
      --ok-text: #9be0aa;
      --err-bg: #2e1918;
      --err-border: #63312d;
      --err-text: #f5aba5;
    }
  }
  [hidden] { display: none !important; }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 24px 16px;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-size: 14px;
    line-height: 1.45;
  }
  .wrap { max-width: 780px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }
  header {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 8px;
    padding-bottom: 8px;
    border-bottom: 1px solid var(--border);
  }
  h1 { margin: 0; font-size: 20px; font-weight: 600; }
  h2 { margin: 0 0 12px 0; font-size: 15px; font-weight: 600; }
  .meta { color: var(--muted); font-size: 13px; }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 16px;
  }
  .notice {
    border-radius: 6px;
    padding: 10px 12px;
    border: 1px solid var(--border);
    font-size: 13px;
  }
  .notice.ok { background: var(--ok-bg); border-color: var(--ok-border); color: var(--ok-text); }
  .notice.err { background: var(--err-bg); border-color: var(--err-border); color: var(--err-text); }
  .key-box {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-bottom: 12px;
    padding: 10px 12px;
    border-radius: 6px;
    background: var(--ok-bg);
    border: 1px solid var(--ok-border);
    color: var(--ok-text);
  }
  .key-box code { flex: 1; word-break: break-all; font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }
  table { width: 100%; border-collapse: collapse; margin-bottom: 14px; }
  th, td {
    text-align: left;
    padding: 8px 6px;
    border-bottom: 1px solid var(--border);
    vertical-align: middle;
  }
  th { font-weight: 600; color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: 0.03em; }
  td.actions { white-space: nowrap; text-align: right; }
  form.row {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
  }
  input, select, button {
    font: inherit;
    padding: 6px 10px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--text);
  }
  input { flex: 1; min-width: 140px; }
  button {
    cursor: pointer;
    background: var(--accent);
    border-color: var(--accent);
    color: #ffffff;
    font-weight: 500;
  }
  button:hover { background: var(--accent-hover); border-color: var(--accent-hover); }
  button.secondary { background: transparent; color: var(--text); border-color: var(--border); }
  button.secondary:hover { background: var(--bg); }
  button.danger { background: transparent; color: var(--danger); border-color: var(--border); }
  button.danger:hover { border-color: var(--danger); }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  .empty { color: var(--muted); margin: 4px 0 12px 0; font-size: 13px; }
  .reset-bar { display: flex; gap: 8px; align-items: center; margin-top: 10px; }
  .reset-bar span { color: var(--muted); font-size: 13px; white-space: nowrap; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>nhentai2komga</h1>
    <div class="meta" id="header-meta">Loading status...</div>
  </header>

  <div id="notice" class="notice" hidden></div>

  <section id="auth-disabled-note" class="card" hidden>
    Authentication is currently disabled (<code>AUTH_ENABLED=false</code>). You can pre-create accounts below,
    then set <code>AUTH_ENABLED=true</code> in <code>.env.local</code> and restart the server to enforce login.
  </section>

  <section id="users-section" class="card" hidden>
    <h2>Users</h2>
    <table id="users-table">
      <thead>
        <tr><th>Username</th><th>Email</th><th>Roles</th><th></th></tr>
      </thead>
      <tbody id="users-tbody"></tbody>
    </table>
    <p id="users-empty" class="empty" hidden>No user accounts created yet.</p>

    <form id="create-user-form" class="row">
      <input name="username" placeholder="Username (min 3 chars)" required minlength="3" autocomplete="off">
      <input name="email" type="email" placeholder="Email (optional)" autocomplete="off">
      <input name="password" type="password" placeholder="Password (min 6 chars)" required minlength="6">
      <select name="role" aria-label="Role">
        <option value="USER">USER</option>
        <option value="ADMIN">ADMIN</option>
      </select>
      <button type="submit">Create user</button>
    </form>

    <div id="reset-bar" class="reset-bar" hidden>
      <span id="reset-label">Reset password</span>
      <input id="reset-input" type="password" placeholder="New password (min 6 chars)" minlength="6">
      <button id="reset-confirm" type="button">Save</button>
      <button id="reset-cancel" type="button" class="secondary">Cancel</button>
    </div>
  </section>

  <section id="keys-section" class="card" hidden>
    <h2>API keys</h2>
    <div id="new-key-box" class="key-box" hidden>
      <code id="new-key-value"></code>
      <button id="copy-key-btn" type="button" class="secondary">Copy</button>
    </div>
    <table id="keys-table">
      <thead>
        <tr><th>Comment</th><th>Preview</th><th>Created</th><th></th></tr>
      </thead>
      <tbody id="keys-tbody"></tbody>
    </table>
    <p id="keys-empty" class="empty" hidden>No API keys yet.</p>

    <form id="create-key-form" class="row">
      <input name="comment" placeholder="Device label (e.g. mihon-phone)" required autocomplete="off">
      <button type="submit">Create key</button>
    </form>
  </section>

  <section id="password-section" class="card" hidden>
    <h2>Password</h2>
    <form id="change-pw-form" class="row">
      <input name="currentPassword" type="password" placeholder="Current password" required>
      <input name="newPassword" type="password" placeholder="New password (min 6 chars)" required minlength="6">
      <button type="submit">Update password</button>
    </form>
  </section>
</div>

<script>
(() => {
  const noticeEl = document.getElementById("notice");
  const headerMeta = document.getElementById("header-meta");
  const disabledNote = document.getElementById("auth-disabled-note");
  const usersSection = document.getElementById("users-section");
  const usersTbody = document.getElementById("users-tbody");
  const usersEmpty = document.getElementById("users-empty");
  const keysSection = document.getElementById("keys-section");
  const keysTbody = document.getElementById("keys-tbody");
  const keysEmpty = document.getElementById("keys-empty");
  const newKeyBox = document.getElementById("new-key-box");
  const newKeyVal = document.getElementById("new-key-value");
  const pwSection = document.getElementById("password-section");
  const resetBar = document.getElementById("reset-bar");
  const resetLabel = document.getElementById("reset-label");
  const resetInput = document.getElementById("reset-input");

  let resetTargetId = null;

  function notify(msg, isError = false) {
    noticeEl.textContent = msg;
    noticeEl.className = isError ? "notice err" : "notice ok";
    noticeEl.hidden = false;
  }

  async function api(url, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (opts.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    const res = await fetch(url, Object.assign({}, opts, { headers }));
    if (res.status === 204) return null;
    let data = null;
    try { data = await res.json(); } catch (_) {}
    if (!res.ok) {
      const detail = data && data.detail ? String(data.detail) : `Request failed (${res.status})`;
      throw new Error(detail);
    }
    return data;
  }

  function makeBtn(label, cls, onClick, disabled = false) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = label;
    btn.className = cls;
    btn.disabled = disabled;
    btn.addEventListener("click", onClick);
    return btn;
  }

  async function loadUsers() {
    const users = await api("/api/v1/admin/users");
    usersTbody.textContent = "";
    usersEmpty.hidden = users.length > 0;
    document.getElementById("users-table").hidden = users.length === 0;
    for (const u of users) {
      const tr = document.createElement("tr");
      const idTd = document.createElement("td");
      idTd.textContent = u.id;
      const emailTd = document.createElement("td");
      emailTd.textContent = u.email;
      const rolesTd = document.createElement("td");
      rolesTd.textContent = u.roles.join(", ");
      const actTd = document.createElement("td");
      actTd.className = "actions";
      actTd.appendChild(makeBtn("Reset password", "secondary", () => {
        resetTargetId = u.id;
        resetLabel.textContent = `New password for ${u.id}:`;
        resetInput.value = "";
        resetBar.hidden = false;
        resetInput.focus();
      }));
      const spacer = document.createTextNode(" ");
      actTd.appendChild(spacer);
      actTd.appendChild(makeBtn("Delete", "danger", async () => {
        try {
          await api(`/api/v1/admin/users/${encodeURIComponent(u.id)}`, { method: "DELETE" });
          notify(`Deleted user ${u.id}.`);
          await loadUsers();
        } catch (err) {
          notify(err.message, true);
        }
      }, u.id === "admin"));
      tr.append(idTd, emailTd, rolesTd, actTd);
      usersTbody.appendChild(tr);
    }
  }

  async function loadKeys() {
    const keys = await api("/api/v2/users/me/api-keys");
    keysTbody.textContent = "";
    keysEmpty.hidden = keys.length > 0;
    document.getElementById("keys-table").hidden = keys.length === 0;
    for (const k of keys) {
      const tr = document.createElement("tr");
      const cTd = document.createElement("td");
      cTd.textContent = k.comment;
      const pTd = document.createElement("td");
      pTd.textContent = k.key;
      const dTd = document.createElement("td");
      dTd.textContent = k.createdDate;
      const actTd = document.createElement("td");
      actTd.className = "actions";
      actTd.appendChild(makeBtn("Revoke", "danger", async () => {
        try {
          await api(`/api/v2/users/me/api-keys/${encodeURIComponent(k.id)}`, { method: "DELETE" });
          notify(`Revoked key ${k.comment}.`);
          await loadKeys();
        } catch (err) {
          notify(err.message, true);
        }
      }));
      tr.append(cTd, pTd, dTd, actTd);
      keysTbody.appendChild(tr);
    }
  }

  async function init() {
    try {
      const status = await api("/api/v1/admin/auth-status");
      const stateLabel = status.authEnabled ? "Auth: Enabled" : "Auth: Disabled";
      const roles = status.currentUser.roles.join(", ");
      headerMeta.textContent = `${stateLabel} | Signed in: ${status.currentUser.id} (${roles})`;
      disabledNote.hidden = status.authEnabled;
      usersSection.hidden = !status.isAdmin;
      keysSection.hidden = !status.authEnabled;
      pwSection.hidden = !status.authEnabled;
      if (status.isAdmin) await loadUsers();
      if (status.authEnabled) await loadKeys();
    } catch (err) {
      headerMeta.textContent = "Status unavailable";
      notify(err.message, true);
    }
  }

  document.getElementById("create-user-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const payload = {
      username: String(fd.get("username") || "").trim(),
      password: String(fd.get("password") || ""),
      role: String(fd.get("role") || "USER"),
    };
    const email = String(fd.get("email") || "").trim();
    if (email) payload.email = email;
    try {
      await api("/api/v1/admin/users", { method: "POST", body: JSON.stringify(payload) });
      e.target.reset();
      notify(`Created user ${payload.username}.`);
      await loadUsers();
    } catch (err) {
      notify(err.message, true);
    }
  });

  document.getElementById("reset-confirm").addEventListener("click", async () => {
    if (!resetTargetId) return;
    const pw = resetInput.value;
    if (pw.length < 6) {
      notify("Password must be at least 6 characters long.", true);
      return;
    }
    try {
      await api(`/api/v1/admin/users/${encodeURIComponent(resetTargetId)}/reset-password`, {
        method: "POST",
        body: JSON.stringify({ newPassword: pw }),
      });
      notify(`Updated password for ${resetTargetId}.`);
      resetBar.hidden = true;
      resetTargetId = null;
      resetInput.value = "";
    } catch (err) {
      notify(err.message, true);
    }
  });

  document.getElementById("reset-cancel").addEventListener("click", () => {
    resetBar.hidden = true;
    resetTargetId = null;
    resetInput.value = "";
  });

  document.getElementById("create-key-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const comment = String(fd.get("comment") || "").trim();
    try {
      const created = await api("/api/v2/users/me/api-keys", {
        method: "POST",
        body: JSON.stringify({ comment }),
      });
      newKeyVal.textContent = created.key;
      newKeyBox.hidden = false;
      e.target.reset();
      notify("API key created. Copy it now; it will be masked after reload.");
      await loadKeys();
    } catch (err) {
      notify(err.message, true);
    }
  });

  document.getElementById("copy-key-btn").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(newKeyVal.textContent || "");
      notify("API key copied to clipboard.");
    } catch (_) {
      notify("Copy failed; select the key text manually.", true);
    }
  });

  document.getElementById("change-pw-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      await api("/api/v2/users/me/password", {
        method: "POST",
        body: JSON.stringify({
          currentPassword: String(fd.get("currentPassword") || ""),
          newPassword: String(fd.get("newPassword") || ""),
        }),
      });
      e.target.reset();
      notify("Password updated.");
    } catch (err) {
      notify(err.message, true);
    }
  });

  init();
})();
</script>
</body>
</html>
"""


def render_admin_page() -> str:
    return _ADMIN_HTML
