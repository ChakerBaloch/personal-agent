"""Entry point for Render's default start command: uvicorn server.main:app."""
from webhook_server import app

__all__ = ["app"]
