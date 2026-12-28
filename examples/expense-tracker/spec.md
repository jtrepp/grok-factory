# Expense tracker pilot

A small, generic pilot for grok-factory. The baseline app
(`examples/expense-tracker/app.py`) already loads transactions and totals net
spending per category. The pilot adds monthly budgets with pacing and a
month summary.

Holdout suite: `holdouts/expense-tracker/` (locked by `MANIFEST.sha256`).
All fixtures are synthetic.

The builder writes the pilot engine to `examples/expense-tracker/pilot.py`.
That module must expose:

- `budget_status(transactions, budgets, as_of)`: for each category in
  `budgets`, a dict with `budget`, `spent`, `remaining`, `pace` and
  `status`. `pace` is the share of the month elapsed through `as_of`
  (day of month divided by days in month). `status` is `under` when
  spent / budget is at most `pace`, `on_pace_to_over` when spending is
  above pace but not over budget, and `over` when spent exceeds budget.
- `month_summary(transactions, budgets, month)`: `month`, `income`,
  `spending`, `net` and `by_category` for one `YYYY-MM` month.
  Transfers between own accounts count as neither income nor spending.
  Refunds reduce spending in their own category.

### Slice 1: Budget pacing

Add `budget_status` with under / on_pace_to_over / over status per category.

- Suite: expense-tracker
- Size: S
- Stakes: normal
- UI: no
- App: examples/expense-tracker/app.py
- Pilot: examples/expense-tracker/pilot.py
- Gates: human reviews the diff and the holdout report

### Slice 2: Month summary

Add `month_summary` with income, spending and net for one month, excluding
transfers and netting refunds against their category.

- Suite: expense-tracker
- Size: M
- Stakes: normal
- UI: no
- App: examples/expense-tracker/app.py
- Pilot: examples/expense-tracker/pilot.py
- Gates: human reviews the diff and the holdout report; merge needs approval
