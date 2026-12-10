"""Request validation: maps a bad event to its (status, error code)."""
import re
from datetime import date, datetime

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT

RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}


class Invalid(Exception):
    def __init__(self, code: str, status: int = 400):
        self.code = code
        self.status = status


def is_int(v):
    return type(v) is int


def is_str(v):
    return isinstance(v, str)


def is_bool(v):
    return type(v) is bool


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _ts_ok(v):
    if not is_str(v) or not TS_RE.match(v):
        return False
    try:
        parse_ts(v)
        return True
    except ValueError:
        return False


def _date_ok(v):
    if not is_str(v) or not DATE_RE.match(v):
        return False
    try:
        date.fromisoformat(v)
        return True
    except ValueError:
        return False


# checker kinds
def _str(v):
    return is_str(v)


def _int(v):
    return is_int(v)


def _nonneg_int(v):
    return is_int(v) and v >= 0


def _pos_int(v):
    return is_int(v) and v > 0


def _bool(v):
    return is_bool(v)


def _enum(values):
    return lambda v: is_str(v) and v in values


def _require(obj: dict, key: str, check):
    if key not in obj or obj[key] is None:
        raise Invalid("MISSING_FIELD")
    if not check(obj[key]):
        raise Invalid("INVALID_FIELD")
    return obj[key]


def _require_obj(obj: dict, key: str) -> dict:
    return _require(obj, key, lambda v: isinstance(v, dict))


def _customer(ev):
    c = _require_obj(ev, "customer")
    _require(c, "id", _str)
    _require(c, "segment", _enum(SEGMENTS))
    _require(c, "age_band", _enum(AGE_BANDS))
    _require(c, "account_age_days", _nonneg_int)
    _require(c, "last_active_days", _nonneg_int)
    _require(c, "avg_monthly_out", _nonneg_int)
    _require(c, "home_geo", _str)


def _optional_memo(ev):
    if "memo" in ev and ev["memo"] is not None and not is_str(ev["memo"]):
        raise Invalid("INVALID_FIELD")


def _money_base(ev):
    _customer(ev)
    _require(ev, "account_id", _str)
    _require(ev, "amount", _pos_int)


def _v_transfer(ev):
    _money_base(ev)
    _require(ev, "rail", _enum(RAILS))
    _require(ev, "device_id", _str)
    _require(ev, "geo", _str)
    cp = _require_obj(ev, "counterparty")
    _require(cp, "account_id", _str)
    _require(cp, "bank", _str)
    _require(cp, "name", _str)
    if "first_seen" not in cp:
        raise Invalid("MISSING_FIELD")
    if cp["first_seen"] is not None and not _date_ok(cp["first_seen"]):
        raise Invalid("INVALID_FIELD")
    _optional_memo(ev)


def _v_cashout(ev):
    _money_base(ev)
    _require(ev, "agent_id", _str)
    _require(ev, "geo", _str)
    _optional_memo(ev)


def _v_card(ev):
    _money_base(ev)
    _require(ev, "card_id", _str)
    m = _require_obj(ev, "merchant")
    _require(m, "id", _str)
    _require(m, "category", _str)
    _require(m, "country", _str)
    _require(ev, "entry_mode", _enum(ENTRY_MODES))


def _v_bill(ev):
    _money_base(ev)
    _require(ev, "biller_category", _str)


def _v_salary(ev):
    _money_base(ev)
    _require(ev, "source", _str)


def _v_remit(ev):
    _money_base(ev)
    _require(ev, "source_country", _str)


def _v_login(ev):
    _customer(ev)
    _require(ev, "device_id", _str)
    _require(ev, "geo", _str)
    _require(ev, "success", _bool)


def _v_device_change(ev):
    _customer(ev)
    _require(ev, "old_device_id", _str)
    _require(ev, "new_device_id", _str)


def _v_reset(ev):
    _customer(ev)
    _require(ev, "device_id", _str)
    _require(ev, "method", _str)


def _v_benef(ev):
    _customer(ev)
    b = _require_obj(ev, "beneficiary")
    _require(b, "account_id", _str)
    _require(b, "bank", _str)
    _require(b, "name", _str)


def _v_sim(ev):
    _customer(ev)


def _v_verdict(ev):
    _require(ev, "ref_seq", _pos_int)
    _require(ev, "verdict", _enum(VERDICTS))


def _v_rules(ev):
    _require_obj(ev, "rules")


def _v_end(ev):
    pass


def _v_start(ev):
    cfg = _require_obj(ev, "config")
    _require(cfg, "night_start", _ts_ok)
    _require(cfg, "night_end", _ts_ok)
    _require(cfg, "hold_capacity_per_hour", _nonneg_int)
    _require(cfg, "gap_timeout_ms", _pos_int)
    accts = _require(cfg, "accounts", lambda v: isinstance(v, list))
    for a in accts:
        if not isinstance(a, dict):
            raise Invalid("INVALID_FIELD")
        _require(a, "account_id", _str)
        _require(a, "customer_id", _str)
        _require(a, "balance", _int)
    _require_obj(cfg, "rules")


VALIDATORS = {
    "ANALYST_VERDICT": _v_verdict,
    "BENEFICIARY_ADD": _v_benef,
    "BILL_PAY": _v_bill,
    "CARD_TXN": _v_card,
    "DEVICE_CHANGE": _v_device_change,
    "LOGIN": _v_login,
    "MFS_CASHOUT": _v_cashout,
    "PASSWORD_RESET": _v_reset,
    "REMITTANCE_IN": _v_remit,
    "RULES_UPDATE": _v_rules,
    "SALARY_CREDIT": _v_salary,
    "SESSION_END": _v_end,
    "SESSION_START": _v_start,
    "SIM_SWAP": _v_sim,
    "TRANSFER": _v_transfer,
}


def validate_event(ev: dict) -> None:
    """Raise Invalid for schema problems (session-independent checks)."""
    _require(ev, "session_id", _str)
    _require(ev, "seq", _pos_int)
    _require(ev, "type", _str)
    if ev["type"] not in VALIDATORS:
        raise Invalid("UNKNOWN_TYPE")
    _require(ev, "ts", _ts_ok)
    _require(ev, "received_at", _ts_ok)
    VALIDATORS[ev["type"]](ev)
