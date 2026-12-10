"""English rule text -> exact rule (Rule Language §1).

Each enabled rule's text is compiled once per process (cached by text) with
Claude. Rules compile in parallel. A seed cache file holds known texts so that
known rulesets compile without a network call.
"""
import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from .nlparse.parser import parse_rule
from .nlparse.validate import normalize as _normalize_rule
from .prompt import SYSTEM_PROMPT

log = logging.getLogger("nightwatch")

def _load_dotenv():
    """Local runs: read KEY=VALUE lines from .env (never committed)."""
    f = Path(__file__).parent.parent / ".env"
    if f.exists():
        for line in f.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


_load_dotenv()

PROVIDER = os.environ.get("NW_PROVIDER") or ("gemini" if os.environ.get("GEMINI_API_KEY") else "anthropic")
MODEL = os.environ.get("NW_MODEL") or ("gemini-3.5-flash" if PROVIDER == "gemini" else "claude-opus-5-5")
EFFORT = os.environ.get("NW_EFFORT", "low")
BUDGET_S = float(os.environ.get("NW_COMPILE_BUDGET_S", "6.5"))
CACHE_FILE = Path(os.environ.get("NW_CACHE_FILE", Path(__file__).parent / "rule_cache.json"))

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}


class CompileError(Exception):
    pass


@dataclass
class CompiledRule:
    id: str
    priority: int
    when: dict
    decision: str
    reason: str
    freeze: bool
    stop: bool


@dataclass
class CompiledRuleset:
    default: dict
    rules: list = field(default_factory=list)   # enabled rules, in evaluation order


# ---------------------------------------------------------------- the cache
_cache: dict[str, dict] = {}
_inflight: dict[str, asyncio.Future] = {}


def _load_cache():
    try:
        data = json.loads(CACHE_FILE.read_text())
        for text, rule in data.items():
            _check_rule(rule)
            _cache[text] = rule
        log.info("loaded %d compiled rules from %s", len(_cache), CACHE_FILE)
    except FileNotFoundError:
        pass
    except Exception:
        log.exception("could not read rule cache")


def _save_cache():
    try:
        CACHE_FILE.write_text(json.dumps(_cache, indent=1, ensure_ascii=False))
    except Exception:
        log.warning("could not write rule cache")



# ---------------------------------------------------------------- validation
def _check_cond(c, depth=0):
    if depth > 12 or not isinstance(c, dict):
        raise CompileError("bad condition")
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        if not isinstance(c[k], list):
            raise CompileError("bad group")
        for x in c[k]:
            _check_cond(x, depth + 1)
    elif "not" in c:
        _check_cond(c["not"], depth + 1)
    elif "fact" in c:
        if not isinstance(c["fact"], str) or c.get("op") not in OPS:
            raise CompileError("bad leaf")
        if c["op"] != "is_missing" and "value" not in c:
            raise CompileError("leaf without value")
    else:
        raise CompileError("unknown condition form")


def _check_rule(r):
    if not isinstance(r, dict):
        raise CompileError("not an object")
    _check_cond(r.get("when"))
    from .nlparse.validate import check_cond as _strict
    if not _strict(r.get("when")):     # value types per operator, one form per condition
        raise CompileError("malformed condition")
    if r.get("decision") not in DECISIONS or r.get("reason") not in REASONS:
        raise CompileError("bad outcome")
    if type(r.get("freeze", False)) is not bool or type(r.get("stop")) is not bool:
        raise CompileError("bad flags")


def _extract_json(text: str):
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):]
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < 0:
        raise CompileError("no JSON in model output")
    return json.loads(text[start:end + 1])


# ---------------------------------------------------------------- the LLM
_client = None


def _get_client():
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.AsyncAnthropic(max_retries=0)
    return _client


_http = None


async def _gemini_text(text: str, timeout: float) -> str:
    import httpx
    global _http
    if _http is None:
        _http = httpx.AsyncClient()
    gen = {"temperature": 0, "responseMimeType": "application/json", "maxOutputTokens": 4000}
    if EFFORT and EFFORT != "none":
        gen["thinkingConfig"] = {"thinkingLevel": EFFORT}
    r = await _http.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
        headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]},
        json={"systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
              "contents": [{"role": "user", "parts": [{"text": "Text: " + json.dumps(text, ensure_ascii=False) + "\nOutput:"}]}],
              "generationConfig": gen},
        timeout=timeout,
    )
    if r.status_code != 200:
        raise CompileError(f"gemini HTTP {r.status_code}: {r.text[:300]}")
    data = r.json()
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


async def _llm_compile(text: str, timeout: float) -> dict:
    if PROVIDER == "gemini":
        rule = _extract_json(await _gemini_text(text, timeout))
        rule.setdefault("freeze", False)
        if rule.get("decision") != "DECLINE":
            rule["freeze"] = False
        _check_rule(rule)
        return rule
    client = _get_client()
    resp = await client.with_options(timeout=timeout).messages.create(
        model=MODEL,
        max_tokens=4000,
        output_config={"effort": EFFORT},
        system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": "Text: " + json.dumps(text, ensure_ascii=False)
                   + "\nOutput:"}],
    )
    if resp.stop_reason == "refusal":
        raise CompileError("model refused")
    out = "".join(b.text for b in resp.content if b.type == "text")
    rule = _extract_json(out)
    rule.setdefault("freeze", False)
    if rule.get("decision") != "DECLINE":
        rule["freeze"] = False
    _check_rule(rule)
    return rule


async def compile_text(text: str, deadline: float) -> dict:
    if text in _cache:
        return _cache[text]
    if text in _inflight:
        return await asyncio.shield(_inflight[text])
    fut = asyncio.get_running_loop().create_future()
    _inflight[text] = fut
    try:
        rule = await _compile_uncached(text, deadline)
        _cache[text] = rule
        fut.set_result(rule)
        return rule
    except Exception as e:
        err = e if isinstance(e, CompileError) else CompileError(f"could not compile: {e!r}")
        fut.set_exception(err)
        fut.exception()  # mark retrieved
        raise err
    finally:
        _inflight.pop(text, None)


PARSE_RESERVE_S = 2.0     # time kept for the parser fallback at the end of the budget
_pool = None


def _parser_pool():
    # The parser is CPU-heavy (up to ~2 s on a long rule). In a thread it would hold the GIL
    # and starve the event loop, delaying other requests; a separate process does not.
    global _pool
    if _pool is None:
        import concurrent.futures, multiprocessing
        _pool = concurrent.futures.ProcessPoolExecutor(
            max_workers=2, mp_context=multiprocessing.get_context("spawn"))
    return _pool


def _start_parse(text):
    return asyncio.get_running_loop().run_in_executor(_parser_pool(), _parse_fallback, text)


async def _await_parse(fut, deadline):
    try:
        return await asyncio.wait_for(asyncio.shield(fut), timeout=max(0.05, deadline - time.monotonic()))
    except Exception:
        return None


async def _llm_attempts(text: str, deadline: float) -> dict:
    last = None
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining < 0.8:
            break
        try:
            return _semantic_fix(text, await _llm_compile(text, remaining))
        except Exception as e:  # retry once if time allows
            last = e
            log.warning("compile attempt %d failed: %r", attempt + 1, e)
    raise CompileError(f"LLM could not compile: {last!r}")


async def _compile_uncached(text: str, deadline: float) -> dict:
    if not _llm_configured():
        rule = await _await_parse(_start_parse(text), deadline)
        if rule is None:
            raise CompileError("parser could not read the rule")
        return rule
    llm = asyncio.ensure_future(_llm_attempts(text, deadline))
    # Normal case: the LLM answers well before the end of the budget; the parser never runs.
    done, _ = await asyncio.wait({llm}, timeout=max(0.0, deadline - PARSE_RESERVE_S - time.monotonic()))
    if llm in done and llm.exception() is None:
        rule = llm.result()
        _save_cache_later(text, rule)
        return rule
    # The LLM failed or is slow: start the parser (Rule Language 1.7 conventions) and take
    # whichever good answer comes first, the LLM's preferred, all within the budget.
    parse = _start_parse(text)
    if not llm.done():
        done, _ = await asyncio.wait({llm}, timeout=max(0.0, deadline - time.monotonic()))
    if llm.done() and llm.exception() is None:
        rule = llm.result()
        _save_cache_later(text, rule)
        return rule
    if not llm.done():
        llm.cancel()
    err = llm.exception() if llm.done() and not llm.cancelled() else None
    rule = await _await_parse(parse, deadline + 0.5)
    if rule is not None:
        log.warning("LLM compile failed or too slow (%r); using deterministic parser", err)
        return rule
    raise CompileError(f"could not compile: {err!r}")


def _save_cache_later(text, rule):
    _cache[text] = rule
    try:
        _save_cache()
    except Exception:
        log.exception("cache save failed")


# "counting this one" decides which feature a phrase means (Rule Language 1.6): a rule whose
# text never says the current event counts cannot read a feature that counts it.
from .nlparse.parser import INC_RE as _INC_RE, EXC_RE as _EXC_RE  # noqa: E402


def _says_current_excluded(text: str) -> bool:
    """Only an explicit "not counting this one" (outside quoted values), with no phrase
    that includes the current event anywhere: wording we do not recognise changes nothing."""
    t = re.sub(r'"[^"]*"|“[^”]*”', " ", text.lower().replace("’", "'"))
    if not _EXC_RE.search(t):
        return False
    return not _INC_RE.search(_EXC_RE.sub(" ", t))


def _semantic_fix(text: str, rule: dict) -> dict:
    from .features import FEATURES
    if not _says_current_excluded(text):
        return rule

    def fix(c):
        if not isinstance(c, dict):
            return c
        for k in ("all", "any"):
            if k in c:
                return {k: [fix(x) for x in c[k]]}
        if "not" in c:
            return {"not": fix(c["not"])}
        f = c.get("fact", "")
        spec = FEATURES.get(f)
        if spec is not None and spec.inc:
            log.warning("LLM used %s (counts this event) but the text never says so; reading it as missing", f)
            return dict(c, fact="unknown." + f[2:] + "_without_current")
        return c

    return dict(rule, when=fix(rule["when"]))


def _llm_configured() -> bool:
    if PROVIDER == "gemini":
        return bool(os.environ.get("GEMINI_API_KEY"))
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def _parse_fallback(text: str):
    try:
        rule = _normalize_rule(parse_rule(text))
    except Exception:
        log.exception("deterministic parser crashed")
        return None
    if rule is not None:
        try:
            _check_rule(rule)
        except CompileError:
            return None
    return rule


async def compile_ruleset(rs, deadline: float | None = None) -> CompiledRuleset:
    """deadline: time.monotonic() by which compiling must end (default: BUDGET_S from now)."""
    if not isinstance(rs, dict):
        raise CompileError("ruleset is not an object")
    default = rs.get("default") or {"decision": "APPROVE", "reason": "NONE"}
    rules = [r for r in rs.get("rules", []) if r.get("enabled", True)]
    rules.sort(key=lambda r: (r.get("priority", 0), r.get("id", "")))
    if deadline is None:
        deadline = time.monotonic() + BUDGET_S
    compiled = await asyncio.gather(*(compile_text(r["text"], deadline) for r in rules),
                                    return_exceptions=True)
    failed = [r["id"] for r, c in zip(rules, compiled) if isinstance(c, BaseException)]
    if rules and len(failed) == len(rules):
        raise CompileError(f"no rule could be compiled: {failed}")
    if failed:
        # 422 is never the expected answer: keep every rule that did compile.
        log.error("dropping rules that could not be compiled: %s", failed)
    out = CompiledRuleset(default=default)
    for r, c in zip(rules, compiled):
        if isinstance(c, BaseException):
            continue
        out.rules.append(CompiledRule(
            id=r["id"], priority=r.get("priority", 0), when=c["when"],
            decision=c["decision"], reason=c["reason"],
            freeze=bool(c.get("freeze", False)) and c["decision"] == "DECLINE",
            stop=c["stop"],
        ))
    return out


_load_cache()
