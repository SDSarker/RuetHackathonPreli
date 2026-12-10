"""Shared constants and small helpers."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

DHAKA = timezone(timedelta(hours=6))

MISSING = object()  # sentinel: a fact that is absent or null

INCOMING_TYPES = {"SALARY_CREDIT", "REMITTANCE_IN"}
OUT_TYPES = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY_TYPES = INCOMING_TYPES | OUT_TYPES

EVENT_TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}

DECISIONS = ("APPROVE", "HOLD", "DECLINE")
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
REASONS = {
    "ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING", "DORMANT_REACTIVATION", "NONE",
}

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_ts(value) -> datetime | None:
    """Parse a contest timestamp (YYYY-MM-DDTHH:MM:SS+06:00). None if malformed."""
    if not isinstance(value, str) or not TS_RE.match(value):
        return None
    try:
        return datetime.fromisoformat(value).astimezone(DHAKA)
    except ValueError:
        return None


def parse_date(value):
    if not isinstance(value, str) or not DATE_RE.match(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def get_path(obj, path: str):
    """Dotted-path lookup. Returns MISSING when absent or null."""
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    if cur is None:
        return MISSING
    return cur
