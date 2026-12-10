"""Generates synthetic nights in the exact Night 0 file format. Expected bodies are hand-derived."""
import json, copy
import os
OUT = os.path.dirname(os.path.abspath(__file__)) + "/"
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}

def T(h, m, s=0): return f"2026-12-10T{h:02d}:{m:02d}:{s:02d}+06:00"
def cust(cid, home="Rajshahi", avg=30000, seg="SALARIED"):
    return {"id": cid, "segment": seg, "age_band": "26-35", "avg_monthly_out": avg, "home_geo": home,
            "account_age_days": 900, "last_active_days": 2}
def money(dec, reasons, matched, bal, facts=None, actions=None):
    b = {"decision": dec, "reason_codes": reasons, "matched_rules": matched, "actions": actions or [], "balance_after": bal}
    if facts is not None: b["facts"] = facts
    return b
def err(code): return {"error": code}

class Night:
    def __init__(self, name, sid):
        self.name, self.sid, self.d, self.waves = name, sid, [], []
    def ev(self, seq, typ, ts, **kw):
        e = {"session_id": self.sid, "seq": seq, "received_at": ts, "ts": ts, "type": typ}; e.update(kw); return e
    def add(self, event, status, body, wave="seq", block=None):
        x = {"event": event, "wave": wave, "status": status, "body": body}
        if block is not None: x["block"] = block
        self.d.append(x); return event
    def save(self):
        json.dump({"night": self.name, "path": "main", "waves": self.waves, "saved_reference": None,
                   "saved_if_answered": None, "night_taka": None, "deliveries": self.d},
                  open(OUT + f"{self.name}.json", "w"), indent=1, ensure_ascii=False)

def transfer(n, seq, ts, c, acct, amt, cp, first_seen=None, rail="NPSB", dev="D-1", geo="Dhaka", memo=None):
    e = n.ev(seq, "TRANSFER", ts, customer=c, account_id=acct, rail=rail, device_id=dev, geo=geo,
             counterparty={"account_id": cp, "bank": "Eastern Bank", "name": "Payee", "first_seen": first_seen}, amount=amt)
    if memo is not None: e["memo"] = memo
    return e
def card(n, seq, ts, c, acct, amt, card_id="K-1"):
    return n.ev(seq, "CARD_TXN", ts, customer=c, account_id=acct, amount=amt, card_id=card_id,
                merchant={"id": "M-1", "category": "GROCERY", "country": "BD"}, entry_mode="ONLINE")
def start(n, ts, accounts, rules, cap=5, gap=1500):
    return n.ev(1, "SESSION_START", ts, config={"night_start": ts, "night_end": "2026-12-11T04:00:00+06:00",
        "hold_capacity_per_hour": cap, "gap_timeout_ms": gap,
        "accounts": [{"account_id": a, "customer_id": c, "balance": b} for a, c, b in accounts], "rules": rules})

# ---------------------------------------------------------------- T-01 ledger
n = Night("T-01-ledger", "S-T01")
C1, C2 = cust("C-201"), cust("C-202", home="Khulna")
rs = {"version": "L-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
    {"id": "R-HOLD-1", "priority": 10, "enabled": True,
     "text": "If the amount is at least 20000 Taka, hold it for the analysts as mule activity and keep checking the rest."},
    {"id": "R-DEC-1", "priority": 20, "enabled": True,
     "text": "If the payee has been confirmed as a fraudster, decline it as mule activity, freeze the account, and don't check any further rules."}]}
n.add(start(n, T(22, 0), [("A-201", "C-201", 50000), ("A-202", "C-202", 3000)], rs, cap=1), 200, ACK)
n.add(transfer(n, 2, T(22, 5), C1, "A-201", 25000, "X-9"), 200, money("HOLD", ["MULE_ACTIVITY"], ["R-HOLD-1"], 25000, {"counterparty.confirmed_fraud": False}))
n.add(transfer(n, 3, T(22, 10), C1, "A-201", 21000, "X-8"), 200, money("APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["R-HOLD-1"], 4000, {"counterparty.confirmed_fraud": False}))
n.add(n.ev(4, "ANALYST_VERDICT", T(22, 15), ref_seq=2, verdict="FRAUD"), 200, ACK)
n.add(n.ev(5, "ANALYST_VERDICT", T(22, 16), ref_seq=2, verdict="FRAUD"), 200, ACK)
n.add(transfer(n, 6, T(22, 20), C1, "A-201", 100, "X-9"), 200, money("DECLINE", ["MULE_ACTIVITY"], ["R-DEC-1"], 29000, {"counterparty.confirmed_fraud": True}, [{"type": "FREEZE", "account_id": "A-201"}]))
n.add(n.ev(7, "SALARY_CREDIT", T(22, 25), customer=C1, account_id="A-201", amount=1000, source="ACME Ltd"), 200, money("APPROVE", ["NONE"], [], 30000))
n.add(n.ev(8, "BILL_PAY", T(22, 30), customer=C1, account_id="A-201", amount=50, biller_category="ELECTRICITY"), 200, money("DECLINE", ["ACCOUNT_FROZEN"], [], 30000))
n.add(transfer(n, 9, T(22, 35), C2, "A-202", 5000, "A-201", first_seen="2026-01-01", rail="INTERNAL"), 200, money("DECLINE", ["INSUFFICIENT_FUNDS"], [], 3000))
n.add(n.ev(10, "REMITTANCE_IN", T(22, 40), customer=C2, account_id="A-202", amount=20000, source_country="AE"), 200, money("APPROVE", ["NONE"], [], 23000))
n.add(transfer(n, 11, T(23, 1), C2, "A-202", 22000, "A-201", first_seen="2026-01-01", rail="INTERNAL"), 200, money("HOLD", ["MULE_ACTIVITY"], ["R-HOLD-1"], 1000, {"counterparty.confirmed_fraud": False}))
n.add(n.ev(12, "ANALYST_VERDICT", T(23, 5), ref_seq=11, verdict="LEGIT"), 200, ACK)
n.add(n.ev(13, "ANALYST_VERDICT", T(23, 6), ref_seq=3, verdict="FRAUD"), 200, ACK)
n.add(transfer(n, 14, T(23, 10), C2, "A-202", 100, "X-8", first_seen="2026-11-01"), 200, money("DECLINE", ["MULE_ACTIVITY"], ["R-DEC-1"], 1000, {"counterparty.confirmed_fraud": True}, [{"type": "FREEZE", "account_id": "A-202"}]))
n.add(card(n, 15, T(23, 15), C1, "A-201", 10), 200, money("DECLINE", ["ACCOUNT_FROZEN"], [], 52000))
n.add(n.ev(16, "SESSION_END", T(23, 30)), 200, ACK)
n.save()

# ---------------------------------------------------------------- T-02 ordering, idempotency, validation
n = Night("T-02-ordering", "S-T02")
C = cust("C-301")
rs = {"version": "O-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
    {"id": "R-CT-1", "priority": 1, "enabled": True,
     "text": "If the account has already made 2 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, decline it as card testing and keep checking the rest."}]}
n.add(start(n, T(22, 0), [("A-301", "C-301", 100000)], rs), 200, ACK)
n.add(card(n, 2, T(22, 1), C, "A-301", 100), 200, money("APPROVE", ["NONE"], [], 99900, {"f.out_count_10m": 0}))
n.waves.append({"kind": "ooo", "order": [5, 4, 3]})
e3 = card(n, 3, T(22, 2), C, "A-301", 200); e4 = card(n, 4, T(22, 3), C, "A-301", 300); e5 = card(n, 5, T(22, 4), C, "A-301", 400)
b4 = money("DECLINE", ["CARD_TESTING"], ["R-CT-1"], 99700, {"f.out_count_10m": 2})
n.add(e3, 200, money("APPROVE", ["NONE"], [], 99700, {"f.out_count_10m": 1}), "ooo", 0)
n.add(e4, 200, b4, "ooo", 0)
n.add(e5, 200, money("DECLINE", ["CARD_TESTING"], ["R-CT-1"], 99700, {"f.out_count_10m": 3}), "ooo", 0)
dup = copy.deepcopy(e4); dup["received_at"] = T(22, 6)
n.add(dup, 200, b4)                                           # duplicate -> same answer
bad = copy.deepcopy(e4); bad["amount"] = 999
n.add(bad, 409, err("PAYLOAD_MISMATCH"))
x = card(n, 6, T(22, 10), C, "A-301", -5); n.add(x, 400, err("INVALID_FIELD"))
x = card(n, 6, T(22, 10), C, "A-301", 5); x["type"] = "WIRE"; n.add(x, 400, err("UNKNOWN_TYPE"))
# seq 6 is lost: seq 7 waits gap_timeout, then 6 is given up
n.add(card(n, 7, T(22, 20), C, "A-301", 50), 200, money("APPROVE", ["NONE"], [], 99650, {"f.out_count_10m": 0}))
n.add(card(n, 6, T(22, 10), C, "A-301", 5), 409, err("STALE_SEQ"))
x = card(n, 8, T(22, 25), C, "A-301", 30); x["account_id"] = "A-999"; n.add(x, 400, err("UNKNOWN_ACCOUNT"))
x = card(n, 8, T(22, 25), C, "A-301", 30); del x["card_id"]; n.add(x, 400, err("MISSING_FIELD"))
x = card(n, 8, T(22, 25), C, "A-301", 30); x["ts"] = "2026-12-10 22:25:00"; n.add(x, 400, err("INVALID_FIELD"))
n.add(n.ev(8, "BILL_PAY", T(22, 25), customer=C, account_id="A-301", amount=30, biller_category="GAS"), 200, money("APPROVE", ["NONE"], [], 99620, {"f.out_count_10m": 1}))
n.add(n.ev(9, "SESSION_END", T(22, 40)), 200, ACK)
n.save()

# ---------------------------------------------------------------- T-03 features, rules update, priority, stop
n = Night("T-03-rules-update", "S-T03")
C1, C2, C3 = cust("C-401"), cust("C-402"), cust("C-403")
rs1 = {"version": "F-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
    {"id": "M-1", "priority": 5, "enabled": True,
     "text": "If the number of different accounts that sent transfers to the same payee account in the 15 minutes before this one, counting this one, is 3 or more, hold it for the analysts as mule activity and keep checking the rest."},
    {"id": "D-1", "priority": 1, "enabled": False,
     "text": "If the customer's SIM was swapped 60 minutes ago or less, decline it as an account takeover and don't check any further rules."}]}
n.add(start(n, T(22, 0), [("A-401", "C-401", 80000), ("A-402", "C-402", 80000), ("A-403", "C-403", 80000)], rs1), 200, ACK)
n.add(n.ev(2, "LOGIN", T(22, 1), customer=C1, device_id="D-1", geo="Dhaka", success=False), 200, ACK)
n.add(transfer(n, 3, T(22, 5), C1, "A-401", 1000, "X-M"), 200, money("APPROVE", ["NONE"], [], 79000, {"f.senders_15m": 1}))
n.add(transfer(n, 4, T(22, 7), C2, "A-402", 1000, "X-M"), 200, money("APPROVE", ["NONE"], [], 79000, {"f.senders_15m": 2}))
n.add(transfer(n, 5, T(22, 9), C3, "A-403", 1000, "X-M"), 200, money("HOLD", ["MULE_ACTIVITY"], ["M-1"], 79000, {"f.senders_15m": 3}))
rs2 = {"version": "F-2", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
    {"id": "A-1", "priority": 10, "enabled": True,
     "text": "If the customer has failed to log in 1 or more times in the 30 minutes before this event, hold it for the analysts as an account takeover and keep checking the rest."},
    {"id": "A-0", "priority": 10, "enabled": True,
     "text": "If the amount is more than 5000 Taka, decline it with no fraud reason and keep checking the rest."},
    {"id": "Z-9", "priority": 30, "enabled": True,
     "text": "If the sum of the amounts of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one, including this one, is 2000 Taka or more, approve it with no fraud reason and don't check any further rules."},
    {"id": "Q-1", "priority": 40, "enabled": True,
     "text": "If the account's available balance is less than 100000, hold it for the analysts as card testing and keep checking the rest."}]}
n.add(n.ev(6, "RULES_UPDATE", T(22, 10), rules=rs2), 200, ACK)
n.add(transfer(n, 7, T(22, 20), C1, "A-401", 6000, "X-1", first_seen="2026-12-01"), 200,
      money("DECLINE", ["ACCOUNT_TAKEOVER"], ["A-0", "A-1", "Z-9"], 79000,
            {"f.failed_logins_30m": 1, "f.out_sum_30m_inc": 7000, "account.balance": 79000}))
n.add(transfer(n, 8, T(22, 45), C2, "A-402", 500, "X-2"), 200,
      money("HOLD", ["CARD_TESTING"], ["Q-1"], 78500, {"f.failed_logins_30m": 0, "f.out_sum_30m_inc": 500, "account.balance": 79000}))
n.add(n.ev(9, "SESSION_END", T(23, 0)), 200, ACK)
n.save()
print("ok")
