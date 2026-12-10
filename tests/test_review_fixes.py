"""Regression tests for the code-review findings: nested unknown fields, and the parser
fallback on features the keyword table does not define."""
import httpx

import backend.main as main
from backend import compiler
from tests.load import ts

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
        "last_active_days": 2, "avg_monthly_out": 30000, "home_geo": "Dhaka"}


def _start(sid, rules):
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": ts(3600), "hold_capacity_per_hour": 5,
                       "gap_timeout_ms": 1500, "accounts": [{"account_id": "A-1", "customer_id": "C-1",
                                                             "balance": 100000}],
                       "rules": rules}}


def _rs(*texts):
    return {"version": "T", "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": f"R-{i}", "priority": i, "enabled": True, "text": t}
                      for i, t in enumerate(texts, 1)]}


def _card(sid, seq, amount):
    return {"session_id": sid, "seq": seq, "type": "CARD_TXN", "ts": ts(60 * seq), "received_at": ts(60 * seq),
            "customer": CUST, "account_id": "A-1", "amount": amount, "card_id": "K-1",
            "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"}, "entry_mode": "ONLINE"}


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t")


async def test_unknown_nested_field_is_not_a_payload_mismatch():
    async with _client() as c:
        assert (await c.post("/decide", json=_start("RV-1", _rs()))).status_code == 200
        login = {"session_id": "RV-1", "seq": 2, "type": "LOGIN", "ts": ts(60), "received_at": ts(60),
                 "customer": CUST, "device_id": "D-1", "geo": "Dhaka", "success": True}
        first = await c.post("/decide", json=login)
        dup = dict(login, customer=dict(CUST, ignored_extra="x"), received_at=ts(61))
        again = await c.post("/decide", json=dup)
        assert again.status_code == 200 and again.json() == first.json() == ACK
        # a defined nested field that changes is still a mismatch
        bad = dict(login, customer=dict(CUST, home_geo="Khulna"))
        assert (await c.post("/decide", json=bad)).status_code == 409


def test_parser_does_not_swap_in_feature_with_other_current_choice():
    # f.card_max_120m counts the current payment; "not counting this one" is undefined
    r = compiler._parse_fallback(
        "If the largest card payment from the same card in the 120 minutes before this one, not counting "
        "this one, is more than 10000, decline it as card testing and don't check any further rules.")
    assert r is not None and r["when"]["fact"] != "f.card_max_120m"
    assert not r["when"]["fact"].startswith("f.")


def test_parser_reads_undefined_subject_as_missing_fact():
    r = compiler._parse_fallback("If the customer's risk score is missing or null, hold it for the analysts "
                                 "as an account takeover and keep checking the rest.")
    assert r["when"] == {"fact": "unknown.risk_score", "op": "is_missing", "value": None}


async def test_fallback_undefined_feature_end_to_end(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    rules = _rs(
        "If the largest card payment from the same card in the 120 minutes before this one, not counting "
        "this one, is more than 10000, decline it as card testing and don't check any further rules.",
        "If the customer's risk score is missing or null, hold it for the analysts as an account takeover "
        "and keep checking the rest.")
    async with _client() as c:
        r = await c.post("/decide", json=_start("RV-2", rules))
        assert r.status_code == 200 and r.json() == ACK
        r = await c.post("/decide", json=_card("RV-2", 2, 20000))
        body = r.json()
        assert body["decision"] == "HOLD" and body["matched_rules"] == ["R-2"]
