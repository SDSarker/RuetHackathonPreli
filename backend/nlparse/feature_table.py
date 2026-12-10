"""Historical features (Rule Language 1.6 + keyword table) and built-in facts (1.5).

History entries are (event_dict, ts_epoch_seconds) for every valid, non-duplicate event
already processed in the night, in seq order.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .common import MISSING, OUT_TYPES, get_path, is_int, parse_date, parse_ts

KEY_PATHS = {
    "account": "account_id",
    "customer": "customer.id",
    "card": "card_id",
    "device": "device_id",
    "payee": "counterparty.account_id",
}


@dataclass(frozen=True)
class Feature:
    kind: str                 # count | distinct | sum | max | last | mins_since
    types: frozenset
    key: str                  # one of KEY_PATHS
    window: int | None = None  # minutes; None for last / mins_since
    include_current: bool = False
    filt: Callable[[dict], bool] | None = None
    field: str | None = None  # distinct / last field path


def _failed(ev):
    return ev.get("success") is False


def _succeeded(ev):
    return ev.get("success") is True


def _amt_at_least(n):
    return lambda ev: is_int(ev.get("amount")) and ev["amount"] >= n


def _amt_at_most(n):
    return lambda ev: is_int(ev.get("amount")) and ev["amount"] <= n


def _first_seen_missing(ev):
    return get_path(ev, "counterparty.first_seen") is MISSING


F = frozenset
OUT = F(OUT_TYPES)
FEATURES: dict[str, Feature] = {
    "f.agents_90m": Feature("distinct", F({"MFS_CASHOUT"}), "account", 90, True, field="agent_id"),
    "f.bills_20m": Feature("count", F({"BILL_PAY"}), "account", 20),
    "f.card_30m": Feature("count", F({"CARD_TXN"}), "card", 30),
    "f.card_cnt_5m": Feature("count", F({"CARD_TXN"}), "card", 5),
    "f.card_count_10m": Feature("count", F({"CARD_TXN"}), "card", 10),
    "f.card_max_120m": Feature("max", F({"CARD_TXN"}), "card", 120, True),
    "f.card_max_30m": Feature("max", F({"CARD_TXN"}), "card", 30),
    "f.card_txn_15m": Feature("count", F({"CARD_TXN"}), "card", 15),
    "f.cash_count_60m": Feature("count", F({"MFS_CASHOUT"}), "customer", 60),
    "f.cash_max_45m": Feature("max", F({"MFS_CASHOUT"}), "account", 45),
    "f.cashouts_10m": Feature("count", F({"MFS_CASHOUT"}), "account", 10),
    "f.cp_senders_30m": Feature("distinct", F({"TRANSFER"}), "payee", 30, True, field="account_id"),
    "f.cust_amt_60m": Feature("sum", F({"TRANSFER", "LOGIN"}), "customer", 60),
    "f.dev_big_60m": Feature("count", F({"TRANSFER", "MFS_CASHOUT"}), "device", 60, filt=_amt_at_least(10000)),
    "f.dev_fail_30m": Feature("count", F({"LOGIN"}), "device", 30, filt=_failed),
    "f.dev_people_60m": Feature("distinct", F({"LOGIN", "TRANSFER"}), "device", 60, field="customer.id"),
    "f.devices_60m": Feature("distinct", F({"LOGIN"}), "customer", 60, field="device_id"),
    "f.failed_25m": Feature("count", F({"LOGIN"}), "customer", 25, filt=_failed),
    "f.last_memo": Feature("last", F({"TRANSFER"}), "account", field="memo"),
    "f.last_out_memo": Feature("last", F({"TRANSFER", "MFS_CASHOUT"}), "account", field="memo"),
    "f.last_reset_method": Feature("last", F({"PASSWORD_RESET"}), "customer", field="method"),
    "f.mins_since_device_change": Feature("mins_since", F({"DEVICE_CHANGE"}), "customer"),
    "f.mins_since_fail": Feature("mins_since", F({"LOGIN"}), "customer", filt=_failed),
    "f.mins_since_login": Feature("mins_since", F({"LOGIN"}), "customer", filt=_succeeded),
    "f.mins_since_out": Feature("mins_since", OUT, "account"),
    "f.mins_since_reset": Feature("mins_since", F({"PASSWORD_RESET"}), "customer"),
    "f.mins_since_sim_swap": Feature("mins_since", F({"SIM_SWAP"}), "customer"),
    "f.new_device": Feature("last", F({"DEVICE_CHANGE"}), "customer", field="new_device_id"),
    "f.out_cnt_60m": Feature("count", OUT, "account", 60),
    "f.out_new_sum_90m": Feature("sum", F({"TRANSFER"}), "account", 90, filt=_first_seen_missing),
    "f.out_sum_30m_inc": Feature("sum", OUT, "account", 30, True),
    "f.payers_60m": Feature("distinct", F({"TRANSFER"}), "payee", 60, field="account_id"),
    "f.senders_15m": Feature("distinct", F({"TRANSFER"}), "payee", 15, True, field="account_id"),
    "f.senders_to_cp_60m": Feature("distinct", F({"TRANSFER"}), "payee", 60, True, field="account_id"),
    "f.small_card_10m": Feature("count", F({"CARD_TXN"}), "card", 10, filt=_amt_at_most(100)),
    "f.tr_max_60m": Feature("max", F({"TRANSFER"}), "account", 60),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = Feature("count", F({"LOGIN"}), "customer", _n, filt=_failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = Feature("count", OUT, "account", _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = Feature("sum", OUT, "account", _n)

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}

# Event fields defined by the keyword table. Anything else reads as missing.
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

KNOWN_FACTS = set(FEATURES) | BUILTINS | EVENT_FIELDS


def _typed(v):
    """Distinct-count key: values of different JSON types differ."""
    return (type(v).__name__ if not isinstance(v, bool) else "bool", v)


def compute_feature(name: str, ev: dict, t: float, history: list) -> object:
    spec = FEATURES.get(name)
    if spec is None:
        return MISSING
    key_path = KEY_PATHS[spec.key]
    key = get_path(ev, key_path)
    if key is MISSING:
        return MISSING

    def matches(e) -> bool:
        if e.get("type") not in spec.types:
            return False
        k = get_path(e, key_path)
        if k is MISSING or _typed(k) != _typed(key):
            return False
        return spec.filt is None or spec.filt(e)

    if spec.kind in ("last", "mins_since"):
        for e, te in reversed(history):
            if matches(e):
                if spec.kind == "mins_since":
                    return int((t - te) // 60)
                return get_path(e, spec.field)
        return MISSING

    lo = t - spec.window * 60
    items = [e for e, te in history if lo <= te <= t and matches(e)]
    if spec.include_current and matches(ev):
        items.append(ev)

    if spec.kind == "count":
        return len(items)
    if spec.kind == "sum":
        return sum(e["amount"] for e in items if is_int(e.get("amount")))
    if spec.kind == "max":
        amts = [e["amount"] for e in items if is_int(e.get("amount"))]
        return max(amts) if amts else MISSING
    if spec.kind == "distinct":
        vals = set()
        for e in items:
            v = get_path(e, spec.field)
            if v is not MISSING:
                vals.add(_typed(v))
        return len(vals)
    return MISSING


def compute_builtin(name: str, ev: dict, t: float, history: list, ctx: dict) -> object:
    """ctx: {'balance': int, 'fraud_payees': set} for the current account."""
    typ = ev.get("type")
    out = typ in OUT_TYPES
    if name == "account.balance":
        return ctx["balance"] if out else MISSING
    if name == "txn.hour":
        return parse_ts(ev["ts"]).hour if out else MISSING
    if name == "txn.geo_is_home":
        geo = get_path(ev, "geo")
        home = get_path(ev, "customer.home_geo")
        if not out or geo is MISSING or home is MISSING:
            return MISSING
        return geo == home
    if name == "txn.amount_pct_of_monthly_avg":
        if not out or not is_int(ev.get("amount")):
            return MISSING
        avg = get_path(ev, "customer.avg_monthly_out")
        avg = avg if is_int(avg) else 0
        return (ev["amount"] * 100) // max(1, avg)
    if typ != "TRANSFER":
        return MISSING
    cp = ev.get("counterparty") or {}
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        d = parse_date(cp.get("first_seen"))
        if d is None:
            return MISSING
        return (parse_ts(ev["ts"]).date() - d).days
    if name == "counterparty.confirmed_fraud":
        return cp.get("account_id") in ctx["fraud_payees"]
    if name == "counterparty.mins_since_beneficiary_add":
        payee = cp.get("account_id")
        cust = get_path(ev, "customer.id")
        if payee is None or cust is MISSING:
            return MISSING
        for e, te in reversed(history):
            if (e.get("type") == "BENEFICIARY_ADD"
                    and get_path(e, "customer.id") == cust
                    and get_path(e, "beneficiary.account_id") == payee):
                return int((t - te) // 60)
        return MISSING
    return MISSING


def read_fact(name: str, ev: dict, t: float, history: list, ctx: dict, cache: dict):
    if name in cache:
        return cache[name]
    if name.startswith("event."):
        val = get_path(ev, name[6:]) if name in EVENT_FIELDS else MISSING
    elif name in FEATURES:
        val = compute_feature(name, ev, t, history)
    elif name in BUILTINS:
        val = compute_builtin(name, ev, t, history, ctx)
    else:
        val = MISSING
    if isinstance(val, (dict, list)):
        val = MISSING
    cache[name] = val
    return val
