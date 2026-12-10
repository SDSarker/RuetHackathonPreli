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


async def test_many_lost_seqs_do_not_add_up_their_gap_waits():
    import asyncio, time
    async with _client() as c:
        assert (await c.post("/decide", json=_start("RV-GAP", _rs()))).status_code == 200
        login = lambda q: {"session_id": "RV-GAP", "seq": q, "type": "LOGIN", "ts": ts(60 * q),
                           "received_at": ts(60 * q), "customer": CUST, "device_id": "D-1",
                           "geo": "Dhaka", "success": True}
        t0 = time.monotonic()

        async def send(q):
            r = await c.post("/decide", json=login(q))
            return q, r.status_code, time.monotonic() - t0

        res = await asyncio.gather(*(send(q) for q in (3, 5, 7, 9, 11, 13)))
        assert all(st == 200 for _, st, _ in res)
        assert max(t for _, _, t in res) < 7.5, res      # was ~9 s: 1.5 s per gap, now capped
        # a late copy of a given-up seq is stale
        assert (await c.post("/decide", json=login(4))).status_code == 409


async def test_nan_and_infinity_are_malformed_json():
    async with _client() as c:
        for lit in ("NaN", "Infinity", "-Infinity"):
            raw = '{"session_id":"RV-NAN","seq":1,"type":"SESSION_END","ts":"2026-12-10T22:00:00+06:00",' \
                  '"received_at":"2026-12-10T22:00:00+06:00","ignored":' + lit + '}'
            r = await c.post("/decide", content=raw, headers={"content-type": "application/json"})
            assert r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"}


def test_llm_feature_counting_current_needs_the_text_to_say_so():
    rule = {"when": {"fact": "f.card_max_120m", "op": "gte", "value": 10000}, "decision": "DECLINE",
            "reason": "CARD_TESTING", "freeze": False, "stop": True}
    excl = ("If the largest card payment on the same card in the 120 minutes before this one, not counting "
            "this one, is 10000 Taka or more, decline it as card testing and don't check any further rules.")
    incl = excl.replace("not counting this one", "counting this one")
    assert not compiler._semantic_fix(excl, rule)["when"]["fact"].startswith("f.")
    assert compiler._semantic_fix(incl, rule)["when"]["fact"] == "f.card_max_120m"


def test_parser_key_account_vs_customer_and_counting_clause():
    acct = compiler._parse_fallback("If the account made 2 or more MFS cash-outs in the 60 minutes before this "
                                    "one, decline it as mule activity and don't check any further rules.")
    cust = compiler._parse_fallback("If the customer made 2 or more MFS cash-outs in the 60 minutes before this "
                                    "one, decline it as mule activity and don't check any further rules.")
    assert acct["when"]["fact"] != "f.cash_count_60m" and cust["when"]["fact"] == "f.cash_count_60m"
    from tests.load import RICH
    for rid, _, text, want in RICH:
        assert compiler._parse_fallback(text)["when"] == want["when"], rid


async def test_compile_budget_holds_when_llm_uses_it_all(monkeypatch):
    import asyncio, time
    from tests.load import RICH
    monkeypatch.setenv("GEMINI_API_KEY", "x")

    async def slow(text, timeout):
        await asyncio.sleep(timeout)
        raise TimeoutError("llm too slow")

    monkeypatch.setattr(compiler, "_llm_compile", slow)
    text = next(t for rid, _, t, _ in RICH if rid == "R-OBS-B")      # the slowest rule to parse
    t0 = time.monotonic()
    rule = await compiler._compile_uncached(text, time.monotonic() + compiler.BUDGET_S)
    assert rule is not None and time.monotonic() - t0 < compiler.BUDGET_S + 0.3


def test_semantic_guard_leaves_unrecognised_inclusion_wording_alone():
    rule = {"when": {"fact": "f.out_sum_30m_inc", "op": "gte", "value": 10000}, "decision": "DECLINE",
            "reason": "MULE_ACTIVITY", "freeze": False, "stop": True}
    text = ("If the total of the outgoing payments (transfers, MFS cash-outs, card payments or bill payments) "
            "from the same account in the 30 minutes before this payment, with this payment added to that sum, "
            "is at least 10000 Taka, decline it as mule activity and don't check any further rules.")
    assert compiler._semantic_fix(text, rule) == rule
    # mixed inclusion/exclusion: the guard does not guess
    mixed = text + ' Also "not counting this one" in a memo.'
    assert compiler._semantic_fix(mixed, rule) == rule


def test_parser_not_scope_and_specific_fields():
    P = compiler._parse_fallback
    r = P('If it is not the case that the merchant\'s country is one of these: "BD", and the card was used '
          'online, hold it for the analysts as card testing and keep checking the rest.')
    assert r["when"] == {"all": [{"not": {"fact": "event.merchant.country", "op": "in", "value": ["BD"]}},
                                 {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"}]}
    r = P("If it is not the case that both the amount is more than 100 and the rail is RTGS, decline it as "
          "mule activity and keep checking the rest.")
    assert "not" in r["when"] and "all" in r["when"]["not"]
    tail = ", hold it for the analysts as an account takeover and keep checking the rest."
    assert P("If the old device identifier is missing or null" + tail)["when"]["fact"] == "event.old_device_id"
    assert P("If the new device identifier is missing or null" + tail)["when"]["fact"] == "event.new_device_id"
    assert P("If the saved payee's account is missing or null" + tail)["when"]["fact"] == "event.beneficiary.account_id"
    assert P('If the bank of the beneficiary is "X"' + tail)["when"]["fact"] == "event.beneficiary.bank"
    r = P("If the same card had 2 or more failed logins in the 30 minutes before this one" + tail)
    assert not r["when"]["fact"].startswith("f.")


async def test_changed_documented_field_on_other_type_is_a_mismatch():
    # a LOGIN's amount is read by f.cust_amt_60m, so changing it is a different payload
    async with _client() as c:
        assert (await c.post("/decide", json=_start("RV-AMT", _rs()))).status_code == 200
        login = {"session_id": "RV-AMT", "seq": 2, "type": "LOGIN", "ts": ts(60), "received_at": ts(60),
                 "customer": CUST, "device_id": "D-1", "geo": "Dhaka", "success": True, "amount": 100}
        assert (await c.post("/decide", json=login)).status_code == 200
        assert (await c.post("/decide", json=dict(login, amount=200))).status_code == 409
        assert (await c.post("/decide", json=dict(login, unknown_extra=1))).status_code == 200


def test_malformed_llm_rules_are_rejected():
    import pytest
    base = {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False, "stop": True}
    bad = [{"fact": "event.amount", "op": "gte", "value": "10000"},
           {"fact": "event.memo", "op": "contains_any", "value": "invest"},
           {"fact": "event.rail", "op": "in", "value": "NPSB"},
           {"all": [], "fact": "event.amount", "op": "gt", "value": 1}]
    for when in bad:
        with pytest.raises(compiler.CompileError):
            compiler._check_rule(dict(base, when=when))
    # a deliberate type mismatch on eq stays valid
    compiler._check_rule(dict(base, when={"fact": "event.amount", "op": "eq", "value": "7000"}))
