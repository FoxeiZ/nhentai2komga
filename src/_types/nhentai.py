from enum import StrEnum
from typing import NotRequired, TypedDict


class TagSort(StrEnum):
    POPULAR = "popular"
    NAME = "name"


class ParsedMangaTitle(TypedDict):
    main_title: str
    chapter_number: int
    chapter_title: str
    english_title: str | None


class CdnConfigResponse(TypedDict):
    image_servers: list[str]
    thumb_servers: list[str]


class CoverInfo(TypedDict):
    path: str
    width: int
    height: int


class PageInfo(TypedDict):
    number: int
    path: str
    width: int
    height: int
    thumbnail: str
    thumbnail_width: int
    thumbnail_height: int


class GalleryTitle(TypedDict):
    english: str
    japanese: str | None
    pretty: str


class TagResponse(TypedDict):
    id: int
    type: str
    name: str
    slug: str
    url: str
    count: int
    description: NotRequired[str | None]
    is_community: NotRequired[bool | None]
    pending_describe_id: NotRequired[str | None]


class GalleryDetailResponse(TypedDict):
    id: int
    media_id: str
    title: GalleryTitle
    cover: CoverInfo
    thumbnail: CoverInfo
    scanlator: NotRequired[str]
    upload_date: int
    tags: list[TagResponse]
    num_pages: int
    num_favorites: int
    pages: NotRequired[list[PageInfo]]


class GalleryListItem(TypedDict):
    id: int
    media_id: str
    english_title: str
    japanese_title: NotRequired[str | None]
    thumbnail: str
    thumbnail_width: int
    thumbnail_height: int
    num_pages: NotRequired[int]
    num_favorites: NotRequired[int]
    tag_ids: NotRequired[list[int]]
    blacklisted: NotRequired[bool]


class PaginatedResponseGalleryListItem(TypedDict):
    result: list[GalleryListItem]
    num_pages: int
    per_page: NotRequired[int]
    total: NotRequired[int | None]


class TagPaginatedResponse(TypedDict):
    result: list[TagResponse]
    num_pages: int
    per_page: NotRequired[int]
    total: NotRequired[int | None]


class SuggestionTag(TypedDict):
    id: int
    type: str
    name: str
    slug: str
    url: str
    description: NotRequired[str | None]


class SuggestionProposer(TypedDict):
    id: int
    username: str
    slug: NotRequired[str | None]
    avatar_url: NotRequired[str | None]


class SuggestionResponse(TypedDict):
    id: str
    gallery_id: int
    tag: SuggestionTag
    action: str
    status: str
    score: NotRequired[int | None]
    voter_count: int
    proposer: SuggestionProposer
    created_at: str
    resolved_at: NotRequired[str | None]
    resolver: NotRequired[SuggestionProposer | None]
    resolution_note: NotRequired[str | None]
    reverted_at: NotRequired[str | None]
    reverter: NotRequired[SuggestionProposer | None]


class SuggestionListResponse(TypedDict):
    result: list[SuggestionResponse]
    has_more: NotRequired[bool | None]
    num_pages: NotRequired[int | None]
    total: NotRequired[int | None]
