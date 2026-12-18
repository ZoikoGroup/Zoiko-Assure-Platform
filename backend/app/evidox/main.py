"""ASGI entry point: `uvicorn app.evidox.main:app --port 8081` (its own process, never the tenant API)."""
from .app import create_app

app = create_app()
