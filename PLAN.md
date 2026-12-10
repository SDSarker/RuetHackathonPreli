# Night Watch: Build Plan (Mission 01)

## What we're building
One HTTP service with two endpoints:
- `GET /health` returns `{"status":"ok"}`.
- `POST /decide` takes one event and returns one decision.

The grader replays many simulated banking "nights" (sessions) against it, several at once, with messy delivery: events arrive out of order, duplicated, late or never. Each night has its own fraud rules, written in **plain English**. We must turn that English into exact rules and apply them while keeping account balances, holds and freezes correct.

Scoring is 100 marks over nine dimensions, plus "Taka saved" as the first tie-break:

| Dimension | Marks |
|---|---|
| Facts & features | 18 |
| Rule engine | 14 |
| Concurrency | 12 |
| Out-of-order handling | 12 |
| Consequences (Taka saved) | 12 |
| Ledger | 10 |
| Idempotency | 9 |
| Validation | 7 |
| Isolation | 6 |

The *rule engine*, *facts and features* and *consequences* marks (44 in total) all depend on translating the English correctly.

## Architecture (Python + FastAPI, one process, one worker, all state in memory)

```
app/
  main.py        /health, /decide (reads the raw body itself, never FastAPI's 422)
  validation.py  per-event-type schema checks → 400 error codes
  session.py     per-session state + sequencer (orders events by seq, waits for gaps, handles duplicates)
  pipeline.py    the 7-step money pipeline: credit, frozen, funds, rules, hold capacity, freeze, apply
  features.py    built-in facts (account.*, txn.*, counterparty.*) and every f.* feature
  engine.py      evaluates compiled conditions with strict typing (missing or wrong type → false)
  compiler.py    English rule text → JSON condition tree using an LLM; cached by text; output checked against a schema
tests/
  replay.py      replays Night_0.json against any base URL (local or live), respecting waves
  test_*.py      unit tests for features, engine and validation, plus our own edge-case nights
```

There must be exactly one worker. All state lives in memory, so several workers would each hold different balances.

### 1. Sequencer (out-of-order handling, idempotency, concurrency)
- Each session keeps `next_seq`, `responses[seq]`, `payloads[seq]`, `given_up` and an asyncio Condition.
- A request with `seq > next_seq` waits. If the missing seq hasn't arrived within `gap_timeout_ms` (1.5 s), we give up its slot and move on.
- A safety cap keeps every reply under 8 s.
- A duplicate (same seq, same payload) gets the stored response back, even if the rules have changed since.
  - If the original is still waiting, the duplicate waits for the same result.
- A different payload for a known seq gets `409 PAYLOAD_MISMATCH`.
- A seq we already gave up gets `409 STALE_SEQ`.
- Invalid events (400) are not stored and don't use up their seq.
- Because each night's events run one at a time in seq order, there are no balance race conditions inside a night. Different nights are independent.

### 2. Validation (400 errors)
- `MALFORMED_JSON`: the body isn't JSON, or isn't a JSON object.
- `MISSING_FIELD`: a required field is absent or `null`.
  - Exceptions: `counterparty.first_seen` must be present but may be `null`; `memo` is optional.
- `INVALID_FIELD`: wrong type or impossible value.
  - `amount` must be a positive whole number; `true` doesn't count, because booleans are not integers.
  - Enum fields must match exactly: rail, entry_mode, verdict, segment, age_band.
  - Timestamps must be exactly `YYYY-MM-DDTHH:MM:SS+06:00`.
- `UNKNOWN_TYPE`: `type` isn't one of the event types.
- `UNKNOWN_SESSION`: the session never had a `SESSION_START`.
- `UNKNOWN_ACCOUNT`: `account_id` isn't in the night's accounts, or the payee of an INTERNAL transfer isn't.
- Fields not listed in the spec are ignored.

### 3. Money pipeline (spec section 10.2)
Money events go through these steps in order:
1. **Money in** (salary credit, incoming remittance): credit the account, APPROVE with reason `NONE`. Credits happen even on a frozen account.
2. **Frozen account:** DECLINE with `ACCOUNT_FROZEN`.
3. **Not enough funds:** DECLINE with `INSUFFICIENT_FUNDS`.
4. **Rule engine.**
5. **Hold capacity:** each Dhaka clock hour allows a limited number of holds. If this hour's capacity is used up, a HOLD becomes APPROVE with reason `HOLD_CAPACITY_EXCEEDED`.
6. **Freeze:** if the final decision is DECLINE and a matched DECLINE rule says freeze, add a FREEZE action and freeze the account.
7. **Apply and store:** APPROVE debits the money, HOLD reserves it, DECLINE changes nothing.

Further mechanics:
- An approved INTERNAL transfer credits the receiving account straight away.
- Analyst verdicts settle open holds:
  - `FRAUD` returns the reserved money to the sender.
  - `LEGIT` makes the debit final, and credits the receiving account if it was an INTERNAL transfer.
  - A `FRAUD` verdict on a transfer also marks its payee as a confirmed fraudster.
- Non-money events always get the plain ACK.

### 4. Facts and features
- **History:** every valid, non-duplicate event processed so far in the night, in seq order, whatever decision it got.
- **Time window:** an event counts if its `ts` falls in `[t-W, t]`; both ends count.
- **"Minutes since":** whole minutes, rounded down.
- **Current event:** each feature says whether the current event itself counts ("does not count" or "also counts if it qualifies").
- **Matching key:** a past event counts only if it shares the feature's key with the current event (same account, customer, card, device or payee). If the current event has no value at that key, the feature is **missing**, not 0.
- **Distinct counts:** values of different types count as different.
- **Parameterised windows:** only the listed sizes exist.
  - `f.out_count_{10,15,20,25,30}m`
  - `f.out_sum_{15,30,60,90}m`
  - `f.failed_logins_{20,30,45,60}m`
  - Any other window size is treated as missing.
- **`facts` in the response:** every built-in fact and feature that an enabled rule in the live ruleset reads, never `event.*` fields, with `null` when missing.

### 5. Rule engine
- **Order:** rules are evaluated by priority, lowest first; ties go by `id` in code-point order. Disabled rules are skipped.
- **Stop:** if a matched rule says stop, no later rules are evaluated.
- **Operators:** `eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing`, plus `all`, `any` and `not`.
  - For every operator except `is_missing`, a leaf is **false** when the fact is missing, `null` or the wrong type. That includes `neq` and `not_in`; a surrounding `not` can turn it into true.
  - `contains_any` lower-cases both sides after Unicode NFC normalization.
- **No match:** the ruleset's `default` decision and reason apply.

### 6. Rule compiler (the "AI" part)
- When a `SESSION_START` or `RULES_UPDATE` arrives, each rule's text goes to the LLM with:
  - the full keyword table;
  - the "how the desk speaks" conventions;
  - the Night 0 worked example;
  - instructions to output strict JSON.
- **Parallel:** one call per rule, all at once.
- **Repeatable:** temperature 0, and results are cached by rule text.
- **Checked:** the output is validated against the grammar. Fact names must come from the keyword table; anything the table doesn't define becomes a missing fact.
- **Repair:** one retry if the output is invalid.
- **Timing (proposed):** reply `ACK` immediately and compile in the background. Events that need the rules wait for the compile, within their own 8 s limit.
  - Why: the expected answer to `SESSION_START` and `RULES_UPDATE` is *always* ACK, and a `422` reply always fails that event's own checks.
  - If compiling truly fails, we fall back the way a 422 would: no rules after a failed SESSION_START, the previous ruleset after a failed RULES_UPDATE.

### 7. Testing
- `tests/replay.py` replays `Night_0.json` and compares status, decision, reason_codes, matched_rules, actions, balance_after and every fact.
- Hand-written edge-case nights cover:
  - duplicates and payload mismatches;
  - a dropped seq, then a stale late copy;
  - insufficient funds, freezes, the hold-capacity limit and analyst verdicts;
  - INTERNAL transfers and validation errors.
- A compiler test bank: rule texts paired with the JSON we expect them to compile to, including the Night 0 rules R-1 and R-2.

## Team decisions (gaps in the spec)
- **Several matched rules:** the most severe decision wins: DECLINE > HOLD > APPROVE.
- **reason_codes:** the reasons of every matched rule, in evaluation order, duplicates removed. `NONE` is dropped unless it is the only reason.
- **Duplicate check:** `received_at` is ignored when comparing a duplicate's payload with the original.
- **Rule compiler:** OpenAI or Gemini (provider still to confirm).

## Timeline (BST)
| Time | Work |
|---|---|
| 18:15–18:25 | First commit, create the private GitHub repo, add collaborators, `/health` skeleton |
| 18:25–19:15 | Validation, sequencer, idempotency, money pipeline (tested with the Night 0 rules hand-compiled) |
| 19:15–20:00 | Features, facts, rule engine, `replay.py` passing Night 0 |
| 20:00–20:35 | LLM compiler, prompt, cache, compiler test bank |
| 20:35–21:00 | Edge-case nights; **deploy to Railway** |
| 21:00–21:30 | Test against the live URL, fixes, README |
| 21:30–21:50 | Record the explanation video, submit the form |
| 22:00 | **Freeze**: no commits, no redeploys. Make the repo **public by 22:05**. Keep the service up until **12 Dec, 22:00** |

## Suggested team split
- **Claude plus the driver:** the code.
- **Teammate A:** hand-write edge-case nights with expected answers, worked out from the spec. This is what tells us whether the code is right.
- **Teammate B:** Railway account and deploy, API key, submission form, README, explanation video script.
