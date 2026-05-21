from fastapi import FastAPI

from .routes import include_all_routes

app = FastAPI()


include_all_routes(app)
