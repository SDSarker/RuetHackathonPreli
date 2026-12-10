"""Load test: many synthetic nights at once, delivered the way the grader does.

  python -m tests.load                                  # in-process, 12 nights
  python -m tests.load --url http://127.0.0.1:8000 --nights 4
  python -m tests.load --url https://<deployed> --nights 4 --cold
  python -m tests.load --slow-compile 6.5               # timeout scenario (in-process)
  python -m tests.load --soak 5                         # 5 minutes of rounds, watch memory/latency
  python -m tests.load --compile 8                      # 8 nights with NEW rule texts (calls the LLM)
  python -m tests.load --report out.json                # also write a JSON report

Every night: failed logins, a SIM swap, a password reset, a device change, a beneficiary
add, a mid-night RULES_UPDATE (Night 0's R-2 plus extra rules that read ~50 facts and
features), a rush of 30 money-out events on 4 accounts (INTERNAL transfers, small card
payments, holds, freezes, hold capacity), analyst verdicts, out-of-order waves (<= 100 ms
stagger) and duplicates. Account ids repeat across nights on purpose (isolation).

Delivery faults per night: two consecutive seqs lost in the rush, sometimes the
RULES_UPDATE lost, the event just before SESSION_END lost, an invalid copy before a valid
one (400), an invalid event never resent (its slot must be given up), late copies of lost
events (409 STALE_SEQ, one sent twice), a verdict naming a lost seq, a changed payload (409).

Checks:
  * reference: every answer equals a calm in-process replay of the same night
    (ordering, concurrency, idempotency, isolation; duplicates repeat the first answer)
  * ledger: an independent re-computation of the bank's money from the answers
    (Problem Statement §10): balances, frozen/insufficient-funds steps, holds, verdicts,
    INTERNAL credits, hold capacity per Dhaka hour, freezes
  * latency: every answer within 8 s
"""
import argparse
import asyncio
import json
import os
import random
import shutil
import statistics
import sys
import tempfile
import time
import tracemalloc
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
NIGHT0 = ROOT / "BYTECITY_AIHackathon_RUET_CSEFEST_2K27/problem_set/Night_Watch_Night_0.json"
DHAKA = timezone(timedelta(hours=6))
T0 = datetime(2026, 12, 10, 22, 30, tzinfo=DHAKA)
GRADED = ["decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"]
TIMEOUT_S, WARN_S, LATE_AFTER_S = 8.0, 6.0, 4.5
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}

# keep the repo's rule cache untouched when this module is imported before the service
if "backend.compiler" not in sys.modules:
    _tmp_cache = Path(tempfile.mkdtemp()) / "rule_cache.json"
    shutil.copy(ROOT / "backend/rule_cache.json", _tmp_cache)
    os.environ["NW_CACHE_FILE"] = str(_tmp_cache)


def ts(sec):
    return (T0 + timedelta(seconds=sec)).isoformat()


# ----------------------------------------------------------------- extra rules
# Texts follow Rule Language §1.7; the compiled form is written by hand. In-process they
# are put straight into the compiler cache (no LLM). Against a URL they are only sent
# with --rich, and the server must compile them itself (a live compile check).
BIG = 999999999


def _leaf(f, op, v):
    return {"fact": f, "op": op, "value": v}


RICH = [
    ("R-CF-01", 5,
     "If it's a transfer to a payee the bank's analysts have confirmed as a fraudster, decline it as "
     "mule activity, freeze the account, and don't check any further rules.",
     {"when": _leaf("counterparty.confirmed_fraud", "eq", True),
      "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True, "stop": True}),
    ("R-CT-01", 30,
     "Decline it as card testing and freeze the account when both of these hold: the same card made "
     "at least 2 card payments of 100 Taka or less in the 10 minutes before this one, and the amount "
     "is 5000 Taka or more. Once that matches, don't check any further rules.",
     {"when": {"all": [_leaf("f.small_card_10m", "gte", 2), _leaf("event.amount", "gte", 5000)]},
      "decision": "DECLINE", "reason": "CARD_TESTING", "freeze": True, "stop": True}),
    ("R-CT-02", 40,
     "If the same card was used for 3 or more card payments in the 5 minutes before this one, hold it "
     "for the analysts as card testing, and keep checking the rest.",
     {"when": _leaf("f.card_cnt_5m", "gte", 3),
      "decision": "HOLD", "reason": "CARD_TESTING", "freeze": False, "stop": False}),
    ("R-MULE-01", 50,
     "Hold it for the analysts as mule activity when two things are true: at least 2 different "
     "accounts sent transfers to this payee account in the 15 minutes before this event, counting "
     "this one, and it's a transfer to a payee the customer has never paid before. Keep checking the rest.",
     {"when": {"all": [_leaf("f.senders_15m", "gte", 2), _leaf("counterparty.is_new", "eq", True)]},
      "decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}),
    ("R-MULE-02", 60,
     "If the account's MFS cash-outs in the 90 minutes before this event, counting this one, went "
     "through 3 or more different agents, decline it as mule activity and keep checking the rest.",
     {"when": _leaf("f.agents_90m", "gte", 3),
      "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}),
    ("R-SE-01", 70,
     "If both the memo contains any of these, ignoring case: \"invest\", \"ভাড়া\" and the customer is "
     "aged 60 or more, hold it for the analysts as a social engineering scam, and keep checking the rest.",
     {"when": {"all": [_leaf("event.memo", "contains_any", ["invest", "ভাড়া"]),
                       _leaf("event.customer.age_band", "eq", "60+")]},
      "decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False, "stop": False}),
    ("R-DR-01", 80,
     "If both the customer was last active 300 or more days before tonight and the account's outgoing "
     "payments (transfers, MFS cash-outs, card payments or bill payments) in the 30 minutes before this "
     "event, counting this one, add up to 30000 Taka or more, decline it as a dormant reactivation and "
     "keep checking the rest.",
     {"when": {"all": [_leaf("event.customer.last_active_days", "gte", 300),
                       _leaf("f.out_sum_30m_inc", "gte", 30000)]},
      "decision": "DECLINE", "reason": "DORMANT_REACTIVATION", "freeze": False, "stop": False}),
]

_OUT4 = "outgoing payments (transfers, MFS cash-outs, card payments or bill payments)"
_N = f"more than {BIG}"
OBSERVE = {  # rules that read many facts but (almost) never match: they exercise `facts`
    "R-OBS-A": [
        *[(f"the account's {_OUT4} in the {n} minutes before this one add up to {_N} Taka",
           f"f.out_sum_{n}m") for n in (15, 30, 60, 90)],
        *[(f"the account made {_N} {_OUT4} in the {n} minutes before this one",
           f"f.out_count_{n}m") for n in (15, 20, 25, 30)],
        (f"the account made {_N} {_OUT4} in the 60 minutes before this one", "f.out_cnt_60m"),
        (f"the account's transfers to payees the customer had never paid before, in the 90 minutes "
         f"before this one, add up to {_N} Taka", "f.out_new_sum_90m"),
        (f"the largest transfer from the account in the 60 minutes before this one is {_N} Taka",
         "f.tr_max_60m"),
        (f"{_N} minutes have passed since the account's latest earlier outgoing payment (a transfer, "
         f"MFS cash-out, card payment or bill payment)", "f.mins_since_out"),
        ("the memo of the account's latest earlier transfer is \"ZZ-never\"", "f.last_memo", "eq", "ZZ-never"),
        ("the memo of the account's latest earlier transfer or MFS cash-out is \"ZZ-never\"",
         "f.last_out_memo", "eq", "ZZ-never"),
    ],
    "R-OBS-B": [
        *[(f"the same card made {_N} card payments in the {n} minutes before this one", k)
          for n, k in ((30, "f.card_30m"), (10, "f.card_count_10m"), (15, "f.card_txn_15m"))],
        (f"the largest card payment on the same card in the 30 minutes before this one is {_N} Taka",
         "f.card_max_30m"),
        (f"the largest card payment on the same card in the 120 minutes before this event, counting "
         f"this one, is {_N} Taka", "f.card_max_120m"),
        (f"the account made {_N} MFS cash-outs in the 10 minutes before this one", "f.cashouts_10m"),
        (f"the customer made {_N} MFS cash-outs in the 60 minutes before this one", "f.cash_count_60m"),
        (f"the largest MFS cash-out from the account in the 45 minutes before this one is {_N} Taka",
         "f.cash_max_45m"),
        (f"the account paid {_N} bills in the 20 minutes before this one", "f.bills_20m"),
        (f"{_N} different accounts sent transfers to this payee account in the 60 minutes before this "
         f"one, not counting this one", "f.payers_60m"),
        (f"{_N} different accounts sent transfers to this payee account in the 30 minutes before this "
         f"event, counting this one", "f.cp_senders_30m"),
        (f"{_N} different accounts sent transfers to this payee account in the 60 minutes before this "
         f"event, counting this one", "f.senders_to_cp_60m"),
        (f"the customer first paid this payee {_N} days ago", "counterparty.first_seen_days"),
        (f"{_N} minutes have passed since the customer last added this payee as a beneficiary",
         "counterparty.mins_since_beneficiary_add"),
        ("whether this is a transfer to a payee the customer has never paid before equals the number 1",
         "counterparty.is_new", "eq", 1),
    ],
    "R-OBS-C": [
        (f"the customer failed to log in {_N} times in the 25 minutes before this one", "f.failed_25m"),
        *[(f"the customer failed to log in {_N} times in the {n} minutes before this one",
           f"f.failed_logins_{n}m") for n in (20, 30, 60)],
        (f"{_N} minutes have passed since the customer's latest successful login", "f.mins_since_login"),
        (f"{_N} minutes have passed since the customer's latest failed login", "f.mins_since_fail"),
        (f"{_N} minutes have passed since the customer's latest device change", "f.mins_since_device_change"),
        (f"{_N} minutes have passed since the customer's latest password reset", "f.mins_since_reset"),
        (f"the customer logged in from {_N} different devices in the 60 minutes before this one",
         "f.devices_60m"),
        (f"{_N} different customers used this device for logins or transfers in the 60 minutes before "
         f"this one", "f.dev_people_60m"),
        (f"this device made {_N} transfers or MFS cash-outs of 10000 Taka or more in the 60 minutes "
         f"before this one", "f.dev_big_60m"),
        (f"this device had {_N} failed logins in the 30 minutes before this one", "f.dev_fail_30m"),
        (f"the customer's transfers and logins in the 60 minutes before this one add up to {_N} Taka",
         "f.cust_amt_60m"),
        ("the new device of the customer's latest device change is \"ZZ-never\"", "f.new_device", "eq", "ZZ-never"),
        ("the method of the customer's latest password reset is \"ZZ-never\"",
         "f.last_reset_method", "eq", "ZZ-never"),
        (f"the amount is {_N} percent of the customer's average monthly outgoing amount",
         "txn.amount_pct_of_monthly_avg"),
        ("what the customer could still spend from the account just before this event is less than -1 Taka",
         "account.balance", "lt", -1),
        ("the hour a clock in Dhaka showed when this happened is more than 23", "txn.hour", "gt", 23),
        ("whether this was made in the customer's usual city is equal to the string \"yes\"",
         "txn.geo_is_home", "eq", "yes"),
    ],
}
for _i, (_rid, _items) in enumerate(OBSERVE.items()):
    _leaves = [_leaf(it[1], it[2], it[3]) if len(it) == 4 else _leaf(it[1], "gt", BIG) for it in _items]
    RICH.append((_rid, 90 + _i,
                 "Approve it with no fraud reason and keep checking the rest when any one of these is "
                 "true: " + "; ".join(it[0] for it in _items) + ".",
                 {"when": {"any": _leaves}, "decision": "APPROVE", "reason": "NONE",
                  "freeze": False, "stop": False}))


def install_rich_rules():
    """Put the extra rules into the in-process compiler cache (memory only)."""
    from backend import compiler
    for _, _, text, compiled in RICH:
        compiler._cache[text] = compiled


def parser_agreement():
    """Informational: does the deterministic parser (backend/nlparse) read the extra texts right?"""
    try:
        from backend.nlparse.parser import parse_rule
        from backend.nlparse.validate import canon, normalize
    except ImportError:
        return None
    bad = []
    for rid, _, text, compiled in RICH:
        try:
            got = normalize(parse_rule(text))
        except Exception:
            got = None
        if got is None or canon(got) != canon(normalize(compiled)):
            bad.append(rid)
    return bad


def rulesets(rich):
    night = json.loads(NIGHT0.read_text(encoding="utf8"))
    evs = {d["event"]["type"]: d["event"] for d in night["deliveries"]}
    r1 = evs["SESSION_START"]["config"]["rules"]
    r2 = json.loads(json.dumps(evs["RULES_UPDATE"]["rules"]))
    if rich:
        r2["version"] = "R-2-RICH"
        r2["rules"] += [{"id": rid, "priority": p, "enabled": True, "text": t} for rid, p, t, _ in RICH]
        r2["rules"].append({"id": "R-OFF-01", "priority": 1, "enabled": False,
                            "text": "If the amount is 1 Taka or more, decline it with no fraud reason "
                                    "and don't check any further rules."})
    return r1, r2


# ----------------------------------------------------------------- synthetic night
def customer(c, rng):
    return {"id": c, "segment": rng.choice(["SALARIED", "STUDENT", "ELDERLY", "BUSINESS"]),
            "age_band": rng.choice(["18-25", "26-35", "46-59", "60+"]),
            "account_age_days": rng.randint(30, 3000), "last_active_days": rng.choice([0, 3, 40, 365]),
            "avg_monthly_out": rng.choice([0, 15000, 30000, 80000]), "home_geo": "Rajshahi"}


def build_night(rng, r1, r2):
    ev, clock = [], [0]
    custs = {f"C-{i}": customer(f"C-{i}", rng) for i in range(1, 5)}
    accts = [f"A-{i}" for i in range(1, 5)]

    def add(typ, step=20, **fields):
        clock[0] += step
        ev.append({"session_id": None, "seq": len(ev) + 1, "type": typ, "ts": ts(clock[0]),
                   "received_at": ts(clock[0] + rng.randint(0, 5)), **fields})
        return len(ev)

    def money_out(a, kind=None):
        c = "C-" + a[2:]
        amt = rng.randint(1000, 20000)
        kind = kind or rng.choice(["TRANSFER", "TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"])
        base = {"customer": custs[c], "account_id": a, "amount": amt}
        if kind == "TRANSFER":
            internal = rng.random() < 0.3
            to = rng.choice([x for x in accts if x != a]) if internal else f"X-{rng.randint(1, 3)}"
            return add(kind, 5, **base, rail="INTERNAL" if internal else rng.choice(["NPSB", "BEFTN", "RTGS"]),
                       device_id=rng.choice([f"D-{c}", "D-shared"]), geo=rng.choice(["Dhaka", "Rajshahi"]),
                       counterparty={"account_id": to, "bank": "Byte City Bank" if internal else "Eastern Bank",
                                     "name": "Payee", "first_seen": rng.choice([None, "2026-01-15"])},
                       memo=rng.choice([None, "rent", "Invest bonus", "ভাড়া"]))
        if kind == "MFS_CASHOUT":
            return add(kind, 5, **base, agent_id=f"AG-{rng.randint(1, 4)}", geo="Dhaka",
                       memo=rng.choice([None, "cash"]))
        if kind == "CARD_TXN":
            if rng.random() < 0.35:
                base["amount"] = rng.randint(50, 100)
            return add(kind, 5, **base, card_id=f"K-{c}", entry_mode=rng.choice(["ONLINE", "POS"]),
                       merchant={"id": "M-1", "category": "GROCERY", "country": "BD"})
        return add(kind, 5, **base, biller_category="ELECTRICITY")

    add("SESSION_START", 0, config={
        "night_start": ts(0), "night_end": ts(5 * 3600), "hold_capacity_per_hour": rng.choice([1, 2, 3]),
        "gap_timeout_ms": 1500, "rules": r1,
        "accounts": [{"account_id": a, "customer_id": "C-" + a[2:], "balance": rng.randint(20000, 60000)}
                     for a in accts]})
    pre = [add("LOGIN", 60, customer=custs["C-1"], device_id="D-x", geo="Dhaka", success=False),
           add("LOGIN", customer=custs["C-1"], device_id="D-x", geo="Dhaka", success=False),
           add("LOGIN", customer=custs["C-2"], device_id="D-shared", geo="Rajshahi", success=True),
           add("SIM_SWAP", customer=custs["C-1"]),
           add("PASSWORD_RESET", customer=custs["C-2"], device_id="D-shared", method="CALL_CENTER"),
           add("DEVICE_CHANGE", customer=custs["C-3"], old_device_id="D-old", new_device_id="D-C-3"),
           add("BENEFICIARY_ADD", customer=custs["C-3"],
               beneficiary={"account_id": "X-1", "bank": "Eastern Bank", "name": "Payee"})]
    rules_seq = add("RULES_UPDATE", rules=r2)
    pre += [rules_seq,
            add("SALARY_CREDIT", customer=custs["C-2"], account_id="A-2", amount=25000, source="ACME"),
            add("LOGIN", customer=custs["C-4"], device_id="D-shared", geo="Dhaka", success=False)]
    rush = []
    for i in range(30):
        a = "A-1" if i % 3 == 0 else rng.choice(accts)
        rush.append(money_out(a, "CARD_TXN" if i % 7 == 0 else None))
    i = rng.randrange(0, len(rush) - 3)
    lost = [rush[i], rush[i + 1]]                                   # two in a row
    refs = rng.sample([s for s in rush if s not in lost], 3) + [lost[0]]
    post = [add("ANALYST_VERDICT", 60, ref_seq=s, verdict=rng.choice(["FRAUD", "LEGIT"])) for s in refs]
    post += [add("REMITTANCE_IN", customer=custs["C-4"], account_id="A-4", amount=10000, source_country="AE")]
    tail = [money_out(rng.choice(accts), "TRANSFER" if k < 3 else None) for k in range(7)]
    post += tail
    end = [add("SESSION_END")]
    invalid_resent, invalid_never = rng.sample(tail[:-1], 2)
    lost.append(tail[-1])                                           # just before SESSION_END
    if rng.random() < 0.5:
        lost.append(rules_seq)                                      # the RULES_UPDATE is lost
    return ev, [pre, rush, post, end], {"lost": lost, "invalid_resent": invalid_resent,
                                         "invalid_never": invalid_never}


class Night:
    def __init__(self, idx, rng, r1, r2):
        self.idx, self.rng = idx, rng
        self.events, self.chunks, meta = build_night(rng, r1, r2)
        self.lost = meta["lost"]
        self.invalid_resent = meta["invalid_resent"]
        self.invalid_never = meta["invalid_never"]
        self.sid = f"LT-{idx}-{uuid.uuid4().hex[:6]}"
        self.records = []           # (seq, expect, status, body, secs)

    @property
    def never_processed(self):
        return set(self.lost) | {self.invalid_never}

    def ev(self, seq, sid=None, **override):
        e = json.loads(json.dumps(self.events[seq - 1]))
        e["session_id"] = sid or self.sid
        e.update(override)
        return e


async def post(client, ev, delay=0.0):
    await asyncio.sleep(delay)
    t = time.perf_counter()
    try:
        r = await client.post("/decide", json=ev, timeout=TIMEOUT_S + 2)
        status, body = r.status_code, (r.json() if r.content else {})
    except Exception as e:
        status, body = 0, {"error": type(e).__name__}
    return status, body, time.perf_counter() - t


async def run_night(client, n: Night):
    async def send(seq, expect=None, delay=0.0, **override):
        st, body, dt = await post(client, n.ev(seq, **override), delay)
        n.records.append((seq, expect, st, body, dt))

    await send(1)                                                   # SESSION_START alone
    for chunk in n.chunks[:-1]:
        jobs = []
        for seq in chunk:
            if seq in n.lost:
                continue
            d = n.rng.uniform(0, 0.1)
            if seq in (n.invalid_resent, n.invalid_never):
                jobs.append(send(seq, (400, "INVALID_FIELD"), 0.0, amount=-5))
                if seq == n.invalid_never:
                    continue
                d = max(d, 0.03)
            jobs.append(send(seq, None, d))
            if n.rng.random() < 0.15:                               # duplicate delivery
                jobs.append(send(seq, None, n.rng.uniform(0, 0.1)))
        n.rng.shuffle(jobs)
        await asyncio.gather(*jobs)
    await send(n.chunks[-1][0])                                     # SESSION_END (after a gap)
    await asyncio.sleep(LATE_AFTER_S)                               # late copies of lost events
    late = [send(s, (409, "STALE_SEQ")) for s in n.lost] + [send(n.lost[0], (409, "STALE_SEQ"))]
    await asyncio.gather(*late)
    await send(n.invalid_resent, (409, "PAYLOAD_MISMATCH"),
               amount=n.events[n.invalid_resent - 1]["amount"] + 1)


async def reference(client, n: Night):
    """Calm replay: one event at a time, in seq order, without the never-processed seqs."""
    sid, ref = "REF-" + n.sid, {}
    for e in n.events:
        if e["seq"] in n.never_processed:
            continue
        st, body, _ = await post(client, n.ev(e["seq"], sid=sid))
        ref[e["seq"]] = (st, body)
    return ref


# ----------------------------------------------------------------- checks
def check_reference(n: Night, ref):
    errs = []
    for seq, expect, st, body, dt in n.records:
        tag = f"night {n.idx} seq {seq} {n.events[seq - 1]['type']}"
        if dt > TIMEOUT_S or st == 0:
            errs.append(f"{tag}: TIMEOUT/ERROR after {dt:.2f}s ({body})")
            continue
        if expect:
            if (st, body.get("error")) != expect:
                errs.append(f"{tag}: got {st} {body} expected {expect}")
            continue
        if seq not in ref:
            errs.append(f"{tag}: answered {st} but this seq should never have been processed")
            continue
        rst, rbody = ref[seq]
        if st != rst:
            errs.append(f"{tag}: status {st} != reference {rst}")
            continue
        for f in GRADED:
            if body.get(f) != rbody.get(f):
                errs.append(f"{tag}: {f} {body.get(f)!r} != reference {rbody.get(f)!r}")
    return errs


def check_ledger(n: Night):
    """Re-compute the money from the answers alone (Problem Statement §10), without the engine."""
    errs = []
    cfg = n.events[0]["config"]
    avail = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
    cap = cfg["hold_capacity_per_hour"]
    frozen, holds, per_hour = set(), {}, {}
    first = {}
    for seq, expect, st, body, _ in n.records:
        if expect is None and st == 200 and seq not in first:
            first[seq] = body
    for seq in sorted(first):
        e, b = n.events[seq - 1], first[seq]
        typ = e["type"]
        tag = f"night {n.idx} seq {seq} {typ}"
        if typ in MONEY_IN:
            avail[e["account_id"]] += e["amount"]
            if b.get("decision") != "APPROVE" or b.get("reason_codes") != ["NONE"]:
                errs.append(f"{tag}: money in must be APPROVE/NONE, got {b.get('decision')} {b.get('reason_codes')}")
        elif typ in MONEY_OUT:
            a, amt, d, rc = e["account_id"], e["amount"], b.get("decision"), b.get("reason_codes")
            if a in frozen:
                if (d, rc, b.get("matched_rules")) != ("DECLINE", ["ACCOUNT_FROZEN"], []):
                    errs.append(f"{tag}: account is frozen, expected DECLINE/ACCOUNT_FROZEN, got {d} {rc}")
            elif amt > avail[a]:
                if (d, rc, b.get("matched_rules")) != ("DECLINE", ["INSUFFICIENT_FUNDS"], []):
                    errs.append(f"{tag}: {amt} > available {avail[a]}, expected INSUFFICIENT_FUNDS, got {d} {rc}")
            elif rc in (["ACCOUNT_FROZEN"], ["INSUFFICIENT_FUNDS"]):
                errs.append(f"{tag}: {rc} but account not frozen and {amt} <= available {avail[a]}")
            hour = datetime.fromisoformat(e["ts"]).astimezone(DHAKA).strftime("%Y-%m-%d %H")
            if rc == ["HOLD_CAPACITY_EXCEEDED"] and (d != "APPROVE" or per_hour.get(hour, 0) < cap):
                errs.append(f"{tag}: HOLD_CAPACITY_EXCEEDED with {per_hour.get(hour, 0)}/{cap} holds used")
            to = e["counterparty"]["account_id"] if typ == "TRANSFER" and e["rail"] == "INTERNAL" else None
            if d == "APPROVE":
                avail[a] -= amt
                if to:
                    avail[to] += amt
            elif d == "HOLD":
                avail[a] -= amt
                holds[seq] = (a, amt, to)
                per_hour[hour] = per_hour.get(hour, 0) + 1
                if per_hour[hour] > cap:
                    errs.append(f"{tag}: {per_hour[hour]} holds in hour {hour}, capacity {cap}")
            freeze = [x for x in b.get("actions", []) if x.get("type") == "FREEZE"]
            if freeze:
                if d != "DECLINE" or freeze != [{"type": "FREEZE", "account_id": a}]:
                    errs.append(f"{tag}: bad freeze action {b.get('actions')} with {d}")
                frozen.add(a)
        elif typ == "ANALYST_VERDICT" and e["ref_seq"] in holds:
            a, amt, to = holds.pop(e["ref_seq"])
            if e["verdict"] == "FRAUD":
                avail[a] += amt
            elif to:
                avail[to] += amt
        if typ in MONEY_IN | MONEY_OUT:
            ba = b.get("balance_after")
            if ba != avail[e["account_id"]]:
                errs.append(f"{tag}: balance_after {ba} != recomputed {avail[e['account_id']]}")
            if isinstance(ba, int) and ba < 0:
                errs.append(f"{tag}: negative balance_after {ba}")
    return errs


# ----------------------------------------------------------------- scenarios
async def slow_compile_scenario(delay_s):
    """A seq before a RULES_UPDATE is lost and compiling is slow: do answers still come in 8 s?"""
    import backend.session as session
    from backend.main import app
    orig = session.compile_ruleset

    async def slow(rs, **kw):
        await asyncio.sleep(delay_s)
        return await orig(rs, **kw)

    r1, r2 = rulesets(False)
    rng = random.Random(5)
    n = Night(999, rng, r1, r2)
    sid = "SLOW-" + n.sid
    rules_seq = n.chunks[0][7]
    session.compile_ruleset = slow
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            st, _, dt0 = await post(c, n.ev(1, sid=sid))
            seqs = [s for s in range(2, rules_seq + 4) if s != rules_seq - 1]   # lose the seq before it
            res = await asyncio.gather(*(post(c, n.ev(s, sid=sid), rng.uniform(0, 0.1)) for s in seqs))
    finally:
        session.compile_ruleset = orig
    rows = [(1, "SESSION_START", st, dt0)] + [(s, n.events[s - 1]["type"], r[0], r[2]) for s, r in zip(seqs, res)]
    print(f"\nslow-compile scenario: compile takes {delay_s}s, seq {rules_seq - 1} (before the RULES_UPDATE) is lost")
    fails = 0
    for s, typ, st, dt in rows:
        bad = dt > TIMEOUT_S
        fails += bad
        print(f"  seq {s:>2} {typ:<15} {st}  {dt:5.2f}s {'TIMEOUT' if bad else ''}")
    return fails


async def compile_burst(client, k, rng, r1):
    """k nights at once whose rule texts are new, so the server must really compile them."""
    async def one(i):
        rs = json.loads(json.dumps(r1))
        for r in rs["rules"]:
            r["text"] = r["text"].replace("50000", str(rng.randint(40001, 59999)))
        sid = f"LTC-{i}-{uuid.uuid4().hex[:6]}"
        e = {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
             "config": {"night_start": ts(0), "night_end": ts(3600), "hold_capacity_per_hour": 1,
                        "gap_timeout_ms": 1500, "rules": rs,
                        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 1}]}}
        st, body, dt = await post(client, e)
        await post(client, {"session_id": sid, "seq": 2, "type": "SESSION_END", "ts": ts(60), "received_at": ts(60)})
        return st, body, dt
    res = await asyncio.gather(*(one(i) for i in range(k)))
    print(f"\ncompile burst: {k} SESSION_STARTs with new rule texts")
    for st, body, dt in res:
        print(f"  {st} {body.get('decision', body.get('error'))}  {dt:.2f}s {'SLOW' if dt > WARN_S else ''}")
    return sum(1 for st, _, dt in res if st != 200 or dt > TIMEOUT_S)


async def http_baseline(client, nights):
    out = {}
    for k in (30, nights * 25):
        async def one():
            t0 = time.perf_counter()
            await client.get("/health", timeout=30)
            return time.perf_counter() - t0
        lat = sorted(await asyncio.gather(*(one() for _ in range(k))))
        out[k] = {"p50": lat[k // 2], "max": lat[-1]}
        print(f"http baseline: {k} concurrent /health  p50 {lat[k // 2]:.3f}s  max {lat[-1]:.3f}s")
    return out


async def cold_start(url):
    t0 = time.perf_counter()
    async with httpx.AsyncClient(base_url=url) as c:
        r = await c.get("/health", timeout=90)
    dt = time.perf_counter() - t0
    print(f"first /health on a new connection: {r.status_code} in {dt:.2f}s "
          f"(a true cold start only happens after a restart or redeploy)")
    return dt


# ----------------------------------------------------------------- one round
def latency_stats(nights):
    lat = sorted(dt for n in nights for *_, dt in n.records)
    q = lambda p: lat[min(len(lat) - 1, int(p * len(lat)))]
    return {"requests": len(lat), "p50": q(.5), "p95": q(.95), "p99": q(.99), "max": lat[-1],
            "mean": statistics.mean(lat), "over_warn": sum(1 for x in lat if x > WARN_S)}


def coverage(nights):
    decisions, facts_seen = {}, {}
    for n in nights:
        for _, expect, st, body, _ in n.records:
            if expect or st != 200:
                continue
            k = body.get("decision") + "".join("/" + r for r in body.get("reason_codes", []) if r != "NONE")
            decisions[k] = decisions.get(k, 0) + 1
            for f, v in (body.get("facts") or {}).items():
                facts_seen.setdefault(f, set())
                if v not in (None, 0, False):
                    facts_seen[f].add(json.dumps(v, ensure_ascii=False))
    return decisions, {f: len(v) for f, v in facts_seen.items()}


async def run_load(nights=12, seed=1, url=None, rich=None, quiet=False):
    """One round. Returns a report dict; errors/ledger_errors are empty when everything passed."""
    from backend.main import app
    rich = (url is None) if rich is None else rich
    if rich and url is None:
        install_rich_rules()
    local = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ref")
    target = (httpx.AsyncClient(base_url=url, limits=httpx.Limits(max_connections=500,
                                                                  max_keepalive_connections=100))
              if url else local)
    rng = random.Random(seed)
    r1, r2 = rulesets(rich)
    ns = [Night(i, random.Random(rng.random()), r1, r2) for i in range(nights)]
    t = time.perf_counter()
    await asyncio.gather(*(run_night(target, n) for n in ns))
    load_s = time.perf_counter() - t
    if rich and url is None:
        install_rich_rules()            # the reference must read the same compiled rules
    refs = await asyncio.gather(*(reference(local, n) for n in ns))
    errors = [e for n, ref in zip(ns, refs) for e in check_reference(n, ref)]
    ledger = [e for n in ns for e in check_ledger(n)]
    decisions, facts = coverage(ns)
    rep = {"target": url or "in-process", "nights": nights, "seed": seed, "rich_rules": rich,
           "load_seconds": load_s, "latency": latency_stats(ns), "decisions": decisions,
           "facts_with_nontrivial_values": facts, "errors": errors, "ledger_errors": ledger}
    if not quiet:
        L = rep["latency"]
        print(f"load phase: {load_s:.1f}s   requests: {L['requests']}   p50 {L['p50']:.3f}s   "
              f"p95 {L['p95']:.3f}s   p99 {L['p99']:.3f}s   max {L['max']:.3f}s")
        if L["over_warn"]:
            print(f"WARNING: {L['over_warn']} requests slower than {WARN_S}s")
        print("decisions:", dict(sorted(decisions.items())))
        dead = sorted(f for f, k in facts.items() if k == 0)
        print(f"facts in answers: {len(facts)}   with non-zero/non-null values: {len(facts) - len(dead)}")
        print(f"reference mismatches: {len(errors)}   ledger errors: {len(ledger)}")
        for e in (errors + ledger)[:30]:
            print("  " + e)
        if len(errors) + len(ledger) > 30:
            print(f"  ... {len(errors) + len(ledger) - 30} more")
    await target.aclose()
    if target is not local:
        await local.aclose()
    return rep


# ----------------------------------------------------------------- CLI
async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", help="service base URL (default: in-process)")
    ap.add_argument("--nights", type=int, default=12)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--rich", action="store_true",
                    help="against a URL: also send the extra rules (the server compiles them for real)")
    ap.add_argument("--slow-compile", type=float, default=0, metavar="SECONDS",
                    help="run the timeout scenario with this compile delay (in-process)")
    ap.add_argument("--soak", type=float, default=0, metavar="MINUTES", help="repeat rounds for this long")
    ap.add_argument("--compile", type=int, default=0, help="nights with new rule texts (calls the LLM)")
    ap.add_argument("--cold", action="store_true", help="time the first /health on a new connection")
    ap.add_argument("--report", help="write a JSON report here")
    a = ap.parse_args()

    print(f"target: {a.url or 'in-process'}   nights: {a.nights}   seed: {a.seed}")
    report, failed = {}, 0
    if a.url and a.cold:
        report["first_health_s"] = await cold_start(a.url)
    if a.url:
        async with httpx.AsyncClient(base_url=a.url, limits=httpx.Limits(max_connections=500)) as c:
            r = await c.get("/health", timeout=90)
            print(f"health: {r.status_code} {r.text}")
            report["http_baseline"] = await http_baseline(c, a.nights)

    rich = a.rich or not a.url
    if rich:
        bad = parser_agreement()
        if bad is not None:
            print(f"deterministic parser vs hand-compiled extra rules: {len(RICH) - len(bad)}/{len(RICH)} agree"
                  + (f"; differs on {', '.join(bad)}" if bad else ""))
            report["parser_disagrees_on"] = bad

    if a.soak:
        from backend.main import SESSIONS
        tracemalloc.start()
        rounds, end = [], time.monotonic() + a.soak * 60
        while time.monotonic() < end:
            rep = await run_load(a.nights, a.seed + len(rounds), a.url, rich, quiet=True)
            mem = tracemalloc.get_traced_memory()[0] / 1e6
            rounds.append({"round": len(rounds) + 1, "p99": rep["latency"]["p99"], "max": rep["latency"]["max"],
                           "errors": len(rep["errors"]) + len(rep["ledger_errors"]),
                           "sessions_in_process": len(SESSIONS), "traced_mb": round(mem, 1)})
            r = rounds[-1]
            print(f"round {r['round']:>3}: errors {r['errors']}  p99 {r['p99']:.2f}s  max {r['max']:.2f}s  "
                  f"in-process sessions {r['sessions_in_process']}  memory {r['traced_mb']} MB")
            failed += r["errors"]
        report["soak"] = rounds
    else:
        rep = await run_load(a.nights, a.seed, a.url, rich)
        report["load"] = rep
        failed += len(rep["errors"]) + len(rep["ledger_errors"])

    if a.slow_compile:
        f = await slow_compile_scenario(a.slow_compile)
        report["slow_compile_timeouts"] = f
        failed += f
    if a.compile:
        async with httpx.AsyncClient(base_url=a.url) if a.url else _inproc() as c:
            f = await compile_burst(c, a.compile, random.Random(a.seed), rulesets(False)[0])
        report["compile_burst_failures"] = f
        failed += f

    if a.report:
        Path(a.report).write_text(json.dumps(report, indent=1, ensure_ascii=False, default=str), encoding="utf8")
        print(f"report written to {a.report}")
    print("\nRESULT:", "PASS" if not failed else f"FAIL ({failed})")
    return 1 if failed else 0


def _inproc():
    from backend.main import app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
