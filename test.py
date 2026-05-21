import json
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from quart import Request

ParamField = tuple[type, bool, Any]  # (type, required, default)


@dataclass
class Params:
    def to_dict(self) -> dict[str, Any]:
        return self.__dict__


def extract_params[T: Params](request: Request, params: type[T]) -> T:
    params_dict = {}
    for field_name, (field_type, required, default) in params.__annotations__.items():
        value = request.args.get(field_name)
        if value is None:
            if required:
                raise ValueError(f"Missing required parameter: {field_name}")
            else:
                params_dict[field_name] = default
        else:
            try:
                params_dict[field_name] = field_type(value)
            except ValueError:
                raise ValueError(f"Invalid type for parameter: {field_name}") from None
    return params(**params_dict)


class TestParams(Params):
    analyze_dimensions: ParamField = (bool, True, False)
    convert_to_cbz: ParamField = (bool, True, False)
    empty_trash_after_scan: ParamField = (bool, True, False)
    hash_files: ParamField = (bool, True, False)
    hash_koreader: ParamField = (bool, True, False)
    hash_pages: ParamField = (bool, True, False)
    id: ParamField = (str, True, "")
    import_barcode_isbn: ParamField = (bool, True, False)
    import_comic_info_book: ParamField = (bool, True, False)
    import_comic_info_collection: ParamField = (bool, True, False)
    import_comic_info_read_list: ParamField = (bool, True, False)
    import_comic_info_series: ParamField = (bool, True, False)
    import_comic_info_series_append_volume: ParamField = (bool, True, False)
    import_epub_book: ParamField = (bool, True, False)
    import_epub_series: ParamField = (bool, True, False)
    import_local_artwork: ParamField = (bool, True, False)
    import_mylar_series: ParamField = (bool, True, False)


test = extract_params(
    Request("GET", "/?analyze_dimensions=true&convert_to_cbz=false&id=123"),
    TestParams,
).to_dict()


def handle_non_serializable(obj: Any) -> Any:
    if isinstance(obj, MappingProxyType):
        return dict(obj)
    return None


print(
    json.dumps(
        TestParams.__dict__,
        default=handle_non_serializable,
    )
)
