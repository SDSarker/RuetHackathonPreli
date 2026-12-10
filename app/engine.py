"""Evaluates compiled rules (Rule Language section 1) against a FactContext."""
import unicodedata

from app.features import MISSING, KEYWORDS

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def _jtype(v):
    """JSON type name; booleans are not numbers."""
    if type(v) is bool:
        return "bool"
    if type(v) is int:
        return "int"
    if type(v) is float:
        return "int" if v.is_integer() else "float"
    if isinstance(v, str):
        return "str"
    if v is None:
        return "null"
    return "other"


def _same(a, b):
    return _jtype(a) == _jtype(b) and a == b


def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def eval_cond(cond, ctx) -> bool:
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(eval_cond(c, ctx) for c in cond["all"])
    if "any" in cond:
        return any(eval_cond(c, ctx) for c in cond["any"])
    if "not" in cond:
        return not eval_cond(cond["not"], ctx)
    op = cond.get("op")
    fact = cond.get("fact")
    val = cond.get("value")
    f = ctx.get(fact) if isinstance(fact, str) else MISSING
    if op == "is_missing":
        return f is MISSING
    if f is MISSING:
        return False
    ft = _jtype(f)
    if op in ("eq", "neq"):
        if _jtype(val) != ft:
            return False
        return (f == val) if op == "eq" else (f != val)
    if op in ("gt", "gte", "lt", "lte"):
        if ft != "int" or _jtype(val) != "int":
            return False
        return {"gt": f > val, "gte": f >= val, "lt": f < val, "lte": f <= val}[op]
    if op in ("in", "not_in"):
        if not isinstance(val, list):
            return False
        hit = any(_same(f, x) for x in val)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if ft != "str" or not isinstance(val, list):
            return False
        nf = _norm(f)
        return any(isinstance(x, str) and _norm(x) in nf for x in val)
    return False


def facts_read(cond, out: list):
    """Collect keyword facts (not event.*) a condition reads, in first-seen order."""
    if not isinstance(cond, dict):
        return
    for k in ("all", "any"):
        if k in cond:
            for c in cond[k]:
                facts_read(c, out)
            return
    if "not" in cond:
        facts_read(cond["not"], out)
        return
    f = cond.get("fact")
    if isinstance(f, str) and f in KEYWORDS and f not in out:
        out.append(f)


def ordered_rules(ruleset: dict, compiled: dict):
    """Enabled rules sorted by (priority, id) paired with their compiled form."""
    rules = [r for r in ruleset.get("rules", []) if r.get("enabled") is True]
    rules.sort(key=lambda r: (r.get("priority", 0), r.get("id", "")))
    return [(r, compiled[r["id"]]) for r in rules if r.get("id") in compiled]


def run_rules(ruleset: dict, compiled: dict, ctx):
    """Returns (decision, reason_codes, matched_ids, freeze_flag, facts_dict)."""
    ordered = ordered_rules(ruleset, compiled)
    fact_names = []
    for _, c in ordered:
        facts_read(c["when"], fact_names)

    matched = []
    for r, c in ordered:
        if eval_cond(c["when"], ctx):
            matched.append((r["id"], c))
            if c["stop"]:
                break

    facts = {}
    for n in fact_names:
        v = ctx.get(n)
        facts[n] = None if v is MISSING else v

    if not matched:
        d = ruleset.get("default") or {}
        return d.get("decision", "APPROVE"), [d.get("reason", "NONE")], [], False, facts

    decision = max((c["decision"] for _, c in matched), key=lambda d: SEVERITY.get(d, 0))
    reasons = []
    for _, c in matched:
        if c["reason"] not in reasons:
            reasons.append(c["reason"])
    if len(reasons) > 1 and "NONE" in reasons:
        reasons.remove("NONE")
    freeze = decision == "DECLINE" and any(
        c["decision"] == "DECLINE" and c.get("freeze") for _, c in matched
    )
    return decision, reasons, [i for i, _ in matched], freeze, facts
