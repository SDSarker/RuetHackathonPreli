"""Compiler accuracy bank: English rule texts -> expected compiled rule. Calls Gemini.

usage: python tests/compile_bank.py        (needs GEMINI_API_KEY in env or .env)
"""
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("RULE_CACHE_FILE", "/dev/null/none.json")  # never use the cache here

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from app.compiler import RuleCompiler  # noqa: E402


def L(fact, op, value):
    return {"fact": fact, "op": op, "value": value}


def R(when, decision, reason, freeze=False, stop=False):
    return {"when": when, "decision": decision, "reason": reason, "freeze": freeze, "stop": stop}


BANK = [
    ("If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules.",
     R({"all": [L("f.mins_since_sim_swap", "lte", 60), L("counterparty.is_new", "eq", True),
                {"any": [L("event.amount", "gte", 50000), L("f.out_count_10m", "gte", 1)]}]},
       "DECLINE", "ACCOUNT_TAKEOVER", True, True)),
    ("Hold it for the analysts as mule activity, and keep checking the rest, when 3 or more different accounts have sent transfers to this same payee in the 15 minutes before this one, counting this transfer too.",
     R(L("f.senders_15m", "gte", 3), "HOLD", "MULE_ACTIVITY")),
    ("If the memo contains any of these, ignoring case: \"invest\", \"bonus\", \"টাকা ফেরত\", and the customer is one of the elderly customers, decline it as a social engineering scam and don't check any further rules.",
     R({"all": [L("event.memo", "contains_any", ["invest", "bonus", "টাকা ফেরত"]),
                L("event.customer.segment", "eq", "ELDERLY")]}, "DECLINE", "SOCIAL_ENGINEERING_SCAM", False, True)),
    ("Approve it with no fraud reason and keep checking the rest when the payee's account is equal to the number 1.",
     R(L("event.counterparty.account_id", "eq", 1), "APPROVE", "NONE")),
    ("When it is not the case that both the place of this payment is the customer's usual city and the transfer was sent by RTGS, hold it as an account takeover and keep checking the rest.",
     R({"not": {"all": [L("txn.geo_is_home", "eq", True), L("event.rail", "eq", "RTGS")]}},
       "HOLD", "ACCOUNT_TAKEOVER")),
    ("If the card has been used for more than 4 card payments of 100 Taka or less in the 10 minutes before this one and the payment was made ONLINE, decline it as card testing, freeze the account, and don't check any further rules.",
     R({"all": [L("f.small_card_10m", "gt", 4), L("event.entry_mode", "eq", "ONLINE")]},
       "DECLINE", "CARD_TESTING", True, True)),
    ("If the customer was last active more than 365 days before tonight and the amount is at least 200 percent of their average monthly outgoing amount, hold it as a dormant reactivation and keep checking the rest.",
     R({"all": [L("event.customer.last_active_days", "gt", 365), L("txn.amount_pct_of_monthly_avg", "gte", 200)]},
       "HOLD", "DORMANT_REACTIVATION")),
    ("Decline it as an account takeover and don't check any further rules if the customer failed to log in 3 or more times in the 15 minutes before this event.",
     R(L("undefined.failed_logins_15m", "gte", 3), "DECLINE", "ACCOUNT_TAKEOVER", False, True)),
    ("If the merchant's country is none of these: \"BD\", hold it as card testing and keep checking the rest.",
     R(L("event.merchant.country", "not_in", ["BD"]), "HOLD", "CARD_TESTING")),
    ("If the memo of the account's latest earlier transfer is missing or null and the amount is less than 1000, approve it with no fraud reason and don't check any further rules.",
     R({"all": [L("f.last_memo", "is_missing", None), L("event.amount", "lt", 1000)]}, "APPROVE", "NONE", False, True)),
    ("Hold it as mule activity and keep checking the rest when the customer is aged 60 or more and the cash-out agent is one of an empty list of values, which is never true.",
     R({"all": [L("event.customer.age_band", "eq", "60+"), L("event.agent_id", "in", [])]}, "HOLD", "MULE_ACTIVITY")),
    ("If the total amount of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from this account in the 60 minutes before this one is more than 80000, or the largest transfer from this account in the 60 minutes before this one is at least 40000, hold it as an account takeover and keep checking the rest.",
     R({"any": [L("f.out_sum_60m", "gt", 80000), L("f.tr_max_60m", "gte", 40000)]}, "HOLD", "ACCOUNT_TAKEOVER")),
    ("If the payee was added as a beneficiary by this customer 30 minutes ago or less and the payee has been confirmed as a fraudster by the analysts, decline it as a social engineering scam, freeze the account and don't check any further rules.",
     R({"all": [L("counterparty.mins_since_beneficiary_add", "lte", 30), L("counterparty.confirmed_fraud", "eq", True)]},
       "DECLINE", "SOCIAL_ENGINEERING_SCAM", True, True)),
    ("When the string \"7000\" equals the amount, approve it with no fraud reason and keep checking the rest.",
     R(L("event.amount", "eq", "7000"), "APPROVE", "NONE")),
]


def canon(x):
    """Order-insensitive comparison for all/any children."""
    if isinstance(x, dict):
        if "all" in x or "any" in x:
            k = "all" if "all" in x else "any"
            return {k: sorted((canon(c) for c in x[k]), key=lambda c: json.dumps(c, sort_keys=True))}
        return {k: canon(v) for k, v in x.items()}
    if isinstance(x, list):
        return [canon(v) for v in x]
    return x


async def main():
    c = RuleCompiler()
    c._cache = {}
    c._save = lambda: None
    t0 = time.monotonic()

    async def one(text, exp):
        s = time.monotonic()
        try:
            got = await c.compile_text(text)
        except Exception as e:  # noqa: BLE001
            return text, exp, f"ERROR {e}", time.monotonic() - s
        return text, exp, got, time.monotonic() - s

    res = await asyncio.gather(*(one(t, e) for t, e in BANK))
    ok = 0
    for text, exp, got, dt in res:
        # undefined facts: any 'undefined.*' name is equivalent
        g = json.loads(json.dumps(got).replace('"undefined.', '"undefined.').replace(" ", " "))
        good = isinstance(got, dict) and canon(_undef(g)) == canon(_undef(exp))
        ok += good
        print(("OK  " if good else "FAIL") + f" {dt:4.1f}s  {text[:90]}")
        if not good:
            print("      expected:", json.dumps(exp, ensure_ascii=False))
            print("      got:     ", json.dumps(got, ensure_ascii=False))
    print(f"\n{ok}/{len(BANK)} correct, wall {time.monotonic() - t0:.1f}s")


def _undef(x):
    s = json.dumps(x, ensure_ascii=False)
    import re
    return json.loads(re.sub(r'"undefined\.[^"]*"', '"undefined.X"', s))


if __name__ == "__main__":
    asyncio.run(main())
