"""Facts and features (Rule Language §1.5, §1.6 and §2).

MISSING is the one sentinel for "missing or null". Every keyword the table
defines is computed here; any other name reads as MISSING.
"""
import unicodedata
from datetime import date, timedelta, timezone

DHAKA = timezone(timedelta(hours=6))


class _Missing:
    def __repr__(self):
        return "MISSING"


MISSING = _Missing()

OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
TR = {"TRANSFER"}
MFS = {"MFS_CASHOUT"}
CARD = {"CARD_TXN"}
LOGIN = {"LOGIN"}

# --- event fields the keyword table defines ---------------------------------
EVENT_FIELDS = {
    "event.type", "event.amount", "event.account_id", "event.customer.id",
    "event.customer.segment", "event.customer.age_band", "event.customer.account_age_days",
    "event.customer.last_active_days", "event.customer.avg_monthly_out",
    "event.customer.home_geo", "event.geo", "event.device_id", "event.rail", "event.memo",
    "event.counterparty.account_id", "event.counterparty.bank", "event.counterparty.name",
    "event.counterparty.first_seen", "event.agent_id", "event.card_id", "event.merchant.id",
    "event.merchant.category", "event.merchant.country", "event.entry_mode",
    "event.biller_category", "event.source", "event.source_country", "event.success",
    "event.old_device_id", "event.new_device_id", "event.method",
    "event.beneficiary.account_id", "event.beneficiary.bank", "event.beneficiary.name",
    "event.ref_seq", "event.verdict",
}

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


def get_path(ev, path):
    """Dotted path into an event dict. MISSING when absent or null."""
    cur = ev
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    return MISSING if cur is None else cur


# --- feature specs -----------------------------------------------------------
KEYS = {
    "account": "account_id",
    "customer": "customer.id",
    "card": "card_id",
    "device": "device_id",
    "payee": "counterparty.account_id",
}


class Feature:
    def __init__(self, agg, types, key, window=None, inc=False, field=None, flt=None):
        self.agg = agg            # count | distinct | sum | max | latest | since
        self.types = types
        self.key = KEYS[key]
        self.window = window      # minutes, or None for "latest earlier"
        self.inc = inc            # does the current event count if it qualifies
        self.field = field
        self.flt = flt


def _failed(ev):
    return ev.get("success") is False


def _succeeded(ev):
    return ev.get("success") is True


def _big(ev):
    a = ev.get("amount")
    return type(a) is int and a >= 10000


def _small(ev):
    a = ev.get("amount")
    return type(a) is int and a <= 100


def _new_payee(ev):
    return get_path(ev, "counterparty.first_seen") is MISSING


FEATURES = {
    "f.agents_90m": Feature("distinct", MFS, "account", 90, True, "agent_id"),
    "f.bills_20m": Feature("count", {"BILL_PAY"}, "account", 20),
    "f.card_30m": Feature("count", CARD, "card", 30),
    "f.card_cnt_5m": Feature("count", CARD, "card", 5),
    "f.card_count_10m": Feature("count", CARD, "card", 10),
    "f.card_max_120m": Feature("max", CARD, "card", 120, True),
    "f.card_max_30m": Feature("max", CARD, "card", 30),
    "f.card_txn_15m": Feature("count", CARD, "card", 15),
    "f.cash_count_60m": Feature("count", MFS, "customer", 60),
    "f.cash_max_45m": Feature("max", MFS, "account", 45),
    "f.cashouts_10m": Feature("count", MFS, "account", 10),
    "f.cp_senders_30m": Feature("distinct", TR, "payee", 30, True, "account_id"),
    "f.cust_amt_60m": Feature("sum", {"TRANSFER", "LOGIN"}, "customer", 60),
    "f.dev_big_60m": Feature("count", {"TRANSFER", "MFS_CASHOUT"}, "device", 60, flt=_big),
    "f.dev_fail_30m": Feature("count", LOGIN, "device", 30, flt=_failed),
    "f.dev_people_60m": Feature("distinct", {"LOGIN", "TRANSFER"}, "device", 60, False, "customer.id"),
    "f.devices_60m": Feature("distinct", LOGIN, "customer", 60, False, "device_id"),
    "f.failed_25m": Feature("count", LOGIN, "customer", 25, flt=_failed),
    "f.last_memo": Feature("latest", TR, "account", field="memo"),
    "f.last_out_memo": Feature("latest", {"TRANSFER", "MFS_CASHOUT"}, "account", field="memo"),
    "f.last_reset_method": Feature("latest", {"PASSWORD_RESET"}, "customer", field="method"),
    "f.mins_since_device_change": Feature("since", {"DEVICE_CHANGE"}, "customer"),
    "f.mins_since_fail": Feature("since", LOGIN, "customer", flt=_failed),
    "f.mins_since_login": Feature("since", LOGIN, "customer", flt=_succeeded),
    "f.mins_since_out": Feature("since", OUT, "account"),
    "f.mins_since_reset": Feature("since", {"PASSWORD_RESET"}, "customer"),
    "f.mins_since_sim_swap": Feature("since", {"SIM_SWAP"}, "customer"),
    "f.new_device": Feature("latest", {"DEVICE_CHANGE"}, "customer", field="new_device_id"),
    "f.out_cnt_60m": Feature("count", OUT, "account", 60),
    "f.out_new_sum_90m": Feature("sum", TR, "account", 90, flt=_new_payee),
    "f.out_sum_30m_inc": Feature("sum", OUT, "account", 30, True),
    "f.payers_60m": Feature("distinct", TR, "payee", 60, False, "account_id"),
    "f.senders_15m": Feature("distinct", TR, "payee", 15, True, "account_id"),
    "f.senders_to_cp_60m": Feature("distinct", TR, "payee", 60, True, "account_id"),
    "f.small_card_10m": Feature("count", CARD, "card", 10, flt=_small),
    "f.tr_max_60m": Feature("max", TR, "account", 60),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = Feature("count", LOGIN, "customer", _n, flt=_failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = Feature("count", OUT, "account", _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = Feature("sum", OUT, "account", _n)

KNOWN_FACTS = EVENT_FIELDS | BUILTINS | set(FEATURES)


def _typed(v):
    """Values of different JSON types differ (True is not 1)."""
    return (type(v).__name__, v)


def compute_feature(spec: Feature, cur: dict, cur_ts, history):
    key_val = get_path(cur, spec.key)
    if key_val is MISSING:
        return MISSING
    lo = cur_ts - timedelta(minutes=spec.window) if spec.window is not None else None

    items = []
    for h in history:
        ev = h.ev
        if ev["type"] not in spec.types:
            continue
        if get_path(ev, spec.key) != key_val or get_path(ev, spec.key) is MISSING:
            continue
        if type(get_path(ev, spec.key)) is not type(key_val):
            continue
        if spec.flt is not None and not spec.flt(ev):
            continue
        if lo is not None and not (lo <= h.ts <= cur_ts):
            continue
        items.append((h.ts, ev))
    if spec.inc and cur["type"] in spec.types and (spec.flt is None or spec.flt(cur)):
        items.append((cur_ts, cur))

    agg = spec.agg
    if agg == "count":
        return len(items)
    if agg == "distinct":
        vals = set()
        for _, ev in items:
            v = get_path(ev, spec.field)
            if v is not MISSING:
                vals.add(_typed(v))
        return len(vals)
    if agg == "sum":
        return sum(ev["amount"] for _, ev in items if type(ev.get("amount")) is int)
    if agg == "max":
        amts = [ev["amount"] for _, ev in items if type(ev.get("amount")) is int]
        return max(amts) if amts else MISSING
    if not items:
        return MISSING
    ts, ev = items[-1]
    if agg == "latest":
        return get_path(ev, spec.field)
    if agg == "since":
        return int((cur_ts - ts).total_seconds()) // 60
    raise RuntimeError(agg)


class FactContext:
    """Lazily computes facts for one money-out event, with caching."""

    def __init__(self, session, ev, ts):
        self.s = session
        self.ev = ev
        self.ts = ts
        self.cache = {}

    def get(self, name):
        if name in self.cache:
            return self.cache[name]
        v = self._compute(name)
        self.cache[name] = v
        return v

    def _compute(self, name):
        ev = self.ev
        if name.startswith("event."):
            if name not in EVENT_FIELDS:
                return MISSING
            return get_path(ev, name[6:])
        if name in FEATURES:
            return compute_feature(FEATURES[name], ev, self.ts, self.s.history)
        typ = ev["type"]
        out = typ in OUT
        if name == "account.balance":
            return self.s.available.get(ev["account_id"], MISSING) if out else MISSING
        if name == "txn.hour":
            return self.ts.astimezone(DHAKA).hour if out else MISSING
        if name == "txn.geo_is_home":
            geo = get_path(ev, "geo")
            home = get_path(ev, "customer.home_geo")
            if not out or geo is MISSING or home is MISSING:
                return MISSING
            return geo == home
        if name == "txn.amount_pct_of_monthly_avg":
            if not out:
                return MISSING
            avg = get_path(ev, "customer.avg_monthly_out")
            avg = avg if type(avg) is int else 0
            return ev["amount"] * 100 // max(1, avg)
        if typ != "TRANSFER":
            return MISSING
        cp = ev.get("counterparty") or {}
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return MISSING
            return (self.ts.astimezone(DHAKA).date() - date.fromisoformat(fs)).days
        if name == "counterparty.confirmed_fraud":
            return cp.get("account_id") in self.s.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            payee = cp.get("account_id")
            cust = get_path(ev, "customer.id")
            last = None
            for h in self.s.history:
                e = h.ev
                if (e["type"] == "BENEFICIARY_ADD"
                        and get_path(e, "customer.id") == cust
                        and get_path(e, "beneficiary.account_id") == payee):
                    last = h.ts
            if last is None:
                return MISSING
            return int((self.ts - last).total_seconds()) // 60
        return MISSING


# --- condition evaluation (Rule Language §1.3, §1.4) ------------------------

def _jtype(v):
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    if isinstance(v, str):
        return "str"
    if isinstance(v, list):
        return "list"
    if isinstance(v, dict):
        return "obj"
    return "null"


def _nfc_lower(s):
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(fv, op, value):
    if op == "is_missing":
        return fv is MISSING or fv is None
    if fv is MISSING or fv is None:
        return False
    if op in ("eq", "neq"):
        if _jtype(fv) != _jtype(value):
            return False
        return (fv == value) if op == "eq" else (fv != value)
    if op in ("gt", "gte", "lt", "lte"):
        if _jtype(fv) != "num" or _jtype(value) != "num":
            return False
        return {"gt": fv > value, "gte": fv >= value, "lt": fv < value, "lte": fv <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        hit = any(_jtype(e) == _jtype(fv) and e == fv for e in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(fv, str) or not isinstance(value, list):
            return False
        f = _nfc_lower(fv)
        return any(isinstance(e, str) and _nfc_lower(e) in f for e in value)
    return False


def eval_cond(c, ctx: FactContext):
    if "all" in c:
        return all(eval_cond(x, ctx) for x in c["all"])
    if "any" in c:
        return any(eval_cond(x, ctx) for x in c["any"])
    if "not" in c:
        return not eval_cond(c["not"], ctx)
    return eval_leaf(ctx.get(c["fact"]), c["op"], c.get("value"))


def facts_read(c, out: list):
    """Every fact a condition reads, in first-seen order."""
    if "all" in c:
        for x in c["all"]:
            facts_read(x, out)
    elif "any" in c:
        for x in c["any"]:
            facts_read(x, out)
    elif "not" in c:
        facts_read(c["not"], out)
    elif "fact" in c:
        if c["fact"] not in out:
            out.append(c["fact"])
    return out
