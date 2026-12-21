import asyncio
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path

import aiosqlite
import pytest
from google.genai import types

from app.config import Settings
from app.db import connect
from app.seed import build_database

ACCOUNT_SID = "AC" + "0" * 32
AUTH_TOKEN = "test-auth-token"
BASE_URL = "https://example.ngrok-free.app"

HANG = object()  # in a scripted reply: block until cancelled


class FakeLLM:
    """Scripted LLM: each call to stream() plays the next reply and records the history."""

    def __init__(self, *replies: list[object]) -> None:
        self.replies = list(replies)
        self.calls: list[list[types.Content]] = []

    async def stream(self, system: str, history: list[types.Content]) -> AsyncIterator[str]:
        self.calls.append(list(history))
        for piece in self.replies.pop(0):
            if piece is HANG:
                await asyncio.sleep(60)
            else:
                await asyncio.sleep(0)
                yield str(piece)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        public_base_url=BASE_URL,
        twilio_account_sid=ACCOUNT_SID,
        twilio_auth_token=AUTH_TOKEN,
    )


SEED_DAY = date(2027, 1, 4)


@pytest.fixture
async def conn(tmp_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    """A freshly seeded database in a temp file."""
    path = tmp_path / "test.db"
    await build_database(path, SEED_DAY)
    async with connect(path) as conn:
        yield conn


def history_text(history: list[types.Content]) -> list[tuple[str, str]]:
    return [(c.role or "", "".join(p.text or "" for p in c.parts or [])) for c in history]
