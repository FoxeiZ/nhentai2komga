from fastapi import APIRouter, Response

router = APIRouter(
    prefix="/readlists",
    tags=["readlists"],
)


@router.get("/")
def get_readlists(page: int = 1, size: int = 20):
    return Response(status_code=404, content="Won't be implemented")


@router.get("/{readlist_id}")
def get_readlist(readlist_id: int):
    return Response(status_code=404, content="Won't be implemented")
