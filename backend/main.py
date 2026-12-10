"""Night Watch: Byte City Bank's real-time rule engine.

GET  /health  -> {"status": "ok"}
POST /decide  -> one event in, one decision out (Problem Statement §5-§8)
"""
import asyncio
import json
import logging
import os
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .session import Session
from .validation import MONEY, ApiError, payload_key, validate

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = FastAPI(title="Night Watch")
SESSIONS: dict[str, Session] = {}
# A finished night is kept this long, so duplicates and late copies still get their stored
# answer; then it is freed. A night never ended is freed after IDLE_S without any event.
SESSION_TTL_S = float(os.environ.get("NW_SESSION_TTL_S", "21600"))
IDLE_S = float(os.environ.get("NW_SESSION_IDLE_S", "21600"))
_BG: set = set()   # background tasks are only weakly held by asyncio


async def _forget(sid: str, sess: Session, after: float):
    await asyncio.sleep(after)
    if SESSIONS.get(sid) is sess:
        del SESSIONS[sid]


def _sweep_idle():
    now = time.monotonic()
    for sid, sess in list(SESSIONS.items()):
        if now - sess.last_seen > IDLE_S and not sess.pending:
            del SESSIONS[sid]


def _err(status, code):
    return JSONResponse(status_code=status, content={"error": code})


def _reject_constant(name):
    raise ValueError(f"not JSON: {name}")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        body = json.loads(raw, parse_constant=_reject_constant)  # NaN/Infinity are not JSON
    except Exception:
        return _err(400, "MALFORMED_JSON")
    if not isinstance(body, dict):
        return _err(400, "MALFORMED_JSON")
    try:
        validate(body)
    except ApiError as e:
        return _err(e.status, e.code)

    sid, typ = body["session_id"], body["type"]
    sess = SESSIONS.get(sid)
    if sess is None:
        if typ != "SESSION_START":
            return _err(400, "UNKNOWN_SESSION")
        _sweep_idle()
        sess = Session(sid, body)
        SESSIONS[sid] = sess

    # account checks need the night's config
    if typ in MONEY and body["account_id"] not in sess.available:
        return _err(400, "UNKNOWN_ACCOUNT")
    if typ == "TRANSFER" and body["rail"] == "INTERNAL" \
            and body["counterparty"]["account_id"] not in sess.available:
        return _err(400, "UNKNOWN_ACCOUNT")

    status, resp = await sess.submit(body, payload_key(body))
    if typ == "SESSION_END" and status == 200 and not sess.forget_scheduled:
        sess.forget_scheduled = True
        task = asyncio.create_task(_forget(sid, sess, SESSION_TTL_S))
        _BG.add(task)
        task.add_done_callback(_BG.discard)
    return JSONResponse(status_code=status, content=resp)
