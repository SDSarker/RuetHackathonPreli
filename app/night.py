"""One simulated night (session): sequencer, ledger and decision pipeline."""
import asyncio
import json
import logging
import time

from app.compiler import compiler
from app.engine import run_rules
from app.features import FactContext
from app.validation import MONEY_IN, MONEY_OUT, parse_ts

log = logging.getLogger("night")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
REQUEST_BUDGET = 6.5  # seconds a request may spend waiting inside the service (limit is 8)


def canonical(ev: dict) -> str:
    """Payload identity for duplicate detection (received_at is network metadata)."""
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"},
                      sort_keys=True, ensure_ascii=False)


class LiveRules:
    """A ruleset whose English is being compiled in the background."""

    def __init__(self, ruleset: dict, prev: "LiveRules | None"):
        self.ruleset = ruleset
        self.prev = prev
        self.task = asyncio.ensure_future(compiler.compile_ruleset(ruleset))
        self.task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    async def resolve(self, deadline: float):
        """(ruleset, compiled) to evaluate with. Falls back like a 422 would."""
        try:
            remaining = max(0.05, deadline - time.monotonic())
            compiled = await asyncio.wait_for(asyncio.shield(self.task), remaining)
            return self.ruleset, compiled
        except Exception as e:  # compile failed or too slow for this request
            log.warning("ruleset %s unavailable: %r", self.ruleset.get("version"), e)
            if self.prev is not None:
                return await self.prev.resolve(deadline)
            # failed SESSION_START: no rules, only the default
            return {"default": self.ruleset.get("default") or {}, "rules": []}, {}


class Night:
    def __init__(self, session_id: str, config: dict):
        self.session_id = session_id
        self.config = config
        self.gap_timeout = config["gap_timeout_ms"] / 1000.0
        self.hold_cap = config["hold_capacity_per_hour"]
        self.accounts = {
            a["account_id"]: {"available": a["balance"], "customer_id": a["customer_id"]}
            for a in config["accounts"]
        }
        self.frozen: set[str] = set()
        self.holds: dict[int, dict] = {}  # seq -> open/closed hold
        self.hold_count: dict[str, int] = {}  # Dhaka hour key -> holds used
        self.confirmed_fraud: set = set()
        self.rules: LiveRules | None = None

        self.history: list[dict] = []
        self.by_seq: dict[int, dict] = {}
        self.responses: dict[int, tuple[int, dict]] = {}
        self.payloads: dict[int, str] = {}
        self.pending: dict[int, dict] = {}  # seq -> {canon, ev, fut, arrived}
        self.next_seq = 1
        self.wake = asyncio.Event()
        self.worker = asyncio.ensure_future(self._run())

    # ------------------------------------------------------------ sequencing
    async def submit(self, ev: dict):
        seq = ev["seq"]
        canon = canonical(ev)
        if seq in self.responses:
            if self.payloads[seq] != canon:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return self.responses[seq]
        if seq in self.pending:
            p = self.pending[seq]
            if p["canon"] != canon:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(p["fut"])
        if seq < self.next_seq:
            return 409, {"error": "STALE_SEQ"}
        fut = asyncio.get_running_loop().create_future()
        self.pending[seq] = {"canon": canon, "ev": ev, "fut": fut, "arrived": time.monotonic()}
        self.wake.set()
        return await asyncio.shield(fut)

    async def _run(self):
        gap_started = None
        while True:
            if self.next_seq in self.pending:
                p = self.pending.pop(self.next_seq)
                seq = self.next_seq
                try:
                    result = await self._process(p["ev"], p["arrived"] + REQUEST_BUDGET)
                except Exception as e:  # never let one event kill the night
                    log.exception("processing failed: %r", e)
                    result = (200, dict(ACK))
                self.responses[seq] = result
                self.payloads[seq] = p["canon"]
                self.next_seq += 1
                gap_started = None
                if not p["fut"].done():
                    p["fut"].set_result(result)
                continue
            if self.pending:
                now = time.monotonic()
                if gap_started is None:
                    gap_started = now
                oldest = min(p["arrived"] for p in self.pending.values())
                deadline = min(gap_started + self.gap_timeout, oldest + REQUEST_BUDGET)
                if now >= deadline:
                    log.info("%s: giving up seq %d", self.session_id, self.next_seq)
                    self.next_seq += 1  # slot given up; a late copy is STALE_SEQ
                    gap_started = now
                    continue
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), deadline - now)
                except asyncio.TimeoutError:
                    pass
            else:
                gap_started = None
                self.wake.clear()
                await self.wake.wait()

    # ------------------------------------------------------------ processing
    async def _process(self, ev: dict, deadline: float):
        t = ev["type"]
        entry = {"seq": ev["seq"], "type": t, "ts": parse_ts(ev["ts"]), "ev": ev}
        try:
            if t == "SESSION_START":
                self.rules = LiveRules(ev["config"]["rules"], None)
                return 200, dict(ACK)
            if t == "RULES_UPDATE":
                self.rules = LiveRules(ev["rules"], self.rules)
                return 200, dict(ACK)
            if t == "ANALYST_VERDICT":
                self._verdict(ev)
                return 200, dict(ACK)
            if t in MONEY_IN:
                return 200, self._money_in(ev)
            if t in MONEY_OUT:
                return 200, await self._money_out(ev, entry, deadline)
            return 200, dict(ACK)
        finally:
            self.history.append(entry)
            self.by_seq[ev["seq"]] = entry

    def _money_in(self, ev):
        acct = self.accounts[ev["account_id"]]
        acct["available"] += ev["amount"]
        return {
            "decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
            "balance_after": acct["available"],
            "explanation": f"APPROVE: incoming {ev['type']} of {ev['amount']} credited.",
        }

    async def _money_out(self, ev, entry, deadline):
        aid, amount = ev["account_id"], ev["amount"]
        acct = self.accounts[aid]
        entry["decision"] = "DECLINE"
        if aid in self.frozen:
            return self._simple_decline(acct, "ACCOUNT_FROZEN", f"account {aid} is frozen")
        if acct["available"] < amount:
            return self._simple_decline(
                acct, "INSUFFICIENT_FUNDS",
                f"available balance {acct['available']} is lower than amount {amount}")

        ruleset, compiled = await self.rules.resolve(deadline)
        ctx = FactContext(self, entry)
        decision, reasons, matched, freeze, facts = run_rules(ruleset, compiled, ctx)

        explanation_extra = ""
        if decision == "HOLD":
            hour = entry["ts"].strftime("%Y-%m-%dT%H")
            if self.hold_count.get(hour, 0) >= self.hold_cap:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
                explanation_extra = " Analyst hold capacity for this hour is used up, so it is approved."
            else:
                self.hold_count[hour] = self.hold_count.get(hour, 0) + 1

        actions = []
        if decision == "DECLINE" and freeze:
            actions = [{"type": "FREEZE", "account_id": aid}]
            self.frozen.add(aid)

        internal_to = None
        if ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL":
            internal_to = ev["counterparty"]["account_id"]
        if decision == "APPROVE":
            acct["available"] -= amount
            if internal_to in self.accounts:
                self.accounts[internal_to]["available"] += amount
        elif decision == "HOLD":
            acct["available"] -= amount
            self.holds[ev["seq"]] = {"account_id": aid, "amount": amount,
                                     "internal_to": internal_to, "open": True}
        entry["decision"] = decision

        fact_txt = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        who = ", ".join(matched) if matched else "default"
        explanation = (f"{decision} by {who} ({', '.join(reasons)}); facts: {fact_txt or 'none'}."
                       + explanation_extra)
        return {
            "decision": decision, "reason_codes": reasons, "matched_rules": matched,
            "actions": actions, "balance_after": acct["available"], "facts": facts,
            "explanation": explanation,
        }

    def _simple_decline(self, acct, code, why):
        return {
            "decision": "DECLINE", "reason_codes": [code], "matched_rules": [], "actions": [],
            "balance_after": acct["available"], "explanation": f"DECLINE: {why}.",
        }

    def _verdict(self, ev):
        ref = self.by_seq.get(ev["ref_seq"])
        if ref is None:
            return  # never processed / given up / in the future
        if ev["verdict"] == "FRAUD" and ref["type"] == "TRANSFER":
            self.confirmed_fraud.add(ref["ev"]["counterparty"]["account_id"])
        hold = self.holds.get(ev["ref_seq"])
        if not hold or not hold["open"]:
            return
        hold["open"] = False
        if ev["verdict"] == "FRAUD":
            self.accounts[hold["account_id"]]["available"] += hold["amount"]  # released
        else:  # LEGIT: captured
            if hold["internal_to"] in self.accounts:
                self.accounts[hold["internal_to"]]["available"] += hold["amount"]
