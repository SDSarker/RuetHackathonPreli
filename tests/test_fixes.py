"""Regression tests for the load-test findings: compile-on-arrival and session cleanup."""
import asyncio

import httpx

import backend.main as main
from tests.load import rulesets, slow_compile_scenario, ts


async def test_slow_compile_after_lost_seq_answers_in_time():
    # Compile takes the whole budget and the seq before the RULES_UPDATE is lost.
    # Before the fix the gap wait (1.5 s) came on top of compiling: ~8.1 s, over the limit.
    assert await slow_compile_scenario(6.5) == 0


def _start(sid, rules):
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": ts(3600), "hold_capacity_per_hour": 1,
                       "gap_timeout_ms": 1500, "rules": rules,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100}]}}


def _end(sid):
    return {"session_id": sid, "seq": 2, "type": "SESSION_END", "ts": ts(60), "received_at": ts(60)}


async def test_ended_session_is_freed_after_ttl(monkeypatch):
    monkeypatch.setattr(main, "SESSION_TTL_S", 0.3)
    r1, _ = rulesets(False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
        assert (await c.post("/decide", json=_start("FREE-1", r1))).status_code == 200
        first = await c.post("/decide", json=_end("FREE-1"))
        assert first.status_code == 200
        # within the TTL a duplicate still gets the stored answer
        again = await c.post("/decide", json=_end("FREE-1"))
        assert again.status_code == 200 and again.json() == first.json()
        assert "FREE-1" in main.SESSIONS
        await asyncio.sleep(0.6)
        assert "FREE-1" not in main.SESSIONS


async def test_idle_session_is_swept_on_next_start(monkeypatch):
    r1, _ = rulesets(False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
        assert (await c.post("/decide", json=_start("IDLE-1", r1))).status_code == 200
        monkeypatch.setattr(main, "IDLE_S", 0.1)
        await asyncio.sleep(0.3)
        assert (await c.post("/decide", json=_start("IDLE-2", r1))).status_code == 200
        assert "IDLE-1" not in main.SESSIONS
        assert "IDLE-2" in main.SESSIONS
