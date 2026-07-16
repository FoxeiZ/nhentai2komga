from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from .routes import include_all_routes

app = FastAPI()


@app.get("/series/{series_id}", response_class=RedirectResponse)
async def get_series(series_id: str):
    return f"/api/v1/series/{series_id}/html"


include_all_routes(app)
