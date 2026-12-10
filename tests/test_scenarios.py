"""Edge-case nights run in-process with hand-compiled rules (no LLM needed)."""
import asyncio
import json
import uuid

import httpx
import pytest

from app.compiler import compiler
from app.main import app

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "avg_monthly_out": 30000,
        "home_geo": "Rajshahi", "account_age_days": 1000, "last_active_days": 1}
CUST2 = dict(CUST, id="C-2")


def ts(h, m, s=0):
    return f"2026-12-10T{h:02d}:{m:02d}:{s:02d}+06:00"


def rule(rid, text, prio=10, enabled=True):
    return {"id": rid, "priority": prio, "enabled": enabled, "text": text}


def ruleset(*rules, default=("APPROVE", "NONE")):
    return {"version": "T", "default": {"decision": default[0], "reason": default[1]}, "rules": list(rules)}


def compiled(when, decision, reason, freeze=False, stop=False):
    return {"when": when, "decision": decision, "reason": reason, "freeze": freeze, "stop": stop}


class N:
    """Helper to drive one night."""

    def __init__(self, client, rules, accounts=None, cap=5, gap=1500):
        self.c = client
        self.sid = "S-" + uuid.uuid4().hex[:8]
        self.seq = 0
        self.accounts = accounts or [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                                     {"account_id": "A-2", "customer_id": "C-2", "balance": 5000}]
        self.rules, self.cap, self.gap = rules, cap, gap

    async def start(self):
        return await self.ev("SESSION_START", ts(22, 0), config={
            "night_start": ts(22, 0), "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": self.cap, "gap_timeout_ms": self.gap,
            "accounts": self.accounts, "rules": self.rules})

    def make(self, type_, t, seq=None, **fields):
        if seq is None:
            self.seq += 1
            seq = self.seq
        return {"session_id": self.sid, "seq": seq, "type": type_, "ts": t, "received_at": t, **fields}

    async def post(self, ev):
        r = await self.c.post("/decide", content=json.dumps(ev))
        return r.status_code, r.json()

    async def ev(self, type_, t, seq=None, **fields):
        return await self.post(self.make(type_, t, seq, **fields))

    def transfer(self, t, amount, acct="A-1", cust=CUST, payee="X-1", first_seen=None, rail="NPSB", seq=None, **kw):
        return self.ev("TRANSFER", t, seq, customer=cust, account_id=acct, amount=amount, rail=rail,
                       device_id="D-1", geo="Dhaka",
                       counterparty={"account_id": payee, "bank": "B", "name": "N", "first_seen": first_seen}, **kw)


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        yield c


def use(text, comp):
    compiler._cache[text] = comp


# ---------------------------------------------------------------- validation
async def test_validation(client):
    n = N(client, ruleset())
    assert (await n.start())[0] == 200
    r = await client.post("/decide", content=b"{not json")
    assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
    r = await client.post("/decide", content=b"[1,2]")
    assert r.json() == {"error": "MALFORMED_JSON"}
    base = n.make("TRANSFER", ts(22, 1), customer=CUST, account_id="A-1", amount=10, rail="NPSB",
                  device_id="D", geo="G", counterparty={"account_id": "X", "bank": "b", "name": "n", "first_seen": None})
    cases = [
        ({"amount": True}, "INVALID_FIELD"), ({"amount": 0}, "INVALID_FIELD"), ({"amount": 1.5}, "INVALID_FIELD"),
        ({"amount": None}, "MISSING_FIELD"), ({"rail": "SWIFT"}, "INVALID_FIELD"),
        ({"ts": "2026-12-10 22:01:00"}, "INVALID_FIELD"), ({"type": "WIRE"}, "UNKNOWN_TYPE"),
        ({"session_id": "nope"}, "UNKNOWN_SESSION"), ({"account_id": "A-9"}, "UNKNOWN_ACCOUNT"),
        ({"rail": "INTERNAL"}, "UNKNOWN_ACCOUNT"),
        ({"counterparty": {"account_id": "X", "bank": "b", "name": "n"}}, "MISSING_FIELD"),
    ]
    for patch, code in cases:
        ev = dict(base, **patch)
        st, body = await n.post(ev)
        assert (st, body) == (400, {"error": code}), (patch, st, body)
    missing = dict(base)
    del missing["geo"]
    assert (await n.post(missing))[1] == {"error": "MISSING_FIELD"}
    # invalid events do not take the seq: a valid seq 2 is still accepted
    st, body = await n.post(dict(base, memo=None))
    assert st == 200 and body["decision"] == "APPROVE" and body["balance_after"] == 99990


# ---------------------------------------------------------------- idempotency / ordering
async def test_duplicates_and_stale(client):
    use("hold big", compiled({"fact": "event.amount", "op": "gte", "value": 1000}, "HOLD", "MULE_ACTIVITY"))
    n = N(client, ruleset(rule("R1", "hold big")), gap=300)
    await n.start()
    st, first = await n.transfer(ts(22, 5), 2000)
    assert first["decision"] == "HOLD"
    # rules change; duplicate of seq 2 must give the original answer
    await n.ev("RULES_UPDATE", ts(22, 6), rules=ruleset())
    st, dup = await n.transfer(ts(22, 5), 2000, seq=2)
    assert (st, dup) == (200, first)
    st, mm = await n.transfer(ts(22, 5), 2001, seq=2)
    assert (st, mm) == (409, {"error": "PAYLOAD_MISMATCH"})
    # seq 4 lost: seq 5 waits for the gap then proceeds; late seq 4 is stale
    st, r5 = await n.ev("SIM_SWAP", ts(22, 8), seq=5, customer=CUST)
    assert r5["decision"] == "ACK"
    st, r4 = await n.ev("SIM_SWAP", ts(22, 7), seq=4, customer=CUST)
    assert (st, r4) == (409, {"error": "STALE_SEQ"})


async def test_out_of_order_wave(client):
    use("swap recent", compiled({"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}, "DECLINE", "ACCOUNT_TAKEOVER"))
    n = N(client, ruleset(rule("R1", "swap recent")))
    await n.start()
    e2 = n.make("SIM_SWAP", ts(22, 10), customer=CUST)
    e3 = n.make("TRANSFER", ts(22, 20), customer=CUST, account_id="A-1", amount=10, rail="NPSB", device_id="D",
                geo="G", counterparty={"account_id": "X", "bank": "b", "name": "n", "first_seen": None})
    t3 = asyncio.create_task(n.post(e3))
    await asyncio.sleep(0.05)
    t2 = asyncio.create_task(n.post(e2))
    (_, b3), (_, b2) = await t3, await t2
    assert b2["decision"] == "ACK"
    assert b3["decision"] == "DECLINE" and b3["facts"] == {"f.mins_since_sim_swap": 10}


# ---------------------------------------------------------------- ledger
async def test_funds_freeze_and_credit(client):
    use("freeze big", compiled({"fact": "event.amount", "op": "gte", "value": 50000}, "DECLINE", "ACCOUNT_TAKEOVER",
                               freeze=True, stop=True))
    n = N(client, ruleset(rule("R1", "freeze big")))
    await n.start()
    _, r = await n.transfer(ts(22, 1), 200000)
    assert r["reason_codes"] == ["INSUFFICIENT_FUNDS"] and r["matched_rules"] == [] and r["balance_after"] == 100000
    _, r = await n.transfer(ts(22, 2), 60000)
    assert r["decision"] == "DECLINE" and r["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    _, r = await n.transfer(ts(22, 3), 10)
    assert r["reason_codes"] == ["ACCOUNT_FROZEN"]
    _, r = await n.ev("SALARY_CREDIT", ts(22, 4), customer=CUST, account_id="A-1", amount=500, source="ACME")
    assert r["decision"] == "APPROVE" and r["balance_after"] == 100500


async def test_internal_transfer_and_hold_capacity(client):
    use("hold all", compiled({"all": []}, "HOLD", "MULE_ACTIVITY"))
    n = N(client, ruleset(rule("R1", "hold all")), cap=1)
    await n.start()
    _, r = await n.transfer(ts(22, 1), 1000, rail="INTERNAL", payee="A-2")
    assert r["decision"] == "HOLD" and r["balance_after"] == 99000
    _, r = await n.transfer(ts(22, 30), 1000, rail="INTERNAL", payee="A-2")
    assert r["decision"] == "APPROVE" and r["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert r["matched_rules"] == ["R1"] and r["balance_after"] == 98000
    # new hour: capacity again
    _, r = await n.transfer(ts(23, 0), 1000, rail="INTERNAL", payee="A-2")
    assert r["decision"] == "HOLD"
    # A-2 got the approved internal transfer only (5000 + 1000)
    _, r = await n.ev("BILL_PAY", ts(23, 1), customer=CUST2, account_id="A-2", amount=6000, biller_category="GAS")
    assert r["decision"] == "HOLD" or r["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert r["balance_after"] == 0


async def test_verdicts(client):
    use("hold all", compiled({"all": []}, "HOLD", "MULE_ACTIVITY"))
    use("fraud payee", compiled({"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                                "DECLINE", "MULE_ACTIVITY", stop=True))
    n = N(client, ruleset(rule("R0", "fraud payee", 1), rule("R1", "hold all", 5)))
    await n.start()
    _, r = await n.transfer(ts(22, 1), 1000, payee="X-9")  # seq 2
    assert r["decision"] == "HOLD" and r["balance_after"] == 99000
    await n.ev("ANALYST_VERDICT", ts(22, 2), ref_seq=2, verdict="FRAUD")  # released
    _, r = await n.ev("BILL_PAY", ts(22, 3), customer=CUST, account_id="A-1", amount=1, biller_category="GAS")
    assert r["balance_after"] == 99999 - 0 or r["balance_after"] == 99999
    _, r = await n.transfer(ts(22, 4), 10, payee="X-9")
    assert r["decision"] == "DECLINE" and r["matched_rules"] == ["R0"]
    assert r["facts"]["counterparty.confirmed_fraud"] is True


# ---------------------------------------------------------------- engine semantics
async def test_engine_severity_and_types(client):
    use("a", compiled({"fact": "event.amount", "op": "gte", "value": 1}, "HOLD", "MULE_ACTIVITY"))
    use("b", compiled({"fact": "counterparty.is_new", "op": "eq", "value": 1}, "DECLINE", "CARD_TESTING"))
    use("c", compiled({"not": {"fact": "counterparty.is_new", "op": "neq", "value": 1}}, "DECLINE",
                      "ACCOUNT_TAKEOVER"))
    use("d", compiled({"fact": "f.undefined_thing", "op": "is_missing", "value": None}, "APPROVE", "NONE"))
    n = N(client, ruleset(rule("R-b", "b", 2), rule("R-a", "a", 1), rule("R-c", "c", 3), rule("R-d", "d", 3),
                          rule("R-x", "a", 0, enabled=False)))
    await n.start()
    _, r = await n.transfer(ts(22, 1), 100)
    assert r["matched_rules"] == ["R-a", "R-c", "R-d"]
    assert r["decision"] == "DECLINE"
    assert r["reason_codes"] == ["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"]
    assert r["facts"] == {"counterparty.is_new": True}


async def test_feature_windows(client):
    use("w", compiled({"all": [{"fact": "f.out_count_10m", "op": "gte", "value": 0},
                               {"fact": "f.out_sum_30m_inc", "op": "gte", "value": 0},
                               {"fact": "f.senders_15m", "op": "gte", "value": 0},
                               {"fact": "f.mins_since_out", "op": "gte", "value": 0},
                               {"fact": "f.failed_logins_20m", "op": "gte", "value": 0},
                               {"fact": "txn.amount_pct_of_monthly_avg", "op": "gte", "value": 0},
                               {"fact": "txn.hour", "op": "gte", "value": 0},
                               {"fact": "counterparty.first_seen_days", "op": "gte", "value": 0}]},
                      "APPROVE", "NONE"))
    n = N(client, ruleset(rule("R", "w")))
    await n.start()
    await n.transfer(ts(22, 0), 100, payee="X-5")  # exactly 10 min before -> inside window
    await n.ev("LOGIN", ts(22, 5), customer=CUST, device_id="D", geo="G", success=False)
    await n.transfer(ts(22, 10), 200, acct="A-2", cust=CUST2, payee="X-5")
    _, r = await n.transfer(ts(22, 10), 300, payee="X-5", first_seen="2026-12-01")
    f = r["facts"]
    assert f["f.out_count_10m"] == 1
    assert f["f.out_sum_30m_inc"] == 400
    assert f["f.senders_15m"] == 2
    assert f["f.mins_since_out"] == 10
    assert f["f.failed_logins_20m"] == 1
    assert f["txn.amount_pct_of_monthly_avg"] == 1
    assert f["txn.hour"] == 22
    assert f["counterparty.first_seen_days"] == 9
