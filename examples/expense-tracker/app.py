"""Tiny expense tracker: the baseline the example holdouts check in contract mode.

Amounts are signed from the account's point of view: spending is negative,
refunds and income are positive. Transfers between your own accounts are not
spending or income.
"""

from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

UNCATEGORIZED = "uncategorized"


def load_transactions(path: str | Path) -> list[dict[str, Any]]:
    rows = []
    with open(path, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            rows.append({
                "id": row["id"],
                "date": row["date"],
                "description": row["description"],
                "amount": round(float(row["amount"]), 2),
                "category": (row.get("category") or "").strip() or UNCATEGORIZED,
                "kind": (row.get("kind") or "purchase").strip(),
            })
    return rows


def is_transfer(txn: dict[str, Any]) -> bool:
    return txn.get("kind") == "transfer"


def spending_by_category(transactions: Iterable[dict[str, Any]]) -> dict[str, float]:
    """Net spending per category as a positive number. Refunds reduce their category."""
    totals: dict[str, float] = defaultdict(float)
    for txn in transactions:
        if is_transfer(txn):
            continue
        if txn["amount"] < 0 or txn.get("kind") == "refund":
            totals[txn["category"]] += -txn["amount"]
    return {cat: round(total, 2) for cat, total in sorted(totals.items())}


def total_spending(transactions: Iterable[dict[str, Any]]) -> float:
    return round(sum(spending_by_category(transactions).values()), 2)
