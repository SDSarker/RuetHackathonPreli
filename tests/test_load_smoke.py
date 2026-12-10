"""Small version of tests/load.py for the normal test run: 2 nights in-process.

Catches regressions in ordering, idempotency, isolation and the ledger under
concurrent, messy delivery. Takes about 10 s (gap waits and late copies are real).
"""
from tests.load import run_load


async def test_load_smoke():
    rep = await run_load(nights=2, seed=11, quiet=True)
    assert rep["errors"] == [], rep["errors"][:10]
    assert rep["ledger_errors"] == [], rep["ledger_errors"][:10]
    assert rep["latency"]["max"] < 8.0
