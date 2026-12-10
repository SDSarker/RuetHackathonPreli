import pytest

from backend.nlparse.parser import parse_rule

CASES = [
    ('If the amount is at least 50000 Taka, decline it as mule activity and keep checking the rest.',
     {'when': {'fact': 'event.amount', 'op': 'gte', 'value': 50000}, 'decision': 'DECLINE', 'reason': 'MULE_ACTIVITY', 'freeze': False, 'stop': False}),
    ("Hold it for the analysts as card testing, and don't check any further rules, when the card has been used for 3 or more card payments in the 10 minutes before this one.",
     {'when': {'fact': 'f.card_count_10m', 'op': 'gte', 'value': 3}, 'decision': 'HOLD', 'reason': 'CARD_TESTING', 'freeze': False, 'stop': True}),
    ("If the number of card payments of 100 Taka or less on the same card in the 10 minutes before this one is 3 or more, decline it as card testing and freeze the account, and don't check any further rules.",
     {'when': {'fact': 'f.small_card_10m', 'op': 'gte', 'value': 3}, 'decision': 'DECLINE', 'reason': 'CARD_TESTING', 'freeze': True, 'stop': True}),
    ('If the memo contains any of these, ignoring case: "lottery", "prize", "পুরস্কার", hold it for the analysts as a social engineering scam and keep checking the rest.',
     {'when': {'fact': 'event.memo', 'op': 'contains_any', 'value': ['lottery', 'prize', 'পুরস্কার']}, 'decision': 'HOLD', 'reason': 'SOCIAL_ENGINEERING_SCAM', 'freeze': False, 'stop': False}),
    ('If the rail is one of "RTGS" or "NPSB", approve it with no fraud reason and keep checking the rest.',
     {'when': {'fact': 'event.rail', 'op': 'in', 'value': ['RTGS', 'NPSB']}, 'decision': 'APPROVE', 'reason': 'NONE', 'freeze': False, 'stop': False}),
    ("If it is not the case that both the customer's latest SIM swap was 30 minutes ago or less and the payee has been confirmed as a fraudster, approve it with no fraud reason and keep checking the rest.",
     {'when': {'not': {'all': [{'fact': 'f.mins_since_sim_swap', 'op': 'lte', 'value': 30}, {'fact': 'counterparty.confirmed_fraud', 'op': 'eq', 'value': True}]}}, 'decision': 'APPROVE', 'reason': 'NONE', 'freeze': False, 'stop': False}),
    ('Decline it as a dormant reactivation when all of these are met: the customer was last active 365 days ago or more, the amount is more than 20000, and either the transfer is sent by RTGS or the payee\'s bank is "City Bank". Don\'t check any further rules.',
     {'when': {'all': [{'fact': 'event.customer.last_active_days', 'op': 'gte', 'value': 365}, {'fact': 'event.amount', 'op': 'gt', 'value': 20000}, {'any': [{'fact': 'event.rail', 'op': 'eq', 'value': 'RTGS'}, {'fact': 'event.counterparty.bank', 'op': 'eq', 'value': 'City Bank'}]}]}, 'decision': 'DECLINE', 'reason': 'DORMANT_REACTIVATION', 'freeze': False, 'stop': True}),
    ("If the customer's segment is elderly and the payee was added as a beneficiary 30 minutes ago or less, hold it for the analysts as a social engineering scam and keep checking the rest.",
     {'when': {'all': [{'fact': 'event.customer.segment', 'op': 'eq', 'value': 'ELDERLY'}, {'fact': 'counterparty.mins_since_beneficiary_add', 'op': 'lte', 'value': 30}]}, 'decision': 'HOLD', 'reason': 'SOCIAL_ENGINEERING_SCAM', 'freeze': False, 'stop': False}),
    ('If the merchant\'s country is none of these: "BD", hold it as card testing, and keep checking the rest.',
     {'when': {'fact': 'event.merchant.country', 'op': 'not_in', 'value': ['BD']}, 'decision': 'HOLD', 'reason': 'CARD_TESTING', 'freeze': False, 'stop': False}),
    ('If the memo is missing or null, approve it with no fraud reason and keep checking the rest.',
     {'when': {'fact': 'event.memo', 'op': 'is_missing', 'value': None}, 'decision': 'APPROVE', 'reason': 'NONE', 'freeze': False, 'stop': False}),
    ("If whether the payee is new equals the number 1, decline it as mule activity and don't check any further rules.",
     {'when': {'fact': 'counterparty.is_new', 'op': 'eq', 'value': 1}, 'decision': 'DECLINE', 'reason': 'MULE_ACTIVITY', 'freeze': False, 'stop': True}),
    ('If the amount is equal to the string "7000", decline it as mule activity and don\'t check any further rules.',
     {'when': {'fact': 'event.amount', 'op': 'eq', 'value': '7000'}, 'decision': 'DECLINE', 'reason': 'MULE_ACTIVITY', 'freeze': False, 'stop': True}),
    ('If the sum of the amounts of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one, including this one, is 100000 Taka or more, hold it for the analysts as account takeover and keep checking the rest.',
     {'when': {'fact': 'f.out_sum_30m_inc', 'op': 'gte', 'value': 100000}, 'decision': 'HOLD', 'reason': 'ACCOUNT_TAKEOVER', 'freeze': False, 'stop': False}),
    ('If the number of different accounts that sent transfers to the same payee account in the 15 minutes before this one, counting this one, is 3 or more, hold it for the analysts as mule activity and keep checking the rest.',
     {'when': {'fact': 'f.senders_15m', 'op': 'gte', 'value': 3}, 'decision': 'HOLD', 'reason': 'MULE_ACTIVITY', 'freeze': False, 'stop': False}),
    ('If all of an empty list of conditions are met, which is always true, approve it with no fraud reason and keep checking the rest.',
     {'when': {'all': []}, 'decision': 'APPROVE', 'reason': 'NONE', 'freeze': False, 'stop': False}),
    ('If the customer is aged 60 or more and the amount is 80 percent or more of the monthly average, hold it for the analysts as a social engineering scam and keep checking the rest.',
     {'when': {'all': [{'fact': 'event.customer.age_band', 'op': 'eq', 'value': '60+'}, {'fact': 'txn.amount_pct_of_monthly_avg', 'op': 'gte', 'value': 80}]}, 'decision': 'HOLD', 'reason': 'SOCIAL_ENGINEERING_SCAM', 'freeze': False, 'stop': False}),
    ("If the amount as a percentage of the customer's average monthly outgoing amount is 300 or more, hold it for the analysts as account takeover and keep checking the rest.",
     {'when': {'fact': 'txn.amount_pct_of_monthly_avg', 'op': 'gte', 'value': 300}, 'decision': 'HOLD', 'reason': 'ACCOUNT_TAKEOVER', 'freeze': False, 'stop': False}),
    ("If the account's available balance is less than 1000, decline it with no fraud reason and keep checking the rest.",
     {'when': {'fact': 'account.balance', 'op': 'lt', 'value': 1000}, 'decision': 'DECLINE', 'reason': 'NONE', 'freeze': False, 'stop': False}),
    ("If the device has had 2 or more failed logins in the 30 minutes before this event, decline it as account takeover and don't check any further rules.",
     {'when': {'fact': 'f.dev_fail_30m', 'op': 'gte', 'value': 2}, 'decision': 'DECLINE', 'reason': 'ACCOUNT_TAKEOVER', 'freeze': False, 'stop': True}),
    ('If the latest memo on a transfer from the same account contains any of these, ignoring case: "invest", hold it for the analysts as a social engineering scam and keep checking the rest.',
     {'when': {'fact': 'f.last_memo', 'op': 'contains_any', 'value': ['invest']}, 'decision': 'HOLD', 'reason': 'SOCIAL_ENGINEERING_SCAM', 'freeze': False, 'stop': False}),
    # number-first "minutes have passed since ..." (the comparator takes the word "minutes")
    ("If more than 90 minutes have passed since the customer's latest successful login, hold it for the analysts as an account takeover and keep checking the rest.",
     {'when': {'fact': 'f.mins_since_login', 'op': 'gt', 'value': 90}, 'decision': 'HOLD', 'reason': 'ACCOUNT_TAKEOVER', 'freeze': False, 'stop': False}),
    ("If 5 or more minutes have passed since the account's latest earlier outgoing payment (a transfer, MFS cash-out, card payment or bill payment), approve it with no fraud reason and keep checking the rest.",
     {'when': {'fact': 'f.mins_since_out', 'op': 'gte', 'value': 5}, 'decision': 'APPROVE', 'reason': 'NONE', 'freeze': False, 'stop': False}),
    ("If less than 10 minutes have passed since the customer's latest password reset, decline it as an account takeover and don't check any further rules.",
     {'when': {'fact': 'f.mins_since_reset', 'op': 'lt', 'value': 10}, 'decision': 'DECLINE', 'reason': 'ACCOUNT_TAKEOVER', 'freeze': False, 'stop': True}),
    # "not counting this one" excludes the current event
    ("If 3 or more different accounts sent transfers to this payee account in the 60 minutes before this one, not counting this one, hold it for the analysts as mule activity and keep checking the rest.",
     {'when': {'fact': 'f.payers_60m', 'op': 'gte', 'value': 3}, 'decision': 'HOLD', 'reason': 'MULE_ACTIVITY', 'freeze': False, 'stop': False}),
    ("If 3 or more different accounts sent transfers to this payee account in the 60 minutes before this event, counting this one, hold it for the analysts as mule activity and keep checking the rest.",
     {'when': {'fact': 'f.senders_to_cp_60m', 'op': 'gte', 'value': 3}, 'decision': 'HOLD', 'reason': 'MULE_ACTIVITY', 'freeze': False, 'stop': False}),
    # the boolean "made in the customer's usual city", compared with another type on purpose
    ("If whether this was made in the customer's usual city is equal to the string \"yes\", decline it with no fraud reason and keep checking the rest.",
     {'when': {'fact': 'txn.geo_is_home', 'op': 'eq', 'value': 'yes'}, 'decision': 'DECLINE', 'reason': 'NONE', 'freeze': False, 'stop': False}),
    ("If it's a transfer to a payee the bank's analysts have confirmed as a fraudster, decline it as mule activity, freeze the account, and don't check any further rules.",
     {'when': {'fact': 'counterparty.confirmed_fraud', 'op': 'eq', 'value': True}, 'decision': 'DECLINE', 'reason': 'MULE_ACTIVITY', 'freeze': True, 'stop': True}),
    # an enum value said as a plain word
    ("If the rail is RTGS and the amount is 100000 Taka or more, hold it for the analysts as mule activity and keep checking the rest.",
     {'when': {'all': [{'fact': 'event.rail', 'op': 'eq', 'value': 'RTGS'}, {'fact': 'event.amount', 'op': 'gte', 'value': 100000}]}, 'decision': 'HOLD', 'reason': 'MULE_ACTIVITY', 'freeze': False, 'stop': False}),
    # a ';' list whose items contain commas, "and" and "or"
    ("Approve it with no fraud reason and keep checking the rest when any one of these is true: the account made more than 5 outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 15 minutes before this one; the customer's transfers and logins in the 60 minutes before this one add up to more than 90000 Taka; or the hour a clock in Dhaka showed when this happened is more than 22.",
     {'when': {'any': [{'fact': 'f.out_count_15m', 'op': 'gt', 'value': 5}, {'fact': 'f.cust_amt_60m', 'op': 'gt', 'value': 90000}, {'fact': 'txn.hour', 'op': 'gt', 'value': 22}]}, 'decision': 'APPROVE', 'reason': 'NONE', 'freeze': False, 'stop': False}),
]


@pytest.mark.parametrize('text,expected', CASES)
def test_parse(text, expected):
    assert parse_rule(text) == expected


def test_p03_texts():
    import json
    from pathlib import Path
    night = json.loads((Path(__file__).parent.parent / "BYTECITY_AIHackathon_RUET_CSEFEST_2K27" / "problem_set" / "Night_Watch_Night_0.json").read_text())
    r2 = night["deliveries"][4]["event"]["rules"]["rules"]
    ato02 = {"all": [{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                     {"fact": "counterparty.is_new", "op": "eq", "value": True},
                     {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                              {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]}
    assert parse_rule(r2[0]["text"]) == {"when": ato02, "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True}
    first = night["deliveries"][0]["event"]["config"]["rules"]["rules"][0]["text"]
    assert parse_rule(first)["when"] == ato02
    assert parse_rule(r2[1]["text"]) == {"when": {"all": [{"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                                                         {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
                                         "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False}


async def test_fallback_compiles_without_llm(monkeypatch):
    from backend import compiler
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(compiler, "_save_cache", lambda: None)
    text = "If the amount is at least 70000 Taka, hold it for the analysts as mule activity and keep checking the rest."
    compiler._cache.pop(text, None)
    rs = await compiler.compile_ruleset({"default": {"decision": "APPROVE", "reason": "NONE"},
                                         "rules": [{"id": "R", "priority": 1, "enabled": True, "text": text},
                                                   {"id": "Z", "priority": 2, "enabled": True, "text": "gibberish rule"}]})
    assert [r.id for r in rs.rules] == ["R"]
    assert rs.rules[0].when == {"fact": "event.amount", "op": "gte", "value": 70000}
