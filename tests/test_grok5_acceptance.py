"""Grok 5 acceptance harness tests (no real models)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from grok_factory import registry
from grok_factory.acceptance import harness
from grok_factory.acceptance.registry_scratch import build_scratch_registry
from grok_factory.acceptance.scoring import (
    acceptance_task_scoring_prereqs,
    checkout_paths_from_merge,
    find_newest_session,
    is_test_overlay_path,
    overlay_paths_for_scoring,
    parse_pacer_unified_go,
    run_score_commands,
    verify_scoring_in_worktree,
)
from grok_factory import ledger as run_ledger
from grok_factory.acceptance.sweep import (
    ACCEPTANCE_PERMISSION_MODE,
    BUILDER_TEST_CMD,
    GROK5_MODEL,
    PlannedRun,
    RunOutcome,
    StagedSweepPlanner,
    default_model_efforts,
    recommend_per_lane,
    replay_test_verdict,
)
from grok_factory.acceptance.tasks import ACCEPTANCE_TASKS, AcceptanceTask

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPT = ROOT / "scripts" / "grok5_acceptance.py"
PY = sys.executable


def _cli(*args: str, env: dict[str, str] | None = None, cwd: Path = ROOT):
    full = dict(os.environ, PYTHONPATH=str(SRC), PYTHONDONTWRITEBYTECODE="1")
    full.update(env or {})
    return subprocess.run([PY, str(SCRIPT), *args], cwd=str(cwd), env=full, capture_output=True, text=True, timeout=120)


def _format_grok_models_cli(model_ids: list[str]) -> str:
    """Mirror real `grok models` layout (bullets, default annotation)."""
    lines = [
        "You are logged in with cursor.com.",
        "",
        "Default model: grok-4.7",
        "",
        "Available models:",
        "  - default",
    ]
    for mid in model_ids:
        if mid == "grok-4.7":
            lines.append("  * grok-4.7 (default)")
        else:
            lines.append(f"  - {mid}")
    return "\n".join(lines)


def _fake_grok_bin(tmp_path: Path, models: list[str], echo_decide: str = "GO") -> Path:
    models_blob = json.dumps(_format_grok_models_cli(models))
    grok = tmp_path / "grok"
    grok.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import json, sys
            cmd = sys.argv[1] if len(sys.argv) > 1 else ""
            if cmd == "models":
                print({models_blob})
                sys.exit(0)
            if cmd == "usage":
                print(json.dumps({{"usedPercent": 10.0}}))
                sys.exit(0)
            if cmd == "-p":
                print('{{"ok":true}}')
                sys.exit(0)
            sys.exit(0)
            """
        ),
        encoding="utf-8",
    )
    grok.chmod(grok.stat().st_mode | stat.S_IEXEC)
    return grok


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "proj"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    subprocess.run(["git", "add", "tests"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "tests"], cwd=repo, check=True)
    merge = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    return repo


def test_list_grok_models_parses_real_cli_format(tmp_path):
    grok = _fake_grok_bin(tmp_path, ["grok-4.7", "grok-4.6", "composer-2.5", "grok-5-beta"])
    ids = harness.list_grok_models(str(grok))
    assert ids == ["default", "grok-4.7", "grok-4.6", "composer-2.5", "grok-5-beta"]
    assert harness.grok5_available(str(grok)) is True

    assert harness.parse_grok_models_line("  - grok-5") == "grok-5"
    assert harness.parse_grok_models_line("  - grok-5-beta-something") == "grok-5-beta-something"
    sub = tmp_path / "almost"
    sub.mkdir()
    grok_no5 = _fake_grok_bin(sub, ["grok-4.7", "grok-5", "grok-5-beta-extra"])
    assert harness.grok5_available(str(grok_no5)) is False


def test_grok5_unavailable_exit_3(tmp_path):
    grok = _fake_grok_bin(tmp_path, ["grok-4.7", "grok-4.6", "composer-2.5"])
    proc = _cli("--grok-bin", str(grok), "--root", str(ROOT))
    assert proc.returncode == harness.EXIT_MODEL_UNAVAILABLE


def test_if_available_zero_when_absent(tmp_path):
    grok = _fake_grok_bin(tmp_path, ["grok-4.7", "grok-4.6", "composer-2.5"])
    proc = _cli("--if-available", "--grok-bin", str(grok), "--root", str(ROOT))
    assert proc.returncode == 0
    assert "grok-5-beta not available" in proc.stdout


def test_staged_sweep_step_down_and_max_only_after_high_fail():
    models = default_model_efforts()
    planner = StagedSweepPlanner(["t1"], models)
    high = PlannedRun("t1", GROK5_MODEL, "high")
    assert high in planner.pending()
    planner.mark_complete(high, True)
    assert PlannedRun("t1", GROK5_MODEL, "medium") in planner.pending()
    planner.mark_complete(PlannedRun("t1", GROK5_MODEL, "medium"), True)
    assert PlannedRun("t1", GROK5_MODEL, "low") in planner.pending()

    planner2 = StagedSweepPlanner(["t2"], models)
    h2 = PlannedRun("t2", GROK5_MODEL, "high")
    planner2.mark_complete(h2, False)
    assert PlannedRun("t2", GROK5_MODEL, "max") in planner2.pending()
    assert PlannedRun("t2", GROK5_MODEL, "medium") not in planner2.pending()

    planner3 = StagedSweepPlanner(["t3"], models)
    hf = PlannedRun("t3", "grok-4.7", "high")
    planner3.mark_complete(hf, False)
    assert not any(r.model == "grok-4.7" and r.effort == "max" for r in planner3.pending())


def test_composer_runs_once_without_effort_ladder():
    models = default_model_efforts()
    planner = StagedSweepPlanner(["t1"], models)
    comp = PlannedRun("t1", "composer-2.5", "")
    assert comp in planner.pending()
    planner.mark_complete(comp, True)
    assert not any(r.model == "composer-2.5" for r in planner.pending())


def test_scratch_registry_routes_candidate(tmp_path):
    reg = build_scratch_registry(ROOT, lane="build-infra", model_id="grok-4.7", dest=tmp_path / "r.json")
    data = json.loads(reg.read_text())
    route = registry.resolve_route("build-infra", "M", registry=data, allow_pending_models=True)
    assert route["model"] == "grok-4.7"


def _simulate_from_fixture(name: str) -> dict[tuple[str, str, str], bool]:
    raw = json.loads((ROOT / "tests" / "fixtures" / name).read_text(encoding="utf-8"))
    out: dict[tuple[str, str, str], bool] = {}
    for key, val in raw.items():
        parts = key.split("|")
        out[(parts[0], parts[1], parts[2])] = bool(val)
    return out


def test_dry_run_simulate_with_grok47_candidate(tmp_path):
    results = tmp_path / "results"
    code = harness.execute_acceptance(
        factory_root=ROOT,
        results_dir=results,
        worktrees_dir=tmp_path / "wt",
        dry_run=True,
        candidate_replace="grok-4.7",
        simulate=_simulate_from_fixture("grok5_sweep_simulate_g47.json"),
    )
    assert code == 0
    payload = json.loads((results / "comparison.json").read_text(encoding="utf-8"))
    ui = payload["recommendations"]["ui"]
    assert ui["model"] == "composer-2.5"
    assert ui["tasks_passed"] == 1
    assert payload["draft_registry"]["lanes"]


def test_dry_run_grok5_plan_fixture(tmp_path):
    results = tmp_path / "results"
    code = harness.execute_acceptance(
        factory_root=ROOT,
        results_dir=results,
        worktrees_dir=tmp_path / "wt",
        dry_run=True,
        simulate=_simulate_from_fixture("grok5_sweep_simulate.json"),
    )
    assert code == 0
    sweep = json.loads((results / "comparison.json").read_text(encoding="utf-8"))["sweep_results"]
    assert sweep["gd1700|grok-5-beta|max"] is True
    assert "gd1699|grok-5-beta|low" not in sweep


def test_pacer_parse_unified_go_nogo():
    go_text = "As of 2026-01-01:\nunified: GO. Max slice L.\n"
    nogo_text = "As of 2026-01-01:\nunified: NO-GO. No room.\n"
    assert parse_pacer_unified_go(go_text) is True
    assert parse_pacer_unified_go(nogo_text) is False
    assert parse_pacer_unified_go("no unified line") is None


def test_run_pacer_decide_fails_closed_without_unified(monkeypatch, tmp_path):
    monkeypatch.setattr(harness, "PACER_SCRIPT", tmp_path / "usage_pacer.py")
    harness.PACER_SCRIPT.write_text("# stub\n", encoding="utf-8")

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="As of 2026\nsomething else\n", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    go, detail = harness.run_pacer_decide()
    assert go is False
    assert "unified" in detail.lower()


def test_replay_verdict_ignores_runner_exit():
    assert replay_test_verdict(score_ok=True) is True
    assert replay_test_verdict(score_ok=False) is False


def test_recommend_per_lane_top_partial_pass():
    lane_tasks = {"build-infra": ["a", "b"]}
    models = {"grok-5-beta": ["high"], "composer-2.5": None}
    outcomes = [
        RunOutcome("a", "grok-5-beta", "high", True, lane="build-infra", scope_creep_files=[]),
    ]
    sweep = {("a", "grok-5-beta", "high"): True}
    rec = recommend_per_lane(
        outcomes,
        lanes=["build-infra"],
        lane_tasks=lane_tasks,
        models=models,
        sweep_results=sweep,
    )
    assert rec["build-infra"]["model"] == "grok-5-beta"
    assert rec["build-infra"]["tasks_passed"] == 1
    assert rec["build-infra"]["tasks_total"] == 2

    rec_none = recommend_per_lane(
        outcomes,
        lanes=["build-infra"],
        lane_tasks=lane_tasks,
        models=models,
        sweep_results={},
    )
    assert rec_none["build-infra"]["model"] is None
    assert rec_none["build-infra"]["note"] == "no passing replay arm"

    sweep[("b", "grok-5-beta", "high")] = True
    outcomes.append(RunOutcome("b", "grok-5-beta", "high", True, lane="build-infra", scope_creep_files=[]))
    rec2 = recommend_per_lane(
        outcomes,
        lanes=["build-infra"],
        lane_tasks=lane_tasks,
        models=models,
        sweep_results=sweep,
    )
    assert rec2["build-infra"]["model"] == "grok-5-beta"
    assert rec2["build-infra"]["tasks_passed"] == 2


def test_score_missing_file_fails(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    ok, out = run_score_commands((sys.executable + " -m pytest -q missing_test.py",), repo)
    assert not ok
    assert "missing" in out.lower()


def test_find_newest_session_skips_dirs_without_meta(tmp_path):
    root = tmp_path / "sessions"
    root.mkdir()
    stray = root / "no-meta-dir"
    stray.mkdir()
    (stray / "touch").write_text("x", encoding="utf-8")
    assert find_newest_session(root, cwd=tmp_path, model="grok-5-beta") is None


def test_runner_uses_stub_test_cmd_not_scoring():
    task = next(t for t in ACCEPTANCE_TASKS if t.id == "gd1700")
    run = PlannedRun("gd1700", GROK5_MODEL, "high")
    line = harness.runner_command_line(ROOT, ROOT / "x.json", task, run, Path("/wt"), "br")
    assert BUILDER_TEST_CMD in line
    assert "test_merge_gate_rerun_guard" not in line
    assert ACCEPTANCE_PERMISSION_MODE in line


def test_if_available_skips_after_partial_without_force(tmp_path):
    grok = _fake_grok_bin(tmp_path, ["grok-5-beta", "grok-4.6", "composer-2.5"])
    results = tmp_path / "results"
    results.mkdir()
    harness.write_partial(
        results,
        {"stop_reason": "budget stop: meter moved 5.01 pts (cap 5.0)", "sweep_finished": False},
    )
    proc = _cli(
        "--if-available",
        "--grok-bin",
        str(grok),
        "--root",
        str(ROOT),
        "--results-dir",
        str(results),
    )
    assert proc.returncode == 0
    assert "acceptance incomplete" in proc.stdout
    assert "--force" in proc.stdout

    proc_force = _cli(
        "--if-available",
        "--force",
        "--dry-run",
        "--grok-bin",
        str(grok),
        "--root",
        str(ROOT),
        "--results-dir",
        str(results),
    )
    assert proc_force.returncode == 0


def test_served_model_probe_fails_without_verify_script(tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "VERIFY_SERVED_SCRIPT", tmp_path / "missing_verify.py")
    grok = tmp_path / "grok"
    grok.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import sys
            sys.exit(0)
            """
        ),
        encoding="utf-8",
    )
    grok.chmod(grok.stat().st_mode | stat.S_IEXEC)
    ok, detail = harness.served_model_probe(str(grok), "grok-5-beta", tmp_path, tmp_path / "sessions")
    assert ok is False
    assert "missing" in detail.lower()


def test_comparison_md_includes_review_rounds_and_builder_sec(tmp_path):
    results = tmp_path / "results"
    harness.execute_acceptance(
        factory_root=ROOT,
        results_dir=results,
        worktrees_dir=tmp_path / "wt",
        dry_run=True,
        simulate={("gd1700", "grok-5-beta", "high"): True},
    )
    md = (results / "comparison.md").read_text(encoding="utf-8")
    assert "review rounds" in md
    assert "builder sec" in md
    assert "unknown" in md


def test_lock_and_idempotent_if_available(tmp_path, monkeypatch):
    grok = _fake_grok_bin(tmp_path, ["grok-5-beta", "grok-4.6", "composer-2.5"])
    results = tmp_path / "results"
    results.mkdir()
    (results / "acceptance_complete.json").write_text('{"done": true}', encoding="utf-8")
    proc = _cli(
        "--if-available",
        "--quiet",
        "--grok-bin",
        str(grok),
        "--root",
        str(ROOT),
        "--results-dir",
        str(results),
    )
    assert proc.returncode == 0

    lock = harness.AcceptanceLock(results / ".acceptance.lock")
    assert lock.acquire()
    try:
        proc2 = _cli(
            "--grok-bin",
            str(grok),
            "--root",
            str(ROOT),
            "--results-dir",
            str(results),
        )
        assert proc2.returncode == harness.EXIT_ALREADY_DONE or proc2.returncode == harness.EXIT_LOCKED
    finally:
        lock.release()


def test_scoring_overlay_tmp_repo(tmp_path):
    repo = _init_repo(tmp_path)
    base = subprocess.check_output(["git", "rev-parse", "HEAD~1"], cwd=repo, text=True).strip()
    merge = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    task = AcceptanceTask(
        id="mini",
        repo=repo,
        base_commit=base,
        merge_commit=merge,
        lane="build-infra",
        size="M",
        brief_name="x.md",
        score_commands=(sys.executable + " -m pytest -q tests/test_app.py",),
    )
    wt = tmp_path / "wt"
    subprocess.run(["git", "worktree", "add", "--detach", str(wt), base], cwd=repo, check=True)
    overlay = overlay_paths_for_scoring(task)
    checkout_paths_from_merge(wt, repo, merge, overlay)
    ok, _ = run_score_commands(task.score_commands, wt)
    assert ok
    subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo, check=True)


def test_dry_run_does_not_touch_live_ledger(tmp_path, monkeypatch):
    db = tmp_path / "runs.db"
    monkeypatch.setenv("GROK_FACTORY_LEDGER_DB", str(db))
    harness.execute_acceptance(
        factory_root=ROOT,
        results_dir=tmp_path / "res",
        worktrees_dir=tmp_path / "wt",
        dry_run=True,
        simulate={("rf8", GROK5_MODEL, "high"): True},
    )
    assert not db.exists()


def test_budget_stop_constant():
    assert harness.PER_RUN_METER_CAP == 2.0
    assert harness.DEFAULT_BUDGET_PCT == 5.0


def test_gd1678_overlay_excludes_production_script():
    task = next(t for t in ACCEPTANCE_TASKS if t.id == "gd1678")
    if reason := acceptance_task_scoring_prereqs(task):
        pytest.skip(reason)
    overlay = overlay_paths_for_scoring(task)
    assert "scripts/mini_runbook_check.py" not in overlay
    assert not is_test_overlay_path("scripts/mini_runbook_check.py")
    assert any("test_surprise_reset_origin_ci" in p for p in overlay)


@pytest.mark.parametrize("task_id", [t.id for t in ACCEPTANCE_TASKS])
def test_overlay_paths_are_tests_only(task_id):
    task = next(t for t in ACCEPTANCE_TASKS if t.id == task_id)
    if reason := acceptance_task_scoring_prereqs(task):
        pytest.skip(reason)
    for path in overlay_paths_for_scoring(task):
        assert is_test_overlay_path(path), path


@pytest.mark.parametrize("task_id", [t.id for t in ACCEPTANCE_TASKS])
def test_scoring_verify_merge_passes_base_fails(task_id, tmp_path):
    task = next(t for t in ACCEPTANCE_TASKS if t.id == task_id)
    if reason := acceptance_task_scoring_prereqs(task):
        pytest.skip(reason)
    report = verify_scoring_in_worktree(task, tmp_path / "verify-wt")
    if report.get("error"):
        pytest.skip(report["error"])
    assert report["merge_pass"] is True, report
    assert report["base_pass_after_overlay"] is False, report


def test_ledger_metrics_from_run_json(tmp_path):
    db = tmp_path / "runs.db"
    run_id = run_ledger.record_run(
        db,
        model_id="grok-5-beta",
        holdout_passed=True,
        builder_sec=42.5,
        usage_before_pct=10.0,
        usage_after_pct=10.12,
    )
    bsec, usage = harness._ledger_metrics_from_run(db, {"ledger": {"id": run_id}})
    assert bsec == 42.5
    assert usage == pytest.approx(0.12)


def test_dry_run_default_fixture_without_explicit_simulate(tmp_path):
    results = tmp_path / "results"
    code = harness.execute_acceptance(
        factory_root=ROOT,
        results_dir=results,
        worktrees_dir=tmp_path / "wt",
        dry_run=True,
        simulate=None,
    )
    assert code == 0
    sweep = json.loads((results / "comparison.json").read_text(encoding="utf-8"))["sweep_results"]
    assert "gd1700|grok-5-beta|max" in sweep