"""Grok 5 acceptance orchestration."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from grok_factory import build_guidance
from grok_factory import ledger as run_ledger
from grok_factory import registry as model_registry
from grok_factory.acceptance.registry_scratch import build_scratch_registry
from grok_factory.acceptance.benchmark import (
    BENCHMARK_SLICE_PREFIX,
    DEFAULT_RESULTS as BENCHMARK_DEFAULT_RESULTS,
    PAID_COST_CAP_USD,
    BenchmarkRun,
    WorkflowBenchmarkPlanner,
    cooldown_blocks_rerun,
    cooldown_days,
    effort_for_model,
    format_results_table,
    included_models,
    load_benchmark_policy,
    model_is_paid,
    plan_lines,
    paid_benchmark_allow_frontier,
    resolve_benchmark_models,
    apply_benchmark_holdout_verdict,
    benchmark_run_slice_id,
    resolve_run_cost_usd,
    sync_benchmark_holdouts_from_results,
    validate_tasks_table,
)
from grok_factory.acceptance.scoring import (
    acceptance_task_scoring_prereqs,
    checkout_paths_from_merge,
    find_newest_session,
    grade_task_deterministic,
    overlay_paths_for_scoring,
    parse_pacer_unified_go,
    parse_session_id_from_run_log,
    parse_usage_json,
    run_score_commands,
    scope_creep_files,
    verify_scoring_in_worktree,
)
from grok_factory.acceptance.tasks import BENCHMARK_TASKS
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
    run_stage_label,
)
from grok_factory.acceptance.tasks import ACCEPTANCE_TASKS, AcceptanceTask, task_by_id
from grok_factory.paths import find_root

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_MODEL_UNAVAILABLE = 3
EXIT_ALREADY_DONE = 4
EXIT_LOCKED = 5
EXIT_PACER_NOGO = 6
EXIT_BUDGET = 7

PACER_SCRIPT = Path("/Users/jtrepp/grok_development/home-lab/scripts/usage_pacer.py")
VERIFY_SERVED_SCRIPT = Path("/Users/jtrepp/grok_development/home-lab/scripts/verify_served_model.py")
DEFAULT_WORKTREES = Path("/Users/jtrepp/grok_wt/g5-acceptance")
DEFAULT_RESULTS = Path(".grok-factory/grok5-acceptance")
PER_RUN_METER_CAP = 2.0
# Up to ~42 replay arms (6 tasks × 7 model/effort arms when every high pass steps down).
# ~0.08 pts/arm composer → ~3.4; generous high/max mix → ~5–6 worst case.
DEFAULT_BUDGET_PCT = 5.0

RunSubprocess = Callable[..., subprocess.CompletedProcess[str]]


def parse_grok_models_line(line: str) -> str | None:
    """Extract a model id from a `grok models` bullet line (- or * prefix)."""
    stripped = line.strip()
    if not stripped or stripped[0] not in "-*":
        return None
    rest = stripped[1:].lstrip()
    if not rest:
        return None
    if rest.startswith("("):
        return None
    model_id = rest.split(" (", 1)[0].strip()
    return model_id or None


def list_grok_models(grok_bin: str = "grok") -> list[str] | None:
    try:
        proc = subprocess.run([grok_bin, "models"], capture_output=True, text=True, timeout=120)
    except (FileNotFoundError, OSError):
        return None
    if proc.returncode != 0:
        return None
    models: list[str] = []
    for line in (proc.stdout or "").splitlines():
        model_id = parse_grok_models_line(line)
        if model_id:
            models.append(model_id)
    return models


def grok5_available(grok_bin: str = "grok") -> bool:
    models = list_grok_models(grok_bin)
    return models is not None and GROK5_MODEL in models


def marker_path(results_dir: Path) -> Path:
    return results_dir / "acceptance_complete.json"


def load_marker(results_dir: Path) -> dict[str, Any] | None:
    path = marker_path(results_dir)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def partial_path(results_dir: Path) -> Path:
    return results_dir / "acceptance_partial.json"


def load_partial(results_dir: Path) -> dict[str, Any] | None:
    path = partial_path(results_dir)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_partial(results_dir: Path, payload: dict[str, Any]) -> None:
    results_dir.mkdir(parents=True, exist_ok=True)
    partial_path(results_dir).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def write_marker(results_dir: Path, payload: dict[str, Any]) -> None:
    results_dir.mkdir(parents=True, exist_ok=True)
    marker_path(results_dir).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    partial_path(results_dir).unlink(missing_ok=True)


class AcceptanceLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self._fd)
            self._fd = None
            return False
        os.ftruncate(self._fd, 0)
        os.write(self._fd, str(os.getpid()).encode())
        return True

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


def run_pacer_decide(python: str = sys.executable) -> tuple[bool, str]:
    if not PACER_SCRIPT.is_file():
        return True, "usage_pacer.py not found; proceeding"
    proc = subprocess.run(
        [python, str(PACER_SCRIPT), "--from-cli", "decide"],
        capture_output=True,
        text=True,
        timeout=300,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    try:
        data = json.loads(proc.stdout)
        if isinstance(data, dict) and "pools" in data:
            uni = (data.get("pools") or {}).get("unified") or {}
            if "go" in uni:
                return bool(uni["go"]), proc.stdout.strip()
    except ValueError:
        pass
    unified = parse_pacer_unified_go(out)
    if unified is None:
        return False, "usage_pacer: missing unified GO/NO-GO line"
    return unified, out.strip()[:400]


def read_meter_pct(grok_bin: str = "grok") -> float | None:
    try:
        proc = subprocess.run([grok_bin, "usage", "--json"], capture_output=True, text=True, timeout=60)
    except (FileNotFoundError, OSError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
        pct = data.get("usedPercent")
        return float(pct) if pct is not None else None
    except (ValueError, TypeError):
        return None


def served_model_probe(grok_bin: str, model: str, cwd: Path, sessions_root: Path) -> tuple[bool, str]:
    session_id = str(uuid.uuid4())
    cmd = [
        grok_bin,
        "-p",
        "Reply with the word ok.",
        "-m",
        model,
        "--effort",
        "medium",
        "--output-format",
        "json",
        "-s",
        session_id,
        "--cwd",
        str(cwd),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, cwd=str(cwd))
    if proc.returncode != 0:
        return False, "grok probe failed: " + (proc.stderr or proc.stdout)[:300]
    sid = session_id
    if not (sessions_root / session_id).is_dir():
        found = find_newest_session(sessions_root, cwd=cwd, model=model)
        if found:
            sid = found
    if not VERIFY_SERVED_SCRIPT.is_file():
        return False, "verify_served_model.py missing"
    verify = subprocess.run(
        [sys.executable, str(VERIFY_SERVED_SCRIPT), "--session", sid, "--requested", model],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if verify.returncode != 0:
        return False, verify.stderr or verify.stdout or "verify_served_model failed"
    return True, sid


def create_worktree(source: Path, base: str, dest: Path, branch: str) -> str | None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        cleanup_replay_worktree(source, dest, branch)
    proc = subprocess.run(
        ["git", "worktree", "add", "-b", branch, str(dest), base],
        cwd=str(source),
        capture_output=True,
        text=True,
        timeout=300,
    )
    if proc.returncode != 0 and "already exists" in (proc.stderr or proc.stdout or ""):
        subprocess.run(["git", "branch", "-D", branch], cwd=str(source), capture_output=True, timeout=60)
        proc = subprocess.run(
            ["git", "worktree", "add", "-b", branch, str(dest), base],
            cwd=str(source),
            capture_output=True,
            text=True,
            timeout=300,
        )
    if proc.returncode != 0:
        return proc.stderr or proc.stdout
    return None


def cleanup_replay_worktree(source: Path, dest: Path, branch: str) -> None:
    subprocess.run(["git", "worktree", "remove", "--force", str(dest)], cwd=str(source), timeout=120)
    subprocess.run(["git", "branch", "-D", branch], cwd=str(source), capture_output=True, timeout=60)


def brief_path_for_guidance_arm(
    factory_root: Path,
    task: AcceptanceTask,
    guidance_arm: str,
    scratch_dir: Path,
) -> Path:
    src = task.brief_path_for(factory_root)
    if guidance_arm != build_guidance.GUIDANCE_ARM_ON:
        return src
    scratch_dir.mkdir(parents=True, exist_ok=True)
    dest = scratch_dir / (task.id + ".md")
    dest.write_bytes(build_guidance.prepend_benchmark_guidance_bytes(src.read_bytes()))
    return dest


def _runner_env_guidance(env: dict[str, str], guidance_arm: str) -> None:
    if guidance_arm == build_guidance.GUIDANCE_ARM_OFF:
        env["GROK_FACTORY_GUIDANCE_ARM"] = build_guidance.GUIDANCE_ARM_OFF
    elif guidance_arm == build_guidance.GUIDANCE_ARM_ON:
        env["GROK_FACTORY_GUIDANCE_ARM"] = build_guidance.GUIDANCE_ARM_ON


def run_factory_arm(
    factory_root: Path,
    registry_path: Path,
    task: AcceptanceTask,
    run: PlannedRun,
    worktree: Path,
    branch: str,
    *,
    dry_run: bool,
    db_path: Path | None,
    slice_prefix: str = "grok5-accept-",
    use_ledger: bool = True,
    slice_extra: str = "",
    allow_frontier: bool = False,
    guidance_arm: str = build_guidance.GUIDANCE_ARM_OFF,
    brief_scratch_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    scratch = brief_scratch_dir or (worktree.parent / "_briefs")
    brief = brief_path_for_guidance_arm(factory_root, task, guidance_arm, scratch)
    slice_id = (
        slice_prefix
        + task.id
        + "-"
        + run.model.replace(".", "-")
        + (("-" + run.effort) if run.effort else "")
        + slice_extra
    )
    cmd = [
        sys.executable,
        "-m",
        "grok_factory",
        "run",
        "--repo",
        str(worktree),
        "--branch",
        branch,
        "--lane",
        task.lane,
        "--size",
        task.size,
        "--brief",
        str(brief),
        "--slice",
        slice_id,
        "--test-cmd",
        BUILDER_TEST_CMD,
        "--permission-mode",
        ACCEPTANCE_PERMISSION_MODE,
        "--json",
    ]
    if use_ledger:
        cmd.append("--ledger")
    if run.effort:
        cmd.extend(["--effort", run.effort])
    if allow_frontier:
        cmd.append("--allow-frontier")
    if dry_run:
        cmd.append("--dry-run")
    if db_path is not None:
        cmd.extend(["--db", str(db_path)])
    env = dict(os.environ)
    env["GROK_FACTORY_REGISTRY"] = str(registry_path)
    env["GROK_FACTORY_ACCEPTANCE"] = "1"
    _runner_env_guidance(env, guidance_arm)
    env["PYTHONPATH"] = str(factory_root / "src") + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(cmd, cwd=str(factory_root), capture_output=True, text=True, timeout=7200, env=env)
    meta: dict[str, Any] = {"cmd": cmd, "exit": proc.returncode, "guidance_arm": guidance_arm}
    if proc.stdout:
        try:
            meta["json"] = json.loads(proc.stdout)
        except ValueError:
            meta["stdout"] = proc.stdout[-2000:]
    return proc.returncode, meta


def _load_simulate_fixture(path: Path) -> dict[tuple[str, str, str], bool]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: dict[tuple[str, str, str], bool] = {}
    for key, val in raw.items():
        parts = key.split("|")
        if len(parts) == 3:
            out[(parts[0], parts[1], parts[2])] = bool(val)
    return out


def _ledger_metrics_from_run(
    db_path: Path | None,
    run_log: dict[str, Any] | None,
) -> tuple[float | None, float | None]:
    """builder_sec and usage_delta from ledger row when runner JSON only has ledger.id."""
    if not db_path or not isinstance(run_log, dict):
        return None, None
    ledger_meta = run_log.get("ledger")
    if not isinstance(ledger_meta, dict):
        return None, None
    run_id = ledger_meta.get("id")
    if not isinstance(run_id, int):
        return None, None
    row = run_ledger.read_run_row(db_path, run_id)
    if not row:
        return None, None
    builder_sec = row.get("builder_sec")
    bsec = float(builder_sec) if builder_sec is not None else None
    before = row.get("usage_before_pct")
    after = row.get("usage_after_pct")
    usage_delta: float | None = None
    if before is not None and after is not None:
        usage_delta = float(after) - float(before)
    return bsec, usage_delta


def runner_command_line(
    factory_root: Path,
    registry_path: Path,
    task: AcceptanceTask,
    run: PlannedRun,
    worktree: Path,
    branch: str,
    *,
    slice_prefix: str = "grok5-accept-",
    use_ledger: bool = True,
    slice_extra: str = "",
    allow_frontier: bool = False,
    guidance_arm: str = build_guidance.GUIDANCE_ARM_OFF,
    brief_scratch_dir: Path | None = None,
) -> str:
    scratch = brief_scratch_dir or (worktree.parent / "_briefs")
    brief = brief_path_for_guidance_arm(factory_root, task, guidance_arm, scratch)
    slice_id = (
        slice_prefix
        + task.id
        + "-"
        + run.model.replace(".", "-")
        + (("-" + run.effort) if run.effort else "")
        + slice_extra
    )
    cmd: list[str] = [
        sys.executable,
        "-m",
        "grok_factory",
        "run",
        "--repo",
        str(worktree),
        "--branch",
        branch,
        "--lane",
        task.lane,
        "--size",
        task.size,
        "--brief",
        str(brief),
        "--test-cmd",
        BUILDER_TEST_CMD,
        "--permission-mode",
        ACCEPTANCE_PERMISSION_MODE,
        "--slice",
        slice_id,
    ]
    if use_ledger:
        cmd.append("--ledger")
    if run.effort:
        cmd.extend(["--effort", run.effort])
    if allow_frontier:
        cmd.append("--allow-frontier")
    env_parts = [
        "GROK_FACTORY_REGISTRY=" + shlex.quote(str(registry_path)),
        "GROK_FACTORY_ACCEPTANCE=1",
    ]
    if guidance_arm in build_guidance.VALID_GUIDANCE_ARMS:
        env_parts.append("GROK_FACTORY_GUIDANCE_ARM=" + shlex.quote(guidance_arm))
    env = " ".join(env_parts)
    return env + " " + " ".join(shlex.quote(c) for c in cmd)


def execute_acceptance(
    *,
    factory_root: Path,
    results_dir: Path,
    worktrees_dir: Path,
    dry_run: bool = False,
    force: bool = False,
    budget_pct: float = DEFAULT_BUDGET_PCT,
    meter_baseline: float | None = None,
    candidate_replace: str | None = None,
    simulate: dict[tuple[str, str, str], bool] | None = None,
    grok_bin: str = "grok",
    quiet: bool = False,
    guidance_arm: str = build_guidance.GUIDANCE_ARM_OFF,
) -> int:
    tasks = list(ACCEPTANCE_TASKS)
    task_ids = [t.id for t in tasks]
    models = default_model_efforts(replace_grok5_with=candidate_replace)
    lanes = sorted({t.lane for t in tasks})
    lane_tasks = {lane: [t.id for t in tasks if t.lane == lane] for lane in lanes}
    planner = StagedSweepPlanner(task_ids, models)
    outcomes: list[RunOutcome] = []
    registry_dir = results_dir / "scratch-registries"
    brief_scratch = results_dir / "brief-scratch"
    comparison: list[dict[str, Any]] = []

    def log(msg: str) -> None:
        if not quiet:
            print(msg)

    def _lane_rec() -> dict[str, dict[str, Any]]:
        return recommend_per_lane(
            outcomes,
            lanes=lanes,
            lane_tasks=lane_tasks,
            models=models,
            sweep_results=planner.results,
        )

    if dry_run and simulate is None:
        default_fixture = factory_root / "tests" / "fixtures" / "grok5_sweep_simulate.json"
        if default_fixture.is_file():
            simulate = _load_simulate_fixture(default_fixture)

    if dry_run and simulate is not None:
        order = planner.simulate_all(simulate)
        for run in order:
            task = task_by_id(run.task_id)
            assert task
            reg = registry_dir / f"{run.task_id}-{run.model}-{run.effort or 'none'}.json"
            build_scratch_registry(factory_root, lane=task.lane, model_id=run.model, dest=reg)
            wt = worktrees_dir / "dry-run" / run.task_id / run.model / (run.effort or "none")
            branch = "g5-dry/" + run.task_id + "/" + uuid.uuid4().hex[:8]
            line = runner_command_line(
                factory_root,
                reg,
                task,
                run,
                wt,
                branch,
                guidance_arm=guidance_arm,
                brief_scratch_dir=brief_scratch,
            )
            passed = simulate.get(run.key, False)
            label = run_stage_label(run)
            follow = planner.mark_complete(run, passed)
            creep = 0 if passed else 2
            outcomes.append(
                RunOutcome(
                    task_id=task.id,
                    model=run.model,
                    effort=run.effort,
                    passed=passed,
                    lane=task.lane,
                    scope_creep_files=["extra"] * creep,
                    builder_sec=120.0,
                    usage_delta=0.08,
                    build_ok=True,
                )
            )
            log(
                f"[guidance-arm={guidance_arm}] {label}: task={run.task_id} model={run.model}"
                f" effort={run.effort or '(none)'} pass={passed}"
            )
            log("  " + line)
            if follow:
                log("  follow-ups: " + ", ".join(f"{f.model}/{f.effort or 'none'}" for f in follow))
            comparison.append({
                "task": run.task_id,
                "lane": task.lane,
                "model": run.model,
                "effort": run.effort or "",
                "stage": label,
                "pass": passed,
                "scope_creep_count": creep,
                "usage_delta": 0.08,
                "builder_sec": 120.0,
                "review_rounds": None,
                "guidance_arm": guidance_arm,
            })
        rec = _lane_rec()
        draft = _draft_lane_registry(rec)
        _write_reports(
            results_dir,
            comparison,
            rec,
            dry_run=True,
            planner=planner,
            draft=draft,
            guidance_arm=guidance_arm,
        )
        _print_recommendation_tables(rec, log)
        return EXIT_OK

    if dry_run:
        log("dry-run requires --simulate or the built-in fixture tests/fixtures/grok5_sweep_simulate.json")
        return EXIT_USAGE

    meter_start = read_meter_pct(grok_bin)
    if meter_baseline is not None and meter_start is not None and meter_start - meter_baseline >= budget_pct:
        log(
            f"budget stop: meter moved {meter_start - meter_baseline:.2f} pts"
            f" before run (cap {budget_pct})"
        )
        return EXIT_BUDGET
    go, pacer_detail = run_pacer_decide()
    if not go:
        log("pacer NO-GO: " + pacer_detail)
        return EXIT_PACER_NOGO

    sessions_root = Path.home() / ".grok" / "agent-host" / "sessions"
    ok, detail = served_model_probe(grok_bin, GROK5_MODEL, factory_root, sessions_root)
    if not ok:
        log("served-model check failed: " + detail)
        write_partial(
            results_dir,
            {
                "sweep_finished": False,
                "stop_reason": "served-model check failed: " + detail,
                "outcomes": [],
            },
        )
        return EXIT_FAILED
    log("served-model ok: session " + detail)

    db_path = factory_root / ".grok-factory" / "runs.db"
    start_budget = meter_baseline if meter_baseline is not None else (meter_start or 0.0)

    stop_reason: str | None = None
    stop_code = EXIT_OK

    while planner.pending():
        go_mid, pacer_mid = run_pacer_decide()
        if not go_mid:
            stop_reason = "pacer NO-GO between runs: " + pacer_mid
            stop_code = EXIT_PACER_NOGO
            log(stop_reason)
            break
        if meter_start is not None:
            now = read_meter_pct(grok_bin)
            if now is not None and now - start_budget >= budget_pct:
                stop_reason = f"budget stop: meter moved {now - start_budget:.2f} pts (cap {budget_pct})"
                stop_code = EXIT_BUDGET
                log(stop_reason)
                break
        run = planner.pending()[0]
        task = task_by_id(run.task_id)
        if not task:
            planner.mark_complete(run, False)
            continue
        before = read_meter_pct(grok_bin)
        reg = registry_dir / f"{run.task_id}-{run.model}-{run.effort or 'x'}.json"
        build_scratch_registry(factory_root, lane=task.lane, model_id=run.model, dest=reg)
        branch = (
            "g5-accept/"
            + task.id
            + "/"
            + run.model.replace(".", "-")
            + ("/" + run.effort if run.effort else "")
            + "/"
            + uuid.uuid4().hex[:8]
        )
        wt = worktrees_dir / task.id / run.model / (run.effort or "base")
        err = create_worktree(task.repo, task.base_commit, wt, branch)
        if err:
            log("worktree: " + err)
            planner.mark_complete(run, False)
            continue
        code, meta = run_factory_arm(
            factory_root,
            reg,
            task,
            run,
            wt,
            branch,
            dry_run=False,
            db_path=db_path,
            guidance_arm=guidance_arm,
            brief_scratch_dir=brief_scratch,
        )
        overlay = overlay_paths_for_scoring(task)
        score_ok, score_out = grade_task_deterministic(
            task, wt, overlay_paths=overlay,
        )
        creep = scope_creep_files(task, wt)
        after = read_meter_pct(grok_bin)
        if before is not None and after is not None and after - before > PER_RUN_METER_CAP:
            stop_reason = f"per-run meter cap exceeded: {after - before:.2f} > {PER_RUN_METER_CAP}"
            stop_code = EXIT_BUDGET
            log(stop_reason)
            cleanup_replay_worktree(task.repo, wt, branch)
            break
        build_ok = code == 0
        score_pass = replay_test_verdict(score_ok=score_ok)
        run_json = meta.get("json") or {}
        ledger_builder_sec, ledger_usage_delta = _ledger_metrics_from_run(db_path, run_json)
        session_id = parse_session_id_from_run_log(run_json)
        if not session_id:
            session_id = find_newest_session(sessions_root, cwd=wt, model=run.model)
        served_ok = False
        if session_id and VERIFY_SERVED_SCRIPT.is_file():
            v = subprocess.run(
                [sys.executable, str(VERIFY_SERVED_SCRIPT), "--session", session_id, "--requested", run.model],
                capture_output=True,
                text=True,
                timeout=120,
            )
            served_ok = v.returncode == 0
        tokens = parse_usage_json(sessions_root / session_id) if session_id else {}
        usage_delta = ledger_usage_delta
        if usage_delta is None and before is not None and after is not None:
            usage_delta = after - before
        final_pass = score_pass and served_ok
        outcome = RunOutcome(
            task_id=task.id,
            model=run.model,
            effort=run.effort,
            passed=final_pass,
            lane=task.lane,
            scope_creep_files=creep,
            builder_sec=ledger_builder_sec,
            usage_delta=usage_delta,
            review_rounds=None,
            tokens=tokens,
            build_ok=build_ok,
        )
        outcomes.append(outcome)
        comparison.append({
            "task": task.id,
            "lane": task.lane,
            "model": run.model,
            "effort": run.effort or "",
            "stage": run_stage_label(run),
            "pass": outcome.passed,
            "score_pass": score_pass,
            "build_ok": build_ok,
            "scope_creep_count": len(creep),
            "usage_delta": outcome.usage_delta,
            "builder_sec": outcome.builder_sec,
            "review_rounds": None,
            "served_verified": served_ok,
            "permission_mode": ACCEPTANCE_PERMISSION_MODE,
            "guidance_arm": guidance_arm,
        })
        planner.mark_complete(run, final_pass)
        cleanup_replay_worktree(task.repo, wt, branch)

    sweep_finished = not planner.pending() and stop_reason is None
    rec = _lane_rec()
    draft = _draft_lane_registry(rec)
    _write_reports(
        results_dir,
        comparison,
        rec,
        dry_run=False,
        planner=planner,
        draft=draft,
        guidance_arm=guidance_arm,
    )
    _print_recommendation_tables(rec, log)

    if sweep_finished:
        payload = {
            "completed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "sweep_finished": True,
            "guidance_arm": guidance_arm,
            "outcomes": [o.__dict__ for o in outcomes],
            "recommendations": rec,
            "draft_lanes": draft,
        }
        write_marker(results_dir, payload)
        return EXIT_OK
    write_partial(
        results_dir,
        {
            "sweep_finished": False,
            "stop_reason": stop_reason,
            "guidance_arm": guidance_arm,
            "outcomes": [o.__dict__ for o in outcomes],
            "recommendations": rec,
        },
    )
    return stop_code if stop_code != EXIT_OK else EXIT_FAILED


def _print_recommendation_tables(rec: dict[str, dict[str, Any]], log: Callable[[str], None]) -> None:
    log("")
    log("## Per-lane recommendations")
    for lane, row in rec.items():
        if not row.get("model"):
            log(f"- **{lane}**: {row.get('note', row)}")
            continue
        log(
            f"- **{lane}**: {row['model']} @ {row['effort']} "
            f"({row.get('tasks_passed')}/{row.get('tasks_total')} tasks, "
            f"scope creep {row.get('scope_creep_files')}, "
            f"usage Σ {row.get('usage_delta_sum')}, "
            f"time Σ {row.get('builder_sec_sum')}s)"
        )
        for alt in row.get("runners_up") or []:
            log(
                f"    runner-up: {alt['model']} @ {alt['effort']} "
                f"({alt['tasks_passed']}/{alt['tasks_total']}, creep {alt['scope_creep_files']})"
            )
        log("    arm table:")
        for arm in row.get("arm_table") or []:
            log(
                f"      {arm['model']}/{arm['effort']}: {arm['tasks_passed']}/{arm['tasks_total']} pass, "
                f"creep {arm['scope_creep_files']}, usage {arm.get('usage_delta_sum')}, time {arm.get('builder_sec_sum')}"
            )


def _draft_lane_registry(rec: dict[str, dict[str, Any]]) -> dict[str, Any]:
    lanes: dict[str, Any] = {}
    for lane, row in rec.items():
        if not row.get("model"):
            continue
        lanes[lane] = {
            "primary": row["model"],
            "effort": row.get("effort"),
            "status": "pending-acceptance",
            "note": "draft from grok5 acceptance; not applied to config/model_registry.json",
        }
    return {"lanes": lanes}


def _write_reports(
    results_dir: Path,
    comparison: list[dict[str, Any]],
    recommendations: dict[str, dict[str, Any]],
    *,
    dry_run: bool,
    planner: StagedSweepPlanner,
    draft: dict[str, Any] | None = None,
    guidance_arm: str = build_guidance.GUIDANCE_ARM_OFF,
) -> None:
    results_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "dry_run": dry_run,
        "guidance_arm": guidance_arm,
        "comparison": comparison,
        "recommendations": recommendations,
        "sweep_results": {f"{k[0]}|{k[1]}|{k[2]}": v for k, v in planner.results.items()},
        "draft_registry": draft or {},
    }
    (results_dir / "comparison.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    lines = [
        "| guidance | task | lane | model | effort | pass | review rounds | builder sec | usage Δ | scope creep |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in comparison:
        rr = row.get("review_rounds")
        review_cell = "unknown" if rr is None else rr
        lines.append(
            "| {guidance_arm} | {task} | {lane} | {model} | {effort} | {pass} | {review_rounds} |"
            " {builder_sec} | {usage_delta} | {scope_creep_count} |".format(
                guidance_arm=row.get("guidance_arm", guidance_arm),
                review_rounds=review_cell,
                builder_sec=row.get("builder_sec", ""),
                usage_delta=row.get("usage_delta", ""),
                scope_creep_count=row.get("scope_creep_count", ""),
                **{k: row.get(k, "") for k in ("task", "lane", "model", "effort", "pass")},
            )
        )
    lines.append("")
    lines.append("## Per-lane recommendations")
    for lane, row in recommendations.items():
        if not row.get("model"):
            lines.append(f"- **{lane}**: {row.get('note', row)}")
            continue
        lines.append(
            f"- **{lane}**: {row['model']} @ {row['effort']} — "
            f"{row.get('tasks_passed')}/{row.get('tasks_total')} tasks, "
            f"scope creep {row.get('scope_creep_files')}"
        )
        for alt in row.get("runners_up") or []:
            lines.append(
                f"  - runner-up: {alt['model']} @ {alt['effort']} "
                f"({alt['tasks_passed']}/{alt['tasks_total']}, creep {alt['scope_creep_files']})"
            )
    (results_dir / "comparison.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def validate_benchmark_tasks(worktrees_dir: Path, *, quiet: bool = False) -> int:
    reports: list[dict[str, Any]] = []
    for task in BENCHMARK_TASKS:
        if reason := acceptance_task_scoring_prereqs(task):
            reports.append({
                "task_id": task.id,
                "task_type": task.benchmark_type,
                "merge_pass": None,
                "base_pass_after_overlay": None,
                "lint_note": "skip: " + reason,
            })
            continue
        report = verify_scoring_in_worktree(task, worktrees_dir)
        reports.append({
            "task_id": task.id,
            "task_type": task.benchmark_type,
            "merge_pass": report.get("merge_pass"),
            "base_pass_after_overlay": report.get("base_pass_after_overlay"),
            "lint_note": "ruff F821 on merge diff",
            "error": report.get("error"),
        })
    table = validate_tasks_table(reports)
    if not quiet:
        print(table)
    ok = all(
        r.get("merge_pass") and r.get("base_pass_after_overlay") is False
        for r in reports
        if r.get("merge_pass") is not None
    )
    return EXIT_OK if ok else EXIT_FAILED


def print_benchmark_table(db_path: Path) -> int:
    rows = run_ledger.benchmark_summary_by_model(db_path)
    if not rows:
        print("no workflow benchmark rows in " + str(db_path))
        return EXIT_OK
    print(format_results_table(rows))
    return EXIT_OK


def _benchmark_planned_run_line(
    factory_root: Path,
    registry_path: Path,
    task: AcceptanceTask,
    run: BenchmarkRun,
    worktree: Path,
    branch: str,
    *,
    allow_frontier: bool = False,
    guidance_arm: str = build_guidance.GUIDANCE_ARM_OFF,
    brief_scratch_dir: Path | None = None,
) -> str:
    planned = PlannedRun(run.task_id, run.model, run.effort)
    return runner_command_line(
        factory_root,
        registry_path,
        task,
        planned,
        worktree,
        branch,
        slice_prefix=BENCHMARK_SLICE_PREFIX,
        use_ledger=False,
        slice_extra="-a" + str(run.attempt),
        allow_frontier=allow_frontier,
        guidance_arm=guidance_arm,
        brief_scratch_dir=brief_scratch_dir,
    )


def execute_workflow_benchmark(
    *,
    factory_root: Path,
    results_dir: Path,
    worktrees_dir: Path,
    dry_run: bool = False,
    force: bool = False,
    allow_paid: bool = False,
    new_candidate: str | None = None,
    models: list[str] | None = None,
    grok_bin: str = "grok",
    quiet: bool = False,
    db_path: Path | None = None,
    guidance_arm: str = build_guidance.GUIDANCE_ARM_OFF,
) -> int:
    try:
        reg_data, reg_path = model_registry.load_valid_registry(root=factory_root)
    except model_registry.RegistryError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_FAILED

    policy = load_benchmark_policy(reg_data)

    def log(msg: str) -> None:
        if not quiet:
            print(msg)

    if models is not None:
        model_list = list(models)
        resolve_err = None
    else:
        model_list, resolve_err = resolve_benchmark_models(
            reg_data, policy, allow_paid=allow_paid, new_candidate=new_candidate,
        )
    if resolve_err:
        log(resolve_err)
        return EXIT_USAGE
    if not model_list:
        log("no models selected for benchmark")
        return EXIT_USAGE

    efforts = {mid: effort_for_model(reg_data, mid, policy) for mid in model_list}

    db = db_path or (factory_root / ".grok-factory" / "runs.db")
    registry_dir = results_dir / "scratch-registries"
    brief_scratch = results_dir / "brief-scratch"
    tasks = list(BENCHMARK_TASKS)
    task_ids = [t.id for t in tasks]

    for mid in model_list:
        cd = cooldown_days(policy)
        if msg := cooldown_blocks_rerun(
            db,
            mid,
            force=force,
            new_candidate=new_candidate,
            days=cd,
            guidance_arm=guidance_arm,
        ):
            log("skip: " + msg)
            return EXIT_ALREADY_DONE

    planner = WorkflowBenchmarkPlanner(task_ids, model_list, efforts)
    all_runs = planner.pending()
    cap = float(policy.get("paid_cost_cap_usd", PAID_COST_CAP_USD))

    def planned_line(task: AcceptanceTask, run: BenchmarkRun) -> str:
        reg = registry_dir / f"plan-{run.task_id}-{run.model}-a{run.attempt}.json"
        frontier = paid_benchmark_allow_frontier(reg_data, allow_paid=allow_paid, model_id=run.model)
        build_scratch_registry(
            factory_root,
            lane=task.lane,
            model_id=run.model,
            dest=reg,
            allow_frontier=frontier,
        )
        return _benchmark_planned_run_line(
            factory_root,
            reg,
            task,
            run,
            worktrees_dir / "dry-run" / run.task_id / run.model,
            "wf-bench/" + run.task_id + "/" + uuid.uuid4().hex[:8],
            allow_frontier=frontier,
            guidance_arm=guidance_arm,
            brief_scratch_dir=brief_scratch,
        )

    if dry_run:
        plan_buf: list[str] = []
        def log_plan(msg: str) -> None:
            plan_buf.append(msg)
            log(msg)

        log_plan(f"guidance-arm: {guidance_arm}")
        if new_candidate:
            log_plan(f"workflow benchmark plan (candidate only): {new_candidate}")
        else:
            log_plan(f"workflow benchmark plan: {len(model_list)} models × {len(task_ids)} tasks")
        log_plan(f"pinned effort: {policy.get('pinned_effort', 'high')} (composer has no effort flag)")
        log_plan("grok CLI: no --temperature flag (only effort/permission/model flags are pinned)")
        for line in plan_lines(
            all_runs,
            factory_root=factory_root,
            registry_path=reg_path,
            task_lookup=task_by_id,
            line_for_run=planned_line,
        ):
            log_plan(line)
        log_plan(
            "after attempt 1: optional attempt 2 for models within "
            + str(policy.get("retry_within_points_of_leader", 10))
            + " points of leader (failed tasks only)"
        )
        results_dir.mkdir(parents=True, exist_ok=True)
        (results_dir / "plan.txt").write_text("\n".join(plan_buf) + "\n", encoding="utf-8")
        return EXIT_OK

    go, pacer_detail = run_pacer_decide()
    if not go:
        log("pacer NO-GO: " + pacer_detail)
        return EXIT_PACER_NOGO

    sessions_root = Path.home() / ".grok" / "agent-host" / "sessions"
    attempt1_complete = False

    while planner.pending():
        run = planner.pending()[0]
        task = task_by_id(run.task_id)
        if not task:
            planner.mark_complete(run, False)
            continue

        if allow_paid and model_is_paid(reg_data, run.model):
            if run_ledger.benchmark_model_cost_sum(db, run.model) >= cap:
                log(f"paid cost cap ${cap:.2f} reached for {run.model}; skipping remaining tasks")
                planner.mark_complete(run, False)
                while planner.pending() and planner.pending()[0].model == run.model:
                    planner.mark_complete(planner.pending()[0], False)
                continue

        before = read_meter_pct(grok_bin)
        reg = registry_dir / f"{run.task_id}-{run.model}-a{run.attempt}.json"
        frontier = paid_benchmark_allow_frontier(reg_data, allow_paid=allow_paid, model_id=run.model)
        build_scratch_registry(
            factory_root,
            lane=task.lane,
            model_id=run.model,
            dest=reg,
            allow_frontier=frontier,
        )
        branch = (
            "wf-bench/"
            + task.id
            + "/"
            + run.model.replace(".", "-")
            + "/a"
            + str(run.attempt)
            + "/"
            + uuid.uuid4().hex[:8]
        )
        wt = worktrees_dir / task.id / run.model / ("a" + str(run.attempt))
        err = create_worktree(task.repo, task.base_commit, wt, branch)
        if err:
            log("worktree: " + err)
            planner.mark_complete(run, False)
            continue

        started = time.time()
        planned = PlannedRun(run.task_id, run.model, run.effort)
        code, meta = run_factory_arm(
            factory_root,
            reg,
            task,
            planned,
            wt,
            branch,
            dry_run=False,
            db_path=db,
            slice_prefix=BENCHMARK_SLICE_PREFIX,
            use_ledger=False,
            slice_extra="-a" + str(run.attempt),
            allow_frontier=frontier,
            guidance_arm=guidance_arm,
            brief_scratch_dir=brief_scratch,
        )
        overlay = overlay_paths_for_scoring(task)
        score_ok, _ = grade_task_deterministic(task, wt, overlay_paths=overlay)
        after = read_meter_pct(grok_bin)
        build_ok = code == 0
        final_pass = replay_test_verdict(score_ok=score_ok)
        run_json = meta.get("json") or {}
        ledger_slice = benchmark_run_slice_id(task.id, run.model, run.effort, run.attempt)
        ledger_meta = run_json.get("ledger") if isinstance(run_json.get("ledger"), dict) else {}
        ledger_run_id = ledger_meta.get("id") if isinstance(ledger_meta.get("id"), int) else None
        apply_benchmark_holdout_verdict(
            db,
            holdout_passed=final_pass,
            run_id=ledger_run_id,
            slice_id=ledger_slice,
        )
        session_id = parse_session_id_from_run_log(run_json)
        if not session_id:
            session_id = find_newest_session(sessions_root, cwd=wt, model=run.model)
        tokens = parse_usage_json(sessions_root / session_id) if session_id else {}
        builder_min = (time.time() - started) / 60.0
        usage_delta: float | None = None
        if before is not None and after is not None:
            usage_delta = after - before
        cost_usd = 0.0
        cost_source = "included"
        if model_is_paid(reg_data, run.model):
            cost_usd, cost_source = resolve_run_cost_usd(reg_data, run.model, session_id)

        run_ledger.record_benchmark_result(
            db,
            model_id=run.model,
            effort=run.effort,
            task_id=task.id,
            task_type=task.benchmark_type,
            attempt=run.attempt,
            passed=final_pass,
            input_tokens=tokens.get("input_tokens"),
            output_tokens=tokens.get("output_tokens"),
            reasoning_tokens=tokens.get("reasoning_tokens"),
            total_tokens=tokens.get("total_tokens"),
            builder_min=builder_min,
            usage_before_pct=before,
            usage_after_pct=after,
            cost_usd=cost_usd,
            notes="build_ok=" + str(build_ok) + "; cost_source=" + cost_source,
            guidance_arm=guidance_arm,
        )
        planner.mark_complete(run, final_pass)
        cleanup_replay_worktree(task.repo, wt, branch)

        if not attempt1_complete and not any(r.attempt == 1 for r in planner.pending()):
            attempt1_complete = True
            retry_models = planner.models_needing_retry(
                len(task_ids),
                within_points=float(policy.get("retry_within_points_of_leader", 10)),
            )
            if retry_models:
                added = planner.schedule_retries(retry_models)
                log("scheduled attempt 2 for: " + ", ".join(sorted(retry_models)) + f" ({len(added)} runs)")

    print_benchmark_table(db)
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Grok 5 acceptance and workflow benchmark harness")
    p.add_argument("--root", type=Path, default=None, help="grok-factory root")
    p.add_argument("--results-dir", type=Path, default=None)
    p.add_argument("--worktrees-dir", type=Path, default=DEFAULT_WORKTREES)
    p.add_argument("--if-available", action="store_true", help="exit 0 quietly when grok-5-beta is absent")
    p.add_argument("--force", action="store_true", help="re-run even if completion marker exists")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--budget-pct", type=float, default=DEFAULT_BUDGET_PCT)
    p.add_argument("--candidate", default="", help="dry-run: treat this model as the grok-5 effort sweep stand-in")
    p.add_argument("--simulate", type=Path, default=None, help="JSON map of task|model|effort -> bool for dry-run sweep proof")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--grok-bin", default="grok")
    p.add_argument(
        "--guidance-arm",
        choices=("off", "on", "both"),
        default="off",
        help="benchmark guidance arm: prepend Grok 5 build guidance (off|on|both; default off)",
    )
    p.add_argument(
        "--workflow-benchmark",
        action="store_true",
        help="deterministic workflow benchmark (included pool models)",
    )
    p.add_argument("--validate-tasks", action="store_true", help="verify pinned tasks (parent fail, merge pass)")
    p.add_argument("--benchmark-table", action="store_true", help="print benchmark aggregates from the ledger DB")
    p.add_argument("--allow-paid", action="store_true", help="allow paid/frontier models ( cap $3/model )")
    p.add_argument(
        "--new-candidate",
        default="",
        help="model id exempt from the 30-day benchmark cooldown",
    )
    p.add_argument("--benchmark-db", type=Path, default=None, help="ledger DB for benchmark rows")
    p.add_argument(
        "--sync-benchmark-holdouts",
        action="store_true",
        help="set runs.holdout_passed from benchmark_results for workflow-benchmark slices",
    )
    return p


def _pending_guidance_arms(
    base_results_dir: Path,
    arms: list[str],
    *,
    force: bool,
    dry_run: bool,
) -> list[str]:
    if dry_run or force:
        return list(arms)
    return [
        arm
        for arm in arms
        if not load_marker(build_guidance.results_dir_for_guidance_arm(base_results_dir, arm))
    ]


def _run_with_guidance_arms(
    arms: list[str],
    *,
    factory_root: Path,
    base_results_dir: Path,
    runner: Callable[..., int],
    **kwargs: Any,
) -> int:
    ran_ok = False
    skipped_cooldown = False
    for arm in arms:
        arm_dir = build_guidance.results_dir_for_guidance_arm(base_results_dir, arm)
        arm_code = runner(factory_root=factory_root, results_dir=arm_dir, guidance_arm=arm, **kwargs)
        if arm_code == EXIT_OK:
            ran_ok = True
            continue
        if arm_code == EXIT_ALREADY_DONE:
            skipped_cooldown = True
            continue
        return arm_code
    if skipped_cooldown and not ran_ok:
        return EXIT_ALREADY_DONE
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    factory_root = (args.root or find_root()).resolve()
    try:
        guidance_arms = build_guidance.expand_guidance_arms(args.guidance_arm)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    if args.workflow_benchmark:
        base_results_dir = (args.results_dir or (factory_root / BENCHMARK_DEFAULT_RESULTS)).resolve()
    else:
        base_results_dir = (args.results_dir or (factory_root / DEFAULT_RESULTS)).resolve()
    results_dir = build_guidance.results_dir_for_guidance_arm(base_results_dir, guidance_arms[0])
    lock = AcceptanceLock(base_results_dir / ".acceptance.lock")

    if args.validate_tasks:
        return validate_benchmark_tasks(args.worktrees_dir, quiet=args.quiet)

    if args.benchmark_table:
        db = args.benchmark_db or run_ledger.db_path(args.benchmark_db, factory_root)
        return print_benchmark_table(Path(db))

    if args.sync_benchmark_holdouts:
        if args.benchmark_db is None:
            print("--sync-benchmark-holdouts requires --benchmark-db PATH", file=sys.stderr)
            return EXIT_USAGE
        db = Path(args.benchmark_db)
        n = sync_benchmark_holdouts_from_results(db)
        print(f"synced holdout_passed on {n} workflow-benchmark run(s) in {db}")
        return EXIT_OK

    if args.workflow_benchmark:
        return _run_with_guidance_arms(
            guidance_arms,
            factory_root=factory_root,
            base_results_dir=base_results_dir,
            runner=execute_workflow_benchmark,
            worktrees_dir=args.worktrees_dir,
            dry_run=args.dry_run,
            force=args.force,
            allow_paid=args.allow_paid,
            new_candidate=args.new_candidate or None,
            grok_bin=args.grok_bin,
            quiet=args.quiet,
            db_path=args.benchmark_db,
        )

    live_arms = _pending_guidance_arms(
        base_results_dir,
        guidance_arms,
        force=args.force,
        dry_run=args.dry_run,
    )

    if args.dry_run:
        if not args.quiet:
            print("dry-run: grok model availability check skipped", file=sys.stderr)
    elif not grok5_available(args.grok_bin):
        if args.if_available:
            print("grok-5-beta not available")
            return EXIT_OK
        print("grok-5-beta is not listed by `grok models`; exiting without spending usage.", file=sys.stderr)
        return EXIT_MODEL_UNAVAILABLE

    if args.if_available and not args.force:
        pending = [
            arm
            for arm in guidance_arms
            if not load_marker(build_guidance.results_dir_for_guidance_arm(base_results_dir, arm))
        ]
        if not pending:
            if not args.quiet:
                print("acceptance already completed")
            return EXIT_OK
        first_partial_arm = next(
            (
                arm
                for arm in guidance_arms
                if load_partial(build_guidance.results_dir_for_guidance_arm(base_results_dir, arm))
            ),
            None,
        )
        if first_partial_arm is not None:
            partial = load_partial(build_guidance.results_dir_for_guidance_arm(base_results_dir, first_partial_arm))
            reason = (partial or {}).get("stop_reason") or "acceptance stopped early"
            if not args.quiet:
                print(f"acceptance incomplete: {reason} (use --force to rerun)")
            return EXIT_OK

    if not args.dry_run:
        if not args.force:
            if not live_arms:
                print("acceptance already completed (use --force)", file=sys.stderr)
                return EXIT_ALREADY_DONE
        if not lock.acquire():
            print("another acceptance run holds the lock", file=sys.stderr)
            return EXIT_LOCKED

    simulate_map: dict[tuple[str, str, str], bool] | None = None
    if args.simulate:
        raw = json.loads(args.simulate.read_text(encoding="utf-8"))
        simulate_map = {}
        for key, val in raw.items():
            parts = key.split("|")
            if len(parts) == 3:
                simulate_map[(parts[0], parts[1], parts[2])] = bool(val)

    meter_baseline: float | None = None
    if not args.dry_run and len(live_arms) > 1:
        meter_baseline = read_meter_pct(args.grok_bin)

    try:
        def _accept(
            *,
            factory_root: Path,
            results_dir: Path,
            guidance_arm: str,
            **_: Any,
        ) -> int:
            _ = factory_root
            return execute_acceptance(
                factory_root=factory_root,
                results_dir=results_dir,
                worktrees_dir=args.worktrees_dir,
                dry_run=args.dry_run,
                force=args.force,
                budget_pct=args.budget_pct,
                meter_baseline=meter_baseline,
                candidate_replace=args.candidate or None,
                simulate=simulate_map,
                grok_bin=args.grok_bin,
                quiet=args.quiet and args.if_available,
                guidance_arm=guidance_arm,
            )

        arms_to_run = guidance_arms if args.dry_run else live_arms
        if len(arms_to_run) == 1:
            arm_dir = build_guidance.results_dir_for_guidance_arm(base_results_dir, arms_to_run[0])
            code = _accept(
                factory_root=factory_root,
                results_dir=arm_dir,
                guidance_arm=arms_to_run[0],
            )
        else:
            code = _run_with_guidance_arms(
                arms_to_run,
                factory_root=factory_root,
                base_results_dir=base_results_dir,
                runner=_accept,
            )
    finally:
        if not args.dry_run and lock._fd is not None:
            lock.release()
    return code


if __name__ == "__main__":
    sys.exit(main())