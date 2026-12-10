"""Request validation (Problem Statement §7 and §8.4).

Every check raises ApiError(status, code). An invalid event changes no state.
"""
import re
from datetime import datetime

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}


class ApiError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def _missing():
    raise ApiError(400, "MISSING_FIELD")


def _invalid():
    raise ApiError(400, "INVALID_FIELD")


def is_int(v):
    return type(v) is int


def parse_ts(s):
    return datetime.fromisoformat(s)


# --- field kinds -------------------------------------------------------------

def _check(v, kind):
    """v is present and not None. Raise INVALID_FIELD when it does not fit kind."""
    if kind == "str":
        if not isinstance(v, str):
            _invalid()
    elif kind == "int":
        if not is_int(v):
            _invalid()
    elif kind == "nonneg":
        if not is_int(v) or v < 0:
            _invalid()
    elif kind == "pos":
        if not is_int(v) or v <= 0:
            _invalid()
    elif kind == "bool":
        if type(v) is not bool:
            _invalid()
    elif kind == "ts":
        if not isinstance(v, str) or not TS_RE.match(v):
            _invalid()
        try:
            parse_ts(v)
        except ValueError:
            _invalid()
    elif kind == "obj":
        if not isinstance(v, dict):
            _invalid()
    elif kind.startswith("enum:"):
        allowed = ENUMS[kind[5:]]
        if not isinstance(v, str) or v not in allowed:
            _invalid()
    elif kind in BLOCKS:
        if not isinstance(v, dict):
            _invalid()
        _check_fields(v, BLOCKS[kind])
        if kind == "counterparty":
            if "first_seen" not in v:
                _missing()
            fs = v["first_seen"]
            if fs is not None:
                if not isinstance(fs, str) or not DATE_RE.match(fs):
                    _invalid()
                try:
                    datetime.strptime(fs, "%Y-%m-%d")
                except ValueError:
                    _invalid()
    else:
        raise RuntimeError("unknown kind " + kind)


def _check_fields(obj, fields):
    for name, kind in fields:
        if name not in obj or obj[name] is None:
            _missing()
    for name, kind in fields:
        _check(obj[name], kind)


ENUMS = {
    "segment": SEGMENTS,
    "age_band": AGE_BANDS,
    "rail": RAILS,
    "entry_mode": ENTRY_MODES,
    "verdict": VERDICTS,
}

BLOCKS = {
    "customer": [
        ("id", "str"), ("segment", "enum:segment"), ("age_band", "enum:age_band"),
        ("account_age_days", "nonneg"), ("last_active_days", "nonneg"),
        ("avg_monthly_out", "nonneg"), ("home_geo", "str"),
    ],
    "counterparty": [("account_id", "str"), ("bank", "str"), ("name", "str")],
    "merchant": [("id", "str"), ("category", "str"), ("country", "str")],
    "beneficiary": [("account_id", "str"), ("bank", "str"), ("name", "str")],
}

CONFIG_FIELDS = [
    ("night_start", "ts"), ("night_end", "ts"), ("hold_capacity_per_hour", "nonneg"),
    ("gap_timeout_ms", "nonneg"), ("accounts", "obj_list"), ("rules", "obj"),
]
# "obj_list" (accounts) is checked by hand in validate()

TYPE_FIELDS = {
    "ANALYST_VERDICT": [("ref_seq", "pos"), ("verdict", "enum:verdict")],
    "BENEFICIARY_ADD": [("customer", "customer"), ("beneficiary", "beneficiary")],
    "BILL_PAY": [("customer", "customer"), ("account_id", "str"), ("amount", "pos"),
                 ("biller_category", "str")],
    "CARD_TXN": [("customer", "customer"), ("account_id", "str"), ("amount", "pos"),
                 ("card_id", "str"), ("merchant", "merchant"), ("entry_mode", "enum:entry_mode")],
    "DEVICE_CHANGE": [("customer", "customer"), ("old_device_id", "str"), ("new_device_id", "str")],
    "LOGIN": [("customer", "customer"), ("device_id", "str"), ("geo", "str"), ("success", "bool")],
    "MFS_CASHOUT": [("customer", "customer"), ("account_id", "str"), ("amount", "pos"),
                    ("agent_id", "str"), ("geo", "str")],
    "PASSWORD_RESET": [("customer", "customer"), ("device_id", "str"), ("method", "str")],
    "REMITTANCE_IN": [("customer", "customer"), ("account_id", "str"), ("amount", "pos"),
                      ("source_country", "str")],
    "RULES_UPDATE": [("rules", "obj")],
    "SALARY_CREDIT": [("customer", "customer"), ("account_id", "str"), ("amount", "pos"),
                      ("source", "str")],
    "SESSION_END": [],
    "SESSION_START": [("config", "config")],
    "SIM_SWAP": [("customer", "customer")],
    "TRANSFER": [("customer", "customer"), ("account_id", "str"), ("amount", "pos"),
                 ("rail", "enum:rail"), ("device_id", "str"), ("geo", "str"),
                 ("counterparty", "counterparty")],
}
OPTIONAL_STR = {"TRANSFER": ["memo"], "MFS_CASHOUT": ["memo"]}

ENVELOPE = ["session_id", "seq", "type", "ts", "received_at"]


def validate(body: dict):
    """Validate shape and types. Session-dependent checks happen later."""
    for f in ENVELOPE:
        if f not in body or body[f] is None:
            _missing()
    if not isinstance(body["type"], str):
        _invalid()
    if body["type"] not in TYPE_FIELDS:
        raise ApiError(400, "UNKNOWN_TYPE")
    if not isinstance(body["session_id"], str):
        _invalid()
    if not is_int(body["seq"]) or body["seq"] < 1:
        _invalid()
    _check(body["ts"], "ts")
    _check(body["received_at"], "ts")

    typ = body["type"]
    fields = TYPE_FIELDS[typ]
    for name, kind in fields:
        if name not in body or body[name] is None:
            _missing()
    for name, kind in fields:
        if kind == "config":
            cfg = body[name]
            if not isinstance(cfg, dict):
                _invalid()
            for n, k in CONFIG_FIELDS:
                if n not in cfg or cfg[n] is None:
                    _missing()
            for n, k in CONFIG_FIELDS:
                if n == "accounts":
                    if not isinstance(cfg[n], list):
                        _invalid()
                    for a in cfg[n]:
                        if not isinstance(a, dict):
                            _invalid()
                        _check_fields(a, [("account_id", "str"), ("customer_id", "str"),
                                          ("balance", "int")])
                else:
                    _check(cfg[n], k)
        else:
            _check(body[name], kind)
    for name in OPTIONAL_STR.get(typ, []):
        v = body.get(name)
        if v is not None and not isinstance(v, str):
            _invalid()


def _project(v, kind):
    """Keep only the defined fields of a nested block: unknown fields are ignored (§7.2),
    so they must not make a duplicate look like a PAYLOAD_MISMATCH."""
    if not isinstance(v, dict):
        return v
    if kind in BLOCKS:
        names = [n for n, _ in BLOCKS[kind]] + (["first_seen"] if kind == "counterparty" else [])
        return {n: v.get(n) for n in names}
    if kind == "config":
        out = {n: v.get(n) for n, _ in CONFIG_FIELDS}
        if isinstance(out["accounts"], list):
            out["accounts"] = [{n: a.get(n) for n in ("account_id", "customer_id", "balance")}
                               if isinstance(a, dict) else a for a in out["accounts"]]
        return out
    return v


_KNOWN_TOP = set(ENVELOPE) | {n for fs in TYPE_FIELDS.values() for n, _ in fs} | \
    {n for fs in OPTIONAL_STR.values() for n in fs}


def payload_key(body: dict) -> str:
    """Identity of an event's payload: the fields this document defines, minus received_at."""
    import json
    typ = body.get("type")
    # every field this document defines for any event type (a documented field on another
    # type, like a LOGIN's amount, still reaches history and features); unknown ones ignored
    keys = ["session_id", "seq", "type", "ts"] + sorted(_KNOWN_TOP - set(ENVELOPE))
    kinds = {n: k for fs in TYPE_FIELDS.values() for n, k in fs}
    proj = {k: _project(body.get(k), kinds.get(k)) for k in keys}
    return json.dumps(proj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
