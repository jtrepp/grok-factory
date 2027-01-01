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
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from grok_factory.paths import factory_main_root, find_root

SCHEMA_VERSION = 3
HEARTBEAT_INTERVAL_SEC = 60

RUN_STATUS_RUNNING = "running"
RUN_STATUS_COMPLETED = "completed"
RUN_STATUS_FAILED = "failed"
RUN_STATUS_REFUSED = "refused"

# Columns added in schema v2 (idempotent migration via ALTER TABLE).
MIGRATION_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("repo", "TEXT NOT NULL DEFAULT ''"),
    ("started_at_utc", "TEXT"),
    ("ended_at_utc", "TEXT"),
    ("builder_sec", "REAL"),
    ("usage_before_pct", "REAL"),
    ("usage_after_pct", "REAL"),
    ("tests_before", "TEXT NOT NULL DEFAULT ''"),
    ("tests_after", "TEXT NOT NULL DEFAULT ''"),
    ("pr_url", "TEXT NOT NULL DEFAULT ''"),
    ("merge_sha", "TEXT NOT NULL DEFAULT ''"),
    ("retro_path", "TEXT NOT NULL DEFAULT ''"),
)

MIGRATION_V3_COLUMNS: tuple[tuple[str, str], ...] = (
    ("status", "TEXT NOT NULL DEFAULT ''"),
    ("heartbeat_at_utc", "TEXT"),
    ("runner_pid", "INTEGER"),
)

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
    notes TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    started_at_utc TEXT,
    ended_at_utc TEXT,
    builder_sec REAL,
    usage_before_pct REAL,
    usage_after_pct REAL,
    tests_before TEXT NOT NULL DEFAULT '',
    tests_after TEXT NOT NULL DEFAULT '',
    pr_url TEXT NOT NULL DEFAULT '',
    merge_sha TEXT NOT NULL DEFAULT '',
    retro_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    heartbeat_at_utc TEXT,
    runner_pid INTEGER
);
CREATE INDEX IF NOT EXISTS runs_model_lane ON runs (model_id, lane);
"""

UPDATABLE_COLUMNS = frozenset({
    "pr_url", "merge_sha", "retries", "retro_path", "tests_after", "tests_before",
    "holdout_passed", "notes", "ended_at_utc", "recorded_at_utc", "status",
    "heartbeat_at_utc", "runner_pid", "duration_sec", "builder_sec",
    "usage_before_pct", "usage_after_pct", "scenarios_passed", "scenarios_total",
})


def db_path(explicit: Path | str | None = None, root: Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("GROK_FACTORY_LEDGER_DB")
    if env:
        return Path(env).expanduser()
    return factory_main_root(root) / ".grok-factory" / "runs.db"


def ledger_enabled(flag: bool = False) -> bool:
    """Automatic logging is opt-in: --ledger on run/verify, or GROK_FACTORY_LEDGER=1."""
    return bool(flag) or os.environ.get("GROK_FACTORY_LEDGER", "").strip() == "1"


def _table_columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(runs)")}


def migrate_schema(conn: sqlite3.Connection) -> None:
    """Add v2/v3 columns to an existing database without altering existing values."""
    existing = _table_columns(conn)
    for name, typedef in MIGRATION_V2_COLUMNS + MIGRATION_V3_COLUMNS:
        if name not in existing:
            conn.execute("ALTER TABLE runs ADD COLUMN " + name + " " + typedef)
    conn.execute("PRAGMA user_version = " + str(SCHEMA_VERSION))


def connect(path: Path) -> sqlite3.Connection:
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate_schema(conn)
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
    repo: str = "",
    effort: str = "",
    scenarios_passed: int = 0,
    scenarios_total: int = 0,
    retries: int = 0,
    duration_sec: float | None = None,
    builder_sec: float | None = None,
    started_at_utc: str | None = None,
    ended_at_utc: str | None = None,
    usage_before_pct: float | None = None,
    usage_after_pct: float | None = None,
    tests_before: str = "",
    tests_after: str = "",
    pr_url: str = "",
    merge_sha: str = "",
    retro_path: str = "",
    estimated_cost_usd: float = 0.0,
    notes: str = "",
    recorded_at_utc: str | None = None,
    status: str = "",
) -> int:
    if not model_id:
        raise ValueError("model_id is required")
    if scenarios_passed < 0 or scenarios_total < 0 or scenarios_passed > scenarios_total:
        raise ValueError("scenarios_passed must be between 0 and scenarios_total")
    if retries < 0:
        raise ValueError("retries must be >= 0")
    stamp = recorded_at_utc or ended_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    bsec = builder_sec if builder_sec is not None else duration_sec
    with closing(connect(Path(path))) as conn, conn:
        cur = conn.execute(
            "INSERT INTO runs (recorded_at_utc, spec_name, slice_id, lane, size, model_id, effort,"
            " holdout_passed, scenarios_passed, scenarios_total, retries, duration_sec,"
            " estimated_cost_usd, notes, repo, started_at_utc, ended_at_utc, builder_sec,"
            " usage_before_pct, usage_after_pct, tests_before, tests_after, pr_url, merge_sha, retro_path,"
            " status, heartbeat_at_utc, runner_pid)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
            (stamp, spec_name, str(slice_id), lane, size, model_id, effort, 1 if holdout_passed else 0,
             int(scenarios_passed), int(scenarios_total), int(retries), duration_sec,
             float(estimated_cost_usd or 0.0), notes, repo, started_at_utc, ended_at_utc, bsec,
             usage_before_pct, usage_after_pct, tests_before, tests_after, pr_url, merge_sha, retro_path,
             status or (RUN_STATUS_COMPLETED if ended_at_utc else "")),
        )
        return int(cur.lastrowid)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def start_run(
    path: Path,
    *,
    model_id: str,
    lane: str = "",
    size: str = "",
    spec_name: str = "",
    slice_id: str = "",
    repo: str = "",
    effort: str = "",
    scenarios_passed: int = 0,
    scenarios_total: int = 0,
    retries: int = 0,
    usage_before_pct: float | None = None,
    tests_before: str = "",
    estimated_cost_usd: float = 0.0,
    notes: str = "",
    started_at_utc: str | None = None,
    recorded_at_utc: str | None = None,
    heartbeat_at_utc: str | None = None,
    runner_pid: int | None = None,
) -> int:
    """Insert an in-flight run row (status running)."""
    if not model_id:
        raise ValueError("model_id is required")
    stamp = started_at_utc or _utc_now()
    recorded = recorded_at_utc or stamp
    heartbeat = heartbeat_at_utc or stamp
    pid = runner_pid if runner_pid is not None else os.getpid()
    with closing(connect(Path(path))) as conn, conn:
        cur = conn.execute(
            "INSERT INTO runs (recorded_at_utc, spec_name, slice_id, lane, size, model_id, effort,"
            " holdout_passed, scenarios_passed, scenarios_total, retries, duration_sec,"
            " estimated_cost_usd, notes, repo, started_at_utc, ended_at_utc, builder_sec,"
            " usage_before_pct, usage_after_pct, tests_before, tests_after, pr_url, merge_sha, retro_path,"
            " status, heartbeat_at_utc, runner_pid)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, NULL, ?, ?, ?, ?, NULL, NULL,"
            " ?, NULL, ?, '', '', '', '', ?, ?, ?)",
            (recorded, spec_name, str(slice_id), lane, size, model_id, effort,
             int(scenarios_passed), int(scenarios_total), int(retries),
             float(estimated_cost_usd or 0.0), notes, repo, stamp,
             usage_before_pct, tests_before,
             RUN_STATUS_RUNNING, heartbeat, int(pid)),
        )
        return int(cur.lastrowid)


def touch_heartbeat(path: Path, run_id: int) -> None:
    stamp = _utc_now()
    update_run(path, run_id, heartbeat_at_utc=stamp)


def finalize_run(path: Path, run_id: int, *, status: str, **fields: Any) -> None:
    if status not in (RUN_STATUS_COMPLETED, RUN_STATUS_FAILED, RUN_STATUS_REFUSED, ""):
        raise ValueError("invalid run status: " + status)
    fields = dict(fields)
    fields["status"] = status
    update_run(path, run_id, **fields)


def record_refused(path: Path, **fields: Any) -> int:
    """One-shot refused row (no heartbeat)."""
    fields = dict(fields)
    fields["holdout_passed"] = False
    stamp = fields.pop("ended_at_utc", None) or fields.pop("started_at_utc", None) or _utc_now()
    fields.setdefault("started_at_utc", stamp)
    fields.setdefault("ended_at_utc", stamp)
    fields.setdefault("recorded_at_utc", stamp)
    fields.setdefault("duration_sec", 0.0)
    fields.setdefault("builder_sec", 0.0)
    with closing(connect(Path(path))) as conn, conn:
        cur = conn.execute(
            "INSERT INTO runs (recorded_at_utc, spec_name, slice_id, lane, size, model_id, effort,"
            " holdout_passed, scenarios_passed, scenarios_total, retries, duration_sec,"
            " estimated_cost_usd, notes, repo, started_at_utc, ended_at_utc, builder_sec,"
            " usage_before_pct, usage_after_pct, tests_before, tests_after, pr_url, merge_sha, retro_path,"
            " status, heartbeat_at_utc, runner_pid)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                fields.get("recorded_at_utc", stamp),
                fields.get("spec_name", ""),
                str(fields.get("slice_id", "")),
                fields.get("lane", ""),
                fields.get("size", ""),
                fields["model_id"],
                fields.get("effort", ""),
                int(fields.get("scenarios_passed", 0)),
                int(fields.get("scenarios_total", 0)),
                int(fields.get("retries", 0)),
                fields.get("duration_sec"),
                float(fields.get("estimated_cost_usd", 0.0)),
                fields.get("notes", ""),
                fields.get("repo", ""),
                fields.get("started_at_utc"),
                fields.get("ended_at_utc"),
                fields.get("builder_sec"),
                fields.get("usage_before_pct"),
                fields.get("usage_after_pct"),
                fields.get("tests_before", ""),
                fields.get("tests_after", ""),
                fields.get("pr_url", ""),
                fields.get("merge_sha", ""),
                fields.get("retro_path", ""),
                RUN_STATUS_REFUSED,
                fields.get("heartbeat_at_utc"),
                fields.get("runner_pid"),
            ),
        )
        return int(cur.lastrowid)


class RunSession:
    """Start a running ledger row, heartbeat while work runs, finalize one row at the end."""

    def __init__(self, path: Path, *, heartbeat_interval: float | None = None) -> None:
        self.path = Path(path)
        self.interval = HEARTBEAT_INTERVAL_SEC if heartbeat_interval is None else heartbeat_interval
        self.run_id: int | None = None
        self.start_error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._start_fields: dict[str, Any] = {}

    def start(self, **fields: Any) -> int | None:
        self._start_fields = dict(fields)
        try:
            self.run_id = start_run(self.path, **fields)
        except (OSError, ValueError, sqlite3.Error) as exc:
            err_type = "sqlite3.Error" if isinstance(exc, sqlite3.Error) else type(exc).__name__
            self.start_error = err_type + ": " + str(exc)
            return None
        self._stop.clear()
        self._thread = threading.Thread(target=self._heartbeat_loop, daemon=True, name="ledger-heartbeat")
        self._thread.start()
        return self.run_id

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self.interval):
            if self.run_id is None:
                continue
            try:
                touch_heartbeat(self.path, self.run_id)
            except (OSError, ValueError, sqlite3.Error):
                pass

    def stop_heartbeat(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval + 5)

    def finish(self, *, status: str, holdout_passed: bool, **fields: Any) -> dict[str, Any]:
        self.stop_heartbeat()
        fields = dict(fields)
        fields["holdout_passed"] = holdout_passed
        if self.run_id is not None:
            try:
                finalize_run(self.path, self.run_id, status=status, **fields)
                return {"recorded": True, "id": self.run_id, "db": str(self.path)}
            except (OSError, ValueError, sqlite3.Error) as exc:
                err_type = "sqlite3.Error" if isinstance(exc, sqlite3.Error) else type(exc).__name__
                return {"recorded": False, "id": self.run_id, "db": str(self.path),
                        "error": err_type + ": " + str(exc)}
        try:
            ended = fields.get("ended_at_utc") or fields.get("recorded_at_utc") or _utc_now()
            run_id = record_run(
                self.path,
                model_id=self._start_fields.get("model_id", "unknown"),
                holdout_passed=holdout_passed,
                status=status,
                **{k: v for k, v in {**self._start_fields, **fields}.items()
                   if k not in ("model_id", "holdout_passed")},
                recorded_at_utc=ended,
            )
            return {"recorded": True, "id": run_id, "db": str(self.path),
                    "fallback_insert": True, "start_error": self.start_error}
        except (OSError, ValueError, sqlite3.Error) as exc:
            err_type = "sqlite3.Error" if isinstance(exc, sqlite3.Error) else type(exc).__name__
            msg = err_type + ": " + str(exc)
            if self.start_error:
                msg = self.start_error + "; finalize: " + msg
            return {"recorded": False, "db": str(self.path), "error": msg, "start_error": self.start_error}


def read_run_row(path: Path, run_id: int) -> dict[str, Any] | None:
    """Read-only fetch of one ledger row (acceptance harness metrics)."""
    if run_id < 1:
        return None
    with closing(connect(Path(path))) as conn:
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        return None
    return dict(row)


def update_run(path: Path, run_id: int, **fields: Any) -> None:
    if run_id < 1:
        raise ValueError("run id must be >= 1")
    unknown = set(fields) - UPDATABLE_COLUMNS
    if unknown:
        raise ValueError("unknown update fields: " + ", ".join(sorted(unknown)))
    if not fields:
        raise ValueError("no fields to update")
    if "retries" in fields and int(fields["retries"]) < 0:
        raise ValueError("retries must be >= 0")
    if "pr_url" in fields and fields["pr_url"] and not str(fields["pr_url"]).startswith("http"):
        raise ValueError("pr_url must be an http(s) URL")
    if "merge_sha" in fields and fields["merge_sha"]:
        sha = str(fields["merge_sha"])
        if len(sha) < 7 or not all(c in "0123456789abcdef" for c in sha.lower()):
            raise ValueError("merge_sha must be a git commit hash")
    if "holdout_passed" in fields:
        fields["holdout_passed"] = 1 if fields["holdout_passed"] else 0
    sets = ", ".join(key + " = ?" for key in fields)
    values = list(fields.values()) + [run_id]
    with closing(connect(Path(path))) as conn, conn:
        cur = conn.execute("UPDATE runs SET " + sets + " WHERE id = ?", values)
        if cur.rowcount == 0:
            raise ValueError("no run with id " + str(run_id))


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
            " FROM runs WHERE status IS NULL OR status != ? GROUP BY model_id, lane",
            (RUN_STATUS_RUNNING,),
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


def create_v1_database(path: Path) -> None:
    """Create a schema-v1 database (for migration tests only)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(path))) as conn:
        conn.executescript("""
CREATE TABLE runs (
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
PRAGMA user_version = 1;
""")
        conn.commit()