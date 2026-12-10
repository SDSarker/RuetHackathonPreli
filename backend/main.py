"""Night Watch: Byte City Bank's real-time rule engine.

GET  /health  -> {"status": "ok"}
POST /decide  -> one event in, one decision out (Problem Statement §5-§8)
"""
import json
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .session import Session
from .validation import MONEY, ApiError, payload_key, validate

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = FastAPI(title="Night Watch")
SESSIONS: dict[str, Session] = {}


def _err(status, code):
    return JSONResponse(status_code=status, content={"error": code})


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        body = json.loads(raw)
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
        sess = Session(sid, body)
        SESSIONS[sid] = sess

    # account checks need the night's config
    if typ in MONEY and body["account_id"] not in sess.available:
        return _err(400, "UNKNOWN_ACCOUNT")
    if typ == "TRANSFER" and body["rail"] == "INTERNAL" \
            and body["counterparty"]["account_id"] not in sess.available:
        return _err(400, "UNKNOWN_ACCOUNT")

    status, resp = await sess.submit(body, payload_key(body))
    return JSONResponse(status_code=status, content=resp)
