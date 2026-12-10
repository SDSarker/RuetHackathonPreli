"""Deterministic parser for the desk's spoken rules (Rule Language 1.7).

It is a backtracking phrase parser: the outcome words are fixed by the conventions,
grouping words ("both ... and", "either ... or", "N things:", "it is not the case that")
build the tree, and each leaf is "<subject> <comparator> <value>" where the subject is
linked to exactly one keyword of the table. When anything is not understood it returns
None, and the caller falls back to (or prefers) the LLM translation.
"""
from __future__ import annotations

import re
from functools import lru_cache

from .feature_table import FEATURES

REASON_PHRASES = [
    (r"account takeover", "ACCOUNT_TAKEOVER"),
    (r"mule activity", "MULE_ACTIVITY"),
    (r"social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    (r"card testing", "CARD_TESTING"),
    (r"dormant reactivation", "DORMANT_REACTIVATION"),
    (r"no fraud reason", "NONE"),
]

KINDS = r"(?:an?\s+)?(?:transfers?|mfs cash-?outs?|card payments?|bill payments?)"
OUT_LIST = re.compile(r"\(?\s*" + r"(?:" + KINDS + r"(?:\s*,\s*(?:or\s+|and\s+)?|\s+(?:or|and)\s+)){3}" + KINDS + r"\s*\)?")
TR_MFS = re.compile(r"\(?(?:transfers?|mfs cash-?outs?)\s*,?\s+(?:or|and)\s+(?:an?\s+)?(?:transfers?|mfs cash-?outs?)\)?")
TR_LOGIN = re.compile(r"\(?(?:transfers?|log-?ins?)\s*,?\s+(?:or|and)\s+(?:an?\s+)?(?:transfers?|log-?ins?)\)?")
LOGIN_TR = TR_LOGIN

ENUM_WORDS = {
    # rails
    "npsb": "NPSB", "beftn": "BEFTN", "rtgs": "RTGS", "internal": "INTERNAL",
    # entry modes
    "online": "ONLINE", "pos": "POS", "point of sale": "POS", "a point of sale": "POS",
    # verdicts
    "fraud": "FRAUD", "legit": "LEGIT",
    # segments
    "student": "STUDENT", "students": "STUDENT", "salaried": "SALARIED",
    "business": "BUSINESS", "elderly": "ELDERLY", "expat family": "EXPAT_FAMILY",
    "expat_family": "EXPAT_FAMILY", "expat families": "EXPAT_FAMILY", "general": "GENERAL",
    # event types
    "transfer": "TRANSFER", "a transfer": "TRANSFER", "mfs cash-out": "MFS_CASHOUT",
    "an mfs cash-out": "MFS_CASHOUT", "card payment": "CARD_TXN", "a card payment": "CARD_TXN",
    "bill payment": "BILL_PAY", "a bill payment": "BILL_PAY", "login": "LOGIN",
    "salary credit": "SALARY_CREDIT", "incoming remittance": "REMITTANCE_IN",
}
UPPER_ENUMS = {
    "NPSB", "BEFTN", "RTGS", "INTERNAL", "ONLINE", "POS", "FRAUD", "LEGIT", "STUDENT",
    "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL", "TRANSFER", "MFS_CASHOUT",
    "CARD_TXN", "BILL_PAY", "LOGIN", "SALARY_CREDIT", "REMITTANCE_IN", "SIM_SWAP",
    "DEVICE_CHANGE", "PASSWORD_RESET", "BENEFICIARY_ADD",
}

VAL = r"(§q\d+§|-?\d+|true|false|null)"
UNITS = r"(?:\s+(?:taka|tk|minutes?|days?|times?|ago|percent|%|hours?|payments?|logins?))*"


class _Ctx:
    def __init__(self, quotes):
        self.quotes = quotes
        self.lists: list = []
        self.allow_unknown = False
        self.not_busy: set = set()


_BARE = r"(?:§q\d+§|-?\d+(?:-\d+)?\+?|true|false|null|npsb|beftn|rtgs|internal|online|pos|fraud|legit|student|salaried|business|elderly|general|expat_family|[a-z]+_[a-z_]+)"
_LIST_RE = re.compile(r"((?:is|are) (?:one|none) of|ignoring case|regardless of case|case-insensitively)\s*(?:these|the following)?\s*(?:values)?\s*:?\s*(" + _BARE + r"(?:\s*(?:,\s*(?:or\s+|and\s+)?|or\s+|and\s+)" + _BARE + r")*)(?![a-z0-9§])")


def _protect_lists(low: str, ctx: "_Ctx") -> str:
    def rep(m):
        try:
            vals = [_val(p, ctx) for p in re.split(r"\s*,\s*(?:or\s+|and\s+)?|\s+or\s+|\s+and\s+", m.group(2).strip()) if p.strip()]
        except ValueError:
            return m.group(0)
        ctx.lists.append(vals)
        return f"{m.group(1)} these: §l{len(ctx.lists) - 1}§"
    return _LIST_RE.sub(rep, low)


def _val(tok: str, ctx: _Ctx):
    tok = tok.strip()
    if tok.startswith("§q"):
        return ctx.quotes[int(tok[2:-1])]
    if tok == "true":
        return True
    if tok == "false":
        return False
    if tok == "null":
        return None
    if re.fullmatch(r"-?\d+", tok):
        return int(tok)
    if tok in ENUM_WORDS:
        return ENUM_WORDS[tok]
    if tok.upper() in UPPER_ENUMS:
        return tok.upper()
    if re.fullmatch(r"\d+-\d+|60\+", tok):
        return tok
    raise ValueError(tok)


def _list(s: str, ctx: _Ctx):
    s = s.strip(" .,:;")
    if not s:
        return []
    s = re.sub(r"^(?:these|the following|this)\s*:?\s*", "", s)
    m = re.match(r"^§l(\d+)§\s*$", s)
    if m:
        return list(ctx.lists[int(m.group(1))])
    parts = [p for p in re.split(r"\s*,\s*(?:or\s+|and\s+)?|\s+or\s+|\s+and\s+", s) if p.strip()]
    return [_val(p, ctx) for p in parts]


# ------------------------------------------------------------------ comparators
def _find_comparator(s: str, ctx: _Ctx):
    """Return (op, value, subject, unit_text) or None."""
    m = re.search(r"\b(?:is|are|was|were)?\s*missing or null\b", s)
    if m:
        return "is_missing", None, s[:m.start()] + s[m.end():], ""
    m = re.search(r"\b(?:is\s+|are\s+)?none of an empty list\b.*$", s)
    if m:
        return "not_in", [], s[:m.start()], ""
    m = re.search(r"\b(?:is\s+|are\s+)?one of an empty list\b.*$", s)
    if m:
        return "in", [], s[:m.start()], ""
    m = re.search(r"\bcontains any of an empty list\b.*$", s)
    if m:
        return "contains_any", [], s[:m.start()], ""
    m = re.search(r"\bcontains any of (?:these|the following)\s*,?\s*(?:ignoring case|case-insensitively|regardless of case)\s*:?\s*(.*)$", s)
    if m:
        return "contains_any", _list(m.group(1), ctx), s[:m.start()], ""
    m = re.search(r"\b(?:is|are)\s+none of\s*(.*)$", s)
    if m:
        return "not_in", _list(m.group(1), ctx), s[:m.start()], ""
    m = re.search(r"\b(?:is|are)\s+one of\s*(.*)$", s)
    if m:
        return "in", _list(m.group(1), ctx), s[:m.start()], ""
    m = re.search(r"\b(?:is not equal to|is something other than|is anything other than|does not equal|is not)\s+(?:the number\s+|the string\s+)?(" + VAL[1:-1] + r"|[a-z_+\-]+(?: [a-z]+)?)\b", s)
    if m and not re.search(r"is not the case", s[m.start():m.start() + 25]):
        try:
            return "neq", _val(m.group(1), ctx), s[:m.start()] + s[m.end():], ""
        except ValueError:
            pass

    cands = []
    for op, pat in (
        ("gte", r"\bat least\s+(?:the number\s+)?" + VAL + UNITS),
        ("gte", r"\b(?:the number\s+)?" + VAL + UNITS + r"\s+ormore\b(?:\s+times)?"),
        ("lte", r"\bno more than\s+(?:the number\s+)?" + VAL + UNITS),
        ("lte", r"\bat most\s+(?:the number\s+)?" + VAL + UNITS),
        ("lte", r"\b(?:the number\s+)?" + VAL + UNITS + r"\s+or(?:less|fewer)\b(?:\s+times)?"),
        ("gt", r"(?<!no )\bmore than\s+(?:the number\s+)?" + VAL + UNITS),
        ("lt", r"\b(?:less|fewer) than\s+(?:the number\s+)?" + VAL + UNITS),
    ):
        for m in re.finditer(pat, s):
            cands.append((m.start(), m.end(), op, m.group(1), m.group(0)))
    if cands:
        cands.sort()
        # drop fixed feature-filter amounts (10000 / 100) when there is another comparator
        if len(cands) > 1:
            def is_filter(c):
                return (c[3] == "10000" and c[2] == "gte") or (c[3] == "100" and c[2] == "lte")
            rest = [c for c in cands if not is_filter(c)]
            if len(rest) == 1:
                cands = rest
        if len(cands) != 1:
            # several comparators: prefer the last one (subject usually comes first)
            cands = [cands[-1]]
        st, en, op, v, txt = cands[0]
        return op, _val(v, ctx), s[:st] + " " + s[en:], txt

    m = re.search(r"\b(?:is equal to|equals|is exactly|is|are|was)\s+(?:the number\s+|the string\s+)?(" + VAL[1:-1] + r")(?=\s|$|[,.;])", s)
    if m:
        return "eq", _val(m.group(1), ctx), s[:m.start()] + " " + s[m.end():], ""
    # a published enum value said as a plain word: "the segment is elderly", "the rail is RTGS"
    m = re.search(r"\b(?:is equal to|equals|is exactly|is|are|was)\s+(" + ENUM_EQ + r")(?=\s|$|[,.;])", s)
    if m:
        return "eq", _val(m.group(1), ctx), s[:m.start()] + " " + s[m.end():], ""
    return None


ENUM_EQ = (r"npsb|beftn|rtgs|internal|online|pos|fraud|legit|students?|salaried|business|elderly|"
           r"general|expat[ _]famil(?:y|ies)|\d+-\d+|60\+")


# ------------------------------------------------------------------ features
def _types(s: str):
    t = set()
    if "§out§" in s or "outgoing payment" in s:
        t |= {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
    if "§trmfs§" in s:
        t |= {"TRANSFER", "MFS_CASHOUT"}
    if "§trlogin§" in s:
        t |= {"TRANSFER", "LOGIN"}
    if t:
        return t
    if re.search(r"card payment|card transaction|charges? on (?:the|this) card|payments? (?:on|with) (?:the|this) card", s):
        t.add("CARD_TXN")
    if re.search(r"cash-?outs?|cash out", s):
        t.add("MFS_CASHOUT")
    if re.search(r"bill payments?|bills?\b", s):
        t.add("BILL_PAY")
    if re.search(r"\btransfers?\b", s) and "CARD_TXN" not in t:
        t.add("TRANSFER")
    if re.search(r"log(?:ged)? ?-?in|logins?", s):
        t.add("LOGIN")
    if re.search(r"\bsim\b", s):
        t.add("SIM_SWAP")
    if re.search(r"password", s):
        t.add("PASSWORD_RESET")
    if re.search(r"device change|changed (?:the |their |his |her )?device|moved .*device|new device|switched device", s):
        t.add("DEVICE_CHANGE")
    return t


INC_RE = re.compile(r"(?:including|counting|plus|as well as|along with|together with)\s+(?:this|the current|the present)\b|"
                    r"(?:this|the current) (?:one|event|payment|transfer|cash-out) (?:included|counted|too|as well|also)|"
                    r"also count(?:s|ing)? (?:this|the current)|this one also counts|"
                    r"the current (?:one|event|transfer|payment) (?:also )?counts")
# "not counting this one" contains "counting this": it excludes the current event
EXC_RE = re.compile(r"(?:not|without|before) (?:counting|including) (?:this|the current)|"
                    r"excluding (?:this|the current)|"
                    r"(?:this|the current) (?:one|event|payment|transfer) (?:does not|doesn't|is not|isn't) (?:count|counted|included)")
MINS_SINCE_RE = re.compile(r"^\s*(?:have|has|had)?\s*(?:passed|gone by|elapsed)?\s*since\b")


def _feature(subj: str, unit_txt: str):
    types = _types(subj)
    if not types:
        return None
    if "ago" in unit_txt or re.search(r"minutes (?:since|ago|have passed|had passed|passed)|how (?:many minutes|long) ago|minutes after", subj) \
            or (re.search(r"\bminutes?\b", unit_txt) and MINS_SINCE_RE.search(subj)):
        # the last form: "more than 90 minutes have passed since ..." (the comparator took "minutes")
        kind = "mins_since"
    elif re.search(r"\bdifferent\b|\bdistinct\b|\bunique\b", subj):
        kind = "distinct"
    elif re.search(r"\b(?:sum|total|combined|add up|adds up|added up|altogether)\b", subj):
        kind = "sum"
    elif re.search(r"\b(?:largest|biggest|highest|maximum|max|largest single)\b", subj):
        kind = "max"
    elif re.search(r"\b(?:latest|last|most recent|previous)\b", subj) and re.search(r"memo|method|new device|device id|which device", subj) and not re.search(r"minutes before", subj):
        kind = "last"
    else:
        kind = "count"
    m = re.search(r"(\d+)\s+minutes\s+(?:before|prior|leading|up to)", subj) or \
        re.search(r"(?:last|past|previous|preceding)\s+(\d+)\s+minutes", subj)
    window = int(m.group(1)) if m else None
    device_key = bool(re.search(r"(?:same|this|that|the) device\b|from (?:one|a single) device|device (?:it|this) (?:was|is) made", subj)) \
        and "DEVICE_CHANGE" not in types
    payee_key = bool(re.search(r"payee|same (?:receiving|destination) account|to (?:the same|this) account|receiving account", subj))
    card_key = "CARD_TXN" in types
    failed = bool(re.search(r"\bfail|unsuccessful|did not work|didn't work|wrong", subj))
    success = bool(re.search(r"\bsuccessful|succeeded|\bworked\b|successfully", subj)) and not failed
    big = bool(re.search(r"10000", subj))
    small = bool(re.search(r"\b100\b", subj))
    new_payee = bool(re.search(r"never paid|not paid before|new payees?|first[- ]time", subj))
    inc = bool(INC_RE.search(subj)) and not EXC_RE.search(subj)
    # whose events are counted: "the account ..." and "the customer ..." are different keys
    owner_txt = re.sub(r"payee(?:'s)? accounts?|receiving accounts?|different accounts|destination accounts?|"
                       r"(?:to|for) (?:this|the same|that) account", " ", subj)
    card_owner = bool(re.search(r"(?:same|this|that) card\b(?! payments?)|the card's|"
                                r"(?:on|from|of|by) the card\b(?! payments?)", subj))
    acct_owner = bool(re.search(r"\baccount(?:'s)?\b", owner_txt))
    cust_owner = bool(re.search(r"\bcustomer(?:'s)?\b", owner_txt))

    def filt_name(spec):
        f = spec.filt
        if f is None:
            return None
        n = f.__name__ if hasattr(f, "__name__") else ""
        return n

    cands = []
    for name, spec in FEATURES.items():
        if spec.kind != kind or set(spec.types) != types:
            continue
        if kind not in ("last", "mins_since") and spec.window != window:
            continue
        fn = filt_name(spec)
        if spec.key == "device" and not device_key:
            continue
        if spec.key != "device" and device_key and "DEVICE_CHANGE" not in types:
            continue
        if spec.key == "payee" and not payee_key:
            continue
        if spec.key == "card" and not card_key:
            continue
        if spec.key != "card" and card_owner:
            continue
        if spec.key == "customer" and acct_owner and not cust_owner:
            continue
        if spec.key == "account" and cust_owner and not acct_owner:
            continue
        if fn == "_failed" and not failed:
            continue
        if fn == "_succeeded" and not success:
            continue
        if fn is None and (failed or success) and types == {"LOGIN"}:
            continue
        if fn == "<lambda>":
            # amount filters
            if name in ("f.dev_big_60m",) and not big:
                continue
            if name == "f.small_card_10m" and not small:
                continue
        elif fn is None and ((big and "10000" in subj and kind == "count") or (small and kind == "count" and card_key)):
            continue
        if fn == "_first_seen_missing" and not new_payee:
            continue
        if fn is None and new_payee and kind == "sum":
            continue
        if kind == "last":
            fld = spec.field
            if fld == "memo" and "memo" not in subj and "note" not in subj:
                continue
            if fld == "method" and "method" not in subj and "how" not in subj:
                continue
            if fld == "new_device_id" and "device" not in subj:
                continue
        cands.append(name)
    if kind not in ("last", "mins_since"):
        # "counting this one" or not is part of the definition: a feature with the other
        # choice is a different, undefined feature (Rule Language 1.6, item 5)
        cands = [c for c in cands if FEATURES[c].include_current == inc]
    elif len(cands) > 1:
        narrowed = [c for c in cands if FEATURES[c].include_current == inc]
        if narrowed:
            cands = narrowed
    if len(cands) == 1:
        return cands[0]
    if not cands:
        return "undefined.feature"
    return None


# ------------------------------------------------------------------ built-ins & event fields
FIELD_PATTERNS = [
    # specific fields first: the generic device / payee / beneficiary patterns come later
    (r"old device", "event.old_device_id"),
    (r"new device(?:'s)? (?:id|identifier)|identifier of the new device|id of the new device", "event.new_device_id"),
    (r"(?:saved payee|beneficiary)(?:'s)? account|account (?:id |number )?of the (?:saved payee|beneficiary)", "event.beneficiary.account_id"),
    (r"(?:saved payee|beneficiary)(?:'s)? bank|bank of the (?:saved payee|beneficiary)", "event.beneficiary.bank"),
    (r"(?:saved payee|beneficiary)(?:'s)? name|name of the (?:saved payee|beneficiary)", "event.beneficiary.name"),
    (r"available balance|\bbalance\b|could still spend|can still spend", "account.balance"),
    (r"\bhour\b|o'clock", "txn.hour"),
    (r"per ?cent|percentage|% of", "txn.amount_pct_of_monthly_avg"),
    (r"(?:days ago|days since|how many days).*(?:first paid|first sent|first payment)|(?:first paid|first payment|first sent).*days ago", "counterparty.first_seen_days"),
    (r"beneficiar|saved (?:this|the) payee|added (?:this|the) payee|added .* as a (?:saved )?payee", "counterparty.mins_since_beneficiary_add"),
    (r"fraudster|confirmed .*fraud|confirmed as (?:a )?fraud", "counterparty.confirmed_fraud"),
    (r"never paid|not paid before|new payee|first time pay|payee is new|payee being new", "counterparty.is_new"),
    (r"date .*first paid|first[- ]seen date|date (?:on which|when) .*first", "event.counterparty.first_seen"),
    (r"average monthly|monthly average|usual monthly", "event.customer.avg_monthly_out"),
    (r"last active|since .*last activ|inactive", "event.customer.last_active_days"),
    (r"account (?:was )?opened|account age|age of the account|old is the account|account is .* days old", "event.customer.account_age_days"),
    (r"segment", "event.customer.segment"),
    (r"age band|age group|aged\b|age bracket", "event.customer.age_band"),
    (r"\brail\b", "event.rail"),
    (r"\bmemo\b|\bnote\b", "event.memo"),
    (r"merchant(?:'s)? (?:category|sells)|what the merchant sells|merchant category|kind of merchant", "event.merchant.category"),
    (r"merchant(?:'s)? country|country of the merchant|merchant is (?:based|located)", "event.merchant.country"),
    (r"merchant", "event.merchant.id"),
    (r"entry mode|how the card was used|card was used", "event.entry_mode"),
    (r"bill(?:er)? category|kind of bill|type of bill|bill is for|biller", "event.biller_category"),
    (r"remittance came from|source country|country (?:the|of the) remittance|remittance.*country", "event.source_country"),
    (r"who paid the salary|salary (?:was )?paid by|salary source|source of the salary|employer", "event.source"),
    (r"payee(?:'s)? bank|bank of the payee|receiving bank", "event.counterparty.bank"),
    (r"payee(?:'s)? name|name of the payee", "event.counterparty.name"),
    (r"payee(?:'s)? account|account of the payee|receiving account", "event.counterparty.account_id"),
    (r"saved payee(?:'s)? account|beneficiary account", "event.beneficiary.account_id"),
    (r"\bagent\b", "event.agent_id"),
    (r"\bcard\b(?: id)?", "event.card_id"),
    (r"reset method|password was reset|method", "event.method"),
    (r"usual city|home (?:city|district|area|geo)|lives", "event.customer.home_geo"),
    (r"\bdevice\b", "event.device_id"),
    (r"where .* (?:made|happened)|\bplace\b|\bcity\b|\bdistrict\b|location|\bgeo\b|made from|made in", "event.geo"),
    (r"event type|type of (?:the )?event|kind of event", "event.type"),
    (r"\bamount\b|\bsum of this\b", "event.amount"),
    (r"customer id|customer's id|customer identifier", "event.customer.id"),
    (r"own account|account id|source account", "event.account_id"),
]


def _subject_fact(subj: str, unit_txt: str, op, value):
    s = subj
    if re.search(r"percent|%", unit_txt):
        return "txn.amount_pct_of_monthly_avg"
    if re.search(r"minutes before|minutes ago|minutes since|minutes have passed|last \d+ minutes|past \d+ minutes|\bdifferent\b|\bnumber of\b|how many|\btimes\b|\bsum\b|\btotal\b|largest|biggest|latest|most recent|\bsim\b|password reset|device change", s) \
            or "ago" in unit_txt:
        if re.search(r"beneficiar|saved (?:this|the) payee|added (?:this|the) payee", s):
            return "counterparty.mins_since_beneficiary_add"
        if re.search(r"first paid|first sent", s) and re.search(r"days", s + unit_txt):
            return "counterparty.first_seen_days"
        f = _feature(s, unit_txt)
        if f is not None:
            return f
    if re.search(r"(?:the )?customer's (?:home|usual)|home (?:city|district|area)", s) and isinstance(value, bool):
        return "txn.geo_is_home"
    # "whether this was made in the customer's usual city" is the boolean fact, whatever value
    # type the desk compares it with ("is equal to the string "yes"" never matches, by design)
    if re.search(r"(?:made|happened|done|took place) (?:in|from|at) (?:the customer's|their|his|her) "
                 r"(?:home|usual)", s):
        return "txn.geo_is_home"
    for pat, fact in FIELD_PATTERNS:
        if re.search(pat, s):
            if fact == "event.customer.home_geo" and isinstance(value, bool):
                return "txn.geo_is_home"
            return fact
    return None


IMPLICIT = [
    # (pattern, fact, op, value)
    (r"(?:to )?a payee (?:they|the customer|this customer|he|she) (?:have|has) never paid(?: before)?|never paid (?:this|the) payee before|a new payee|a payee never paid before", "counterparty.is_new", "eq", True),
    (r"(?:to )?a payee (?:they|the customer|this customer) (?:have|has) paid before|a payee (?:they|the customer) already paid", "counterparty.is_new", "eq", False),
    (r"payee (?:has been|was|is) confirmed (?:as )?(?:a )?fraud(?:ster)?|confirmed fraudster|"
     r"payee (?:that |whom )?(?:the )?(?:bank's )?analysts? (?:have|has|had) confirmed (?:as )?(?:an? )?fraud(?:ster)?|"
     r"analysts? (?:have|has|had) confirmed (?:this|the) payee (?:as )?(?:an? )?fraud(?:ster)?",
     "counterparty.confirmed_fraud", "eq", True),
    (r"(?:made|happens?|happened|done) (?:in|from) (?:the customer's|their|his|her) (?:home|usual) (?:city|district|area|place)", "txn.geo_is_home", "eq", True),
    (r"(?:made|happens?|happened|done) (?:outside|away from) (?:the customer's|their|his|her) (?:home|usual) (?:city|district|area|place)", "txn.geo_is_home", "eq", False),
]

ENUM_IMPLICIT = [
    (r"(?:sent|made|paid|going|goes) (?:by|over|via|on|through) (npsb|beftn|rtgs|internal)\b|\b(npsb|beftn|rtgs|internal) (?:transfer|rail)", "event.rail"),
    (r"\b(elderly|student|salaried|business|general|expat family|expat_family)(?: segment)? customers?\b|customers? (?:in|from) the (elderly|student|salaried|business|general|expat family|expat_family) segment", "event.customer.segment"),
    (r"\b(online)\b|\b(?:at )?(a point of sale|point of sale|pos)\b", "event.entry_mode"),
]


def _leaf(s: str, ctx: _Ctx):
    s0 = s.strip(" ,.;:")
    s = re.sub(r"^(?:and|or|also|then|that|if|when)\s+", "", s0)
    s = re.sub(r"^(?:on top of (?:both of )?(?:those|that|these|this)|in addition|as well|on top),?\s+", "", s)
    if not s:
        return None
    # age bands said in words
    m = re.search(r"aged (\d+) or(?:more|older)", s)
    if m and m.group(1) == "60":
        rest = s[:m.start()] + s[m.end():]
        neg = bool(re.search(r"\bnot\b", rest))
        return {"fact": "event.customer.age_band", "op": "neq" if neg else "eq", "value": "60+"}
    m = re.search(r"aged (\d+) ?(?:-|to) ?(\d+)", s)
    if m:
        return {"fact": "event.customer.age_band", "op": "eq", "value": f"{m.group(1)}-{m.group(2)}"}
    try:
        cmp_ = _find_comparator(s, ctx)
    except ValueError:
        return None
    if cmp_ is None:
        for pat, fact, op, val in IMPLICIT:
            if re.search(pat, s):
                return {"fact": fact, "op": op, "value": val}
        for pat, fact in ENUM_IMPLICIT:
            m = re.search(pat, s)
            if m:
                word = next(g for g in m.groups() if g)
                return {"fact": fact, "op": "eq", "value": ENUM_WORDS.get(word, word.upper())}
        m = re.search(r"(?:it is|it's|this is|the event is) (an? [a-z\- ]+?)$", s)
        if m and m.group(1) in ENUM_WORDS:
            return {"fact": "event.type", "op": "eq", "value": ENUM_WORDS[m.group(1)]}
        return None
    op, value, subj, unit_txt = cmp_
    fact = _subject_fact(subj, unit_txt, op, value)
    if fact is None and ctx.allow_unknown:
        fact = _unknown_fact(subj)
    if fact is None:
        return None
    return {"fact": fact, "op": op, "value": value}


_UNKNOWN_SUBJ = re.compile(r"^(?:the |this |its |their )?(?:(?:customer|account|payee|merchant|card|device)'s )?"
                           r"([a-z][a-z ]{1,40}?)$")
_STOP = re.compile(r"\b(?:and|or|not|if|when|than|both|either|case|it|is|are|was|were|has|have|had|made|"
                   r"minutes?|times?|number|count|sum|total)\b|§")


def _unknown_fact(subj: str):
    """A plain noun phrase the keyword table does not define ("the customer's risk score")
    reads a missing fact (Rule Language 1.6, item 5)."""
    subj = re.sub(r"\s+", " ", subj).strip(" ,.;:")
    subj = re.sub(r"\s+(?:is|are|was|were)$", "", subj)
    m = _UNKNOWN_SUBJ.match(subj)
    if not m or _STOP.search(m.group(1)) or len(m.group(1).split()) > 4:
        return None
    return "unknown." + m.group(1).strip().replace(" ", "_")


# ------------------------------------------------------------------ grouping
NUM_WORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
SEP = re.compile(r"\s*;\s*(?:and\s+|or\s+)?|\s*,\s*(?:and\s+|or\s+)?(?:also\s+)?|\s+and\s+|\s+or\s+")


def _parse(s: str, ctx: _Ctx, depth=0):
    s = s.strip(" ,.;:")
    s = re.sub(r"^(?:and|also|then|if|when|whenever)\s+", "", s).strip(" ,.;:")
    s = re.sub(r"^(?:on top of (?:both of |all of )?(?:those|that|these|this)|in addition|on top of that|as well as that|plus),?\s+", "", s)
    if depth > 8 or not s:
        return None
    m = re.match(r"^(?:it is|it's) not the case that\s+(.*)$", s)
    if m:
        # Without a grouping word right after it ("both", "either", "any/all of", "N things")
        # the not covers only the next condition: "not A, and B" is all(not A, B).
        grouped = re.match(r"^(?:both|either|all|any|each|at least one|one of|"
                           r"(?:two|three|four|five|six|\d+) things)\b", m.group(1))
        if not grouped and s not in ctx.not_busy:
            ctx.not_busy.add(s)
            try:
                for joiner, key in (("and", "all"), ("or", "any")):
                    parts = _split(s, ctx, depth, None, joiner=joiner)
                    if parts and len(parts) >= 2:
                        return {key: parts}
            finally:
                ctx.not_busy.discard(s)
        c = _parse(m.group(1), ctx, depth + 1)
        return {"not": c} if c is not None else None
    if re.match(r"^(?:all|each) of an empty list of conditions", s):
        return {"all": []}
    if re.match(r"^(?:any|at least one|one)(?: one)? of an empty list of conditions", s):
        return {"any": []}
    m = re.match(r"^(?:(two|three|four|five|six|\d+) things(?: come together| are all true| are true| hold| all hold| happen together)?|all of (?:these|the following)(?: conditions)?(?: are (?:met|true)| hold)?|all (?:these|the following) (?:are true|hold))\s*:\s*(.*)$", s)
    if m:
        n = m.group(1)
        n = NUM_WORDS.get(n, int(n) if n and n.isdigit() else None)
        parts = _semicolon_list(m.group(2), ctx, depth, n) or _split(m.group(2), ctx, depth, n)
        return {"all": parts} if parts else None
    m = re.match(r"^(?:any (?:one )?of (?:these|the following)(?: conditions)?(?: is true| holds)?|at least one of (?:these|the following)(?: is true| holds)?|one of (?:these|the following) (?:is true|holds))\s*:\s*(.*)$", s)
    if m:
        parts = _semicolon_list(m.group(1), ctx, depth, None) or _split(m.group(1), ctx, depth, None)
        return {"any": parts} if parts else None
    m = re.match(r"^both\s+(.*)$", s)
    if m:
        parts = _split(m.group(1), ctx, depth, 2, joiner="and")
        if parts:
            return {"all": parts}
    m = re.match(r"^either\s+(.*)$", s)
    if m:
        parts = _split(m.group(1), ctx, depth, 2, joiner="or")
        if parts:
            return {"any": parts}
    # top-level list joined by "and" (all) or "or" (any); else a single leaf
    for joiner, key in (("and", "all"), ("or", "any")):
        parts = _split(s, ctx, depth, None, joiner=joiner)
        if parts and len(parts) >= 2:
            return {key: parts}
    return _leaf(s, ctx)


def _semicolon_list(s: str, ctx: _Ctx, depth: int, n):
    """A spoken list whose items are separated by ';' ("any one of these: A; B; or C").

    Splitting on ';' first keeps the commas, 'and' and 'or' inside each item (lists of
    payment kinds, "X or more") from being read as separators. None if it does not apply.
    """
    if ";" not in s:
        return None
    items = [re.sub(r"^(?:and|or)\s+", "", p.strip(" ,.:")) for p in s.split(";")]
    items = [p for p in items if p]
    if len(items) < 2 or (n is not None and len(items) != n):
        return None
    parts = [_parse(p, ctx, depth + 1) for p in items]
    return None if any(p is None for p in parts) else parts


def _split(s: str, ctx: _Ctx, depth: int, n, joiner=None):
    """Split s into parts that each parse. Backtracking over separator positions."""
    s = s.strip(" ,.;:")
    seps = [(m.start(), m.end(), m.group(0)) for m in SEP.finditer(s)]
    if joiner == "and":
        seps = [x for x in seps if " or " not in x[2] and not x[2].strip().startswith("or")]
    elif joiner == "or":
        seps = [x for x in seps if " and " not in x[2]]

    @lru_cache(maxsize=None)
    def go(start: int, need):
        rest = s[start:]
        if need == 1 or need is None:
            whole = _parse(rest, ctx, depth + 1)
            if whole is not None and need == 1:
                return (whole,)
            if whole is not None and need is None and start > 0:
                return (whole,)
        if need == 1:
            return None
        for st, en, _ in seps:
            if st <= start:
                continue
            head = _parse(s[start:st], ctx, depth + 1)
            if head is None:
                continue
            tail = go(en, None if need is None else need - 1)
            if tail is not None:
                return (head,) + tail
        return None

    res = go(0, n)
    if res is None or len(res) < 2:
        return None
    return list(res)


# ------------------------------------------------------------------ entry point
def parse_rule(text: str) -> dict | None:
    quotes: list[str] = []

    def q(m):
        quotes.append(m.group(1))
        return f" §q{len(quotes) - 1}§ "

    t = text.replace("“", '"').replace("”", '"').replace("’", "'")
    t = re.sub(r'"([^"]*)"', q, t)
    low = t.lower()
    low = re.sub(r"\s+", " ", low)
    low = re.sub(r"the string (§q\d+§)", r"\1", low)
    low = re.sub(r"the number (-?\d+)", r"\1", low)
    low = OUT_LIST.sub(" §out§ ", low)
    low = TR_MFS.sub(" §trmfs§ ", low)
    low = TR_LOGIN.sub(" §trlogin§ ", low)
    low = re.sub(r"\s+or\s+(more|less|fewer|older)\b", r" or\1", low)
    low = re.sub(r",\s+(?=(?:not |without )?(?:counting|including) (?:this|the current)\b|excluding (?:this|the current)\b)",
                 " ", low)
    low = re.sub(r"\s+", " ", low)
    ctx = _Ctx(quotes)
    low = _protect_lists(low, ctx)

    # outcome
    decisions = set(re.findall(r"\b(approve|hold|decline)\s+(?:it|the (?:event|payment|transaction|transfer))\b", low))
    if len(decisions) != 1:
        return None
    decision = decisions.pop().upper()
    reasons = [code for pat, code in REASON_PHRASES if re.search(pat, low)]
    if len(reasons) != 1:
        return None
    freeze = bool(re.search(r"freeze the account", low))
    if re.search(r"(?:don't|do not|dont) check any (?:further|more) rules", low):
        stop = True
    elif re.search(r"keep checking the rest", low):
        stop = False
    else:
        return None

    cond = low
    for pat in (
        r"(?:,\s*|\.\s*)?(?:and\s+)?(?:then\s+)?(?:approve|hold|decline)\s+(?:it|the (?:event|payment|transaction|transfer))(?:\s+for\s+(?:the\s+)?analysts?(?:\s+to\s+review)?)?(?:\s*,?\s*(?:as\s+(?:an?\s+)?(?:account takeover|mule activity|social engineering scam|card testing|dormant reactivation)|with\s+no\s+fraud\s+reason))?",
        r"(?:,\s*)?(?:and\s+)?freeze\s+the\s+account",
        r"(?:,\s*|\.\s*)?(?:and\s+)?(?:once\s+(?:that|it|this|the rule)\s+matches,?\s*|when\s+(?:that|it|this)\s+matches,?\s*|if\s+(?:that|it|this)\s+matches,?\s*)?(?:don't|do not|dont)\s+check\s+any\s+(?:further|more)\s+rules",
        r"(?:,\s*|\.\s*)?(?:and\s+)?(?:once\s+(?:that|it|this)\s+matches,?\s*)?keep\s+checking\s+the\s+rest",
    ):
        cond = re.sub(pat, " ", cond)
    cond = re.sub(r"\s+", " ", cond).strip(" ,.;:")
    cond = re.sub(r"\bthen$", "", cond).strip(" ,.;:")
    cond = re.sub(r"^(?:if|when|whenever|in case)\s+", "", cond)
    cond = re.sub(r"^(?:it )?(?:when|if)\s+", "", cond)
    cond = cond.strip(" ,.;:")
    when = _parse(cond, ctx)
    if when is None:
        # second pass: let a plain subject the table does not define read a missing fact
        ctx.allow_unknown = True
        when = _parse(cond, ctx)
    if when is None:
        return None
    when = _flatten(when)
    return {"when": when, "decision": decision, "reason": reasons[0], "freeze": freeze, "stop": stop}


def _flatten(c):
    for k in ("all", "any"):
        if k in c:
            out = []
            for x in c[k]:
                x = _flatten(x)
                if k in x and len(x) == 1:
                    out.extend(x[k])
                else:
                    out.append(x)
            return {k: out}
    if "not" in c:
        return {"not": _flatten(c["not"])}
    return c
