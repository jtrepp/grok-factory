"""Deterministic workflow benchmark (included models, pinned effort, one harness)."""

from __future__ import annotations

import json
import re
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from grok_factory import ledger as run_ledger
from grok_factory.acceptance.tasks import AcceptanceTask
from grok_factory.acceptance.sweep import ACCEPTANCE_PERMISSION_MODE, BUILDER_TEST_CMD, COMPOSER_MODEL

GROK47 = "grok-4.7"
GROK46 = "grok-4.6"
GROK45 = "grok-4.5"
DEFAULT_INCLUDED = (GROK47, GROK46, GROK45, COMPOSER_MODEL)
PINNED_EFFORT = "high"
BENCHMARK_SLICE_PREFIX = "workflow-benchmark-"
COOLDOWN_DAYS = 30
PAID_COST_CAP_USD = 3.0
RETRY_WITHIN_POINTS = 10
DEFAULT_RESULTS = Path(".grok-factory/workflow-benchmark")


@dataclass(frozen=True)
class BenchmarkRun:
    task_id: str
    model: str
    effort: str
    attempt: int = 1

    @property
    def key(self) -> tuple[str, str, str, int]:
        return (self.task_id, self.model, self.effort or "", self.attempt)


def load_benchmark_policy(registry: dict[str, Any]) -> dict[str, Any]:
    wf = registry.get("workflow_benchmark")
    if not isinstance(wf, dict):
        return {}
    return wf


def paid_benchmark_allow_frontier(
    registry: dict[str, Any],
    *,
    allow_paid: bool,
    model_id: str,
) -> bool:
    """True when a paid workflow benchmark may route a frontier model with --allow-frontier."""
    return bool(allow_paid and model_is_paid(registry, model_id))


def resolve_benchmark_models(
    registry: dict[str, Any],
    policy: dict[str, Any],
    *,
    allow_paid: bool,
    new_candidate: str | None,
) -> tuple[list[str], str | None]:
    """Models to benchmark. --new-candidate restricts to that single model."""
    models = registry.get("models") if isinstance(registry.get("models"), dict) else {}
    if new_candidate:
        if new_candidate not in models:
            return [], f"unknown model: {new_candidate}"
        paid = model_is_paid(registry, new_candidate)
        if paid and not allow_paid:
            return [], f"refusing paid model {new_candidate} (pass --allow-paid)"
        return [new_candidate], None
    out = list(included_models(policy))
    for mid in out:
        if mid not in models:
            return [], f"unknown model: {mid}"
        if model_is_paid(registry, mid) and not allow_paid:
            return [], f"refusing paid model {mid} (pass --allow-paid)"
    return out, None


def included_models(policy: dict[str, Any]) -> tuple[str, ...]:
    raw = policy.get("included_models")
    if isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        return tuple(raw)
    return DEFAULT_INCLUDED


def pinned_effort(policy: dict[str, Any]) -> str:
    raw = policy.get("pinned_effort")
    return str(raw) if isinstance(raw, str) and raw else PINNED_EFFORT


def model_is_paid(registry: dict[str, Any], model_id: str) -> bool:
    model = registry.get("models", {}).get(model_id)
    if not isinstance(model, dict):
        return False
    tier = model.get("tier")
    if tier == "frontier":
        return True
    cost = model.get("cost_per_slice_usd_est", 0.0)
    return isinstance(cost, (int, float)) and float(cost) > 0.0


def effort_for_model(registry: dict[str, Any], model_id: str, policy: dict[str, Any]) -> str:
    model = registry.get("models", {}).get(model_id)
    if isinstance(model, dict) and model.get("supports_effort") is False:
        return ""
    levels = []
    if isinstance(model, dict) and isinstance(model.get("effort_levels"), list):
        levels = list(model["effort_levels"])
    want = pinned_effort(policy)
    if not want or want not in levels:
        if "high" in levels:
            return "high"
        return levels[0] if levels else want
    return want


def pass_rate_points(passed: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return 100.0 * passed / total


def last_benchmark_completed_at(db_path: Path, model_id: str, *, guidance_arm: str = "off") -> str | None:
    return run_ledger.benchmark_last_completed_at(db_path, model_id, guidance_arm=guidance_arm)


def cooldown_days(policy: dict[str, Any]) -> int:
    raw = policy.get("rerun_cooldown_days", COOLDOWN_DAYS)
    if isinstance(raw, int) and raw >= 1:
        return raw
    return COOLDOWN_DAYS


def cooldown_blocks_rerun(
    db_path: Path,
    model_id: str,
    *,
    force: bool,
    new_candidate: str | None,
    days: int = COOLDOWN_DAYS,
    guidance_arm: str = "off",
) -> str | None:
    if force:
        return None
    if new_candidate and model_id == new_candidate:
        return None
    stamp = last_benchmark_completed_at(db_path, model_id, guidance_arm=guidance_arm)
    if not stamp:
        return None
    try:
        ended = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    if datetime.now(timezone.utc) - ended < timedelta(days=days):
        return (
            f"{model_id} benchmarked on {stamp} (< {days} days); "
            "use --force or mark --new-candidate for a new model"
        )
    return None


class WorkflowBenchmarkPlanner:
    """One attempt per task per model; optional second attempt when near the leader."""

    def __init__(
        self,
        tasks: list[str],
        models: list[str],
        efforts: dict[str, str],
        *,
        retry_models: set[str] | None = None,
    ) -> None:
        self.tasks = list(tasks)
        self.models = list(models)
        self.efforts = dict(efforts)
        self._pending: list[BenchmarkRun] = []
        self._done: set[tuple[str, str, str, int]] = set()
        self._results: dict[tuple[str, str, str, int], bool] = {}
        retry_models = retry_models or set()
        for mid in models:
            effort = efforts.get(mid, "")
            for tid in tasks:
                if mid in retry_models:
                    self._pending.append(BenchmarkRun(tid, mid, effort, attempt=2))
                else:
                    self._pending.append(BenchmarkRun(tid, mid, effort, attempt=1))

    def pending(self) -> list[BenchmarkRun]:
        return list(self._pending)

    def mark_complete(self, run: BenchmarkRun, passed: bool) -> None:
        self._done.add(run.key)
        self._results[run.key] = passed
        if run in self._pending:
            self._pending.remove(run)

    @property
    def results(self) -> dict[tuple[str, str, str, int], bool]:
        return dict(self._results)

    def models_needing_retry(self, tasks_count: int, within_points: float = RETRY_WITHIN_POINTS) -> set[str]:
        by_model: dict[str, tuple[int, int]] = {}
        for mid in self.models:
            passed = sum(
                1
                for tid in self.tasks
                if self._results.get((tid, mid, self.efforts.get(mid, ""), 1), False)
            )
            by_model[mid] = (passed, tasks_count)
        if not by_model:
            return set()
        leader = max(pass_rate_points(p, t) for p, t in by_model.values())
        out: set[str] = set()
        for mid, (p, t) in by_model.items():
            if t and leader - pass_rate_points(p, t) <= within_points + 1e-9:
                if p < t:
                    out.add(mid)
        return out

    def schedule_retries(self, models: set[str]) -> list[BenchmarkRun]:
        added: list[BenchmarkRun] = []
        for mid in models:
            effort = self.efforts.get(mid, "")
            for tid in self.tasks:
                key = (tid, mid, effort, 2)
                if key in self._done or any(r.key == key for r in self._pending):
                    continue
                if not self._results.get((tid, mid, effort, 1), True):
                    run = BenchmarkRun(tid, mid, effort, attempt=2)
                    self._pending.append(run)
                    added.append(run)
        return added


def validate_tasks_table(reports: list[dict[str, Any]]) -> str:
    lines = [
        "| task | type | merge pass | parent+overlay pass | lint noted |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in reports:
        mp = row.get("merge_pass")
        bp = row.get("base_pass_after_overlay")
        lines.append(
            "| {task} | {type} | {merge} | {base} | {lint} |".format(
                task=row.get("task_id", ""),
                type=row.get("task_type", ""),
                merge="PASS" if mp else "FAIL",
                base="PASS" if bp else "FAIL (expected)" if bp is False else "?",
                lint=row.get("lint_note", ""),
            )
        )
    ok = all(r.get("merge_pass") and r.get("base_pass_after_overlay") is False for r in reports)
    lines.append("")
    lines.append("validation: " + ("OK" if ok else "FAILED"))
    return "\n".join(lines) + "\n"


def format_results_table(rows: list[dict[str, Any]]) -> str:
    lines = [
        "| model | guidance | pass | rate | median min | tokens | meter Δ / $ | by type |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        lines.append(
            "| {model} | {arm} | {passed}/{total} | {rate} | {med} | {tokens} | {meter} | {types} |".format(
                model=row.get("model_id", ""),
                arm=row.get("guidance_arm", "off"),
                passed=row.get("passed", ""),
                total=row.get("total", ""),
                rate=row.get("pass_rate", ""),
                med=row.get("median_minutes", ""),
                tokens=row.get("total_tokens", ""),
                meter=row.get("meter_or_cost", ""),
                types=row.get("by_type", ""),
            )
        )
    return "\n".join(lines) + "\n"


def resolve_run_cost_usd(
    registry: dict[str, Any],
    model_id: str,
    session_id: str | None,
) -> tuple[float, str]:
    """Paid benchmark row cost: credit-spend.jsonl when present, else registry estimate."""
    from grok_factory.acceptance.scoring import credit_spend_usd_for_session

    if session_id:
        spend, src = credit_spend_usd_for_session(session_id)
        if spend is not None:
            return spend, src
    est = float(registry.get("models", {}).get(model_id, {}).get("cost_per_slice_usd_est", 0.0))
    return est, "registry_estimate"


def real_run_override_active(
    policy: dict[str, Any],
    samples_by_type: dict[str, int],
) -> dict[str, bool]:
    """True per task_type when real-run sample count meets the override threshold."""
    thresh = policy.get("real_run_override_min_samples_per_task_type", 10)
    if not isinstance(thresh, int) or thresh < 1:
        thresh = 10
    return {tt: int(samples_by_type.get(tt, 0)) >= thresh for tt in samples_by_type}


def benchmark_runner_env(
    factory_root: Path,
    registry_path: Path,
) -> str:
    import os
    import shlex

    env = (
        "GROK_FACTORY_REGISTRY="
        + shlex.quote(str(registry_path))
        + " GROK_FACTORY_ACCEPTANCE=1"
        + " PYTHONPATH="
        + shlex.quote(str(factory_root / "src"))
    )
    return env


def plan_lines(
    runs: list[BenchmarkRun],
    *,
    factory_root: Path,
    registry_path: Path,
    task_lookup: Callable[[str], AcceptanceTask | None],
    line_for_run: Callable[..., str],
) -> list[str]:
    out: list[str] = []
    for run in runs:
        task = task_lookup(run.task_id)
        if not task:
            continue
        out.append(
            f"attempt={run.attempt} task={run.task_id} type={task.benchmark_type} "
            f"model={run.model} effort={run.effort or '(none)'}"
        )
        out.append("  " + line_for_run(task, run))
    return out


def benchmark_run_slice_id(task_id: str, model: str, effort: str, attempt: int) -> str:
    """Ledger slice id for one workflow-benchmark factory arm."""
    return (
        BENCHMARK_SLICE_PREFIX
        + task_id
        + "-"
        + model.replace(".", "-")
        + (("-" + effort) if effort else "")
        + "-a"
        + str(attempt)
    )


def parse_benchmark_run_slice(
    slice_id: str,
    *,
    model_id: str,
    effort: str,
) -> tuple[str, int] | None:
    """When slice_id is a workflow-benchmark slice for model_id/effort, return (task_id, attempt)."""
    if not slice_id.startswith(BENCHMARK_SLICE_PREFIX):
        return None
    match = re.search(r"-a(\d+)$", slice_id)
    if not match:
        return None
    attempt = int(match.group(1))
    tail = (
        "-"
        + model_id.replace(".", "-")
        + (("-" + effort) if effort else "")
        + "-a"
        + str(attempt)
    )
    body = slice_id[len(BENCHMARK_SLICE_PREFIX) :]
    if not body.endswith(tail):
        return None
    task_id = body[: -len(tail)]
    if not task_id:
        return None
    return task_id, attempt


def apply_benchmark_holdout_verdict(
    db_path: Path,
    *,
    holdout_passed: bool,
    run_id: int | None = None,
    slice_id: str | None = None,
) -> bool:
    """After hidden-holdout grading, align runs.holdout_passed with the benchmark verdict."""
    path = Path(db_path)
    resolved_id = run_id
    if resolved_id is None and slice_id:
        resolved_id = run_ledger.find_run_id_by_slice_id(path, slice_id)
    if resolved_id is None:
        return False
    return run_ledger.set_run_holdout_passed(path, resolved_id, holdout_passed)


def sync_benchmark_holdouts_from_results(db_path: Path) -> int:
    """Backfill runs.holdout_passed from benchmark_results for matched workflow-benchmark rows."""
    path = Path(db_path)
    changed = 0
    prefix_like = BENCHMARK_SLICE_PREFIX + "%"
    with closing(run_ledger.connect(path)) as conn:
        run_rows = conn.execute(
            "SELECT id, slice_id, model_id, effort, holdout_passed, guidance_arm FROM runs"
            " WHERE slice_id LIKE ?",
            (prefix_like,),
        ).fetchall()
        for row in run_rows:
            parsed = parse_benchmark_run_slice(
                str(row["slice_id"]),
                model_id=str(row["model_id"]),
                effort=str(row["effort"] or ""),
            )
            if parsed is None:
                continue
            task_id, attempt = parsed
            run_arm = str(row["guidance_arm"] or "off")
            br = conn.execute(
                "SELECT passed FROM benchmark_results"
                " WHERE model_id = ? AND effort = ? AND task_id = ? AND attempt = ? AND guidance_arm = ?",
                (row["model_id"], row["effort"] or "", task_id, attempt, run_arm),
            ).fetchone()
            if br is None:
                continue
            want = int(br["passed"])
            if int(row["holdout_passed"]) == want:
                continue
            cur = conn.execute(
                "UPDATE runs SET holdout_passed = ? WHERE id = ?",
                (want, row["id"]),
            )
            if cur.rowcount:
                changed += 1
        conn.commit()
    return changed


def load_policy_from_registry_path(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return load_benchmark_policy(data if isinstance(data, dict) else {})


__all__ = [
    "BENCHMARK_SLICE_PREFIX",
    "DEFAULT_INCLUDED",
    "DEFAULT_RESULTS",
    "PAID_COST_CAP_USD",
    "BenchmarkRun",
    "WorkflowBenchmarkPlanner",
    "apply_benchmark_holdout_verdict",
    "benchmark_run_slice_id",
    "cooldown_blocks_rerun",
    "effort_for_model",
    "format_results_table",
    "included_models",
    "model_is_paid",
    "parse_benchmark_run_slice",
    "plan_lines",
    "real_run_override_active",
    "sync_benchmark_holdouts_from_results",
    "validate_tasks_table",
    "BUILDER_TEST_CMD",
    "ACCEPTANCE_PERMISSION_MODE",
]