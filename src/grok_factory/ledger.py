"""Zero-dependency local SQLite run ledger.

Every holdout run can be recorded with the model, lane, outcome, retries,
duration and estimated cost. model_stats() turns those rows into a
leaderboard per (model, lane) and checks each row against the registry's
promotion_policy, so model promotions rest on measured holdout outcomes.

    from grok_factory import ledger
    ledger.record_run(ledger.db_path(), model_id="grok-4.7", lane="build", holdout_passed=True)

Default database: <project>/.grok-factory/runs.db (gitignored). Override with
--db on the registry commands or the GROK_FACTORY_LEDGER_DB environment
variable. Uses only the standard-library sqlite3 module.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from grok_factory.paths import find_root

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at_utc TEXT NOT NULL,
    spec_name TEXT NOT NULL DEFAULT '',
    slice_id TEXT NOT NULL DEFAULT '',
    lane TEXT NOT NULL DEFAULT '',
    size TEXT NOT NULL DEFAULT '',
    model_id TEXT NOT NULL,
    effort TEXT NOT NULL DEFAULT '',
    holdout_passed INTEGER NOT NULL CHECK (holdout_passed IN (0, 1)),
    scenarios_passed INTEGER NOT NULL DEFAULT 0,
    scenarios_total INTEGER NOT NULL DEFAULT 0,
    retries INTEGER NOT NULL DEFAULT 0,
    duration_sec REAL,
    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
    notes TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS runs_model_lane ON runs (model_id, lane);
"""


def db_path(explicit: Path | str | None = None, root: Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("GROK_FACTORY_LEDGER_DB")
    if env:
        return Path(env).expanduser()
    return (root or find_root()) / ".grok-factory" / "runs.db"


def ledger_enabled(flag: bool = False) -> bool:
    """Automatic logging is opt-in: --ledger on run/verify, or GROK_FACTORY_LEDGER=1."""
    return bool(flag) or os.environ.get("GROK_FACTORY_LEDGER", "").strip() == "1"


def connect(path: Path) -> sqlite3.Connection:
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.execute("PRAGMA user_version = " + str(SCHEMA_VERSION))
    conn.commit()
    return conn


def record_run(
    path: Path,
    *,
    model_id: str,
    holdout_passed: bool,
    lane: str = "",
    size: str = "",
    spec_name: str = "",
    slice_id: str = "",
    effort: str = "",
    scenarios_passed: int = 0,
    scenarios_total: int = 0,
    retries: int = 0,
    duration_sec: float | None = None,
    estimated_cost_usd: float = 0.0,
    notes: str = "",
    recorded_at_utc: str | None = None,
) -> int:
    if not model_id:
        raise ValueError("model_id is required")
    if scenarios_passed < 0 or scenarios_total < 0 or scenarios_passed > scenarios_total:
        raise ValueError("scenarios_passed must be between 0 and scenarios_total")
    if retries < 0:
        raise ValueError("retries must be >= 0")
    stamp = recorded_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with closing(connect(Path(path))) as conn, conn:
        cur = conn.execute(
            "INSERT INTO runs (recorded_at_utc, spec_name, slice_id, lane, size, model_id, effort,"
            " holdout_passed, scenarios_passed, scenarios_total, retries, duration_sec,"
            " estimated_cost_usd, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (stamp, spec_name, str(slice_id), lane, size, model_id, effort, 1 if holdout_passed else 0,
             int(scenarios_passed), int(scenarios_total), int(retries), duration_sec,
             float(estimated_cost_usd or 0.0), notes),
        )
        return int(cur.lastrowid)


def promotion_check(row: dict[str, Any], policy: dict[str, Any] | None) -> tuple[bool | None, list[str]]:
    """Return (eligible, blockers). eligible is None when no policy is available."""
    if not policy:
        return None, []
    blockers = []
    if row["runs"] < policy["min_runs"]:
        blockers.append("runs " + str(row["runs"]) + " < min_runs " + str(policy["min_runs"]))
    rate = row["holdout_pass_rate"]
    if rate is None or rate < policy["min_holdout_pass_rate"]:
        blockers.append("holdout pass rate " + ("n/a" if rate is None else format(rate * 100, ".1f") + "%")
                        + " < " + format(policy["min_holdout_pass_rate"] * 100, ".1f") + "%")
    if row["avg_retries"] is not None and row["avg_retries"] > policy["max_avg_retries"]:
        blockers.append("avg retries " + format(row["avg_retries"], ".2f") + " > "
                        + format(policy["max_avg_retries"], ".2f"))
    return not blockers, blockers


def model_stats(path: Path, policy: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Leaderboard rows per (model_id, lane), best holdout pass rate first.

    cost_per_passing_slice_usd is total estimated cost divided by passing runs,
    so failed attempts count against the model. None when nothing passed.
    A missing database returns an empty list and is not created.
    """
    path = Path(path)
    if str(path) != ":memory:" and not path.is_file():
        return []
    with closing(connect(path)) as conn:
        rows = conn.execute(
            "SELECT model_id, lane, COUNT(*) AS runs, SUM(holdout_passed) AS passed,"
            " AVG(retries) AS avg_retries, AVG(duration_sec) AS avg_duration_sec,"
            " SUM(estimated_cost_usd) AS total_cost_usd, SUM(scenarios_passed) AS scenarios_passed,"
            " SUM(scenarios_total) AS scenarios_total"
            " FROM runs GROUP BY model_id, lane"
        ).fetchall()
    out = []
    for r in rows:
        runs = int(r["runs"])
        passed = int(r["passed"] or 0)
        item: dict[str, Any] = {
            "model_id": r["model_id"],
            "lane": r["lane"],
            "runs": runs,
            "passed": passed,
            "holdout_pass_rate": (passed / runs) if runs else None,
            "avg_retries": r["avg_retries"],
            "avg_duration_sec": r["avg_duration_sec"],
            "total_cost_usd": float(r["total_cost_usd"] or 0.0),
            "cost_per_passing_slice_usd": (float(r["total_cost_usd"] or 0.0) / passed) if passed else None,
            "scenarios_passed": int(r["scenarios_passed"] or 0),
            "scenarios_total": int(r["scenarios_total"] or 0),
        }
        item["promotion_eligible"], item["promotion_blockers"] = promotion_check(item, policy)
        out.append(item)
    out.sort(key=lambda s: (-(s["holdout_pass_rate"] or 0), s["avg_retries"] or 0, s["model_id"], s["lane"]))
    return out


def scenario_counts(report: dict[str, Any]) -> tuple[int, int]:
    """Count passed and total checks (existing + pilot) in a holdout report."""
    passed = total = 0
    for row in report.get("scenarios") or []:
        for key in ("existing", "pilot"):
            if key in row:
                total += 1
                passed += row[key].get("status") == "pass"
    return passed, total
