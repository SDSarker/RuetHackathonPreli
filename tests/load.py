"""Load test: many synthetic nights at once, delivered the way the grader does.

  python -m tests.load                          # in-process service
  python -m tests.load --url http://localhost:8000
  python -m tests.load --url https://<deployed>  --nights 20
  python -m tests.load --compile 8              # also: 8 nights with NEW rule texts (calls the LLM)

Each night uses the Night 0 rule texts (already in rule_cache.json, so no LLM calls)
and has: failed logins + SIM swap, a mid-night RULES_UPDATE, a rush of ~30 money-out
events on 4 accounts (INTERNAL transfers, holds, a freeze, hold capacity), analyst
verdicts, out-of-order waves (<=100 ms stagger), duplicates, one dropped seq with a
late copy (expects 409 STALE_SEQ), one invalid copy (expects 400) and one changed
payload (expects 409 PAYLOAD_MISMATCH). Account ids repeat across nights on purpose.

Checks: every answer equals a calm in-process replay of the same night (ordering,
concurrency, idempotency, isolation), duplicates repeat the first answer,
balance_after is never negative, and latency stays under 8 s.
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
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
NIGHT0 = ROOT / "BYTECITY_AIHackathon_RUET_CSEFEST_2K27/problem_set/Night_Watch_Night_0.json"
DHAKA = timezone(timedelta(hours=6))
T0 = datetime(2026, 12, 10, 22, 30, tzinfo=DHAKA)
GRADED = ["decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"]
TIMEOUT_S, WARN_S = 8.0, 6.0

# keep the repo's rule cache untouched: the service writes to a temp copy
_tmp_cache = Path(tempfile.mkdtemp()) / "rule_cache.json"
shutil.copy(ROOT / "backend/rule_cache.json", _tmp_cache)
os.environ["NW_CACHE_FILE"] = str(_tmp_cache)


def ts(sec):
    return (T0 + timedelta(seconds=sec)).isoformat()


def rulesets():
    night = json.loads(NIGHT0.read_text(encoding="utf8"))
    evs = {d["event"]["type"]: d["event"] for d in night["deliveries"]}
    return evs["SESSION_START"]["config"]["rules"], evs["RULES_UPDATE"]["rules"]


def customer(c, rng):
    return {"id": c, "segment": rng.choice(["SALARIED", "STUDENT", "ELDERLY", "BUSINESS"]),
            "age_band": rng.choice(["18-25", "26-35", "46-59", "60+"]),
            "account_age_days": rng.randint(30, 3000), "last_active_days": rng.randint(0, 400),
            "avg_monthly_out": rng.choice([0, 15000, 30000, 80000]), "home_geo": "Rajshahi"}


def build_night(rng, r1, r2):
    """Returns (events, chunks): chunks are lists of seqs delivered as one wave."""
    ev, clock = [], [0]
    custs = {f"C-{i}": customer(f"C-{i}", rng) for i in range(1, 5)}
    accts = [f"A-{i}" for i in range(1, 5)]

    def add(typ, step=20, **fields):
        clock[0] += step
        e = {"session_id": None, "seq": len(ev) + 1, "type": typ, "ts": ts(clock[0]),
             "received_at": ts(clock[0] + rng.randint(0, 5)), **fields}
        ev.append(e)
        return e["seq"]

    def money_out(a):
        c = "C-" + a[2:]
        amt = rng.randint(1000, 20000)
        kind = rng.choice(["TRANSFER", "TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"])
        base = {"customer": custs[c], "account_id": a, "amount": amt}
        if kind == "TRANSFER":
            internal = rng.random() < 0.3
            to = rng.choice([x for x in accts if x != a]) if internal else f"X-{rng.randint(1, 5)}"
            return add(kind, 5, **base, rail="INTERNAL" if internal else rng.choice(["NPSB", "BEFTN", "RTGS"]),
                       device_id=f"D-{c}", geo=rng.choice(["Dhaka", "Rajshahi"]),
                       counterparty={"account_id": to, "bank": "Byte City Bank" if internal else "Eastern Bank",
                                     "name": "Payee", "first_seen": rng.choice([None, "2026-01-15"])},
                       memo=rng.choice([None, "rent", "invest bonus", "ভাড়া"]))
        if kind == "MFS_CASHOUT":
            return add(kind, 5, **base, agent_id=f"AG-{rng.randint(1, 3)}", geo="Dhaka")
        if kind == "CARD_TXN":
            return add(kind, 5, **base, card_id=f"K-{c}", entry_mode=rng.choice(["ONLINE", "POS"]),
                       merchant={"id": "M-1", "category": "GROCERY", "country": "BD"})
        return add(kind, 5, **base, biller_category="ELECTRICITY")

    add("SESSION_START", 0, config={
        "night_start": ts(0), "night_end": ts(5 * 3600), "hold_capacity_per_hour": 2,
        "gap_timeout_ms": 1500, "rules": r1,
        "accounts": [{"account_id": a, "customer_id": "C-" + a[2:], "balance": rng.randint(20000, 60000)}
                     for a in accts]})
    pre = [add("LOGIN", 60, customer=custs["C-1"], device_id="D-x", geo="Dhaka", success=False),
           add("LOGIN", customer=custs["C-1"], device_id="D-x", geo="Dhaka", success=False),
           add("LOGIN", customer=custs["C-2"], device_id="D-C-2", geo="Rajshahi", success=True),
           add("SIM_SWAP", customer=custs["C-1"]),
           add("BENEFICIARY_ADD", customer=custs["C-3"],
               beneficiary={"account_id": "X-1", "bank": "Eastern Bank", "name": "Payee"}),
           add("RULES_UPDATE", rules=r2),
           add("SALARY_CREDIT", customer=custs["C-2"], account_id="A-2", amount=25000, source="ACME")]
    rush = [money_out("A-1") if i % 3 == 0 else money_out(rng.choice(accts)) for i in range(30)]
    post = [add("ANALYST_VERDICT", 60, ref_seq=s, verdict=rng.choice(["FRAUD", "LEGIT"]))
            for s in rng.sample(rush, 4)]
    post += [add("REMITTANCE_IN", customer=custs["C-4"], account_id="A-4", amount=10000, source_country="AE")]
    post += [money_out(rng.choice(accts)) for _ in range(6)]
    end = [add("SESSION_END")]
    return ev, [pre, rush, post, end]


class Night:
    def __init__(self, idx, rng, r1, r2):
        self.idx, self.rng = idx, rng
        self.events, self.chunks = build_night(rng, r1, r2)
        self.sid = f"LT-{idx}-{uuid.uuid4().hex[:6]}"
        self.dropped = rng.choice(self.chunks[1][:-1])          # lost in the rush, late copy later
        self.invalid = rng.choice([s for s in self.chunks[2]    # an invalid copy goes first
                                   if "amount" in self.events[s - 1]])
        self.records = []                                       # (seq, expect, status, body, secs)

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
        status, body = 0, {"error": f"{type(e).__name__}"}
    return status, body, time.perf_counter() - t


async def run_night(client, n: Night):
    async def send(seq, expect=None, delay=0.0, **override):
        st, body, dt = await post(client, n.ev(seq, **override), delay)
        n.records.append((seq, expect, st, body, dt))

    await send(1)                                               # SESSION_START alone
    late = []
    for chunk in n.chunks[:-1]:
        jobs = []
        for seq in chunk:
            if seq == n.dropped:
                # late copy, well after its slot is given up
                late.append(asyncio.create_task(send(seq, (409, "STALE_SEQ"), 6.0)))
                continue
            d = n.rng.uniform(0, 0.1)
            if seq == n.invalid:
                jobs.append(send(seq, (400, "INVALID_FIELD"), 0.0, amount=-5))
                d = max(d, 0.03)
            jobs.append(send(seq, None, d))
            if n.rng.random() < 0.15:                           # duplicate delivery
                jobs.append(send(seq, None, n.rng.uniform(0, 0.1)))
        n.rng.shuffle(jobs)
        await asyncio.gather(*jobs)
    await asyncio.gather(*late)
    await send(n.chunks[-1][0])                                 # SESSION_END
    victim = n.invalid
    await send(victim, (409, "PAYLOAD_MISMATCH"), amount=n.events[victim - 1]["amount"] + 1)


async def reference(client, n: Night):
    """Calm replay: one event at a time, in seq order, without the dropped seq."""
    sid, ref = "REF-" + n.sid, {}
    for e in n.events:
        if e["seq"] == n.dropped:
            continue
        st, body, _ = await post(client, n.ev(e["seq"], sid=sid))
        ref[e["seq"]] = (st, body)
    return ref


def check(n: Night, ref):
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
        rst, rbody = ref[seq]
        if st != rst:
            errs.append(f"{tag}: status {st} != reference {rst}")
            continue
        for f in GRADED:
            if body.get(f) != rbody.get(f):
                errs.append(f"{tag}: {f} {body.get(f)!r} != reference {rbody.get(f)!r}")
        if isinstance(body.get("balance_after"), int) and body["balance_after"] < 0:
            errs.append(f"{tag}: negative balance_after {body['balance_after']}")
    return errs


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
        await post(client, {"session_id": sid, "seq": 2, "type": "SESSION_END",
                            "ts": ts(60), "received_at": ts(60)})
        return st, body, dt
    res = await asyncio.gather(*(one(i) for i in range(k)))
    print(f"\ncompile burst: {k} SESSION_STARTs with new rule texts")
    for st, body, dt in res:
        flag = "SLOW" if dt > WARN_S else ""
        print(f"  {st} {body.get('decision', body.get('error'))}  {dt:.2f}s {flag}")
    return sum(1 for st, _, dt in res if st != 200 or dt > TIMEOUT_S)


def latency_report(nights):
    lat = sorted(dt for n in nights for *_, dt in n.records)
    q = lambda p: lat[min(len(lat) - 1, int(p * len(lat)))]
    print(f"requests: {len(lat)}   p50 {q(.5):.3f}s   p95 {q(.95):.3f}s   p99 {q(.99):.3f}s   "
          f"max {lat[-1]:.3f}s   mean {statistics.mean(lat):.3f}s")
    slow = sum(1 for x in lat if x > WARN_S)
    if slow:
        print(f"WARNING: {slow} requests slower than {WARN_S}s")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", help="service base URL (default: in-process)")
    ap.add_argument("--nights", type=int, default=12)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--compile", type=int, default=0, help="nights with new rule texts (calls the LLM)")
    a = ap.parse_args()

    from backend.main import app
    local = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ref")
    limits = httpx.Limits(max_connections=500, max_keepalive_connections=100)
    target = httpx.AsyncClient(base_url=a.url, limits=limits) if a.url else local

    rng = random.Random(a.seed)
    r1, r2 = rulesets()
    nights = [Night(i, random.Random(rng.random()), r1, r2) for i in range(a.nights)]
    print(f"target: {a.url or 'in-process'}   nights: {a.nights}   seed: {a.seed}")

    if a.url:
        r = await target.get("/health", timeout=90)
        print(f"health: {r.status_code} {r.text}")
        # HTTP baseline: if this is already slow, the delay is the network/host, not the engine
        for n in (30, a.nights * 25):
            async def one():
                t0 = time.perf_counter()
                await target.get("/health", timeout=30)
                return time.perf_counter() - t0
            lat = sorted(await asyncio.gather(*(one() for _ in range(n))))
            print(f"http baseline: {n} concurrent /health  p50 {lat[n // 2]:.3f}s  max {lat[-1]:.3f}s")

    t = time.perf_counter()
    await asyncio.gather(*(run_night(target, n) for n in nights))
    print(f"load phase: {time.perf_counter() - t:.1f}s")
    latency_report(nights)

    refs = await asyncio.gather(*(reference(local, n) for n in nights))
    errs = [e for n, ref in zip(nights, refs) for e in check(n, ref)]

    decisions = {}
    for n in nights:
        for _, expect, st, body, _ in n.records:
            if not expect and st == 200:
                k = body.get("decision")
                for rc in body.get("reason_codes", []):
                    if rc != "NONE":
                        k += "/" + rc
                decisions[k] = decisions.get(k, 0) + 1
    print("coverage:", dict(sorted(decisions.items())))

    bad = 0
    if a.compile:
        bad = await compile_burst(target, a.compile, rng, r1)

    print(f"\nchecks failed: {len(errs)}")
    for e in errs[:30]:
        print("  " + e)
    if len(errs) > 30:
        print(f"  ... {len(errs) - 30} more")
    await target.aclose()
    if target is not local:
        await local.aclose()
    return 1 if errs or bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
