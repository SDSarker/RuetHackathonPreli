# Night Watch: Real-Time Fraud Rule Engine

Submission for the **Byte City AI Hackathon** (RUET CSE Fest 2K27), Mission 01: Online Preliminary.

Night Watch is Byte City Bank's real-time rule engine. The grader streams the events of many simulated banking nights to `POST /decide`. For each event the service:

- puts the event back in its night's order;
- keeps the ledger (balances, holds, freezes);
- turns the risk desk's fraud rules, written in **plain English**, into exact rules using an LLM;
- answers with the single correct decision.

## Live Deployment

- **Base URL:** _TBD_
- `GET /health` returns `200 {"status":"ok"}`
- `POST /decide` takes one event JSON and returns one decision JSON

## Architecture

```
app/
  main.py        HTTP layer: raw-body JSON parsing, validation, session lookup, UNKNOWN_* errors
  validation.py  per-event-type schema checks returning MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE (400)
  night.py       one session: sequencer, idempotency, 7-step decision pipeline, ledger, holds, verdicts, freezes
  features.py    built-in facts (account.*, txn.*, counterparty.*) and every f.* feature from the keyword table
  engine.py      evaluates compiled rules with strict JSON typing (missing or wrong type makes a leaf false)
  compiler.py    English rule text compiled to a JSON condition tree with Google Gemini, validated and cached
```

### How a night is handled
- **Sequencer.** Each session runs one worker that processes events strictly in `seq` order.
  - An event that arrives early waits. A missing `seq` is waited for up to `gap_timeout_ms`, then its slot is given up, and a late copy gets `409 STALE_SEQ`.
  - Every request is answered within a 6.5 s internal budget, well under the 8 s limit.
- **Idempotency.**
  - A duplicate (same `seq`, same payload) gets back exactly the stored response, even after the rules change.
  - A duplicate of an event that is still waiting shares the original's result.
  - A different payload for a known `seq` gets `409 PAYLOAD_MISMATCH`.
  - Invalid events (400) are never stored and don't use up their `seq`.
- **Concurrency and isolation.** All state is per `session_id` and held in memory, in one asyncio process. Within a night, processing is serial, so balances can never race.
- **Decision pipeline** (spec section 10.2):
  1. Money coming in is credited.
  2. A frozen account is declined.
  3. Insufficient funds is declined.
  4. The rule engine runs.
  5. Hourly hold capacity is applied.
  6. FREEZE is applied.
  7. The ledger is updated and the response stored.
- **Analyst verdicts.** `FRAUD` releases a hold and marks the payee as a confirmed fraudster. `LEGIT` captures the hold and credits an INTERNAL payee.

### AI: compiling spoken rules
Every rule arrives as free English text. `compiler.py` sends each enabled rule's text to **Google Gemini**. The prompt contains:
- the full keyword table;
- the operator and boundary conventions;
- the outcome vocabulary;
- worked examples.

Gemini returns the exact rule JSON, `{when, decision, reason, freeze, stop}`. The code then:
- checks the result against the rule grammar;
- maps any fact the keyword table doesn't define to a *missing* fact, as the spec requires;
- repairs small slips, such as a missing `event.` prefix.

Speed and accuracy:
- Two models are **raced**: `gemini-3.8-flash` (more accurate) and `gemini-3.5-flash-lite` (faster). The accurate answer is used when it arrives within 5 s.
- Results are cached by text, so the same text always compiles the same way.
- `SESSION_START` and `RULES_UPDATE` are acknowledged at once while compiling continues in the background. The next event that needs the rules waits for them.
- If compiling fails, the night continues as the spec says for a 422: no rules (only the default) after a failed `SESSION_START`, and the previous ruleset after a failed `RULES_UPDATE`.

Our compiler test bank (`tests/compile_bank.py`) has 14 tricky phrasings: negation, "the number 1", empty lists, Bangla memo words, and windows the table doesn't define. It currently scores **14/14**.

## Setup & Run Locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
echo "GEMINI_API_KEY=<your key>" > .env
uvicorn app.main:app --port 8000 --workers 1
```

Use **one worker only**: state lives in memory.

Optional environment variables:

| Variable | Default |
|---|---|
| `GEMINI_MODEL` | `gemini-3.8-flash` |
| `GEMINI_THINKING` | `low` |
| `GEMINI_FAST_MODEL` | `gemini-3.5-flash-lite` |
| `ACCURATE_WAIT` | `5.0` |
| `RULE_CACHE_FILE` | `rule_cache.json` |

## Testing

```bash
pytest -q                                                     # edge-case nights, hand-compiled rules, no API needed
python tests/replay.py tests/fixtures/night0.json [base_url]  # replay Night 0, diff every graded field
python tests/compile_bank.py                                  # compiler accuracy against expected rule JSON
```

## Tech Stack

- Python 3.12, FastAPI, Uvicorn (asyncio)
- Google Gemini through the `google-genai` SDK
- Hosting: Railway

## AI Tools Used

- **Claude Code** (Anthropic, Claude Opus 5.5): AI coding assistant for design, implementation, tests and documentation. Every team member has reviewed the code and can explain it.
- **Google Gemini** (`gemini-3.8-flash`, `gemini-3.5-flash-lite`): runtime model that compiles the risk desk's English rules into exact rule JSON.

## Credits

Open-source libraries:

- [FastAPI](https://fastapi.tiangolo.com/) (MIT)
- [Uvicorn](https://www.uvicorn.org/) (BSD-3-Clause)
- [python-dotenv](https://github.com/theskumar/python-dotenv) (BSD-3-Clause)
- [google-genai](https://github.com/googleapis/python-genai) (Apache-2.0)
- [HTTPX](https://www.python-httpx.org/) (BSD-3-Clause)
- [pytest](https://pytest.org/) (MIT)

## Team

_TBD_
