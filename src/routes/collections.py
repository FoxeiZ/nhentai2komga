from fastapi import APIRouter, Response

router = APIRouter(
    prefix="/collections",
    tags=["collections"],
)


@router.get("/{collection_id}/series")
def get_collection_series(collection_id: int):
    return Response(status_code=404, content="Won't be implemented")
