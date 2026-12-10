"""Replay a Night file (Night_0.json format) against a running service and diff every graded field.

usage: python tests/replay.py <night.json> [base_url]   (default http://localhost:8000)
Each run uses a fresh session_id suffix so it can be repeated against the same server.
"""
import asyncio
import json
import sys
import time
import uuid

import httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")


def diff(exp_status, exp_body, status, body):
    problems = []
    if status != exp_status:
        problems.append(f"status {status} != {exp_status}")
    if exp_status != 200:
        if body.get("error") != exp_body.get("error"):
            problems.append(f"error {body.get('error')} != {exp_body.get('error')}")
        return problems
    for k in GRADED:
        if k in exp_body and body.get(k) != exp_body.get(k):
            problems.append(f"{k}: {body.get(k)!r} != {exp_body.get(k)!r}")
    for k, v in (exp_body.get("facts") or {}).items():
        got = (body.get("facts") or {}).get(k, "<absent>")
        if got != v or type(got) is not type(v):
            problems.append(f"facts[{k}]: {got!r} != {v!r}")
    return problems


async def send(client, url, d, sid):
    ev = dict(d["event"])
    ev["session_id"] = sid
    t0 = time.monotonic()
    r = await client.post(url + "/decide", content=json.dumps(ev))
    dt = time.monotonic() - t0
    try:
        body = r.json()
    except Exception:
        body = {"<non-json>": r.text}
    return d, r.status_code, body, dt


async def main(path, url):
    night = json.loads(open(path).read())
    sid = f"{night['deliveries'][0]['event']['session_id']}-{uuid.uuid4().hex[:6]}"
    deliveries = night["deliveries"]
    ooo_orders = [w["order"] for w in night.get("waves", []) if w.get("kind") == "ooo"]
    results, fails = [], 0
    async with httpx.AsyncClient(timeout=10) as client:
        i = 0
        while i < len(deliveries):
            d = deliveries[i]
            if d.get("wave") == "ooo":
                block = [x for x in deliveries[i:] if x.get("wave") == "ooo" and x.get("block") == d.get("block")]
                i += len(block)
                by_seq = {x["event"]["seq"]: x for x in block}
                order = next((o for o in ooo_orders if set(o) == set(by_seq)), list(by_seq))
                tasks = []
                for s in order:
                    tasks.append(asyncio.create_task(send(client, url, by_seq[s], sid)))
                    await asyncio.sleep(0.05)
                results += await asyncio.gather(*tasks)
            else:
                results.append(await send(client, url, d, sid))
                i += 1
    for d, status, body, dt in results:
        p = diff(d["status"], d["body"], status, body)
        mark = "OK " if not p else "FAIL"
        fails += bool(p)
        print(f"{mark} seq={d['event']['seq']:<3} {d['event']['type']:<16} {dt*1000:6.0f}ms "
              + ("" if not p else " | ".join(p)))
    print(f"\n{len(results) - fails}/{len(results)} deliveries match")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8000"))
