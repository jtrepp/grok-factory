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


def test_real_factory_runs_by_task_type(tmp_path):
    data = json.loads((ROOT / "config" / "model_registry.json").read_text())
    db = tmp_path / "runs.db"
    ledger.record_run(
        db,
        model_id="grok-4.7",
        holdout_passed=True,
        lane="build",
        slice_id="factory-slice-1",
    )
    ledger.record_run(
        db,
        model_id="grok-4.7",
        holdout_passed=True,
        lane="build-infra",
        slice_id="workflow-benchmark-gd1700-grok-4-7-high-a1",
    )
    counts = registry.real_factory_runs_by_task_type(data, db)
    assert counts.get("build-infra", 0) == 1


def test_resolve_benchmark_models_paid_candidate_only():
    data = json.loads((ROOT / "config" / "model_registry.json").read_text())
    policy = data["workflow_benchmark"]
    models, err = benchmark.resolve_benchmark_models(
        data, policy, allow_paid=True, new_candidate="gpt-6.3-astra",
    )
    assert err is None
    assert models == ["gpt-6.3-astra"]
    _, err2 = benchmark.resolve_benchmark_models(
        data, policy, allow_paid=False, new_candidate="gpt-6.3-astra",
    )
    assert err2 and "allow-paid" in err2


def test_parse_usage_json_nested_session(tmp_path):
    session = Path(
        "/Users/jtrepp/.grok/agent-host/sessions/9eb642f6-5e8f-40c9-a379-7a06831d0eda"
    )
    if session.is_dir():
        out = scoring.parse_usage_json(session)
    else:
        stub = tmp_path / "sess"
        stub.mkdir()
        (stub / "usage.json").write_text(
            json.dumps({
                "session": {
                    "inputTokens": 100,
                    "outputTokens": 20,
                    "reasoningTokens": 5,
                    "totalTokens": 125,
                }
            }),
            encoding="utf-8",
        )
        out = scoring.parse_usage_json(stub)
    assert out.get("total_tokens", 0) > 0
    assert out.get("input_tokens", 0) > 0


def test_scratch_registry_included_models(tmp_path):
    from grok_factory.acceptance.registry_scratch import build_scratch_registry

    for model_id in ("grok-4.7", "grok-4.6", "grok-4.5", "composer-2.5"):
        dest = tmp_path / f"{model_id}.json"
        build_scratch_registry(ROOT, lane="build-infra", model_id=model_id, dest=dest)
        assert dest.is_file()
        data = json.loads(dest.read_text(encoding="utf-8"))
        assert data["lanes"]["build-infra"]["requires_approval"] is False


def test_paid_scratch_registry_frontier_models(tmp_path):
    from grok_factory.acceptance.registry_scratch import build_scratch_registry

    for model_id in ("gpt-6.3-astra", "claude-opus-5.6"):
        dest = tmp_path / f"{model_id}.json"
        build_scratch_registry(
            ROOT,
            lane="build-infra",
            model_id=model_id,
            dest=dest,
            allow_frontier=True,
        )
        data = json.loads(dest.read_text(encoding="utf-8"))
        assert data["lanes"]["build-infra"]["primary"] == model_id
        assert data["lanes"]["build-infra"]["requires_approval"] is True
        route = registry.resolve_route(
            "build-infra",
            "M",
            allow_frontier=True,
            registry=data,
        )
        assert route["model"] == model_id
        assert route["downgraded_from"] is None


def test_paid_dry_run_includes_allow_frontier(tmp_path):
    proc = _cli(
        "--workflow-benchmark",
        "--dry-run",
        "--allow-paid",
        "--new-candidate",
        "gpt-6.3-astra",
        "--force",
        "--root",
        str(ROOT),
        "--results-dir",
        str(tmp_path / "res"),
    )
    assert proc.returncode == 0
    assert "--allow-frontier" in proc.stdout


def test_apply_benchmark_holdout_verdict_fail_and_pass(tmp_path):
    db = tmp_path / "runs.db"
    slice_fail = benchmark.benchmark_run_slice_id("gd1700", "grok-4.7", "high", 1)
    ledger.start_run(
        db,
        model_id="grok-4.7",
        effort="high",
        lane="build-infra",
        slice_id=slice_fail,
    )
    ledger.finalize_run(db, 1, status=ledger.RUN_STATUS_COMPLETED, holdout_passed=True)
    benchmark.apply_benchmark_holdout_verdict(
        db,
        holdout_passed=False,
        slice_id=slice_fail,
    )
    with closing(sqlite3.connect(str(db))) as conn:
        row = conn.execute("SELECT holdout_passed FROM runs WHERE id = 1").fetchone()
    assert row[0] == 0

    slice_ok = benchmark.benchmark_run_slice_id("gd1701", "grok-4.7", "high", 1)
    ledger.start_run(db, model_id="grok-4.7", effort="high", lane="build-infra", slice_id=slice_ok)
    ledger.finalize_run(db, 2, status=ledger.RUN_STATUS_COMPLETED, holdout_passed=False)
    benchmark.apply_benchmark_holdout_verdict(db, holdout_passed=True, run_id=2)
    with closing(sqlite3.connect(str(db))) as conn:
        row = conn.execute("SELECT holdout_passed FROM runs WHERE id = 2").fetchone()
    assert row[0] == 1


def test_sync_benchmark_holdouts_from_results(tmp_path):
    db = tmp_path / "runs.db"
    bench_slice = benchmark.benchmark_run_slice_id("gd1700", "grok-4.7", "high", 1)
    ledger.record_run(
        db,
        model_id="grok-4.7",
        effort="high",
        holdout_passed=True,
        lane="build-infra",
        slice_id=bench_slice,
    )
    ledger.record_run(
        db,
        model_id="grok-4.7",
        effort="high",
        holdout_passed=True,
        lane="build-infra",
        slice_id=benchmark.benchmark_run_slice_id("gd1701", "grok-4.7", "high", 1),
    )
    ledger.record_run(
        db,
        model_id="grok-4.7",
        holdout_passed=True,
        lane="build",
        slice_id="factory-real-slice",
    )
    unmatched_slice = benchmark.benchmark_run_slice_id("gd1702", "grok-4.7", "high", 1)
    ledger.record_run(
        db,
        model_id="grok-4.7",
        effort="high",
        holdout_passed=True,
        lane="build-infra",
        slice_id=unmatched_slice,
    )
    ledger.record_benchmark_result(
        db,
        model_id="grok-4.7",
        effort="high",
        task_id="gd1700",
        task_type="build-infra",
        attempt=1,
        passed=False,
    )
    ledger.record_benchmark_result(
        db,
        model_id="grok-4.7",
        effort="high",
        task_id="gd1701",
        task_type="build-infra",
        attempt=1,
        passed=True,
    )
    n = benchmark.sync_benchmark_holdouts_from_results(db)
    assert n == 1
    with closing(sqlite3.connect(str(db))) as conn:
        rows = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT slice_id, holdout_passed FROM runs ORDER BY id",
            ).fetchall()
        }
    assert rows[bench_slice] == 0
    assert rows[benchmark.benchmark_run_slice_id("gd1701", "grok-4.7", "high", 1)] == 1
    assert rows["factory-real-slice"] == 1
    assert rows[unmatched_slice] == 1
    assert benchmark.sync_benchmark_holdouts_from_results(db) == 0


def test_cli_sync_benchmark_holdouts(tmp_path):
    db = tmp_path / "runs.db"
    bench_slice = benchmark.benchmark_run_slice_id("t1", "composer-2.5", "", 1)
    ledger.record_run(
        db,
        model_id="composer-2.5",
        effort="",
        holdout_passed=True,
        slice_id=bench_slice,
    )
    ledger.record_benchmark_result(
        db,
        model_id="composer-2.5",
        effort="",
        task_id="t1",
        task_type="build-infra",
        attempt=1,
        passed=False,
    )
    proc = _cli("--sync-benchmark-holdouts", "--benchmark-db", str(db), "--root", str(ROOT))
    assert proc.returncode == 0
    assert "1 workflow-benchmark" in proc.stdout
    proc2 = _cli("--sync-benchmark-holdouts", "--benchmark-db", str(db), "--root", str(ROOT))
    assert proc2.returncode == 0
    assert "0 workflow-benchmark" in proc2.stdout


def test_paid_dry_run_plans_single_model(tmp_path):
    proc = _cli(
        "--workflow-benchmark",
        "--dry-run",
        "--allow-paid",
        "--new-candidate",
        "gpt-6.3-astra",
        "--force",
        "--root",
        str(ROOT),
        "--results-dir",
        str(tmp_path / "res"),
    )
    assert proc.returncode == 0
    combined = proc.stdout + proc.stderr
    assert "candidate only" in combined
    assert "gpt-6.3-astra" in combined
    assert combined.count("attempt=1") == len(BENCHMARK_TASKS)
    assert "model=grok-4.7" not in combined
    assert "model=composer-2.5" not in combined