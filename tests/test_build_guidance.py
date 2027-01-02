"""Standard build guidance template and harness arms."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest import mock

import pytest

from grok_factory import build_guidance, external, factory, ledger
from grok_factory.acceptance import benchmark, harness
from grok_factory.acceptance.sweep import PlannedRun
from grok_factory.acceptance.tasks import ACCEPTANCE_TASKS, BENCHMARK_TASKS

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TEMPLATE = SRC / "grok_factory" / "templates" / "grok-build-brief.md"
SPEC = ROOT / "examples" / "expense-tracker" / "spec.md"
SCRIPT = ROOT / "scripts" / "grok5_acceptance.py"
PY = sys.executable

POTETO_TWO_PARAGRAPHS_BYTES = (
    b"Do the hard, right thing. Reject workarounds, embrace the pain, and fix root causes. "
    b"Caching, timeouts, limits, caps are a crutch until the code is fast.\n"
    b"\n"
    b"Push to the limits of physics. On hot paths and scale, never accept the first working result. "
    b"Compute hardware limits in bandwidth, cycles, cores, or frame time, iterate hard until near them, "
    b"and keep only measured gains. Leave cold bugfixes simple.\n"
)

POTETO_PREFIX_BYTES = POTETO_TWO_PARAGRAPHS_BYTES


def _expected_on_brief_bytes(task_brief_bytes: bytes) -> bytes:
    scope = build_guidance.SCOPE_SENTENCE.encode("utf-8")
    body = task_brief_bytes
    out = POTETO_PREFIX_BYTES + b"\n" + body
    if not out.endswith(b"\n"):
        out += b"\n"
    return out + scope + b"\n"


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


def _simulate_from_fixture(name: str) -> dict[tuple[str, str, str], bool]:
    raw = json.loads((ROOT / "tests" / "fixtures" / name).read_text(encoding="utf-8"))
    return {(p[0], p[1], p[2]): bool(v) for k, v in raw.items() if len(p := k.split("|")) == 3}


def _write_completion_marker(results_dir: Path, arm: str) -> None:
    results_dir.mkdir(parents=True, exist_ok=True)
    harness.write_marker(
        results_dir,
        {"completed_at": "2026-01-01T00:00:00Z", "sweep_finished": True, "guidance_arm": arm},
    )


def test_template_matches_independent_literal_bytes():
    assert TEMPLATE.read_bytes() == POTETO_TWO_PARAGRAPHS_BYTES
    assert build_guidance.load_guidance_block().encode("utf-8") == POTETO_TWO_PARAGRAPHS_BYTES


def test_apply_standard_inserts_scope_and_paragraphs_once():
    core = "Build the thing."
    out = build_guidance.apply_build_guidance(core, arm=None)
    assert build_guidance.SCOPE_SENTENCE in out
    assert POTETO_TWO_PARAGRAPHS_BYTES.decode("utf-8").strip() in out
    assert out.index(build_guidance.SCOPE_SENTENCE) < out.index("Do the hard")
    again = build_guidance.apply_build_guidance(out, arm=None)
    assert again.count("Do the hard, right thing.") == 1


def test_empty_external_brief_rejected_before_guidance(tmp_path):
    brief = tmp_path / "empty.md"
    brief.write_text("   \n", encoding="utf-8")
    log, code = external.run_external_repo(
        repo=tmp_path,
        branch="b",
        lane="build",
        size="S",
        brief=brief,
        dry_run=True,
        factory_root=ROOT,
    )
    assert code == external.EXIT_USAGE
    assert "brief is empty" in log.get("error", "")


def test_off_arm_leaves_brief_and_grok_prompt_unchanged(tmp_path):
    brief = tmp_path / "b.md"
    brief.write_text("Only the task.\n", encoding="utf-8")
    with mock.patch.dict(os.environ, {"GROK_FACTORY_GUIDANCE_ARM": "off"}, clear=False):
        log, code = external.run_external_repo(
            repo=tmp_path,
            branch="b",
            lane="build",
            size="S",
            brief=brief,
            dry_run=True,
            factory_root=ROOT,
        )
    assert code == 0
    prompt = log["grok_cmd"][log["grok_cmd"].index("-p") + 1]
    assert prompt == "Only the task."
    assert "Do the hard" not in prompt


def test_on_arm_brief_prefix_and_scope_after_task(tmp_path):
    task = ACCEPTANCE_TASKS[0]
    src_bytes = task.brief_path_for(ROOT).read_bytes()
    scratch = tmp_path / "scratch"
    on_brief = harness.brief_path_for_guidance_arm(ROOT, task, "on", scratch)
    assert on_brief.read_bytes() == _expected_on_brief_bytes(src_bytes)
    with mock.patch.dict(os.environ, {"GROK_FACTORY_GUIDANCE_ARM": "on"}, clear=False):
        log, code = external.run_external_repo(
            repo=tmp_path,
            branch="b",
            lane=task.lane,
            size=task.size,
            brief=on_brief,
            dry_run=True,
            factory_root=ROOT,
        )
    assert code == 0
    prompt = log["grok_cmd"][log["grok_cmd"].index("-p") + 1]
    assert prompt.count("Do the hard, right thing.") == 1
    assert build_guidance.SCOPE_SENTENCE in prompt
    assert prompt.index(build_guidance.SCOPE_SENTENCE) > prompt.index(src_bytes.decode("utf-8").strip()[:10])


def test_spec_and_external_normal_builds_include_guidance(tmp_path):
    sl = factory.find_slice(factory.parse_spec(SPEC), "1")
    prompt = factory.builder_prompt("examples/expense-tracker/spec.md", sl)
    assert build_guidance.SCOPE_SENTENCE in prompt
    assert "Do the hard, right thing." in prompt

    brief = tmp_path / "brief.md"
    brief.write_text("external slice work\n", encoding="utf-8")
    log, code = external.run_external_repo(
        repo=tmp_path,
        branch="work",
        lane="build",
        size="S",
        brief=brief,
        dry_run=True,
        factory_root=ROOT,
    )
    assert code == 0
    prompt = log["grok_cmd"][log["grok_cmd"].index("-p") + 1]
    assert build_guidance.SCOPE_SENTENCE in prompt
    assert "Do the hard, right thing." in prompt


@pytest.mark.parametrize("arm", ["off", "on", "both"])
def test_main_dry_run_brief_bytes_per_task(tmp_path, arm: str, monkeypatch):
    briefs_seen: list[tuple[str, str, bytes]] = []
    real_brief_path = harness.brief_path_for_guidance_arm

    def capture_brief(factory_root, task, guidance_arm, scratch_dir):
        path = real_brief_path(factory_root, task, guidance_arm, scratch_dir)
        briefs_seen.append((guidance_arm, task.id, path.read_bytes()))
        return path

    monkeypatch.setattr(harness, "brief_path_for_guidance_arm", capture_brief)
    results = tmp_path / "results"
    code = harness.main(
        [
            "--root",
            str(ROOT),
            "--results-dir",
            str(results),
            "--worktrees-dir",
            str(tmp_path / "wt"),
            "--dry-run",
            "--guidance-arm",
            arm,
            "--simulate",
            str(ROOT / "tests" / "fixtures" / "grok5_sweep_simulate_g47.json"),
            "--candidate",
            "grok-4.7",
            "--quiet",
        ]
    )
    assert code == harness.EXIT_OK
    arms_ran = ("off", "on") if arm == "both" else (arm,)
    for task in ACCEPTANCE_TASKS:
        src_bytes = task.brief_path_for(ROOT).read_bytes()
        for a in arms_ran:
            expected = src_bytes if a == "off" else _expected_on_brief_bytes(src_bytes)
            assert any(
                gid == task.id and blob == expected for garm, gid, blob in briefs_seen if garm == a
            ), f"missing brief for arm={a} task={task.id}"


def test_main_live_both_grok_prompts(tmp_path, monkeypatch):
    prompts_seen: list[tuple[str, str]] = []
    real = harness.brief_path_for_guidance_arm

    def capture_brief(factory_root, task, guidance_arm, scratch_dir):
        return real(factory_root, task, guidance_arm, scratch_dir)

    monkeypatch.setattr(harness, "brief_path_for_guidance_arm", capture_brief)

    def fake_run(cmd, cwd=None, capture_output=True, text=True, timeout=7200, env=None):
        out = {
            "dry_run": True,
            "grok_cmd": ["grok", "-p", "PLACEHOLDER", "-m", "grok-4.7"],
            "route": {"model": "grok-4.7"},
        }
        if "--brief" in cmd:
            brief_path = Path(cmd[cmd.index("--brief") + 1])
            raw = brief_path.read_text(encoding="utf-8")
            arm_flag = (env or {}).get("GROK_FACTORY_GUIDANCE_ARM", "off")
            resolved = build_guidance.resolve_guidance_arm(arm_flag)
            prompt = build_guidance.apply_build_guidance(raw, arm=resolved).strip()
            prompts_seen.append((arm_flag, prompt))
            out["grok_cmd"][2] = prompt
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

    monkeypatch.setattr(harness.subprocess, "run", fake_run)
    task = ACCEPTANCE_TASKS[0]
    run = PlannedRun(task.id, "grok-4.7", "high")
    reg = tmp_path / "r.json"
    from grok_factory.acceptance.registry_scratch import build_scratch_registry as real_build

    monkeypatch.setattr(
        "grok_factory.acceptance.harness.build_scratch_registry",
        lambda fr, lane, model_id, dest, **kw: real_build(fr, lane=lane, model_id=model_id, dest=dest),
    )
    wt = tmp_path / "wt"
    wt.mkdir()
    scratch = tmp_path / "briefs"
    for arm in ("off", "on"):
        harness.run_factory_arm(
            ROOT, reg, task, run, wt, "br", dry_run=True, db_path=None,
            guidance_arm=arm, brief_scratch_dir=scratch,
        )
    off_prompt = next(p for a, p in prompts_seen if a == "off")
    on_prompt = next(p for a, p in prompts_seen if a == "on")
    assert "Do the hard" not in off_prompt
    on_brief = scratch / (task.id + ".md")
    assert on_prompt == on_brief.read_text(encoding="utf-8").strip()
    assert build_guidance.SCOPE_SENTENCE in on_prompt


@pytest.mark.parametrize("arm", ["off", "on"])
def test_harness_dry_run_records_guidance_arm(tmp_path, arm: str):
    results = tmp_path / "results"
    code = harness.execute_acceptance(
        factory_root=ROOT,
        results_dir=results,
        worktrees_dir=tmp_path / "wt",
        dry_run=True,
        simulate=_simulate_from_fixture("grok5_sweep_simulate_g47.json"),
        candidate_replace="grok-4.7",
        guidance_arm=arm,
    )
    assert code == harness.EXIT_OK
    payload = json.loads((results / "comparison.json").read_text(encoding="utf-8"))
    assert payload["guidance_arm"] == arm
    assert all(row["guidance_arm"] == arm for row in payload["comparison"])


def test_workflow_benchmark_dry_run_records_guidance_arm(tmp_path):
    results = tmp_path / "results"
    code = harness.execute_workflow_benchmark(
        factory_root=ROOT,
        results_dir=results,
        worktrees_dir=tmp_path / "wt",
        dry_run=True,
        guidance_arm="on",
    )
    assert code == harness.EXIT_OK
    plan = (results / "plan.txt").read_text(encoding="utf-8")
    assert "guidance-arm: on" in plan


def test_pending_guidance_arms_skips_completed(tmp_path):
    base = tmp_path / "results"
    _write_completion_marker(base, "off")
    pending = harness._pending_guidance_arms(
        base,
        ["off", "on"],
        force=False,
        dry_run=False,
    )
    assert pending == ["on"]
    assert harness._pending_guidance_arms(base, ["off", "on"], force=False, dry_run=True) == ["off", "on"]


def test_both_live_runs_only_remaining_arm(tmp_path, monkeypatch):
    base = tmp_path / "results"
    _write_completion_marker(base, "off")
    ran: list[str] = []

    def fake_accept(**kwargs):
        ran.append(kwargs["guidance_arm"])
        return harness.EXIT_OK

    monkeypatch.setattr(harness, "execute_acceptance", fake_accept)
    monkeypatch.setattr(harness, "grok5_available", lambda _: True)
    monkeypatch.setattr(harness.AcceptanceLock, "acquire", lambda self: True)
    monkeypatch.setattr(harness.AcceptanceLock, "release", lambda self: None)
    code = harness.main(
        [
            "--root",
            str(ROOT),
            "--results-dir",
            str(base),
            "--worktrees-dir",
            str(tmp_path / "wt"),
            "--guidance-arm",
            "both",
            "--simulate",
            str(ROOT / "tests" / "fixtures" / "grok5_sweep_simulate_g47.json"),
            "--grok-bin",
            str(ROOT / "tests" / "fixtures" / "noop-grok"),
            "--quiet",
        ]
    )
    assert code == harness.EXIT_OK
    assert ran == ["on"]


def test_both_all_completed_exits_four(tmp_path, monkeypatch):
    base = tmp_path / "results"
    _write_completion_marker(base, "off")
    _write_completion_marker(base / "guidance-on", "on")
    monkeypatch.setattr(harness, "grok5_available", lambda _: True)
    code = harness.main(
        [
            "--root",
            str(ROOT),
            "--results-dir",
            str(base),
            "--worktrees-dir",
            str(tmp_path / "wt"),
            "--guidance-arm",
            "both",
            "--grok-bin",
            "grok",
            "--quiet",
        ]
    )
    assert code == harness.EXIT_ALREADY_DONE


def test_run_with_guidance_arms_stops_after_failure():
    calls: list[str] = []

    def runner(**kwargs):
        calls.append(kwargs["guidance_arm"])
        return harness.EXIT_BUDGET if kwargs["guidance_arm"] == "off" else harness.EXIT_OK

    code = harness._run_with_guidance_arms(
        ["off", "on"],
        factory_root=ROOT,
        base_results_dir=Path("/tmp/unused"),
        runner=runner,
    )
    assert code == harness.EXIT_BUDGET
    assert calls == ["off"]


def test_shared_meter_baseline_across_arms(tmp_path, monkeypatch):
    meter = {"value": 0.0}

    def fake_read(_grok_bin):
        return meter["value"]

    monkeypatch.setattr(harness, "read_meter_pct", fake_read)
    monkeypatch.setattr(harness, "run_pacer_decide", lambda: (False, "no-go"))

    code = harness.execute_acceptance(
        factory_root=ROOT,
        results_dir=tmp_path / "on",
        worktrees_dir=tmp_path / "wt",
        dry_run=False,
        budget_pct=5.0,
        meter_baseline=0.0,
        guidance_arm="on",
    )
    assert code == harness.EXIT_PACER_NOGO
    meter["value"] = 6.0
    code2 = harness.execute_acceptance(
        factory_root=ROOT,
        results_dir=tmp_path / "on2",
        worktrees_dir=tmp_path / "wt2",
        dry_run=False,
        budget_pct=5.0,
        meter_baseline=0.0,
        guidance_arm="on",
    )
    assert code2 == harness.EXIT_BUDGET


def test_sync_holdouts_matches_guidance_arm(tmp_path):
    db = tmp_path / "runs.db"
    bench_slice = benchmark.benchmark_run_slice_id("gd1700", "grok-4.7", "high", 1)
    ledger.record_run(
        db,
        model_id="grok-4.7",
        effort="high",
        holdout_passed=True,
        lane="build-infra",
        slice_id=bench_slice,
        guidance_arm="on",
    )
    ledger.record_benchmark_result(
        db,
        model_id="grok-4.7",
        effort="high",
        task_id="gd1700",
        task_type="build-infra",
        attempt=1,
        passed=False,
        guidance_arm="on",
    )
    ledger.record_benchmark_result(
        db,
        model_id="grok-4.7",
        effort="high",
        task_id="gd1700",
        task_type="build-infra",
        attempt=1,
        passed=True,
        guidance_arm="off",
    )
    n = benchmark.sync_benchmark_holdouts_from_results(db)
    assert n == 1
    with closing(sqlite3.connect(str(db))) as conn:
        row = conn.execute("SELECT holdout_passed FROM runs WHERE id = 1").fetchone()
    assert row[0] == 0


def _create_v4_database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    schema_v4 = """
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
CREATE TABLE IF NOT EXISTS benchmark_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at_utc TEXT NOT NULL,
    model_id TEXT NOT NULL,
    effort TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL,
    task_type TEXT NOT NULL DEFAULT '',
    attempt INTEGER NOT NULL DEFAULT 1,
    passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
    input_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    total_tokens INTEGER,
    builder_min REAL,
    usage_before_pct REAL,
    usage_after_pct REAL,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    notes TEXT NOT NULL DEFAULT ''
);
PRAGMA user_version = 4;
"""
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(schema_v4)
        conn.execute(
            "INSERT INTO runs (recorded_at_utc, spec_name, slice_id, lane, size, model_id, effort,"
            " holdout_passed, scenarios_passed, scenarios_total, retries, duration_sec,"
            " estimated_cost_usd, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-01-01T00:00:00Z", "s", "slice-1", "build", "S", "grok-4.7", "high",
             1, 1, 1, 0, 12.0, 0.0, "keep"),
        )
        conn.execute(
            "INSERT INTO benchmark_results (recorded_at_utc, model_id, effort, task_id, task_type,"
            " attempt, passed) VALUES (?,?,?,?,?,?,?)",
            ("2026-01-01T00:00:00Z", "grok-4.7", "high", "t1", "build", 1, 1),
        )
        conn.commit()


def test_migration_v4_database_preserves_rows(tmp_path):
    db = tmp_path / "runs.db"
    _create_v4_database(db)
    with closing(sqlite3.connect(db)) as conn:
        before_runs = conn.execute(
            "SELECT spec_name, slice_id, model_id, notes FROM runs WHERE id = 1"
        ).fetchone()
        before_bench = conn.execute(
            "SELECT model_id, task_id, passed FROM benchmark_results WHERE id = 1"
        ).fetchone()
    ledger.connect(db)
    with closing(sqlite3.connect(db)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        after_runs = conn.execute(
            "SELECT spec_name, slice_id, model_id, notes, guidance_arm FROM runs WHERE id = 1"
        ).fetchone()
        after_bench = conn.execute(
            "SELECT model_id, task_id, passed, guidance_arm FROM benchmark_results WHERE id = 1"
        ).fetchone()
    assert version == ledger.SCHEMA_VERSION == 5
    assert before_runs == after_runs[:4]
    assert after_runs[4] == "off"
    assert before_bench == after_bench[:3]
    assert after_bench[3] == "off"