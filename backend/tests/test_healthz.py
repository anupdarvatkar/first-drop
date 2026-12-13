"""Phase 0 placeholder test: the app imports and /healthz responds."""

import httpx

from app.config import Settings
from app.main import app


async def test_healthz() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_settings_defaults_load_without_env() -> None:
    settings = Settings(_env_file=None)
    assert settings.gemini_model == "gemini-2.5-flash"
    assert settings.high_value_eur == 500
