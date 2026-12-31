from __future__ import annotations

import json
from html import escape
from typing import TYPE_CHECKING

from .series_dto import parse_gallery

if TYPE_CHECKING:
    from .._types.nhentai import GalleryDetailResponse
    from ..manga import GalleryCbzFile
    from ..utils.xml import ComicInfoDict


def render_local_html_page(cbz: GalleryCbzFile, info: ComicInfoDict, series_id: str) -> str:
    title = info.get("series") or info.get("title") or str(cbz.id)
    artists = info.get("penciller") or "Unknown"
    groups = info.get("writer") or "None"
    languages = info.get("language") or "Unknown"
    categories = ", ".join(info.get("genre", [])) or "None"
    pages = info.get("page_count") or 0
    return _build_html_page(
        series_id=series_id,
        title=title,
        artists=artists,
        groups=groups,
        categories=categories,
        languages=languages,
        pages=pages,
    )


def render_html_page(gallery: GalleryDetailResponse, series_id: str) -> str:
    parsed_data = parse_gallery(gallery)
    title = parsed_data["raw_title"]
    pages = gallery.get("num_pages", 0)

    tags_list = gallery.get("tags", [])
    artists = ", ".join([t["name"] for t in tags_list if t.get("type") == "artist"]) or "Unknown"
    groups = ", ".join([t["name"] for t in tags_list if t.get("type") == "group"]) or "None"
    languages = ", ".join([t["name"] for t in tags_list if t.get("type") == "language"]) or "English"
    categories = ", ".join([t["name"] for t in tags_list if t.get("type") == "category"]) or "None"
    return _build_html_page(
        series_id=series_id,
        title=title,
        artists=artists,
        groups=groups,
        categories=categories,
        languages=languages,
        pages=pages,
    )


def _build_html_page(
    *,
    series_id: str,
    title: str,
    artists: str,
    groups: str,
    categories: str,
    languages: str,
    pages: int,
) -> str:
    safe_title = escape(title)
    safe_series_id = escape(series_id, quote=True)
    safe_series_id_js = json.dumps(series_id)
    safe_artists = escape(artists)
    safe_groups = escape(groups)
    safe_languages = escape(languages)
    safe_categories = escape(categories)
    safe_pages = escape(str(pages))

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{safe_title}</title>
<style>
  :root {{
    --bg-color: #ffffff;
    --text-color: #333333;
    --card-bg: #f5f5f5;
    --border-color: #cccccc;
    --accent-color: #0066cc;
    --danger-color: #cc0000;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg-color: #121212;
      --text-color: #e0e0e0;
      --card-bg: #1e1e1e;
      --border-color: #333333;
      --accent-color: #3700b3;
      --danger-color: #cf6679;
    }}
  }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background-color: var(--bg-color);
    color: var(--text-color);
    margin: 0;
    padding: 20px;
    display: flex;
    justify-content: center;
  }}
  .container {{
    max-width: 600px;
    width: 100%;
    background-color: var(--card-bg);
    border: 1px solid var(--border-color);
    border-radius: 8px;
    padding: 20px;
    box-sizing: border-box;
  }}
  .header {{
    display: flex;
    gap: 20px;
    margin-bottom: 20px;
  }}
  .cover {{
    width: 150px;
    height: auto;
    border-radius: 4px;
    border: 1px solid var(--border-color);
  }}
  .details {{
    flex: 1;
  }}
  h1 {{
    font-size: 1.3rem;
    margin-top: 0;
    margin-bottom: 10px;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    margin-bottom: 20px;
  }}
  th, td {{
    padding: 8px;
    text-align: left;
    border-bottom: 1px solid var(--border-color);
    font-size: 0.9rem;
  }}
  th {{
    width: 100px;
    font-weight: 600;
  }}
  .actions {{
    display: flex;
    gap: 10px;
    margin-top: 20px;
    flex-wrap: wrap;
  }}
  button {{
    padding: 10px 20px;
    font-size: 1rem;
    border-radius: 4px;
    border: none;
    cursor: pointer;
    font-weight: bold;
  }}
  .btn-primary {{
    background-color: var(--accent-color);
    color: white;
  }}
  .btn-danger {{
    background-color: var(--danger-color);
    color: white;
  }}
  .progress-container {{
    margin-top: 20px;
    display: none;
  }}
  .progress-bar {{
    width: 100%;
    background-color: var(--border-color);
    height: 20px;
    border-radius: 10px;
    overflow: hidden;
    margin-bottom: 5px;
  }}
  .progress-fill {{
    background-color: var(--accent-color);
    height: 100%;
    width: 0%;
    transition: width 0.3s ease;
  }}
  .status-text {{
    font-weight: bold;
    margin-bottom: 5px;
  }}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <img class="cover" src="/api/v1/series/{safe_series_id}/thumbnail" alt="Cover">
    <div class="details">
      <h1>{safe_title}</h1>
      <table>
        <tr><th>ID</th><td>{safe_series_id}</td></tr>
        <tr><th>Artist</th><td>{safe_artists}</td></tr>
        <tr><th>Group</th><td>{safe_groups}</td></tr>
        <tr><th>Category</th><td>{safe_categories}</td></tr>
        <tr><th>Languages</th><td>{safe_languages}</td></tr>
        <tr><th>Pages</th><td>{safe_pages}</td></tr>
        <tr><th>Status</th><td id="status-val">Loading...</td></tr>
      </table>
    </div>
  </div>

  <div id="progress-sec" class="progress-container">
    <div class="status-text">Download Progress:</div>
    <div class="progress-bar">
      <div id="progress-fill" class="progress-fill"></div>
    </div>
    <div id="progress-text" style="font-size: 0.9rem;"></div>
  </div>

  <div class="actions">
    <button id="btn-download" class="btn-primary" onclick="performAction('download')" style="display:none;">Download</button>
    <button id="btn-delete" class="btn-danger" onclick="performAction('delete')" style="display:none;">Delete</button>
    <button id="btn-redownload" class="btn-primary" onclick="performAction('redownload')" style="display:none; background-color: gray;">Redownload</button>
    <button id="btn-refresh" class="btn-primary" onclick="performAction('refresh')" style="background-color: #2e7d32;">Refresh Metadata</button>
  </div>
</div>

<script>
  const seriesId = {safe_series_id_js};
  let pollTimer = null;
  let lastStatus = null;

  function isActiveStatus(status) {{
    return status === "downloading" || status === "pending";
  }}

  function stopPolling() {{
    if (pollTimer !== null) {{
      clearInterval(pollTimer);
      pollTimer = null;
    }}
  }}

  function startPolling() {{
    if (document.hidden || pollTimer !== null) return;
    pollTimer = setInterval(updateStatus, 2000);
  }}

  async function updateStatus() {{
    try {{
      const res = await fetch(`/api/v1/series/${{seriesId}}/download-status`);
      if (!res.ok) return;
      const data = await res.json();
      lastStatus = data.status;

      const statusEl = document.getElementById("status-val");
      const progressContainer = document.getElementById("progress-sec");
      const progressFill = document.getElementById("progress-fill");
      const progressText = document.getElementById("progress-text");

      statusEl.textContent = data.status.toUpperCase();

      if (data.status === "downloading" || data.status === "pending" || data.status === "partial") {{
        progressContainer.style.display = "block";
        progressFill.style.width = data.progress + "%";
        progressText.textContent = data.downloaded + " / " + data.total + " (" + Math.round(data.progress) + "%)";
      }} else {{
        progressContainer.style.display = "none";
      }}

      const btnDownload = document.getElementById("btn-download");
      const btnDelete = document.getElementById("btn-delete");
      const btnRedownload = document.getElementById("btn-redownload");

      if (data.status === "completed") {{
        btnDownload.style.display = "none";
        btnDelete.style.display = "inline-block";
        btnDelete.textContent = "Delete";
        btnDelete.dataset.action = "delete";
        btnRedownload.style.display = "inline-block";
      }} else if (data.status === "downloading" || data.status === "pending") {{
        btnDownload.style.display = "none";
        btnDelete.style.display = "inline-block";
        btnDelete.textContent = "Cancel";
        btnDelete.dataset.action = "cancel";
        btnRedownload.style.display = "none";
      }} else if (data.status === "partial") {{
        btnDownload.style.display = "inline-block";
        btnDownload.textContent = "Resume Download";
        btnDelete.style.display = "inline-block";
        btnDelete.textContent = "Delete";
        btnDelete.dataset.action = "delete";
        btnRedownload.style.display = "inline-block";
      }} else {{
        btnDownload.style.display = "inline-block";
        btnDownload.textContent = "Download";
        btnDelete.style.display = "none";
        btnDelete.dataset.action = "delete";
        btnRedownload.style.display = "none";
      }}

      if (isActiveStatus(data.status) && !document.hidden) {{
        startPolling();
      }} else {{
        stopPolling();
      }}
    }} catch (e) {{
      console.error(e);
      stopPolling();
    }}
  }}

  async function performAction(action) {{
    if (action === "delete") {{
      const btnDelete = document.getElementById("btn-delete");
      if (btnDelete && btnDelete.dataset.action === "cancel") {{
        action = "cancel";
      }}
    }}
    const url = action === "cancel"
      ? `/api/v1/downloads/${{seriesId}}/cancel`
      : `/api/v1/series/${{seriesId}}/` + action;
    try {{
      const res = await fetch(url, {{ method: "POST" }});
      if (res.ok) {{
        await updateStatus();
      }} else {{
        alert("Action failed: " + await res.text());
      }}
    }} catch (e) {{
      alert("Error: " + e);
    }}
  }}

  document.addEventListener("visibilitychange", () => {{
    if (document.hidden) {{
      stopPolling();
    }} else if (isActiveStatus(lastStatus)) {{
      updateStatus();
    }}
  }});
  window.addEventListener("pagehide", stopPolling);
  window.onload = updateStatus;
</script>
</body>
</html>
"""  # noqa: E501
