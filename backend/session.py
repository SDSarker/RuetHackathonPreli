"""One night: ordering, ledger, decision pipeline (Problem Statement §6, §10)."""
import asyncio
import logging
import time

from .compiler import BUDGET_S, CompileError, CompiledRuleset, compile_ruleset
from .features import MISSING, FactContext, KNOWN_FACTS, EVENT_FIELDS, eval_cond, facts_read, DHAKA
from .validation import MONEY_IN, MONEY_OUT, parse_ts

log = logging.getLogger("nightwatch")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


class HistItem:
    __slots__ = ("seq", "ev", "ts")

    def __init__(self, seq, ev, ts):
        self.seq = seq
        self.ev = ev
        self.ts = ts


class Session:
    def __init__(self, sid: str, start_event: dict):
        cfg = start_event["config"]
        self.sid = sid
        self.gap_s = max(cfg.get("gap_timeout_ms", 1500), 0) / 1000.0
        self.hold_cap = cfg.get("hold_capacity_per_hour", 0)
        self.available = {}
        self.owner = {}
        for a in cfg["accounts"]:
            self.available[a["account_id"]] = a["balance"]
            self.owner[a["account_id"]] = a["customer_id"]
        self.ruleset: CompiledRuleset | None = None   # None: no rules, use default
        self.default = {"decision": "APPROVE", "reason": "NONE"}
        self.frozen = set()
        self.fraud_payees = set()
        self.holds = {}          # seq -> open hold {account, amount, internal_to}
        self.holds_per_hour = {}  # (date, hour) -> count
        self.history: list[HistItem] = []
        self.events = {}         # seq -> (event, decision) for processed events

        # ordering
        self.next_seq = 1
        self.pending = {}        # seq -> (event, key, future)
        self.responses = {}      # seq -> (status, body, key)
        self.arrived = asyncio.Event()
        self.pump_task = None
        self.skip = set()        # missing seqs already given up, ahead of next_seq
        self.compiles = {}       # seq -> task compiling that event's ruleset, started on arrival
        self.last_seen = time.monotonic()
        self.forget_scheduled = False

    # ------------------------------------------------------------------ ordering
    async def submit(self, ev: dict, key: str):
        seq = ev["seq"]
        self.last_seen = time.monotonic()
        if seq in self.responses:
            st, body, k = self.responses[seq]
            if k != key:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return st, body
        if seq in self.pending:
            _, k, fut = self.pending[seq]
            if k != key:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(fut)
        if seq < self.next_seq or seq in self.skip:
            return 409, {"error": "STALE_SEQ"}
        if ev["type"] in ("SESSION_START", "RULES_UPDATE"):
            # Compile now, not when the event's turn comes: a gap wait before it (up to
            # gap_timeout) must not add to the compile time, or the answer misses 8 s.
            rules = ev["config"]["rules"] if ev["type"] == "SESSION_START" else ev["rules"]
            self.compiles[seq] = asyncio.create_task(
                compile_ruleset(rules, deadline=time.monotonic() + BUDGET_S))
        fut = asyncio.get_running_loop().create_future()
        self.pending[seq] = (ev, key, fut)
        self.arrived.set()
        if self.pump_task is None or self.pump_task.done():
            self.pump_task = asyncio.create_task(self._pump())
        return await asyncio.shield(fut)

    async def _pump(self):
        while True:
            seq = self.next_seq
            if seq in self.pending:
                ev, key, fut = self.pending[seq]
                try:
                    st, body = await self._process(ev)
                except Exception:  # never leave a request hanging
                    log.exception("processing failed: %s seq %s", self.sid, seq)
                    st, body = 200, dict(ACK)
                self.responses[seq] = (st, body, key)
                del self.pending[seq]
                self.next_seq = seq + 1
                if not fut.done():
                    fut.set_result((st, body))
                continue
            if not self.pending:
                return
            if seq in self.skip:            # given up together with an earlier gap
                self.skip.discard(seq)
                self.next_seq = seq + 1
                continue
            # gap: wait for the missing seq, at most gap_timeout. Every other gap already
            # known now (a hole below a waiting event) has waited just as long when this
            # wait runs out, so all of them are given up together: waits don't add up.
            holes = {q for q in range(seq + 1, max(self.pending)) if q not in self.pending}
            try:
                await asyncio.wait_for(self._wait_for(seq), timeout=self.gap_s)
            except asyncio.TimeoutError:
                if self.next_seq == seq and seq not in self.pending and self.pending:
                    lo = min(self.pending)
                    log.info("%s: giving up seq %s..%s", self.sid, seq, lo - 1)
                    self.next_seq = lo
                    gone = {q for q in holes if q > lo and q not in self.pending}
                    if gone:
                        log.info("%s: giving up seqs %s too", self.sid, sorted(gone))
                        self.skip |= gone

    async def _wait_for(self, seq):
        while seq not in self.pending:
            self.arrived.clear()
            await self.arrived.wait()

    # ---------------------------------------------------------------- pipeline
    async def _process(self, ev: dict):
        typ = ev["type"]
        ts = parse_ts(ev["ts"])
        if typ in ("SESSION_START", "RULES_UPDATE"):
            rules = ev["config"]["rules"] if typ == "SESSION_START" else ev["rules"]
            task = self.compiles.pop(ev["seq"], None)
            try:
                compiled = await (task if task is not None else compile_ruleset(rules))
            except CompileError as e:
                log.warning("%s seq %s: compilation failed: %s", self.sid, ev["seq"], e)
                if typ == "SESSION_START":
                    d = rules.get("default") if isinstance(rules, dict) else None
                    if isinstance(d, dict):
                        self.default = d
                self._record(ev, ts, None)
                return 422, {"error": "COMPILATION_FAILED"}
            self.ruleset = compiled
            self.default = compiled.default
            self._record(ev, ts, None)
            return 200, dict(ACK)

        if typ == "ANALYST_VERDICT":
            self._verdict(ev)
            self._record(ev, ts, None)
            return 200, dict(ACK)

        if typ in MONEY_IN:
            acct = ev["account_id"]
            self.available[acct] += ev["amount"]
            self._record(ev, ts, "APPROVE")
            return 200, {
                "decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [],
                "actions": [], "balance_after": self.available[acct],
                "explanation": f"Money coming in ({typ}) is always credited; no rules are evaluated.",
            }

        if typ in MONEY_OUT:
            body = self._money_out(ev, ts)
            self._record(ev, ts, body["decision"])
            return 200, body

        # every other event: plain ACK
        self._record(ev, ts, None)
        return 200, dict(ACK)

    def _record(self, ev, ts, decision):
        self.history.append(HistItem(ev["seq"], ev, ts))
        self.events[ev["seq"]] = (ev, decision)

    def _money_out(self, ev, ts):
        acct = ev["account_id"]
        amount = ev["amount"]
        bal = self.available[acct]
        if acct in self.frozen:
            return self._resp("DECLINE", ["ACCOUNT_FROZEN"], [], [], bal,
                              f"DECLINE: account {acct} is frozen.")
        if bal < amount:
            return self._resp("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], bal,
                              f"DECLINE: available balance {bal} is lower than amount {amount}.")

        # step 4: rule engine
        ctx = FactContext(self, ev, ts)
        rules = self.ruleset.rules if self.ruleset else []
        matched = []
        for r in rules:
            if eval_cond(r.when, ctx):
                matched.append(r)
                if r.stop:
                    break
        if matched:
            decision = max((r.decision for r in matched), key=lambda d: SEVERITY[d])
            reasons = []
            for r in matched:
                if r.reason != "NONE" and r.reason not in reasons:
                    reasons.append(r.reason)
            reasons = reasons or ["NONE"]
        else:
            decision = self.default.get("decision", "APPROVE")
            reasons = [self.default.get("reason", "NONE")]
        matched_ids = [r.id for r in matched]

        facts = {}
        read = []
        for r in rules:
            facts_read(r.when, read)
        for name in read:
            if name in EVENT_FIELDS or name not in KNOWN_FACTS:
                continue
            v = ctx.get(name)
            facts[name] = None if v is MISSING else v

        # step 5: hold capacity
        hour = ts.astimezone(DHAKA)
        hkey = (hour.date(), hour.hour)
        if decision == "HOLD":
            if self.holds_per_hour.get(hkey, 0) >= self.hold_cap:
                decision = "APPROVE"
                reasons = ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.holds_per_hour[hkey] = self.holds_per_hour.get(hkey, 0) + 1

        # step 6: freeze
        actions = []
        if decision == "DECLINE" and any(r.decision == "DECLINE" and r.freeze for r in matched):
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)

        # step 7: apply
        internal_to = None
        if ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL":
            internal_to = ev["counterparty"]["account_id"]
        if decision == "APPROVE":
            self.available[acct] -= amount
            if internal_to in self.available:
                self.available[internal_to] += amount
        elif decision == "HOLD":
            self.available[acct] -= amount
            self.holds[ev["seq"]] = {"account": acct, "amount": amount, "internal_to": internal_to}

        expl = self._explain(decision, reasons, matched_ids, facts)
        return self._resp(decision, reasons, matched_ids, actions, self.available[acct], expl, facts)

    @staticmethod
    def _resp(decision, reasons, matched, actions, bal, expl, facts=None):
        body = {"decision": decision, "reason_codes": reasons, "matched_rules": matched,
                "actions": actions, "balance_after": bal, "explanation": expl}
        if facts is not None:
            body["facts"] = facts
        return body

    @staticmethod
    def _explain(decision, reasons, matched, facts):
        fs = ", ".join(f"{k}={'null' if v is None else str(v).lower() if isinstance(v, bool) else v}"
                       for k, v in facts.items())
        who = f"by {', '.join(matched)}" if matched else "by default (no rule matched)"
        return f"{decision} {who} ({', '.join(reasons)}); facts: {fs or 'none'}."

    def _verdict(self, ev):
        ref = ev["ref_seq"]
        if ref not in self.events:
            return
        ref_ev, _ = self.events[ref]
        verdict = ev["verdict"]
        hold = self.holds.pop(ref, None)
        if hold is not None:
            if verdict == "FRAUD":
                self.available[hold["account"]] += hold["amount"]
            else:  # LEGIT: the reservation becomes the debit
                if hold["internal_to"] in self.available:
                    self.available[hold["internal_to"]] += hold["amount"]
        if verdict == "FRAUD" and ref_ev["type"] == "TRANSFER":
            self.fraud_payees.add(ref_ev["counterparty"]["account_id"])
