"""Workflow benchmark planner, ledger, and harness flags (no live models)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from grok_factory import ledger, registry
from grok_factory.acceptance import benchmark, harness, scoring
from grok_factory.acceptance.benchmark import WorkflowBenchmarkPlanner
from grok_factory.acceptance.tasks import BENCHMARK_TASKS, AcceptanceTask, RUFF_BIN

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPT = ROOT / "scripts" / "grok5_acceptance.py"
PY = sys.executable


def _cli(*args: str, env: dict[str, str] | None = None):
    full = dict(os.environ, PYTHONPATH=str(SRC), PYTHONDONTWRITEBYTECODE="1")
    full.update(env or {})
    return subprocess.run(
        [PY, str(SCRIPT), *args],
        cwd=str(ROOT),
        env=full,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _registry_cli(*args: str):
    full = dict(os.environ, PYTHONPATH=str(SRC), PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [PY, "-m", "grok_factory.registry", *args],
        cwd=str(ROOT),
        env=full,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_benchmark_task_count_and_types():
    assert 6 <= len(BENCHMARK_TASKS) <= 8
    types = {t.benchmark_type for t in BENCHMARK_TASKS}
    assert "build-infra" in types
    assert all("grok_development" in str(t.repo) for t in BENCHMARK_TASKS)


def test_planner_one_attempt_then_retry_near_leader():
    tasks = ["a", "b"]
    models = ["m1", "m2"]
    efforts = {"m1": "high", "m2": "high"}
    planner = WorkflowBenchmarkPlanner(tasks, models, efforts)
    assert len(planner.pending()) == 4
    for run in list(planner.pending()):
        passed = run.model == "m1" and run.task_id == "a"
        planner.mark_complete(run, passed)
    assert planner.models_needing_retry(2) == {"m1"}


def test_cooldown_blocks_recent(tmp_path):
    db = tmp_path / "runs.db"
    ledger.record_benchmark_result(
        db,
        model_id="grok-4.7",
        task_id="gd1700",
        task_type="build-infra",
        passed=True,
    )
    msg = benchmark.cooldown_blocks_rerun(db, "grok-4.7", force=False, new_candidate=None)
    assert msg and "30" in msg
    assert benchmark.cooldown_blocks_rerun(db, "grok-4.7", force=True, new_candidate=None) is None
    assert benchmark.cooldown_blocks_rerun(db, "grok-4.6", force=False, new_candidate="grok-4.6") is None


def test_refuse_paid_without_flag():
    data = json.loads((ROOT / "config" / "model_registry.json").read_text())
    assert benchmark.model_is_paid(data, "gpt-6.3-astra")
    assert not benchmark.model_is_paid(data, "grok-4.7")


def test_ledger_benchmark_migration_and_summary(tmp_path):
    db = tmp_path / "runs.db"
    ledger.record_benchmark_result(
        db,
        model_id="grok-4.7",
        effort="high",
        task_id="t1",
        task_type="build-infra",
        passed=True,
        builder_min=2.0,
        total_tokens=100,
        usage_before_pct=1.0,
        usage_after_pct=1.1,
    )
    ledger.record_benchmark_result(
        db,
        model_id="grok-4.7",
        effort="high",
        task_id="t2",
        task_type="build-infra",
        passed=False,
        attempt=1,
    )
    ledger.record_benchmark_result(
        db,
        model_id="grok-4.7",
        effort="high",
        task_id="t2",
        task_type="build-infra",
        passed=True,
        attempt=2,
    )
    summaries = ledger.benchmark_summary_by_model(db)
    assert summaries[0]["passed"] == 2
    assert summaries[0]["total"] == 2


def test_schema_version_four(tmp_path):
    db = tmp_path / "runs.db"
    ledger.connect(db)
    with closing(sqlite3.connect(str(db))) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert version == ledger.SCHEMA_VERSION == 4


def test_dry_run_workflow_benchmark_plan(tmp_path):
    results = tmp_path / "res"
    code = harness.execute_workflow_benchmark(
        factory_root=ROOT,
        results_dir=results,
        worktrees_dir=tmp_path / "wt",
        dry_run=True,
    )
    assert code == 0
    plan = (results / "plan.txt").read_text(encoding="utf-8")
    assert "workflow benchmark plan" in plan
    assert plan.count("attempt=1") == len(BENCHMARK_TASKS) * 4


def test_cli_workflow_benchmark_dry_run(tmp_path):
    proc = _cli(
        "--workflow-benchmark",
        "--dry-run",
        "--root",
        str(ROOT),
        "--results-dir",
        str(tmp_path / "res"),
    )
    assert proc.returncode == 0
    combined = proc.stdout + proc.stderr
    assert "grok-4.7" in combined
    assert "composer-2.5" in combined
    assert "temperature" in combined


def test_grade_ruff_f821_detects_undefined(tmp_path):
    if not Path(RUFF_BIN).is_file():
        return
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (repo / "app.py").write_text("y = undefined_symbol\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-am", "bad"], cwd=repo, check=True)
    merge = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    task = AcceptanceTask(
        id="mini",
        repo=repo,
        base_commit=base,
        merge_commit=merge,
        lane="build-infra",
        size="M",
        brief_name="x.md",
        score_commands=(PY + ' -c "import sys; sys.exit(0)"',),
    )
    wt = tmp_path / "wt"
    subprocess.run(["git", "worktree", "add", "--detach", str(wt), merge], cwd=repo, check=True)
    ok, _ = scoring.grade_task_deterministic(task, wt, lint_from_merge_diff=True)
    subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo, check=True)
    assert not ok


def test_registry_benchmark_summary_cli(tmp_path):
    proc = _registry_cli("benchmark-summary", "--db", str(tmp_path / "runs.db"))
    assert proc.returncode == 0


def test_holdout_override_mapping(tmp_path):
    data = json.loads((ROOT / "config" / "model_registry.json").read_text())
    db = tmp_path / "runs.db"
    ledger.record_run(db, model_id="grok-4.7", holdout_passed=True, lane="build")
    counts = registry.holdout_runs_by_task_type(data, db)
    assert counts.get("build-infra", 0) >= 1