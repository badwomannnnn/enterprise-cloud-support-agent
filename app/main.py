"""Default ASGI entry point. The standalone v1 demo lives in app.legacy_api."""

from app.portal import app

__all__ = ["app"]
