import json
import logging

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

from app.night import Night  # noqa: E402
from app.validation import MONEY, Invalid, validate_event  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

app = FastAPI(title="Night Watch")
sessions: dict[str, Night] = {}


def err(status: int, code: str):
    return JSONResponse(status_code=status, content={"error": code})


def _reject_constant(_):
    raise ValueError("non-standard JSON constant")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, UnicodeDecodeError):
        return err(400, "MALFORMED_JSON")
    if not isinstance(ev, dict):
        return err(400, "MALFORMED_JSON")

    try:
        validate_event(ev)
    except Invalid as e:
        return err(e.status, e.code)

    sid, t = ev["session_id"], ev["type"]
    night = sessions.get(sid)
    if night is None:
        if t != "SESSION_START":
            return err(400, "UNKNOWN_SESSION")
        night = Night(sid, ev["config"])
        sessions[sid] = night

    if t in MONEY:
        if ev["account_id"] not in night.accounts:
            return err(400, "UNKNOWN_ACCOUNT")
        if t == "TRANSFER" and ev["rail"] == "INTERNAL" \
                and ev["counterparty"]["account_id"] not in night.accounts:
            return err(400, "UNKNOWN_ACCOUNT")

    status, body = await night.submit(ev)
    return JSONResponse(status_code=status, content=body)
