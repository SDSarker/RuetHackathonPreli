"""Replay every synthetic night in tests/nights/ (same file format as Night 0).

Expected bodies were derived by hand from the Problem Statement and Rule Language,
not by running this service. Rules are compiled from their English text, so without
GEMINI_API_KEY this exercises the deterministic parser fallback end to end.
"""
import json
from pathlib import Path

import httpx
import pytest

from backend.main import app
from tests.replay import replay

NIGHTS = sorted((Path(__file__).parent / "nights").glob("*.json"))


@pytest.mark.parametrize("path", NIGHTS, ids=[p.stem for p in NIGHTS])
async def test_night(path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    night = json.loads(path.read_text(encoding="utf-8"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        failures = await replay(night, c, verbose=False)
    assert failures == 0
