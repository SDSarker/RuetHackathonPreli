"""Compiles a rule's English text into the exact rule language using Gemini.

Results are cached by text (in memory and in a JSON file) so the same text always
compiles to the same rule, and repeated rules cost no latency.
"""
import asyncio
import json
import logging
import os
import re
from pathlib import Path

from app.features import KEYWORDS

log = logging.getLogger("compiler")

CACHE_FILE = Path(os.getenv("RULE_CACHE_FILE", "rule_cache.json"))

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
           "CARD_TESTING", "DORMANT_REACTIVATION", "NONE"}
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
EVENT_FIELDS = {"event." + f for f in (
    "type amount account_id customer.id customer.segment customer.age_band customer.account_age_days "
    "customer.last_active_days customer.avg_monthly_out customer.home_geo geo device_id rail memo "
    "counterparty.account_id counterparty.bank counterparty.name counterparty.first_seen agent_id card_id "
    "merchant.id merchant.category merchant.country entry_mode biller_category source source_country success "
    "old_device_id new_device_id method beneficiary.account_id beneficiary.bank beneficiary.name ref_seq verdict "
    "session_id seq ts received_at").split()}

# Accurate model raced against a fast one: use accurate if it answers within ACCURATE_WAIT seconds.
ACCURATE = (os.getenv("GEMINI_MODEL", "gemini-3.8-flash"), os.getenv("GEMINI_THINKING", "low"))
FAST = (os.getenv("GEMINI_FAST_MODEL", "gemini-3.5-flash-lite"), os.getenv("GEMINI_FAST_THINKING", "minimal"))
ACCURATE_WAIT = float(os.getenv("ACCURATE_WAIT", "5.0"))

SYSTEM_PROMPT = r"""
You translate ONE fraud rule, spoken in English by a bank's risk desk, into an exact JSON rule.
Output ONLY a JSON object:
{"when": <condition>, "decision": "APPROVE"|"HOLD"|"DECLINE",
 "reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE",
 "freeze": true|false, "stop": true|false}

condition := {"fact": <keyword>, "op": <operator>, "value": <value>}
           | {"all": [condition, ...]} | {"any": [condition, ...]} | {"not": condition}

OPERATORS
eq / neq: value same JSON type as the fact. ("is not equal to", "is something other than" = neq)
gt ("more than X"), gte ("X or more", "at least X"), lt ("less than X"), lte ("X or less", "no more than X"): integer value.
in ("is one of"), not_in ("is none of"): value is an array.
contains_any ("contains any of these, ignoring case: ..."): array of strings.
is_missing ("is missing or null"): value null.
"it is not the case that ..." = {"not": ...} wrapping exactly the group it covers.
"both A and B" / "all of these" / "three things: ..." = all. "either A or B" / "any one of these" = any.
"one of an empty list of values, which is never true" -> {"op":"in","value":[]}. "all of an empty list of conditions, which is always true" -> {"all": []}. "any of an empty list" -> {"any": []}.

VALUES: numbers exactly as written, as JSON integers (50000 not "50000"). Quoted text values ("Cash", "GROCERY")
copied EXACTLY (case, spacing, Bangla kept) without the quotes. Booleans true/false. When the text names a different
type ("the number 1", "the string \"7000\"") use THAT type literally (1 or "7000") even if it mismatches the fact.
Published enums in plain words map to their exact value: rails NPSB, BEFTN, RTGS, INTERNAL ("sent by RTGS" -> event.rail eq "RTGS");
segments STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL ("elderly customers" -> ELDERLY, "expat family" -> EXPAT_FAMILY);
age bands "18-25","26-35","36-45","46-59","60+" ("aged 60 or more" -> "60+"); entry modes ONLINE, POS; verdicts FRAUD, LEGIT;
event types: LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER, MFS_CASHOUT ("MFS cash-out"),
CARD_TXN ("card payment"), BILL_PAY ("bill payment"), SALARY_CREDIT, REMITTANCE_IN ("incoming remittance"), ANALYST_VERDICT.

OUTCOME: "approve" APPROVE, "hold (for the analysts)" HOLD, "decline" DECLINE.
"as an account takeover" ACCOUNT_TAKEOVER, "as mule activity" MULE_ACTIVITY, "as a social engineering scam" SOCIAL_ENGINEERING_SCAM,
"as card testing" CARD_TESTING, "as a dormant reactivation" DORMANT_REACTIVATION, "with no fraud reason" NONE.
"and freeze the account" -> freeze true, else false. "don't check any further rules" -> stop true; "keep checking the rest" -> stop false.

FACT KEYWORDS (use exactly one keyword per phrase; pick the one whose meaning fits exactly, including event types counted,
key shared with the current event, window minutes and whether the current event counts).
Event fields of the CURRENT event: event.type, event.amount, event.account_id, event.customer.id, event.customer.segment,
event.customer.age_band, event.customer.account_age_days ("days since the account was opened"), event.customer.last_active_days
("days since the customer was last active before tonight"), event.customer.avg_monthly_out, event.customer.home_geo, event.geo
("where this event was made"), event.device_id, event.rail, event.memo, event.counterparty.account_id, event.counterparty.bank,
event.counterparty.name, event.counterparty.first_seen, event.agent_id, event.card_id, event.merchant.id, event.merchant.category,
event.merchant.country, event.entry_mode, event.biller_category, event.source, event.source_country, event.success,
event.old_device_id, event.new_device_id, event.method, event.beneficiary.account_id, event.beneficiary.bank,
event.beneficiary.name, event.ref_seq, event.verdict.
Built-in facts:
account.balance = what the customer could still spend from the account just before this event.
txn.hour = hour on a Dhaka clock when the event happened (0-23).
txn.geo_is_home = whether the event's place is exactly the customer's usual city (boolean).
txn.amount_pct_of_monthly_avg = amount as a whole percent of the customer's average monthly outgoing amount.
counterparty.is_new = transfer to a payee this customer has never paid before (boolean).
counterparty.first_seen_days = how many days ago the customer first paid this payee.
counterparty.confirmed_fraud = analysts have confirmed this payee as a fraudster (boolean).
counterparty.mins_since_beneficiary_add = minutes since this customer last added this payee as a beneficiary.
Features ("outgoing payments" ALWAYS means transfers, MFS cash-outs, card payments and bill payments; "before this event"
means the current event does NOT count unless the text says it also counts):
f.agents_90m = number of different MFS agents among MFS cash-outs from the same account in the 90 min before, current also counts.
f.bills_20m = number of bill payments from the same account in the 20 min before.
f.card_30m = number of card payments with the same card in the 30 min before.
f.card_cnt_5m = number of card payments with the same card in the 5 min before.
f.card_count_10m = number of card payments with the same card in the 10 min before.
f.card_max_120m = largest amount among card payments with the same card in the 120 min before, current also counts.
f.card_max_30m = largest amount among card payments with the same card in the 30 min before (current does not count).
f.card_txn_15m = number of card payments with the same card in the 15 min before.
f.cash_count_60m = number of MFS cash-outs by the same CUSTOMER in the 60 min before.
f.cash_max_45m = largest amount among MFS cash-outs from the same account in the 45 min before.
f.cashouts_10m = number of MFS cash-outs from the same account in the 10 min before.
f.cp_senders_30m = number of different sending accounts among transfers to the same payee account in the 30 min before, current also counts.
f.cust_amt_60m = total amount over transfers or logins by the same customer in the 60 min before.
f.dev_big_60m = number of transfers or MFS cash-outs from the same device with amount at least 10000 in the 60 min before.
f.dev_fail_30m = number of failed logins on the same device in the 30 min before.
f.dev_people_60m = number of different customers among logins or transfers on the same device in the 60 min before.
f.devices_60m = number of different devices among logins by the same customer in the 60 min before.
f.failed_25m = number of failed logins by the same customer in the 25 min before.
f.failed_logins_20m / f.failed_logins_30m / f.failed_logins_45m / f.failed_logins_60m = number of failed logins by the same customer in the N min before (ONLY N = 20, 30, 45, 60).
f.last_memo = memo of the latest earlier transfer from the same account.
f.last_out_memo = memo of the latest earlier transfer or MFS cash-out from the same account.
f.last_reset_method = method of the customer's latest earlier password reset.
f.mins_since_device_change = minutes since the customer's latest device change.
f.mins_since_fail = minutes since the customer's latest failed login.
f.mins_since_login = minutes since the customer's latest successful login.
f.mins_since_out = minutes since the latest outgoing payment from the same account.
f.mins_since_reset = minutes since the customer's latest password reset.
f.mins_since_sim_swap = minutes since the customer's latest SIM swap ("SIM was swapped N minutes ago or less" -> f.mins_since_sim_swap lte N).
f.new_device = the new device of the customer's latest device change.
f.out_cnt_60m = number of outgoing payments from the same account in the 60 min before.
f.out_count_10m / 15m / 20m / 25m / 30m = number of outgoing payments from the same account in the N min before (ONLY N = 10, 15, 20, 25, 30).
f.out_new_sum_90m = total amount of transfers from the same account to payees never paid before (first seen missing/null) in the 90 min before.
f.out_sum_30m_inc = total amount of outgoing payments from the same account in the 30 min before, current also counts.
f.out_sum_15m / 30m / 60m / 90m = total amount of outgoing payments from the same account in the N min before, current does not count (ONLY N = 15, 30, 60, 90).
f.payers_60m = number of different sending accounts among transfers to the same payee in the 60 min before (current does not count).
f.senders_15m = number of different sending accounts among transfers to the same payee in the 15 min before, current also counts.
f.senders_to_cp_60m = number of different sending accounts among transfers to the same payee in the 60 min before, current also counts.
f.small_card_10m = number of card payments of at most 100 with the same card in the 10 min before.
f.tr_max_60m = largest amount among transfers from the same account in the 60 min before.

If the text mentions something NO keyword defines exactly (a risk score, a window the table does not list such as
"failed logins in the last 15 minutes", a different key, an inclusion rule that does not match), use the fact name
"undefined.<short_snake_name>" for it. Never approximate with a nearby keyword. Never add conditions that are not said,
never drop conditions that are said. Translate the text literally even if it looks like a mistake.

EXAMPLE
Text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
Output: {"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false,"stop":false}
Text: "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."
Output: {"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true,"stop":true}
"""


class CompileError(Exception):
    pass


def _normalize_value(v):
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, list):
        return [_normalize_value(x) for x in v]
    return v


def _check_cond(c, depth=0):
    if depth > 8 or not isinstance(c, dict):
        raise CompileError("bad condition")
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        if not isinstance(c[k], list):
            raise CompileError("bad group")
        return {k: [_check_cond(x, depth + 1) for x in c[k]]}
    if "not" in c:
        return {"not": _check_cond(c["not"], depth + 1)}
    fact, op = c.get("fact"), c.get("op")
    if not isinstance(fact, str) or op not in OPS:
        raise CompileError(f"bad leaf {c}")
    if fact.startswith("event."):
        if fact not in EVENT_FIELDS:
            fact = "undefined." + fact
    elif fact not in KEYWORDS:
        if "event." + fact in EVENT_FIELDS:
            fact = "event." + fact  # model forgot the prefix
        else:
            fact = "undefined." + fact  # anything outside the table reads as missing
    return {"fact": fact, "op": op, "value": _normalize_value(c.get("value"))}


def check_compiled(obj) -> dict:
    if not isinstance(obj, dict):
        raise CompileError("not an object")
    decision, reason = obj.get("decision"), obj.get("reason")
    if decision not in DECISIONS or reason not in REASONS:
        raise CompileError("bad outcome")
    if not isinstance(obj.get("stop"), bool):
        raise CompileError("stop not said")
    return {
        "when": _check_cond(obj.get("when")),
        "decision": decision,
        "reason": reason,
        "freeze": bool(obj.get("freeze")) and decision == "DECLINE",
        "stop": obj["stop"],
    }


class RuleCompiler:
    def __init__(self):
        self._cache: dict[str, dict] = {}
        self._inflight: dict[str, asyncio.Future] = {}
        self._client = None
        if CACHE_FILE.exists():
            try:
                self._cache = json.loads(CACHE_FILE.read_text())
            except Exception:
                self._cache = {}

    def _get_client(self):
        if self._client is None:
            from google import genai

            key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
            if not key:
                raise CompileError("no GEMINI_API_KEY")
            self._client = genai.Client(api_key=key)
        return self._client

    def _save(self):
        try:
            CACHE_FILE.write_text(json.dumps(self._cache, ensure_ascii=False, indent=1))
        except Exception:
            pass

    async def _call_llm(self, text: str, model: str, thinking: str) -> dict:
        from google.genai import types

        client = self._get_client()
        cfg = dict(system_instruction=SYSTEM_PROMPT, temperature=0,
                   response_mime_type="application/json")
        if thinking.isdigit():
            cfg["thinking_config"] = types.ThinkingConfig(thinking_budget=int(thinking))
        elif thinking:
            cfg["thinking_config"] = types.ThinkingConfig(thinking_level=thinking)
        resp = await client.aio.models.generate_content(
            model=model,
            contents=f"Text: {json.dumps(text, ensure_ascii=False)}\nOutput:",
            config=types.GenerateContentConfig(**cfg),
        )
        raw = resp.text or ""
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            raise CompileError("no json")
        return check_compiled(json.loads(m.group(0)))

    async def _with_retry(self, text, model, thinking, attempts=3):
        last = None
        for i in range(attempts):
            try:
                return await asyncio.wait_for(self._call_llm(text, model, thinking), 12)
            except Exception as e:  # noqa: BLE001
                last = e
                log.warning("compile attempt failed (%s): %s", model, e)
                await asyncio.sleep(0.3 * (i + 1))
        raise CompileError(str(last))

    async def _race(self, text: str) -> dict:
        """Accurate model if it answers within ACCURATE_WAIT, else the fast one."""
        acc = asyncio.ensure_future(self._with_retry(text, *ACCURATE))
        fast = asyncio.ensure_future(self._with_retry(text, *FAST))

        def store_accurate(t):
            if not t.cancelled() and t.exception() is None:
                self._cache[text] = t.result()  # later nights get the accurate version
                self._save()

        acc.add_done_callback(store_accurate)
        fast.add_done_callback(lambda t: t.cancelled() or t.exception())
        try:
            return await asyncio.wait_for(asyncio.shield(acc), ACCURATE_WAIT)
        except Exception:  # noqa: BLE001
            pass
        try:
            result = await fast
            log.info("using fast compile for: %.60s", text)
            self._cache.setdefault(text, result)
            return result
        except Exception:  # noqa: BLE001
            return await acc

    async def compile_text(self, text: str) -> dict:
        if text in self._cache:
            return self._cache[text]
        if text in self._inflight:
            return await asyncio.shield(self._inflight[text])
        fut = asyncio.get_running_loop().create_future()
        self._inflight[text] = fut
        try:
            result = await self._race(text)
            fut.set_result(result)
            return result
        except Exception as e:
            if not fut.done():
                fut.set_exception(e)
                fut.exception()  # mark retrieved
            raise
        finally:
            self._inflight.pop(text, None)

    async def compile_ruleset(self, ruleset: dict) -> dict:
        """Returns {rule_id: compiled} for every enabled rule. Raises on failure."""
        rules = [r for r in (ruleset.get("rules") or []) if r.get("enabled") is True]
        results = await asyncio.gather(*(self.compile_text(r["text"]) for r in rules))
        return {r["id"]: c for r, c in zip(rules, results)}


compiler = RuleCompiler()
