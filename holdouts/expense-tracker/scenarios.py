"""Expense tracker holdout scenarios (hash-locked by MANIFEST.sha256).

Written before the pilot build and kept outside the builder's edit scope:
grok_factory.verify refuses to run (exit 3) when any file in this folder
changed, was added, or was removed. Every fixture here is synthetic.

Each scenario has two checks:

* existing: baseline checks against examples/expense-tracker/app.py. They run
  in contract mode and full mode.
* pilot: acceptance checks against the pilot engine
  (examples/expense-tracker/pilot.py). They run in full mode only and report
  not_implemented until that module exists.
"""

from __future__ import annotations

import calendar
import importlib.util
import json
from datetime import date
from pathlib import Path
from typing import Any, NamedTuple

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
ROOT = HERE.parents[1]
APP_PATH = ROOT / "examples" / "expense-tracker" / "app.py"
PILOT_PATH = ROOT / "examples" / "expense-tracker" / "pilot.py"

MONTH = "2026-03"
AS_OF = date(2026, 3, 15)


class CheckFailure(AssertionError):
    """A holdout expectation did not hold."""


def expect(condition: Any, message: str) -> None:
    if not condition:
        raise CheckFailure(message)


def close(a: Any, b: float, tol: float = 0.005) -> bool:
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load " + str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def app() -> Any:
    return _load("expense_tracker_app", APP_PATH)


def load_pilot() -> Any | None:
    if not PILOT_PATH.is_file():
        return None
    return _load("expense_tracker_pilot", PILOT_PATH)


def transactions() -> list[dict[str, Any]]:
    return app().load_transactions(FIXTURES / "transactions.csv")


def march() -> list[dict[str, Any]]:
    return [t for t in transactions() if t["date"].startswith(MONTH)]


def budget_fixture() -> dict[str, Any]:
    return json.loads((FIXTURES / "budgets.json").read_text(encoding="utf-8"))


def pilot_call(pilot: Any, name: str, *args: Any) -> Any:
    fn = getattr(pilot, name, None)
    expect(callable(fn), "pilot engine has no " + name + "()")
    return fn(*args)


# --- baseline (contract) checks ----------------------------------------------

def baseline_loads_fixture() -> str:
    rows = transactions()
    expect(len(rows) == 13, "expected 13 fixture rows, got " + str(len(rows)))
    expect(all(isinstance(r["amount"], float) for r in rows), "amounts must be floats")
    return "13 rows loaded"


def baseline_transfers_excluded() -> str:
    totals = app().spending_by_category(march())
    expect("transfer" not in totals, "transfers between own accounts counted as spending")
    return "transfers excluded"


def baseline_refunds_net_in_category() -> str:
    totals = app().spending_by_category(march())
    # groceries: 42.50 + 37.25 - 10.00 refund = 69.75; books: 30.00 - 12.00 refund = 18.00
    expect(close(totals.get("groceries"), 69.75), "groceries net " + str(totals.get("groceries")) + " != 69.75")
    expect(close(totals.get("books"), 18.00), "books net " + str(totals.get("books")) + " != 18.00")
    return "refunds netted"


def baseline_month_total() -> str:
    total = app().total_spending(march())
    expect(close(total, 190.50), "March spending " + str(total) + " != 190.50")
    return "March spending 190.50"


# --- pilot (acceptance) checks ------------------------------------------------

def pilot_budget_fields(pilot: Any) -> str:
    status = pilot_call(pilot, "budget_status", march(), budget_fixture()["budgets"], AS_OF)
    expect(set(status) == {"groceries", "dining", "transport", "books"},
           "budget_status categories " + str(sorted(status)) + " are wrong")
    for cat, row in status.items():
        missing = {"budget", "spent", "remaining", "pace", "status"} - set(row)
        expect(not missing, cat + " is missing " + str(sorted(missing)))
    return "fields present"


def pilot_pace_is_day_share(pilot: Any) -> str:
    status = pilot_call(pilot, "budget_status", march(), budget_fixture()["budgets"], AS_OF)
    want = AS_OF.day / calendar.monthrange(AS_OF.year, AS_OF.month)[1]
    for cat, row in status.items():
        expect(close(row["pace"], want, 0.001), cat + " pace " + str(row["pace"]) + " != " + str(round(want, 4)))
    return "pace " + str(round(want, 4))


def pilot_status_bands(pilot: Any) -> str:
    status = pilot_call(pilot, "budget_status", march(), budget_fixture()["budgets"], AS_OF)
    # pace on the 15th of a 31-day month is about 0.484
    # groceries 69.75/150 = 0.465 -> under; dining 42.75/40 -> over;
    # transport 60/60 = 1.0, at budget but above pace -> on_pace_to_over; books 18/50 -> under
    want = {"groceries": "under", "dining": "over", "transport": "on_pace_to_over", "books": "under"}
    for cat, band in want.items():
        got = status[cat]["status"]
        expect(got == band, cat + " status " + str(got) + " != " + band)
    expect(close(status["dining"]["remaining"], -2.75), "dining remaining should be -2.75")
    return "status bands correct"


def pilot_budget_ignores_other_months(pilot: Any) -> str:
    status = pilot_call(pilot, "budget_status", transactions(), budget_fixture()["budgets"], AS_OF)
    expect(close(status["groceries"]["spent"], 69.75),
           "groceries spent " + str(status["groceries"]["spent"]) + " includes other months or refunds")
    return "other months ignored"


def pilot_summary_excludes_transfers(pilot: Any) -> str:
    summary = pilot_call(pilot, "month_summary", transactions(), budget_fixture()["budgets"], MONTH)
    expect(close(summary.get("income"), 3000.00), "income " + str(summary.get("income")) + " != 3000.00")
    expect(close(summary.get("spending"), 190.50), "spending " + str(summary.get("spending")) + " != 190.50")
    expect(close(summary.get("net"), 2809.50), "net " + str(summary.get("net")) + " != 2809.50")
    expect("transfer" not in (summary.get("by_category") or {}), "summary lists transfers as a category")
    return "summary excludes transfers"


def pilot_summary_refund_only_month(pilot: Any) -> str:
    summary = pilot_call(pilot, "month_summary", transactions(), budget_fixture()["budgets"], "2026-02")
    expect(close(summary.get("spending"), 64.50), "February spending " + str(summary.get("spending")) + " != 64.50")
    expect(close(summary.get("income"), 0.0), "February income should be 0")
    return "February spending 64.50"


class Scenario(NamedTuple):
    id: str
    invariant: str
    slice: str
    existing: Any
    pilot: Any



SCENARIOS = [
    Scenario("baseline-loads-fixture", "fixture loads with typed amounts", "0",
             baseline_loads_fixture, lambda pilot: "baseline only"),
    Scenario("baseline-transfers-excluded", "transfers are not spending", "0",
             baseline_transfers_excluded, lambda pilot: "baseline only"),
    Scenario("baseline-refunds-net", "refunds reduce their own category", "0",
             baseline_refunds_net_in_category, lambda pilot: "baseline only"),
    Scenario("baseline-month-total", "monthly spending total matches the fixture", "0",
             baseline_month_total, lambda pilot: "baseline only"),
    Scenario("pilot-budget-fields", "budget_status reports every budgeted category", "1",
             lambda: "covered by baseline", pilot_budget_fields),
    Scenario("pilot-pace", "pace is the elapsed share of the month", "1",
             lambda: "covered by baseline", pilot_pace_is_day_share),
    Scenario("pilot-status-bands", "under / on_pace_to_over / over bands", "1",
             lambda: "covered by baseline", pilot_status_bands),
    Scenario("pilot-month-scope", "budget spending ignores other months", "1",
             lambda: "covered by baseline", pilot_budget_ignores_other_months),
    Scenario("pilot-summary-transfers", "summary excludes transfers and nets refunds", "2",
             lambda: "covered by baseline", pilot_summary_excludes_transfers),
    Scenario("pilot-summary-february", "summary for a month with no income", "2",
             lambda: "covered by baseline", pilot_summary_refund_only_month),
]
