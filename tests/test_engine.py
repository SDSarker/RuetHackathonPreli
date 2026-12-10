"""Edge cases from the Problem Statement. Rules are injected into the compiler cache,
so these tests need no network."""
import asyncio
import json
import uuid
from pathlib import Path

import httpx
import pytest

from backend import compiler
from backend.main import app
from tests.replay import replay

NIGHT0 = Path(__file__).parent.parent / "BYTECITY_AIHackathon_RUET_CSEFEST_2K27/problem_set/Night_Watch_Night_0.json"

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}
CUST2 = dict(CUST, id="C-2")


def rule(text, when, decision="DECLINE", reason="ACCOUNT_TAKEOVER", freeze=False, stop=True):
    compiler._cache[text] = {"when": when, "decision": decision, "reason": reason,
                             "freeze": freeze, "stop": stop}
    return text


BIG_DECLINE = rule("T: amount at least 50000 -> decline+freeze",
                   {"fact": "event.amount", "op": "gte", "value": 50000}, freeze=True)
HOLD_MID = rule("T: amount at least 10000 -> hold",
                {"fact": "event.amount", "op": "gte", "value": 10000}, "HOLD", "MULE_ACTIVITY", stop=False)
COUNT_RULE = rule("T: out_count_10m at least 2 -> decline",
                  {"fact": "f.out_count_10m", "op": "gte", "value": 2}, "DECLINE", "CARD_TESTING")
FRAUD_PAYEE = rule("T: confirmed fraud payee -> decline",
                   {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True})
NOT_MISSING = rule("T: not(merchant country neq BD) -> hold",
                   {"not": {"fact": "event.merchant.country", "op": "neq", "value": "BD"}}, "HOLD", "NONE")


def ruleset(*texts):
    return {"version": "T", "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": f"R{i}", "priority": i, "enabled": True, "text": t}
                      for i, t in enumerate(texts)]}


class Night:
    def __init__(self, client, rules, balances=(("A-1", "C-1", 100000), ("A-2", "C-2", 5000)),
                 hold_cap=5):
        self.c = client
        self.sid = f"S-{uuid.uuid4().hex[:6]}"
        self.rules = rules
        self.balances = balances
        self.hold_cap = hold_cap
        self.minute = 0

    def ts(self, minute):
        from datetime import datetime, timedelta
        t = datetime(2026, 12, 10, 22, 0) + timedelta(minutes=minute)
        return t.strftime("%Y-%m-%dT%H:%M:%S+06:00")

    def ev(self, seq, typ, minute=None, **fields):
        if minute is None:
            minute = seq
        e = {"session_id": self.sid, "seq": seq, "type": typ, "ts": self.ts(minute),
             "received_at": self.ts(minute)}
        e.update(fields)
        return e

    def start(self):
        return self.ev(1, "SESSION_START", 0, config={
            "night_start": self.ts(0), "night_end": self.ts(300),
            "hold_capacity_per_hour": self.hold_cap, "gap_timeout_ms": 300,
            "accounts": [{"account_id": a, "customer_id": c, "balance": b} for a, c, b in self.balances],
            "rules": self.rules})

    def transfer(self, seq, amount, minute=None, acct="A-1", cust=CUST, payee="X-9", rail="NPSB",
                 first_seen=None, **kw):
        return self.ev(seq, "TRANSFER", minute, customer=cust, account_id=acct, amount=amount,
                       rail=rail, device_id="D-1", geo="Dhaka",
                       counterparty={"account_id": payee, "bank": "B", "name": "N",
                                     "first_seen": first_seen}, **kw)

    async def send(self, e):
        r = await self.c.post("/decide", json=e)
        return r.status_code, r.json()


@pytest.fixture
def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_night0(client):
    async with client:
        assert await replay(json.load(open(NIGHT0)), client, verbose=False) == 0


async def test_duplicates_mismatch_stale_and_lost(client):
    async with client:
        n = Night(client, ruleset(BIG_DECLINE))
        assert (await n.send(n.start()))[0] == 200
        st, b = await n.send(n.transfer(2, 1000))
        assert b["decision"] == "APPROVE" and b["balance_after"] == 99000
        # duplicate: same answer, no second debit
        assert await n.send(n.transfer(2, 1000)) == (st, b)
        # same seq, different payload
        assert await n.send(n.transfer(2, 2000)) == (409, {"error": "PAYLOAD_MISMATCH"})
        # seq 3 is lost: seq 4 waits for the gap timeout, then goes on
        st, b = await n.send(n.transfer(4, 1000))
        assert b["balance_after"] == 98000
        # the late copy of 3 is stale
        assert await n.send(n.transfer(3, 1000)) == (409, {"error": "STALE_SEQ"})


async def test_out_of_order_wave(client):
    async with client:
        n = Night(client, ruleset(COUNT_RULE))
        await n.send(n.start())
        evs = [n.transfer(s, 100, minute=s) for s in (2, 3, 4)]
        res = await asyncio.gather(*(n.send(e) for e in reversed(evs)))
        res = list(reversed(res))
        # processed in seq order: 2 and 3 approve, 4 sees 2 earlier payments
        assert [r[1]["decision"] for r in res] == ["APPROVE", "APPROVE", "DECLINE"]
        assert res[2][1]["facts"] == {"f.out_count_10m": 2}
        assert res[2][1]["reason_codes"] == ["CARD_TESTING"]


async def test_rush_never_overdraws(client):
    async with client:
        n = Night(client, ruleset(), balances=(("A-1", "C-1", 10000),))
        await n.send(n.start())
        res = await asyncio.gather(*(n.send(n.transfer(s, 1000, minute=2)) for s in range(2, 32)))
        approved = [b for _, b in res if b["decision"] == "APPROVE"]
        declined = [b for _, b in res if b["reason_codes"] == ["INSUFFICIENT_FUNDS"]]
        assert len(approved) == 10 and len(declined) == 20


async def test_freeze_hold_capacity_and_verdicts(client):
    async with client:
        n = Night(client, ruleset(BIG_DECLINE, HOLD_MID), hold_cap=1)
        await n.send(n.start())
        _, b = await n.send(n.transfer(2, 20000, minute=2))
        assert (b["decision"], b["balance_after"], b["matched_rules"]) == ("HOLD", 80000, ["R1"])
        _, b = await n.send(n.transfer(3, 20000, minute=3))
        assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert b["matched_rules"] == ["R1"] and b["balance_after"] == 60000
        # FRAUD on the open hold releases it and marks the payee
        await n.send(n.ev(4, "ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))
        _, b = await n.send(n.ev(5, "SALARY_CREDIT", customer=CUST, account_id="A-1",
                                 amount=1, source="ACME"))
        assert b["balance_after"] == 80001
        # repeated verdict: nothing more
        await n.send(n.ev(6, "ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))
        _, b = await n.send(n.transfer(7, 60000, minute=7))
        assert b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        assert b["balance_after"] == 80001
        _, b = await n.send(n.transfer(8, 10, minute=8))
        assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == []
        # money in still lands on a frozen account
        _, b = await n.send(n.ev(9, "REMITTANCE_IN", customer=CUST, account_id="A-1",
                                 amount=99, source_country="AE"))
        assert b["decision"] == "APPROVE" and b["balance_after"] == 80100


async def test_confirmed_fraud_payee_and_internal(client):
    async with client:
        n = Night(client, ruleset(FRAUD_PAYEE))
        await n.send(n.start())
        _, b = await n.send(n.transfer(2, 100, payee="A-2", rail="INTERNAL"))
        assert b["decision"] == "APPROVE" and b["facts"] == {"counterparty.confirmed_fraud": False}
        # INTERNAL credit landed on A-2 (5000 + 100)
        _, b = await n.send(n.transfer(3, 5100, acct="A-2", cust=CUST2, payee="X-1"))
        assert b["decision"] == "APPROVE" and b["balance_after"] == 0
        await n.send(n.ev(4, "ANALYST_VERDICT", ref_seq=3, verdict="FRAUD"))
        _, b = await n.send(n.transfer(5, 10, payee="X-1"))
        assert b["decision"] == "DECLINE" and b["facts"] == {"counterparty.confirmed_fraud": True}


async def test_missing_fact_under_not(client):
    async with client:
        n = Night(client, ruleset(NOT_MISSING))
        await n.send(n.start())
        # merchant.country missing on a TRANSFER: neq is false, the not makes it true
        _, b = await n.send(n.transfer(2, 100))
        assert b["decision"] == "HOLD" and b["reason_codes"] == ["NONE"]
        assert "facts" in b and b["facts"] == {}


async def test_validation(client):
    async with client:
        n = Night(client, ruleset())
        r = await client.post("/decide", content=b"{bad")
        assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
        r = await client.post("/decide", content=b"[1]")
        assert r.json() == {"error": "MALFORMED_JSON"}
        assert await n.send(n.transfer(2, 100)) == (400, {"error": "UNKNOWN_SESSION"})
        await n.send(n.start())
        assert await n.send(n.ev(2, "NOPE")) == (400, {"error": "UNKNOWN_TYPE"})
        assert await n.send(n.transfer(2, 0)) == (400, {"error": "INVALID_FIELD"})
        assert await n.send(n.transfer(2, 10.5)) == (400, {"error": "INVALID_FIELD"})
        assert await n.send(n.transfer(2, True)) == (400, {"error": "INVALID_FIELD"})
        assert await n.send(n.transfer(2, 100, rail="SWIFT")) == (400, {"error": "INVALID_FIELD"})
        assert await n.send(n.transfer(2, 100, acct="A-404")) == (400, {"error": "UNKNOWN_ACCOUNT"})
        assert await n.send(n.transfer(2, 100, payee="A-404", rail="INTERNAL")) == \
            (400, {"error": "UNKNOWN_ACCOUNT"})
        e = n.transfer(2, 100)
        del e["device_id"]
        assert await n.send(e) == (400, {"error": "MISSING_FIELD"})
        e = n.transfer(2, 100)
        e["memo"] = None   # memo may be null
        e["extra_field"] = {"ignored": True}
        st, b = await n.send(e)
        assert st == 200 and b["decision"] == "APPROVE"
        e = n.transfer(3, 100)
        e["ts"] = "2026-12-10 22:03:00"
        assert await n.send(e) == (400, {"error": "INVALID_FIELD"})
