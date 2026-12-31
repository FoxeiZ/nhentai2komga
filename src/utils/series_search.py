from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, cast

_VALID_READ_STATUSES = frozenset({"UNREAD", "READ", "IN_PROGRESS"})


def _empty_str_list() -> list[str]:
    return []


def _empty_str_set() -> set[str]:
    return set()


def _empty_parsed_list() -> list[ParsedSeriesSearch]:
    return []


@dataclass(slots=True)
class ParsedSeriesSearch:
    search: str = ""
    library_ids: list[str] = field(default_factory=_empty_str_list)
    collection_id: str | None = None
    genres: list[str] = field(default_factory=_empty_str_list)
    tags: list[str] = field(default_factory=_empty_str_list)
    authors: list[str] = field(default_factory=_empty_str_list)
    languages: list[str] = field(default_factory=_empty_str_list)
    deleted: bool = False
    read_statuses: set[str] | None = None
    empty_read_status: bool = False
    any_of_branches: list[ParsedSeriesSearch] = field(default_factory=_empty_parsed_list)
    _search_terms: list[str] = field(default_factory=_empty_str_list)
    _included_read_statuses: set[str] = field(default_factory=_empty_str_set)
    _excluded_read_statuses: set[str] = field(default_factory=_empty_str_set)


def _as_dict(value: object) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return cast("dict[str, Any]", value)
    return None


def _as_list(value: object) -> list[Any] | None:
    if isinstance(value, list):
        return cast("list[Any]", value)
    return None


def _apply_author_condition(op: dict[str, Any], out: ParsedSeriesSearch) -> None:
    if op.get("operator") != "is":
        return
    val = op.get("value")
    if isinstance(val, str) and val.strip():
        out.authors.append(val.strip())
    elif isinstance(val, dict):
        val_map = cast("dict[str, Any]", val)
        name = val_map.get("name")
        if isinstance(name, str) and name.strip():
            out.authors.append(name.strip())


def _apply_read_status_condition(op: dict[str, Any], out: ParsedSeriesSearch) -> None:
    operator = op.get("operator")
    raw_val = op.get("value")
    if not isinstance(raw_val, str):
        return
    status = raw_val.strip().upper()
    if status not in _VALID_READ_STATUSES:
        return
    if operator == "is":
        out._included_read_statuses.add(status)
    elif operator == "isNot":
        out._excluded_read_statuses.add(status)


def _apply_deleted_condition(op: dict[str, Any], out: ParsedSeriesSearch) -> None:
    operator = op.get("operator")
    if operator == "isTrue":
        out.deleted = True
    elif operator == "isFalse":
        out.deleted = False
    elif operator == "is" and isinstance(op.get("value"), bool):
        out.deleted = bool(op["value"])


def _apply_string_is(op: dict[str, Any], target: list[str]) -> None:
    if op.get("operator") != "is":
        return
    val = op.get("value")
    if isinstance(val, str) and val.strip():
        target.append(val.strip())


def _apply_condition(node: dict[str, Any], out: ParsedSeriesSearch) -> None:
    all_of = _as_list(node.get("allOf"))
    if all_of is not None:
        for child in all_of:
            child_dict = _as_dict(child)
            if child_dict is not None:
                _apply_condition(child_dict, out)
        return

    any_of = _as_list(node.get("anyOf"))
    if any_of is not None:
        children = [child_dict for child in any_of if (child_dict := _as_dict(child)) is not None]
        if len(children) == 1:
            _apply_condition(children[0], out)
            return
        if children and all(
            (rs := _as_dict(child.get("readStatus"))) is not None and rs.get("operator") == "is" for child in children
        ):
            for child in children:
                _apply_read_status_condition(cast("dict[str, Any]", child["readStatus"]), out)
            return
        # preserve multi-branch anyOf instead of silently flattening into allOf
        for child in children:
            branch = parse_series_search({"condition": child})
            out.any_of_branches.append(branch)
        return

    if (op := _as_dict(node.get("libraryId"))) is not None:
        _apply_string_is(op, out.library_ids)
    elif (op := _as_dict(node.get("collectionId"))) is not None:
        if op.get("operator") == "is" and isinstance(op.get("value"), str) and op["value"].strip():
            out.collection_id = op["value"].strip()
    elif (op := _as_dict(node.get("deleted"))) is not None:
        _apply_deleted_condition(op, out)
    elif (op := _as_dict(node.get("genre"))) is not None:
        _apply_string_is(op, out.genres)
    elif (op := _as_dict(node.get("tag"))) is not None:
        _apply_string_is(op, out.tags)
    elif (op := _as_dict(node.get("language"))) is not None:
        _apply_string_is(op, out.languages)
    elif (op := _as_dict(node.get("author"))) is not None:
        _apply_author_condition(op, out)
    elif (op := _as_dict(node.get("readStatus"))) is not None:
        _apply_read_status_condition(op, out)
    elif (op := _as_dict(node.get("title"))) is not None and op.get("operator") in ("contains", "is", "beginsWith"):
        val = op.get("value")
        if isinstance(val, str) and val.strip():
            out._search_terms.append(val.strip())


def parse_series_search(body: dict[str, Any] | None) -> ParsedSeriesSearch:
    """translate Komga SeriesSearch JSON into flat filters for the nhentai query pipeline"""
    parsed = ParsedSeriesSearch()
    if not body:
        return parsed

    full_text = body.get("fullTextSearch")
    if isinstance(full_text, str) and full_text.strip():
        parsed._search_terms.append(full_text.strip())

    condition = _as_dict(body.get("condition"))
    if condition is not None:
        _apply_condition(condition, parsed)

    parsed.search = " ".join(parsed._search_terms).strip()

    if parsed._included_read_statuses:
        effective = parsed._included_read_statuses - parsed._excluded_read_statuses
        if not effective:
            parsed.empty_read_status = True
        else:
            parsed.read_statuses = effective
    elif parsed._excluded_read_statuses:
        effective = set(_VALID_READ_STATUSES) - parsed._excluded_read_statuses
        if not effective:
            parsed.empty_read_status = True
        else:
            parsed.read_statuses = effective

    return parsed
