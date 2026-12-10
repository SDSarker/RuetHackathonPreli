"""Replay a night file (Night 0 format) against the service and diff every graded field.

  python -m tests.replay path/to/night.json              # in-process
  python -m tests.replay path/to/night.json https://...  # against a deployed URL
"""
import asyncio
import json
import sys
import uuid

import httpx

GRADED = ["decision", "reason_codes", "matched_rules", "actions", "balance_after"]


def diff(expected_status, expected, status, got):
    errs = []
    if status != expected_status:
        errs.append(f"status {status} != {expected_status}")
    if "error" in expected:
        if got.get("error") != expected["error"]:
            errs.append(f"error {got.get('error')} != {expected['error']}")
        return errs
    for f in GRADED:
        if f in expected and got.get(f) != expected[f]:
            errs.append(f"{f}: {got.get(f)!r} != {expected[f]!r}")
    for k, v in (expected.get("facts") or {}).items():
        gv = (got.get("facts") or {}).get(k, "<absent>")
        if gv != v or type(gv) is not type(v):
            errs.append(f"facts[{k}]: {gv!r} != {v!r}")
    return errs


def _batches(deliveries, waves):
    """Group deliveries: consecutive ooo deliveries of one block are sent together."""
    out, i = [], 0
    ooo_orders = [w["order"] for w in waves if w.get("kind") == "ooo"]
    oi = 0
    while i < len(deliveries):
        d = deliveries[i]
        if d.get("wave") == "ooo":
            block = d.get("block")
            group = []
            while i < len(deliveries) and deliveries[i].get("wave") == "ooo" \
                    and deliveries[i].get("block") == block:
                group.append(deliveries[i])
                i += 1
            order = ooo_orders[oi] if oi < len(ooo_orders) else None
            oi += 1
            if order:
                by_seq = {g["event"]["seq"]: g for g in group}
                group = [by_seq[s] for s in order if s in by_seq] + \
                        [g for g in group if g["event"]["seq"] not in order]
            out.append(group)
        else:
            out.append([d])
            i += 1
    return out


async def replay(night: dict, client: httpx.AsyncClient, fresh_session=True, verbose=True):
    sid = f"T-{uuid.uuid4().hex[:8]}" if fresh_session else None
    failures = 0

    async def send(d, delay):
        await asyncio.sleep(delay)
        ev = dict(d["event"])
        if sid:
            ev["session_id"] = sid
        r = await client.post("/decide", json=ev, timeout=10)
        return d, r.status_code, r.json()

    for group in _batches(night["deliveries"], night.get("waves", [])):
        results = await asyncio.gather(*(send(d, 0.02 * k) for k, d in enumerate(group)))
        for d, st, body in sorted(results, key=lambda x: x[0]["event"]["seq"]):
            errs = diff(d["status"], d["body"], st, body)
            seq, typ = d["event"]["seq"], d["event"]["type"]
            if errs:
                failures += 1
                print(f"FAIL seq {seq} {typ}: " + "; ".join(errs))
            elif verbose:
                print(f"ok   seq {seq} {typ}: {body.get('decision', body.get('error'))}")
    return failures


async def _main(path, url=None):
    night = json.load(open(path))
    if url:
        client = httpx.AsyncClient(base_url=url)
    else:
        from backend.main import app
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    async with client:
        f = await replay(night, client)
    print("failures:", f)
    return f


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(_main(*sys.argv[1:3])) else 0)
