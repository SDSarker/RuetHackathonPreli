"""Live check of the LLM rule compiler (needs ANTHROPIC_API_KEY).

Compiles Night 0's texts plus paraphrases WITHOUT the seed cache, and compares
with the expected rules. Prints the time each compile took.

  python -m tests.compile_check
"""
import asyncio
import json
import os
import tempfile
import time

# never overwrite the seed cache from this script
os.environ["NW_CACHE_FILE"] = os.path.join(tempfile.mkdtemp(), "rule_cache.json")

from backend import compiler  # noqa: E402

A = {"when": {"all": [{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                      {"fact": "counterparty.is_new", "op": "eq", "value": True},
                      {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                               {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
     "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True}
B = {"when": {"all": [{"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                      {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
     "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False}

CASES = [
    ("Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules.", A),
    ("If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.", B),
    ("Hold it for the analysts as mule activity, and keep checking the rest, when the number of different accounts that sent transfers to the same payee account in the 15 minutes before this event, counting this one, is 3 or more.",
     {"when": {"fact": "f.senders_15m", "op": "gte", "value": 3}, "decision": "HOLD",
      "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}),
    ("If it is not the case that the merchant's country is one of these: \"BD\", and the card was used online, decline it as card testing and don't check any further rules.",
     {"when": {"all": [{"not": {"fact": "event.merchant.country", "op": "in", "value": ["BD"]}},
                       {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"}]},
      "decision": "DECLINE", "reason": "CARD_TESTING", "freeze": False, "stop": True}),
    ("When the memo contains any of these, ignoring case: \"invest\", \"bonus\", \"লাভ\", and the customer is aged 60 or more, hold it for the analysts as a social engineering scam, and keep checking the rest.",
     {"when": {"all": [{"fact": "event.memo", "op": "contains_any", "value": ["invest", "bonus", "লাভ"]},
                       {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}]},
      "decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False, "stop": False}),
    ("If the customer's risk score is more than 80, decline it with no fraud reason and don't check any further rules.",
     None),  # undefined fact: any "unknown.*" leaf with gt 80 is fine
]


def canon(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False)


async def main():
    compiler._cache.clear()
    ok = 0
    for text, want in CASES:
        t0 = time.monotonic()
        try:
            got = await compiler.compile_text(text, time.monotonic() + 7.5)
        except Exception as e:
            print(f"ERROR ({time.monotonic()-t0:.1f}s): {e}\n  {text[:90]}")
            continue
        dt = time.monotonic() - t0
        if want is None:
            leaf = got["when"]
            good = (leaf.get("fact", "").startswith("unknown.") and leaf.get("op") == "gt"
                    and leaf.get("value") == 80 and got["decision"] == "DECLINE")
        else:
            good = canon(got) == canon(want)
        ok += good
        print(f"{'ok  ' if good else 'DIFF'} {dt:4.1f}s  {text[:70]}...")
        if not good:
            print("   got :", canon(got))
            print("   want:", canon(want))
    print(f"{ok}/{len(CASES)} correct")


if __name__ == "__main__":
    asyncio.run(main())
