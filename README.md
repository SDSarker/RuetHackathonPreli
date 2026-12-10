# Byte City — Mission 01 API

Submission for the **Byte City AI Hackathon** (RUET CSE Fest 2K27), Mission 01: Online Preliminary.

**Night Watch** is Byte City Bank's real-time fraud rule engine. The grader streams the events of many simulated banking nights to `POST /decide`; for each event the service returns the one correct decision (`APPROVE` / `HOLD` / `DECLINE` / `ACK`), keeping balances, holds and freezes right while events arrive late, twice, out of order or never.

### How it works

| Part | File | What it does |
|---|---|---|
| Validation | `backend/validation.py` | 400 errors: `MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE` (strict JSON types: `true` is not `1`) |
| Ordering | `backend/session.py` | Per-night buffer keyed by `seq`. Processes strictly in seq order; waits `gap_timeout_ms` for a missing seq, then gives it up (late copy → `409 STALE_SEQ`). Duplicates get the stored first answer; a changed payload → `409 PAYLOAD_MISMATCH` |
| Ledger + pipeline | `backend/session.py` | Problem Statement §10.2 steps 1–7: money in, frozen, funds, rules, hold capacity per Dhaka hour, freeze, apply. Analyst verdicts release/capture holds and mark fraud payees |
| Facts & features | `backend/features.py` | Every keyword of the table: event fields, built-ins, ~45 history features (window `[t−W, t]`, key, include-current rules) and the condition evaluator (missing → false, strict types, NFC + lower-case `contains_any`) |
| Rule compiler | `backend/compiler.py`, `backend/prompt.py` | Each spoken rule → exact JSON rule via Gemini (`gemini-3.5-flash`, Claude also supported), rules compiled in parallel, cached by text, validated; failure → `422 COMPILATION_FAILED` |

Concurrency: one process, asyncio; each night's events are applied one at a time in seq order, so a rush of ~30 requests can never overdraw an account. **Run with one worker** (state is in memory).

### Assumption to know
When several rules match (earlier ones with "keep checking the rest"), the final decision is the most severe (`DECLINE` > `HOLD` > `APPROVE`); `reason_codes` lists the matched rules' reasons in evaluation order without duplicates (`NONE` dropped unless it is the only one).

Other choices where the documents leave room:

- **Gap timeout.** Each missing seq is waited for `gap_timeout_ms` from when the night reaches it. Many lost seqs in a row would add up, so once the oldest waiting request has waited 6.5 s the remaining gaps are given up at once: every answer stays within the 8 s limit.
- **A rule that cannot be compiled.** Gemini compiles each rule; if it fails or is slow, a deterministic parser of the desk's conventions (Rule Language 1.7, `backend/nlparse/`) takes over, in a separate process so it never delays other requests. If a rule still cannot be compiled, the others in the ruleset are kept (the expected answer is always the ACK and later answers are graded against the new rules); only if none compiles is the answer `422 COMPILATION_FAILED`.
- **Undefined facts.** A phrase that matches no keyword exactly (other window, other key, or "not counting this one" for a feature that counts it) reads a missing fact. When the text explicitly says "not counting this one" and Gemini picked a feature that counts the current event, that leaf reads a missing fact too. Gemini output is also checked strictly (value types per operator, one form per condition) and retried or replaced by the parser if malformed.
- **Ended nights** are kept in memory for 6 hours after `SESSION_END`, so late duplicates still get their stored answer.

## Live Deployment

- **Base URL:** https://night-watch-74668790514.asia-southeast1.run.app
- **Health check:** `GET /health` → `200 {"status": "ok"}`

## Tech Stack

- **Language:** Python 3.12
- **Framework:** FastAPI + Uvicorn
- **Database:** none (in-memory state per night)
- **Rule compiler:** Gemini API (`gemini-3.5-flash`, REST via HTTPX); Claude API optional
- **Hosting:** Google Cloud Run, `asia-southeast1` (`Dockerfile`; min = max = 1 instance, since state is in memory). A `Procfile` is also included for Railway.

### Environment variables

| Name | Default | Meaning |
|---|---|---|
| `GEMINI_API_KEY` | required | Key for the rule compiler (Gemini) |
| `NW_PROVIDER` | `gemini` if `GEMINI_API_KEY` is set, else `anthropic` | Which LLM compiles rules |
| `NW_MODEL` | `gemini-3.5-flash` | Model used to compile rules |
| `NW_EFFORT` | `low` | Thinking level for compiling (lower is faster) |
| `ANTHROPIC_API_KEY` | – | Only if `NW_PROVIDER=anthropic` |

Locally, put `GEMINI_API_KEY=...` in `.env` (gitignored); it is loaded at startup.
| `NW_COMPILE_BUDGET_S` | `6.5` | Time budget for compiling one ruleset (the grader's limit is 8 s) |

## Setup & Run Locally

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn backend.main:app --reload --port 8000
```

The API is then available at `http://localhost:8000` and interactive docs at `http://localhost:8000/docs`.

## API Endpoints

- `GET /health` → `200 {"status":"ok"}`
- `POST /decide` → one event (Problem Statement §7) in, one response (§8) out

## Testing

```bash
pytest                                   # Night 0 replay + edge cases (no network)
python -m tests.replay BYTECITY_AIHackathon_RUET_CSEFEST_2K27/problem_set/Night_Watch_Night_0.json            # in-process
python -m tests.replay BYTECITY_AIHackathon_RUET_CSEFEST_2K27/problem_set/Night_Watch_Night_0.json https://<your-url>   # deployed
python -m tests.compile_check            # live LLM compile accuracy + latency (needs GEMINI_API_KEY)
```

### Synthetic nights (our own test cases)

Beyond Night 0, we wrote three more nights in the exact Night 0 file format (`tests/nights/`).
Their expected answers were derived by hand from the Problem Statement and Rule Language, not by
running this service, so they check the engine independently. `pytest` replays all of them
(`tests/test_nights.py`); without `GEMINI_API_KEY` this also exercises the deterministic parser fallback.

| Night | What it covers |
|---|---|
| `T-01-ledger` | holds, hold capacity per hour, FRAUD verdict (twice), confirmed-fraud payee, freeze, money in, frozen account, INTERNAL transfer with insufficient funds |
| `T-02-ordering` | out-of-order wave, duplicate (same answer), PAYLOAD_MISMATCH, lost seq then STALE_SEQ, every validation error code |
| `T-03-rules-update` | windowed features, RULES_UPDATE mid-night, priority order, `stop`, multiple matching rules |

```bash
python tests/nights/generate.py          # regenerate the night files
python -m tests.replay tests/nights/T-02-ordering.json https://<your-url>
```

A Postman collection built from every night file, with a test on each graded field, is in
`postman/NightWatch.postman_collection.json` (rebuild with `python tests/make_postman.py`).

### Regression tests from code review

`tests/test_review_fixes.py` holds one test per bug found while reviewing the service (each failed before its fix): unknown nested fields vs PAYLOAD_MISMATCH, a changed documented field (a LOGIN's amount) as a mismatch, many lost seqs within the 8 s limit, NaN/Infinity as MALFORMED_JSON, the compile budget with a slow LLM, malformed LLM rules, and parser fallback cases (undefined features, "not counting this one", account vs customer vs card keys, scope of "it is not the case that", device and beneficiary fields).

Branches merged into `main` are kept as tags: `archive/rjb`, `archive/Rafid`, `archive/labib`, `archive/soumya`.

### Load test

`tests/load.py` plays many synthetic nights at once, delivered like the grader does (out-of-order
waves, duplicates, lost seqs with late copies, invalid and changed payloads, rushes of 30 money-out
events). Every answer is checked against a calm in-process replay and against an independent
re-computation of the ledger (§10), and must come back within 8 s. `pytest` runs a 2-night version
(`tests/test_load_smoke.py`).

```bash
python -m tests.load                                   # in-process, 12 nights
python -m tests.load --url http://127.0.0.1:8000 --nights 4
python -m tests.load --url https://<your-url> --nights 4 --cold
python -m tests.load --slow-compile 6.5                # a lost seq before a slow RULES_UPDATE
python -m tests.load --soak 5                          # 5 minutes of rounds: memory and latency drift
python -m tests.load --compile 8                       # 8 nights with new rule texts (calls the LLM)
python -m tests.load --report load.json                # JSON report
```

Over HTTP on one machine, keep `--nights` around 4: the run prints an HTTP `/health` baseline, and if
that is already slow the delay is the host, not the engine.

## AI Tools Used

- **Claude Code** (Anthropic, Claude Opus 5.5): used as an AI coding assistant for implementation, tests and documentation. All team members have reviewed and can explain the submitted code.
- **Gemini API** (`gemini-3.5-flash`): used at runtime to translate the desk's English rules into the exact rule language.

## Credits

Open-source libraries used:

- [FastAPI](https://fastapi.tiangolo.com/) (MIT)
- [Uvicorn](https://www.uvicorn.org/) (BSD-3-Clause)
- [Pydantic](https://docs.pydantic.dev/) (MIT)
- Google Gemini API (rule compilation); [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python) (MIT) as an optional provider
- [HTTPX](https://www.python-httpx.org/) (BSD-3-Clause), [pytest](https://pytest.org/) (MIT), [pytest-asyncio](https://github.com/pytest-dev/pytest-asyncio) (Apache-2.0)

## Team

**BUET_Namnai**

- Soumya Deep Sarkar
- Farhan Labib
- Rafid Mostafiz
- Rafsan Jani Bin Islam
