"""Staged effort sweep planner for acceptance."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


GROK5_MODEL = "grok-5-beta"
GROK47_MODEL = "grok-4.7"
COMPOSER_MODEL = "composer-2.5"

EFFORT_ORDER = ("low", "medium", "high", "max")
MODEL_PREFERENCE = (COMPOSER_MODEL, GROK47_MODEL, GROK5_MODEL)

ACCEPTANCE_PERMISSION_MODE = "bypassPermissions"
BUILDER_TEST_CMD = "true"


def default_model_efforts(*, replace_grok5_with: str | None = None) -> dict[str, list[str] | None]:
    """Model -> supported efforts, or None for models without effort flags."""
    if replace_grok5_with == GROK47_MODEL:
        return {
            GROK47_MODEL: ["low", "medium", "high"],
            COMPOSER_MODEL: None,
        }
    g5 = replace_grok5_with or GROK5_MODEL
    efforts: dict[str, list[str] | None] = {
        g5: ["low", "medium", "high", "max"],
        GROK47_MODEL: ["low", "medium", "high"],
        COMPOSER_MODEL: None,
    }
    if replace_grok5_with and replace_grok5_with != GROK5_MODEL:
        efforts.pop(GROK5_MODEL, None)
    return efforts


def planned_arms(models: dict[str, list[str] | None] | None = None) -> list[tuple[str, str]]:
    models = models or default_model_efforts()
    arms: list[tuple[str, str]] = []
    for model, efforts in models.items():
        if efforts is None:
            arms.append((model, ""))
        else:
            for effort in efforts:
                arms.append((model, effort))
    return arms


def run_stage_label(run: "PlannedRun") -> str:
    if not run.effort:
        return "stage 1 (composer, no effort ladder)"
    if run.effort == "high":
        return "stage 1 high"
    if run.effort == "max":
        return "max after high failure"
    if run.effort == "medium":
        return "step-down medium"
    if run.effort == "low":
        return "step-down low"
    return "effort " + run.effort


@dataclass
class PlannedRun:
    task_id: str
    model: str
    effort: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.task_id, self.model, self.effort or "")


@dataclass
class RunOutcome:
    task_id: str
    model: str
    effort: str
    passed: bool
    lane: str = ""
    scope_creep_files: list[str] = field(default_factory=list)
    builder_sec: float | None = None
    usage_delta: float | None = None
    review_rounds: int | str = 0
    tokens: dict[str, Any] = field(default_factory=dict)
    build_ok: bool = True

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.task_id, self.model, self.effort or "")


class StagedSweepPlanner:
    """Queue staged replay runs: high-first, step down on pass, max only after high fail (grok-5)."""

    def __init__(
        self,
        task_ids: list[str],
        models: dict[str, list[str] | None] | None = None,
    ) -> None:
        self.task_ids = list(task_ids)
        self.models = models or default_model_efforts()
        self._results: dict[tuple[str, str, str], bool] = {}
        self._pending: list[PlannedRun] = []
        self._done: set[tuple[str, str, str]] = set()
        self._seed_initial()

    def _seed_initial(self) -> None:
        for tid in self.task_ids:
            for model, efforts in self.models.items():
                if efforts is None:
                    self._enqueue(PlannedRun(tid, model, ""))
                elif "high" in efforts:
                    self._enqueue(PlannedRun(tid, model, "high"))

    def _enqueue(self, run: PlannedRun) -> None:
        if run.key in self._done or run.key in {r.key for r in self._pending}:
            return
        self._pending.append(run)

    def pending(self) -> list[PlannedRun]:
        return list(self._pending)

    def mark_complete(self, run: PlannedRun, passed: bool) -> list[PlannedRun]:
        self._done.add(run.key)
        self._results[run.key] = passed
        if run in self._pending:
            self._pending.remove(run)
        followups: list[PlannedRun] = []
        for extra in self._followups(run, passed):
            self._enqueue(extra)
            followups.append(extra)
        return followups

    def _followups(self, run: PlannedRun, passed: bool) -> list[PlannedRun]:
        efforts = self.models.get(run.model)
        if efforts is None:
            return []
        out: list[PlannedRun] = []
        if run.effort == "high":
            if passed and "medium" in efforts:
                out.append(PlannedRun(run.task_id, run.model, "medium"))
            elif (
                not passed
                and run.model == GROK5_MODEL
                and "max" in efforts
            ):
                out.append(PlannedRun(run.task_id, run.model, "max"))
        elif run.effort == "medium" and passed and "low" in efforts:
            out.append(PlannedRun(run.task_id, run.model, "low"))
        return out

    def simulate_all(self, outcomes: dict[tuple[str, str, str], bool]) -> list[PlannedRun]:
        """Drain the queue using predetermined pass/fail (dry-run proof). Returns execution order."""
        order: list[PlannedRun] = []
        while self._pending:
            run = self._pending.pop(0)
            passed = outcomes.get(run.key, False)
            order.append(run)
            self._done.add(run.key)
            self._results[run.key] = passed
            for extra in self._followups(run, passed):
                self._enqueue(extra)
        return order

    @property
    def results(self) -> dict[tuple[str, str, str], bool]:
        return dict(self._results)


def effort_rank(effort: str) -> int:
    if not effort:
        return 0
    try:
        return EFFORT_ORDER.index(effort) + 1
    except ValueError:
        return 99


def model_rank(model: str) -> int:
    try:
        return MODEL_PREFERENCE.index(model)
    except ValueError:
        return len(MODEL_PREFERENCE)


def replay_test_verdict(*, score_ok: bool) -> bool:
    """Pass/fail comes from harness scoring after overlay; not from the factory runner exit code."""
    return score_ok


def _outcome_index(outcomes: list[RunOutcome]) -> dict[tuple[str, str, str], RunOutcome]:
    return {o.key: o for o in outcomes}


def _arm_stats(
    lane_tasks: list[str],
    model: str,
    effort: str,
    outcomes: list[RunOutcome],
    sweep_results: dict[tuple[str, str, str], bool],
) -> dict[str, Any]:
    idx = _outcome_index(outcomes)
    passed_tasks = 0
    creep = 0
    usage_vals: list[float] = []
    time_vals: list[float] = []
    for tid in lane_tasks:
        key = (tid, model, effort or "")
        if sweep_results.get(key, False):
            passed_tasks += 1
        o = idx.get(key)
        if o is not None:
            creep += len(o.scope_creep_files)
            if o.usage_delta is not None:
                usage_vals.append(float(o.usage_delta))
            if o.builder_sec is not None:
                time_vals.append(float(o.builder_sec))
    total = len(lane_tasks)
    return {
        "model": model,
        "effort": effort or "(none)",
        "tasks_passed": passed_tasks,
        "tasks_total": total,
        "scope_creep_files": creep,
        "usage_delta_sum": sum(usage_vals) if usage_vals else None,
        "builder_sec_sum": sum(time_vals) if time_vals else None,
    }


def recommend_per_lane(
    outcomes: list[RunOutcome],
    *,
    lanes: list[str],
    lane_tasks: dict[str, list[str]],
    models: dict[str, list[str] | None],
    sweep_results: dict[tuple[str, str, str], bool] | None = None,
) -> dict[str, dict[str, Any]]:
    """Cheapest arm that reaches the best pass+quality bar in each lane."""
    sweep_results = sweep_results or {o.key: o.passed for o in outcomes}
    arms = planned_arms(models)
    rec: dict[str, dict[str, Any]] = {}

    def cost_key(row: dict[str, Any]) -> tuple:
        eff = row.get("effort") or ""
        if eff == "(none)":
            eff = ""
        return (
            effort_rank(str(eff)),
            model_rank(str(row.get("model") or "")),
            row.get("usage_delta_sum") if row.get("usage_delta_sum") is not None else 9999.0,
            row.get("builder_sec_sum") if row.get("builder_sec_sum") is not None else 9999.0,
        )

    for lane in lanes:
        tasks = lane_tasks.get(lane, [])
        if not tasks:
            rec[lane] = {"model": None, "effort": None, "note": "no tasks in lane"}
            continue
        table = [_arm_stats(tasks, model, effort, outcomes, sweep_results) for model, effort in arms]
        total = len(tasks)
        full_pass = [r for r in table if r["tasks_passed"] == total and total > 0]
        if not full_pass:
            rec[lane] = {
                "model": None,
                "effort": None,
                "note": "no passing replay arm",
                "arm_table": table,
            }
            continue
        top_pass = max(r["tasks_passed"] for r in table)
        at_top = [r for r in full_pass if r["tasks_passed"] == top_pass]
        min_creep = min(r["scope_creep_files"] for r in at_top)
        at_quality = [r for r in at_top if r["scope_creep_files"] == min_creep]
        ranked = sorted(at_quality, key=cost_key)
        winner = ranked[0]
        runners_up = ranked[1:4]
        rec[lane] = {
            "model": winner["model"],
            "effort": winner["effort"],
            "tasks_passed": winner["tasks_passed"],
            "tasks_total": winner["tasks_total"],
            "scope_creep_files": winner["scope_creep_files"],
            "usage_delta_sum": winner["usage_delta_sum"],
            "builder_sec_sum": winner["builder_sec_sum"],
            "status": "pending-acceptance",
            "arm_table": table,
            "runners_up": runners_up,
        }
    return rec