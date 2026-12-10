"""Strict structural check of a compiled rule (from Gemini or the parser)."""
from __future__ import annotations

from .common import DECISIONS, REASONS, is_int

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}


def _scalar(v):
    return v is None or isinstance(v, (bool, str)) or is_int(v)


def check_cond(c, depth=0) -> bool:
    if not isinstance(c, dict) or depth > 12:
        return False
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        return len(c) == 1 and isinstance(c[k], list) and all(check_cond(x, depth + 1) for x in c[k])
    if "not" in c:
        return len(c) == 1 and check_cond(c["not"], depth + 1)
    if set(c) - {"fact", "op", "value"} or "fact" not in c or "op" not in c:
        return False
    if not isinstance(c["fact"], str) or c["op"] not in OPS:
        return False
    op, v = c["op"], c.get("value")
    if op == "is_missing":
        return True
    if op in ("gt", "gte", "lt", "lte"):
        return is_int(v)
    if op in ("in", "not_in"):
        return isinstance(v, list) and all(_scalar(x) for x in v)
    if op == "contains_any":
        return isinstance(v, list) and all(isinstance(x, str) for x in v)
    return _scalar(v)


def normalize(rule) -> dict | None:
    if not isinstance(rule, dict):
        return None
    when = rule.get("when")
    if not check_cond(when):
        return None
    d, r = rule.get("decision"), rule.get("reason")
    if d not in DECISIONS or r not in REASONS:
        return None
    freeze, stop = rule.get("freeze", False), rule.get("stop")
    if not isinstance(freeze, bool) or not isinstance(stop, bool):
        return None
    return {"when": _fill(when), "decision": d, "reason": r,
            "freeze": bool(freeze and d == "DECLINE"), "stop": stop}


def _fill(c):
    if "all" in c:
        return {"all": [_fill(x) for x in c["all"]]}
    if "any" in c:
        return {"any": [_fill(x) for x in c["any"]]}
    if "not" in c:
        return {"not": _fill(c["not"])}
    return {"fact": c["fact"], "op": c["op"], "value": c.get("value")}


def canon(rule: dict) -> str:
    import json
    return json.dumps(rule, sort_keys=True, ensure_ascii=False)
