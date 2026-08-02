from __future__ import annotations

import asyncio
import re
import shutil
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, TypedDict

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse

from .._types.komga import (
    AuthorDto,
    BookDto,
    BookMetadataAggregationDto,
    BookMetadataDto,
    MediaDto,
    Pageable,
    PageWrapperDto,
    SeriesDto,
    SeriesMetadata,
    Sort,
)
from ..client.nhentai import NhentaiClientWithCache
from ..config import Config
from ..downloader import DownloadPool
from ..enums import FileStatus
from ..manga import (
    SUPPORTED_IMAGE_TYPES,
    GalleryScanner,
    check_file_status_gallery,
    clean_and_parse_title,
    make_gallery_path,
)
from ..utils.logger import get_logger

if TYPE_CHECKING:
    from .._types.nhentai import GalleryDetailResponse, GalleryListItem, ParsedMangaTitle

    class ParserResult(TypedDict):
        created_iso: str
        release_date: str
        authors: list[AuthorDto]
        tags: list[str]
        lang_code: str
        series_title: str
        parsed_title: ParsedMangaTitle
        raw_title: str


logger = get_logger(__name__)

router = APIRouter(
    prefix="/series",
    tags=["series"],
)


class MediaStatus(StrEnum):
    UNKNOWN = "UNKNOWN"
    ERROR = "ERROR"
    READY = "READY"
    UNSUPPORTED = "UNSUPPORTED"
    OUTDATED = "OUTDATED"


# ---------------------------------------------------------
# REUSABLE MOCK OBJECTS
# ---------------------------------------------------------
MOCK_SORT: Sort = {"empty": True, "sorted": False, "unsorted": True}
MOCK_PAGEABLE: Pageable = {
    "offset": 0,
    "pageNumber": 0,
    "pageSize": 20,
    "paged": True,
    "sort": MOCK_SORT,
    "unpaged": False,
}
WHITELISTED_TAGS_FILTER = ("tag", "artist", "parody", "language", "character")
TAGS_PARSE_REGEX = rf"({'|'.join(WHITELISTED_TAGS_FILTER)}):\s*(\S+(?: (?!{':|'.join(WHITELISTED_TAGS_FILTER)}:)\S+)*)"


def _parser(gallery: GalleryDetailResponse) -> ParserResult:
    try:
        created_dt = datetime.fromtimestamp(gallery["upload_date"], UTC)
        created_iso = created_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        release_date = created_dt.strftime("%Y-%m-%d")
    except Exception:
        created_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        release_date = datetime.now(UTC).strftime("%Y-%m-%d")

    tags_list = gallery.get("tags", [])
    artists = [t["name"] for t in tags_list if t.get("type") == "artist"]
    writers = [t["name"] for t in tags_list if t.get("type") == "group"]
    tags: list[str] = [
        f"{t['type'].lower()}: {t['name'].strip()}"
        for t in tags_list
        if t.get("type") in WHITELISTED_TAGS_FILTER
        and not (t.get("type") == "language" and t.get("name") == "translated")
    ]

    languages = [t["name"] for t in tags_list if t.get("type") == "language" and t.get("name") != "translated"]
    language = languages[0] if languages else "english"

    authors: list[AuthorDto] = [{"name": artist, "role": "writer"} for artist in artists]
    authors.extend({"name": writer, "role": "writer"} for writer in writers)

    if not authors:
        authors.append({"name": "Unknown", "role": "writer"})

    lang_map = {
        "english": "en",
        "japanese": "ja",
        "chinese": "zh",
    }
    lang_code = lang_map.get(language.lower(), "en")

    title_dict = gallery.get("title", {})
    raw_title = title_dict.get("english") or title_dict.get("japanese") or title_dict.get("pretty") or ""
    parsed_title = clean_and_parse_title(raw_title)
    series_title = parsed_title.get("english_title") or parsed_title.get("main_title") or "Unknown Gallery"

    return {
        "created_iso": created_iso,
        "release_date": release_date,
        "authors": authors,
        "tags": tags,
        "lang_code": lang_code,
        "series_title": series_title,
        "parsed_title": parsed_title,
        "raw_title": raw_title,
    }


def gallery_to_series_dto(gallery: GalleryDetailResponse) -> SeriesDto:
    parsed_data = _parser(gallery)
    metadata = SeriesMetadata(
        status="ENDED",
        statusLock=True,
        created=parsed_data["created_iso"],
        lastModified=parsed_data["created_iso"],
        title=parsed_data["parsed_title"]["main_title"],
        titleLock=True,
        titleSort=parsed_data["series_title"],
        titleSortLock=True,
        summary=f"Extracted from nHentai tags. Uploaded on {parsed_data['created_iso']}.",
        summaryLock=True,
        readingDirection="RIGHT_TO_LEFT",
        readingDirectionLock=True,
        publisher=gallery.get("scanlator") or "",
        publisherLock=True,
        ageRating=18,
        ageRatingLock=True,
        language=parsed_data["lang_code"],
        languageLock=True,
        genres=["doujinshi"],
        genresLock=True,
        tags=parsed_data["tags"],
        tagsLock=True,
        totalBookCount=1,
        totalBookCountLock=True,
        sharingLabels=[],
        sharingLabelsLock=True,
        links=[{"label": "nHentai", "url": f"https://nhentai.net/g/{gallery['id']}/"}],
        linksLock=True,
        alternateTitles=[],
        alternateTitlesLock=True,
    )

    books_metadata = BookMetadataAggregationDto(
        authors=parsed_data["authors"],
        tags=parsed_data["tags"],
        releaseDate=parsed_data["release_date"],
        summary="",
        summaryNumber="",
        created=parsed_data["created_iso"],
        lastModified=parsed_data["created_iso"],
    )

    return SeriesDto(
        id=str(gallery["id"]),
        libraryId="virtual-nhentai-lib",
        name=parsed_data["series_title"],
        created=parsed_data["created_iso"],
        lastModified=parsed_data["created_iso"],
        fileLastModified=parsed_data["created_iso"],
        booksCount=1,
        deleted=False,
        oneshot=True,
        url=f"/api/v1/series/{gallery['id']}",
        metadata=metadata,
        booksMetadata=books_metadata,
    )


def list_item_to_series_dto(item: GalleryListItem) -> SeriesDto:
    created_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    release_date = datetime.now(UTC).strftime("%Y-%m-%d")

    authors: list[AuthorDto] = [{"name": "Unknown", "role": "writer"}]

    tag_ids = item.get("tag_ids", [])
    if 6346 in tag_ids:
        lang_code = "ja"
    elif 29963 in tag_ids:
        lang_code = "zh"
    else:
        lang_code = "en"

    raw_title = item.get("english_title") or item.get("japanese_title") or ""
    parsed_title = clean_and_parse_title(raw_title)
    series_title = parsed_title.get("english_title") or parsed_title.get("main_title") or "Unknown Gallery"

    metadata = SeriesMetadata(
        status="ENDED",
        statusLock=True,
        created=created_iso,
        lastModified=created_iso,
        title=parsed_title["main_title"],
        titleLock=True,
        titleSort=series_title,
        titleSortLock=True,
        summary="Extracted from nHentai list results.",
        summaryLock=True,
        readingDirection="RIGHT_TO_LEFT",
        readingDirectionLock=True,
        publisher="",
        publisherLock=True,
        ageRating=18,
        ageRatingLock=True,
        language=lang_code,
        languageLock=True,
        genres=["doujinshi"],
        genresLock=True,
        tags=[],
        tagsLock=True,
        totalBookCount=1,
        totalBookCountLock=True,
        sharingLabels=[],
        sharingLabelsLock=True,
        links=[{"label": "nHentai", "url": f"https://nhentai.net/g/{item['id']}/"}],
        linksLock=True,
        alternateTitles=[],
        alternateTitlesLock=True,
    )

    books_metadata = BookMetadataAggregationDto(
        authors=authors,
        tags=[],
        releaseDate=release_date,
        summary="",
        summaryNumber="",
        created=created_iso,
        lastModified=created_iso,
    )

    return SeriesDto(
        id=str(item["id"]),
        libraryId="virtual-nhentai-lib",
        name=series_title,
        created=created_iso,
        lastModified=created_iso,
        fileLastModified=created_iso,
        booksCount=1,
        deleted=False,
        oneshot=True,
        url=f"/api/v1/series/{item['id']}",
        metadata=metadata,
        booksMetadata=books_metadata,
    )


def gallery_to_book_dto(gallery: GalleryDetailResponse, media_status: MediaStatus) -> BookDto:
    parsed_data = _parser(gallery)
    return BookDto(
        id=f"{gallery['id']}",
        seriesId=str(gallery["id"]),
        seriesTitle=parsed_data["series_title"],
        name="Oneshot",
        number=1.0,
        created=parsed_data["created_iso"],
        lastModified=parsed_data["created_iso"],
        fileLastModified=parsed_data["created_iso"],
        sizeBytes=0,
        size="0 B",
        media=MediaDto(
            status=media_status.value,
            mediaType="application/zip",
            pagesCount=gallery["num_pages"],
            mediaProfile="DIVINA",
            epubDivinaCompatible=False,
        ),
        metadata=BookMetadataDto(
            title="Oneshot",
            titleLock=True,
            summary="",
            summaryLock=True,
            number="1",
            numberLock=True,
            numberSort=1.0,
            numberSortLock=True,
            releaseDate=parsed_data["release_date"],
            releaseDateLock=True,
            authors=parsed_data["authors"],
            authorsLock=True,
            tags=parsed_data["tags"],
            tagsLock=True,
        ),
    )


@router.get("/")
async def get_series(
    search: str = "",
    library_id: Annotated[list[str] | None, Query()] = None,
    collection_id: Annotated[str | None, Query()] = None,
    page: int = 0,
    deleted: bool = False,
    sort: Annotated[list[str] | None, Query()] = None,
    genre: Annotated[list[str] | None, Query()] = None,
    tag: Annotated[list[str] | None, Query()] = None,
    author: Annotated[list[str] | None, Query()] = None,
    read_status: Annotated[list[str] | None, Query()] = None,
) -> PageWrapperDto[SeriesDto]:
    """facade for nHentai search/list, supporting dynamic query translation"""
    _client = NhentaiClientWithCache()

    tag_list = tag or []
    author_list = author or []
    query_parts: list[str] = []

    search = search.strip()
    if search:
        for match in re.finditer(TAGS_PARSE_REGEX, search, re.IGNORECASE | re.MULTILINE | re.DOTALL):
            key: str = match.group(1).lower()
            value: str = match.group(2).strip()
            if key == "tag":
                query_parts.append(f'tag:"{value}"')
            elif key == "artist":
                author_list.append(value)
            elif key == "parody":
                query_parts.append(f'parody:"{value}"')
            elif key == "language":
                query_parts.append(f'language:"{value}"')
            elif key == "character":
                query_parts.append(f'character:"{value}"')

        extra_query = re.sub(TAGS_PARSE_REGEX, "", search, flags=re.IGNORECASE | re.MULTILINE | re.DOTALL)
        extra_query = re.sub(r"\s+", " ", extra_query).strip()
        if extra_query:
            query_parts.append(extra_query)

    # query_parts.extend(f'tag:"{g}"' for g in genre_list)
    query_parts.extend(f'tag:"{t}"' for t in tag_list)
    query_parts.extend(f'artist:"{a}"' for a in author_list)

    sort_type = "date"
    if "language" not in query_parts:  # noqa: SIM102
        if library_id:
            if len(library_id) == 1 and "," in library_id[0]:
                library_id = library_id[0].split(",")

            for lib_id in library_id:
                lt, lv = lib_id.split("-", maxsplit=1)
                if lt == "lang":
                    query_parts.append(f'language:"{lv}"')
                elif lt == "sort":
                    sort_type = lv
        # else:
        #     query_parts.append('language:"english"')

    query_str = " ".join(query_parts)

    if query_str:
        list_items = await _client.search(query_str, sort_type, page + 1)
    elif sort_type != "date":
        list_items = await _client.search(" ", sort_type, page + 1)
    else:
        list_items = await _client.get_homepage(page + 1)

    content = [list_item_to_series_dto(item) for item in list_items]

    return PageWrapperDto[SeriesDto](
        content=content,
        empty=len(content) == 0,
        first=page == 0,
        last=len(content) < 25,
        number=page,
        numberOfElements=len(content),
        size=25,
        totalElements=len(content) + (25 if len(content) >= 25 else 0),
        totalPages=page + 1 + (1 if len(content) >= 25 else 0),
        pageable=MOCK_PAGEABLE,
        sort=MOCK_SORT,
    )


@router.get("/{series_id}", response_model=None)
async def get_series_by_id(series_id: str, request: Request) -> SeriesDto | HTMLResponse:
    """fetch metadata for a single gallery dynamically"""
    _client = NhentaiClientWithCache()

    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        raise HTTPException(status_code=404, detail="Series not found")

    accept = request.headers.get("accept", "")
    if "text/html" in accept:
        return HTMLResponse(content=render_html_page(gallery, series_id))

    return gallery_to_series_dto(gallery)


@router.get("/{series_id}/html", response_class=HTMLResponse)
async def get_series_html(series_id: str, request: Request):
    _client = NhentaiClientWithCache()

    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        raise HTTPException(status_code=404, detail="Series not found")

    return HTMLResponse(content=render_html_page(gallery, series_id))


@router.get("/{series_id}/thumbnail")
async def get_series_thumbnail(series_id: str):
    """stream the cover image from nHentai CDN dynamically"""
    _client = NhentaiClientWithCache()

    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    # check if CBZ exists and serve its thumbnail
    cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
    if cbz_file:
        try:
            thumb_path = await cbz_file.get_thumbnail()
            if await asyncio.to_thread(thumb_path.exists):
                logger.info("serving thumbnail of series %s from local CBZ", series_id)
                thumb_ext = thumb_path.suffix.lower().lstrip(".")
                thumb_mime = "image/jpeg" if thumb_ext in ("jpg", "jpeg") else f"image/{thumb_ext}"

                def stream_thumbnail():
                    with thumb_path.open("rb") as f:
                        while True:
                            chunk = f.read(8192)
                            if not chunk:
                                break
                            yield chunk

                return StreamingResponse(stream_thumbnail(), media_type=thumb_mime)
        except Exception as e:
            logger.error("failed to read thumbnail from CBZ: %s", e)

    # resolve cover path without making a full get_gallery call if possible
    cover_path = await _client.get_cover_path(gallery_id)
    if not cover_path:
        gallery = await _client.get_gallery(gallery_id)
        if not gallery:
            raise HTTPException(status_code=404, detail="Series not found")

        cover = gallery.get("cover", {})
        cover_path = cover.get("path", "cover.jpg")

    ext = cover_path.split(".")[-1].lower()

    stream = _client.get_thumbnail_image_cache(series_id, cover_path)
    mime = f"image/{ext}"
    if ext == "jpg":
        mime = "image/jpeg"

    return StreamingResponse(stream, media_type=mime)


@router.get("/{series_id}/books")
async def get_series_books(
    series_id: str,
    unpaged: bool = True,
    media_status: MediaStatus = MediaStatus.READY,
    deleted: bool = False,
) -> PageWrapperDto[BookDto]:
    """hallucinate the single Book layer required by Komga clients"""
    _client = NhentaiClientWithCache()

    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        raise HTTPException(status_code=404, detail="Series not found")

    book_dto = gallery_to_book_dto(gallery, media_status)

    return PageWrapperDto[BookDto](
        content=[book_dto],
        empty=False,
        first=True,
        last=True,
        number=0,
        numberOfElements=1,
        size=20,
        totalElements=1,
        totalPages=1,
        pageable=MOCK_PAGEABLE,
        sort=MOCK_SORT,
    )


def render_html_page(gallery: GalleryDetailResponse, series_id: str) -> str:
    parsed_data = _parser(gallery)
    title = parsed_data["raw_title"]
    pages = gallery.get("num_pages", 0)

    tags_list = gallery.get("tags", [])
    artists = ", ".join([t["name"] for t in tags_list if t.get("type") == "artist"]) or "Unknown"
    groups = ", ".join([t["name"] for t in tags_list if t.get("type") == "group"]) or "None"
    languages = ", ".join([t["name"] for t in tags_list if t.get("type") == "language"]) or "English"
    categories = ", ".join([t["name"] for t in tags_list if t.get("type") == "category"]) or "None"

    html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title}</title>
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
    <img class="cover" src="/api/v1/series/{series_id}/thumbnail" alt="Cover">
    <div class="details">
      <h1>{title}</h1>
      <table>
        <tr><th>ID</th><td>{series_id}</td></tr>
        <tr><th>Artist</th><td>{artists}</td></tr>
        <tr><th>Group</th><td>{groups}</td></tr>
        <tr><th>Category</th><td>{categories}</td></tr>
        <tr><th>Languages</th><td>{languages}</td></tr>
        <tr><th>Pages</th><td>{pages}</td></tr>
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
  </div>
</div>

<script>
  const seriesId = "{series_id}";
  
  async function updateStatus() {{
    try {{
      const res = await fetch(`/api/v1/series/${{seriesId}}/download-status`);
      if (!res.ok) return;
      const data = await res.json();
      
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
        btnRedownload.style.display = "inline-block";
      }} else if (data.status === "downloading" || data.status === "pending") {{
        btnDownload.style.display = "none";
        btnDelete.style.display = "inline-block";
        btnDelete.textContent = "Cancel";
        btnRedownload.style.display = "none";
      }} else if (data.status === "partial") {{
        btnDownload.style.display = "inline-block";
        btnDownload.textContent = "Resume Download";
        btnDelete.style.display = "inline-block";
        btnDelete.textContent = "Delete";
        btnRedownload.style.display = "inline-block";
      }} else {{
        btnDownload.style.display = "inline-block";
        btnDownload.textContent = "Download";
        btnDelete.style.display = "none";
        btnRedownload.style.display = "none";
      }}
    }} catch (e) {{
      console.error(e);
    }}
  }}

  async function performAction(action) {{
    try {{
      const res = await fetch(`/api/v1/series/${{seriesId}}/` + action, {{ method: "POST" }});
      if (res.ok) {{
        updateStatus();
      }} else {{
        alert("Action failed: " + await res.text());
      }}
    }} catch (e) {{
      alert("Error: " + e);
    }}
  }}
  
  setInterval(updateStatus, 2000);
  window.onload = updateStatus;
</script>
</body>
</html>
"""  # noqa: E501, W293
    return html


@router.get("/{series_id}/download-status")
async def get_download_status(series_id: str):
    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    pool = DownloadPool()
    progress_ctx = await pool.get_progress(gallery_id)
    if progress_ctx:
        async with progress_ctx.context_lock() as p:
            return {
                "status": p.status.value,
                "downloaded": p.downloaded_images,
                "failed": p.failed_images,
                "total": p.total_images,
                "progress": p.progress_percentage,
            }

    _client = NhentaiClientWithCache()
    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        raise HTTPException(status_code=404, detail="Series not found")

    file_status = await check_file_status_gallery(gallery)
    total_pages = len(gallery.get("pages", []))

    if file_status in (FileStatus.CONVERTED, FileStatus.COMPLETED):
        return {
            "status": "completed",
            "downloaded": total_pages,
            "failed": 0,
            "total": total_pages,
            "progress": 100.0,
        }
    elif file_status == FileStatus.MISSING:
        raw_title = (
            gallery["title"].get("english") or gallery["title"].get("japanese") or gallery["title"].get("pretty") or ""
        )
        gallery_title = clean_and_parse_title(raw_title)
        languages = [
            t["name"] for t in gallery.get("tags", []) if t.get("type") == "language" and t.get("name") != "translated"
        ]
        gallery_language = languages[0] if languages else "english"

        gallery_path = await make_gallery_path(gallery_title=gallery_title, gallery_language=gallery_language)
        img_dir = gallery_path / str(gallery_id)
        downloaded = 0
        if img_dir.exists() and img_dir.is_dir():
            for entry in img_dir.iterdir():
                if entry.is_file() and entry.suffix.lower().lstrip(".") in SUPPORTED_IMAGE_TYPES:
                    downloaded += 1
        return {
            "status": "partial",
            "downloaded": downloaded,
            "failed": 0,
            "total": total_pages,
            "progress": (downloaded / total_pages * 100.0) if total_pages > 0 else 0.0,
        }
    else:
        return {
            "status": "not_downloaded",
            "downloaded": 0,
            "failed": 0,
            "total": total_pages,
            "progress": 0.0,
        }


@router.post("/{series_id}/download")
async def start_download(series_id: str):
    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    _client = NhentaiClientWithCache()
    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        raise HTTPException(status_code=404, detail="Series not found")

    pool = DownloadPool()
    await pool.add(gallery)
    return {"message": "download started"}


@router.post("/{series_id}/delete")
async def delete_series(series_id: str):
    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    pool = DownloadPool()
    await pool.cancel(gallery_id)

    cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
    if cbz_file:
        try:
            cbz_path = cbz_file.path
            if cbz_path.exists():
                cbz_path.unlink()
            if cbz_file._info_file.exists():
                cbz_file._info_file.unlink()
            thumb_dir = Path(Config.cache_path) / "thumbnails"
            for thumb in thumb_dir.glob(f"{gallery_id}.*"):
                thumb.unlink()
        except Exception as e:
            logger.error("failed to delete CBZ file: %s", e)

    _client = NhentaiClientWithCache()
    gallery = await _client.get_gallery(gallery_id)
    if gallery:
        raw_title = (
            gallery["title"].get("english") or gallery["title"].get("japanese") or gallery["title"].get("pretty") or ""
        )
        gallery_title = clean_and_parse_title(raw_title)
        languages = [
            t["name"] for t in gallery.get("tags", []) if t.get("type") == "language" and t.get("name") != "translated"
        ]
        gallery_language = languages[0] if languages else "english"

        gallery_path = await make_gallery_path(gallery_title=gallery_title, gallery_language=gallery_language)
        img_dir = gallery_path / str(gallery_id)
        if img_dir.exists() and img_dir.is_dir():
            try:
                shutil.rmtree(img_dir)
            except Exception as e:
                logger.error("failed to delete raw directory: %s", e)

    cache_dir = Path(Config.cache_path) / "galleries" / str(gallery_id)
    if cache_dir.exists() and cache_dir.is_dir():
        try:
            shutil.rmtree(cache_dir)
        except Exception as e:
            logger.error("failed to delete cache directory: %s", e)

    GalleryScanner.clear_gallery_dirs()
    return {"message": "deleted"}


@router.post("/{series_id}/redownload")
async def redownload_series(series_id: str):
    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    await delete_series(series_id)
    return RedirectResponse(url=f"/api/v1/series/{series_id}/download", status_code=303)
