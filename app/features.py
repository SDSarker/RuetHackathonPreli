"""Facts (event fields, built-ins) and features (f.*) from the night's history.

History entry: dict with keys seq, type, ts (aware datetime), ev (raw event dict).
MISSING is returned for any fact that is absent / null / not applicable / undefined.
"""
from datetime import date, timedelta

from app.validation import MONEY_OUT


class _Missing:
    def __repr__(self):
        return "MISSING"


MISSING = _Missing()

OUT_TYPES = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")


# ---------- key extractors (the value shared with the current event) ----------
def k_account(ev):
    return ev.get("account_id")


def k_customer(ev):
    c = ev.get("customer")
    return c.get("id") if isinstance(c, dict) else None


def k_card(ev):
    return ev.get("card_id")


def k_device(ev):
    return ev.get("device_id")


def k_payee(ev):
    cp = ev.get("counterparty")
    return cp.get("account_id") if isinstance(cp, dict) else None


def g_amount(ev):
    a = ev.get("amount")
    return a if type(a) is int else None


def g_path(*path):
    def get(ev):
        cur = ev
        for p in path:
            if not isinstance(cur, dict) or p not in cur:
                return None
            cur = cur[p]
        return cur

    return get


def _typed(v):
    # values of different types differ (1 vs "1" vs True)
    return (type(v).__name__, v)


# ---------- feature specs ----------
# kind: count | sum | max | distinct | last | since
# fields: types, key, window (minutes or None), include_current, pred, value getter
FEATURES = {}


def _f(name, kind, types, key, window=None, inc=False, pred=None, value=None):
    FEATURES[name] = dict(kind=kind, types=set(types), key=key, window=window,
                          inc=inc, pred=pred, value=value)


_failed = lambda ev: ev.get("success") is False
_succeeded = lambda ev: ev.get("success") is True

_f("f.agents_90m", "distinct", ["MFS_CASHOUT"], k_account, 90, True, value=g_path("agent_id"))
_f("f.bills_20m", "count", ["BILL_PAY"], k_account, 20)
_f("f.card_30m", "count", ["CARD_TXN"], k_card, 30)
_f("f.card_cnt_5m", "count", ["CARD_TXN"], k_card, 5)
_f("f.card_count_10m", "count", ["CARD_TXN"], k_card, 10)
_f("f.card_max_120m", "max", ["CARD_TXN"], k_card, 120, True, value=g_amount)
_f("f.card_max_30m", "max", ["CARD_TXN"], k_card, 30, value=g_amount)
_f("f.card_txn_15m", "count", ["CARD_TXN"], k_card, 15)
_f("f.cash_count_60m", "count", ["MFS_CASHOUT"], k_customer, 60)
_f("f.cash_max_45m", "max", ["MFS_CASHOUT"], k_account, 45, value=g_amount)
_f("f.cashouts_10m", "count", ["MFS_CASHOUT"], k_account, 10)
_f("f.cp_senders_30m", "distinct", ["TRANSFER"], k_payee, 30, True, value=g_path("account_id"))
_f("f.cust_amt_60m", "sum", ["TRANSFER", "LOGIN"], k_customer, 60, value=g_amount)
_f("f.dev_big_60m", "count", ["TRANSFER", "MFS_CASHOUT"], k_device, 60,
   pred=lambda ev: type(ev.get("amount")) is int and ev["amount"] >= 10000)
_f("f.dev_fail_30m", "count", ["LOGIN"], k_device, 30, pred=_failed)
_f("f.dev_people_60m", "distinct", ["LOGIN", "TRANSFER"], k_device, 60, value=g_path("customer", "id"))
_f("f.devices_60m", "distinct", ["LOGIN"], k_customer, 60, value=g_path("device_id"))
_f("f.failed_25m", "count", ["LOGIN"], k_customer, 25, pred=_failed)
for _n in (20, 30, 45, 60):
    _f(f"f.failed_logins_{_n}m", "count", ["LOGIN"], k_customer, _n, pred=_failed)
_f("f.last_memo", "last", ["TRANSFER"], k_account, value=g_path("memo"))
_f("f.last_out_memo", "last", ["TRANSFER", "MFS_CASHOUT"], k_account, value=g_path("memo"))
_f("f.last_reset_method", "last", ["PASSWORD_RESET"], k_customer, value=g_path("method"))
_f("f.mins_since_device_change", "since", ["DEVICE_CHANGE"], k_customer)
_f("f.mins_since_fail", "since", ["LOGIN"], k_customer, pred=_failed)
_f("f.mins_since_login", "since", ["LOGIN"], k_customer, pred=_succeeded)
_f("f.mins_since_out", "since", OUT_TYPES, k_account)
_f("f.mins_since_reset", "since", ["PASSWORD_RESET"], k_customer)
_f("f.mins_since_sim_swap", "since", ["SIM_SWAP"], k_customer)
_f("f.new_device", "last", ["DEVICE_CHANGE"], k_customer, value=g_path("new_device_id"))
_f("f.out_cnt_60m", "count", OUT_TYPES, k_account, 60)
for _n in (10, 15, 20, 25, 30):
    _f(f"f.out_count_{_n}m", "count", OUT_TYPES, k_account, _n)
_f("f.out_new_sum_90m", "sum", ["TRANSFER"], k_account, 90,
   pred=lambda ev: g_path("counterparty", "first_seen")(ev) is None, value=g_amount)
_f("f.out_sum_30m_inc", "sum", OUT_TYPES, k_account, 30, True, value=g_amount)
for _n in (15, 30, 60, 90):
    _f(f"f.out_sum_{_n}m", "sum", OUT_TYPES, k_account, _n, value=g_amount)
_f("f.payers_60m", "distinct", ["TRANSFER"], k_payee, 60, value=g_path("account_id"))
_f("f.senders_15m", "distinct", ["TRANSFER"], k_payee, 15, True, value=g_path("account_id"))
_f("f.senders_to_cp_60m", "distinct", ["TRANSFER"], k_payee, 60, True, value=g_path("account_id"))
_f("f.small_card_10m", "count", ["CARD_TXN"], k_card, 10,
   pred=lambda ev: type(ev.get("amount")) is int and ev["amount"] <= 100)
_f("f.tr_max_60m", "max", ["TRANSFER"], k_account, 60, value=g_amount)

BUILTINS = {
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}

KEYWORDS = set(FEATURES) | BUILTINS


def _mins(later, earlier):
    return int((later - earlier).total_seconds() // 60)


class FactContext:
    """Computes facts for one current event that reached the rule engine."""

    def __init__(self, night, entry):
        self.night = night
        self.entry = entry  # current event entry (not yet in history)
        self.ev = entry["ev"]
        self._cache = {}

    def get(self, name):
        if name in self._cache:
            return self._cache[name]
        v = self._compute(name)
        if v is None:
            v = MISSING
        self._cache[name] = v
        return v

    def _compute(self, name):
        if name.startswith("event."):
            return self._event_path(name[len("event."):])
        if name in FEATURES:
            return self._feature(FEATURES[name])
        if name in BUILTINS:
            return self._builtin(name)
        return None

    def _event_path(self, path):
        cur = self.ev
        for p in path.split("."):
            if not isinstance(cur, dict) or p not in cur:
                return None
            cur = cur[p]
        if isinstance(cur, (dict, list)):
            return None
        return cur

    # ---- built-in facts ----
    def _builtin(self, name):
        ev, t = self.ev, self.entry["type"]
        is_out = t in MONEY_OUT
        cust = ev.get("customer") or {}
        if name == "account.balance":
            if not is_out:
                return None
            return self.night.accounts[ev["account_id"]]["available"]
        if name == "txn.hour":
            return self.entry["ts"].hour if is_out else None
        if name == "txn.geo_is_home":
            if not is_out or ev.get("geo") is None:
                return None
            return ev.get("geo") == cust.get("home_geo")
        if name == "txn.amount_pct_of_monthly_avg":
            if not is_out:
                return None
            avg = cust.get("avg_monthly_out")
            if type(avg) is not int:
                return None
            return (ev["amount"] * 100) // max(1, avg)
        if t != "TRANSFER":
            return None
        cp = ev.get("counterparty") or {}
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return None
            return (self.entry["ts"].date() - date.fromisoformat(fs)).days
        if name == "counterparty.confirmed_fraud":
            return cp.get("account_id") in self.night.confirmed_fraud
        if name == "counterparty.mins_since_beneficiary_add":
            payee = cp.get("account_id")
            cid = cust.get("id")
            for h in reversed(self.night.history):
                if h["type"] != "BENEFICIARY_ADD":
                    continue
                hev = h["ev"]
                if k_customer(hev) == cid and g_path("beneficiary", "account_id")(hev) == payee:
                    return _mins(self.entry["ts"], h["ts"])
            return None
        return None

    # ---- features ----
    def _feature(self, spec):
        key_val = spec["key"](self.ev)
        if key_val is None:
            return None
        kind = spec["kind"]
        t_now = self.entry["ts"]
        types, pred = spec["types"], spec["pred"]

        def qualifies(h):
            if h["type"] not in types:
                return False
            if spec["key"](h["ev"]) != key_val:
                return False
            return pred is None or bool(pred(h["ev"]))

        if kind in ("last", "since"):
            for h in reversed(self.night.history):
                if qualifies(h):
                    if kind == "since":
                        return _mins(t_now, h["ts"])
                    v = spec["value"](h["ev"])
                    return v  # None -> missing
            return None

        lo = t_now - timedelta(minutes=spec["window"])
        pool = [h for h in self.night.history if lo <= h["ts"] <= t_now and qualifies(h)]
        if spec["inc"] and qualifies(self.entry):
            pool.append(self.entry)

        if kind == "count":
            return len(pool)
        if kind == "sum":
            return sum(v for v in (spec["value"](h["ev"]) for h in pool) if v is not None)
        if kind == "max":
            vals = [v for v in (spec["value"](h["ev"]) for h in pool) if v is not None]
            return max(vals) if vals else None
        if kind == "distinct":
            vals = {_typed(v) for v in (spec["value"](h["ev"]) for h in pool) if v is not None}
            return len(vals)
        return None
