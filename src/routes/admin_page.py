from __future__ import annotations

_ADMIN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>nhentai2komga admin</title>
<style>
  [hidden] { display: none !important; }
  body {
    max-width: 760px;
    margin: 24px auto;
    padding: 0 12px;
    font-family: sans-serif;
    font-size: 14px;
    line-height: 1.4;
  }
  header { margin-bottom: 16px; border-bottom: 1px solid #999; padding-bottom: 8px; }
  h1 { margin: 0 0 4px 0; font-size: 18px; }
  h2 { margin: 20px 0 8px 0; font-size: 15px; }
  table { width: 100%; border-collapse: collapse; margin-bottom: 12px; }
  th, td { text-align: left; padding: 6px; border-bottom: 1px solid #ccc; }
  td.actions { white-space: nowrap; text-align: right; }
  fieldset { margin: 10px 0; padding: 10px; border: 1px solid #999; }
  input[type="text"], input[type="email"], input[type="password"] { padding: 4px; margin: 2px 4px 2px 0; }
  label.perm { margin-right: 10px; white-space: nowrap; }
  .notice-ok { color: #1a662b; }
  .notice-err { color: #a11a1a; }
  .muted { color: #555; }
  @media (prefers-color-scheme: dark) {
    body { background: #181818; color: #e4e4e4; }
    header, fieldset { border-color: #555; }
    th, td { border-color: #3a3a3a; }
    input, button { background: #262626; color: #e4e4e4; border: 1px solid #555; }
    .notice-ok { color: #8ad697; }
    .notice-err { color: #f29696; }
    .muted { color: #aaa; }
  }
</style>
</head>
<body>
<header>
  <h1>nhentai2komga</h1>
  <div id="header-meta" class="muted">Loading...</div>
</header>

<p id="notice" role="status" hidden></p>

<p id="auth-disabled-note" hidden>
  Authentication is disabled (<code>AUTH_ENABLED=false</code>).
  Set <code>AUTH_ENABLED=true</code> and restart to enforce login.
</p>

<section id="users-section" hidden>
  <h2>Users</h2>
  <table id="users-table">
    <thead>
      <tr><th>Username</th><th>Email</th><th>Roles / Permissions</th><th></th></tr>
    </thead>
    <tbody id="users-tbody"></tbody>
  </table>
  <p id="users-empty" class="muted" hidden>No users yet.</p>

  <fieldset id="roles-editor" hidden>
    <legend id="roles-legend">Edit permissions</legend>
    <div id="roles-checkboxes"></div>
    <p class="muted">USER grants READ and DOWNLOAD. ADMIN grants all permissions.</p>
    <button id="roles-save" type="button">Save permissions</button>
    <button id="roles-cancel" type="button">Cancel</button>
  </fieldset>

  <fieldset id="reset-bar" hidden>
    <legend id="reset-label">Reset password</legend>
    <input id="reset-input" type="password" placeholder="New password (min 6 chars)" minlength="6">
    <button id="reset-confirm" type="button">Save</button>
    <button id="reset-cancel" type="button">Cancel</button>
  </fieldset>

  <fieldset>
    <legend>Create user</legend>
    <form id="create-user-form">
      <div>
        <input
          name="username"
          type="text"
          placeholder="Username (min 3 chars)"
          required
          minlength="3"
          autocomplete="off"
        >
        <input name="email" type="email" placeholder="Email (optional)" autocomplete="off">
        <input name="password" type="password" placeholder="Password (min 6 chars)" required minlength="6">
      </div>
      <div id="create-roles-box"></div>
      <p><button type="submit">Create user</button></p>
    </form>
  </fieldset>
</section>

<section id="keys-section" hidden>
  <h2>API keys</h2>
  <p id="new-key-box" hidden>
    New key (copy now, masked on reload): <code id="new-key-value"></code>
    <button id="copy-key-btn" type="button">Copy</button>
  </p>
  <table id="keys-table">
    <thead>
      <tr><th>Comment</th><th>Preview</th><th>Created</th><th></th></tr>
    </thead>
    <tbody id="keys-tbody"></tbody>
  </table>
  <p id="keys-empty" class="muted" hidden>No API keys yet.</p>

  <form id="create-key-form">
    <input name="comment" type="text" placeholder="Device label (e.g. mihon-phone)" required autocomplete="off">
    <button type="submit">Create key</button>
  </form>
</section>

<section id="password-section" hidden>
  <h2>Change password</h2>
  <form id="change-pw-form">
    <input name="currentPassword" type="password" placeholder="Current password" required>
    <input name="newPassword" type="password" placeholder="New password (min 6 chars)" required minlength="6">
    <button type="submit">Update password</button>
  </form>
</section>

<script>
(() => {
  const ROLE_OPTIONS = ["USER", "ADMIN", "READ", "DOWNLOAD", "DELETE"];
  const noticeEl = document.getElementById("notice");
  const headerMeta = document.getElementById("header-meta");
  const disabledNote = document.getElementById("auth-disabled-note");
  const usersSection = document.getElementById("users-section");
  const usersTbody = document.getElementById("users-tbody");
  const usersEmpty = document.getElementById("users-empty");
  const rolesEditor = document.getElementById("roles-editor");
  const rolesLegend = document.getElementById("roles-legend");
  const rolesCheckboxes = document.getElementById("roles-checkboxes");
  const createRolesBox = document.getElementById("create-roles-box");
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
  let rolesTargetId = null;

  function notify(msg, isError = false) {
    noticeEl.textContent = msg;
    noticeEl.className = isError ? "notice-err" : "notice-ok";
    noticeEl.hidden = false;
  }

  function renderRoleCheckboxes(container, selectedRoles, lockAdmin = false) {
    container.textContent = "";
    const selected = new Set(selectedRoles);
    for (const token of ROLE_OPTIONS) {
      const label = document.createElement("label");
      label.className = "perm";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = token;
      cb.checked = selected.has(token);
      if (lockAdmin && token === "ADMIN") {
        cb.checked = true;
        cb.disabled = true;
      }
      label.append(cb, document.createTextNode(" " + token));
      container.appendChild(label);
    }
  }

  function getCheckedRoles(container) {
    return Array.from(container.querySelectorAll('input[type="checkbox"]:checked')).map((el) => el.value);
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

  function makeBtn(label, onClick, disabled = false) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = label;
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
      actTd.appendChild(makeBtn("Edit permissions", () => {
        rolesTargetId = u.id;
        rolesLegend.textContent = `Edit permissions for ${u.id}`;
        renderRoleCheckboxes(rolesCheckboxes, u.roles, u.id === "admin");
        rolesEditor.hidden = false;
        resetBar.hidden = true;
      }));
      actTd.appendChild(document.createTextNode(" "));
      actTd.appendChild(makeBtn("Reset password", () => {
        resetTargetId = u.id;
        resetLabel.textContent = `New password for ${u.id}`;
        resetInput.value = "";
        resetBar.hidden = false;
        rolesEditor.hidden = true;
        resetInput.focus();
      }));
      actTd.appendChild(document.createTextNode(" "));
      actTd.appendChild(makeBtn("Delete", async () => {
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
      actTd.appendChild(makeBtn("Revoke", async () => {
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
    renderRoleCheckboxes(createRolesBox, ["USER"], false);
    try {
      const status = await api("/api/v1/admin/auth-status");
      const stateLabel = status.authEnabled ? "Auth enabled" : "Auth disabled";
      const roles = status.currentUser.roles.join(", ");
      headerMeta.textContent = `${stateLabel} | ${status.currentUser.id} (${roles})`;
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

  document.getElementById("roles-save").addEventListener("click", async () => {
    if (!rolesTargetId) return;
    const roles = getCheckedRoles(rolesCheckboxes);
    if (roles.length === 0) {
      notify("Select at least one role or permission.", true);
      return;
    }
    try {
      await api(`/api/v1/admin/users/${encodeURIComponent(rolesTargetId)}/roles`, {
        method: "PATCH",
        body: JSON.stringify({ roles }),
      });
      notify(`Updated permissions for ${rolesTargetId}.`);
      rolesEditor.hidden = true;
      rolesTargetId = null;
      await loadUsers();
    } catch (err) {
      notify(err.message, true);
    }
  });

  document.getElementById("roles-cancel").addEventListener("click", () => {
    rolesEditor.hidden = true;
    rolesTargetId = null;
  });

  document.getElementById("create-user-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const roles = getCheckedRoles(createRolesBox);
    if (roles.length === 0) {
      notify("Select at least one role or permission.", true);
      return;
    }
    const payload = {
      username: String(fd.get("username") || "").trim(),
      password: String(fd.get("password") || ""),
      roles,
    };
    const email = String(fd.get("email") || "").trim();
    if (email) payload.email = email;
    try {
      await api("/api/v1/admin/users", { method: "POST", body: JSON.stringify(payload) });
      e.target.reset();
      renderRoleCheckboxes(createRolesBox, ["USER"], false);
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
      notify("API key created.");
      await loadKeys();
    } catch (err) {
      notify(err.message, true);
    }
  });

  document.getElementById("copy-key-btn").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(newKeyVal.textContent || "");
      notify("Copied.");
    } catch (_) {
      notify("Copy failed; select the text manually.", true);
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
