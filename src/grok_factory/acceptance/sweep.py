"""Staged effort sweep planner for acceptance."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


GROK5_MODEL = "grok-5-beta"
GROK47_MODEL = "grok-4.7"
COMPOSER_MODEL = "composer-2.5"

EFFORT_ORDER = ("low", "medium", "high", "max")
MODEL_PREFERENCE = (COMPOSER_MODEL, GROK47_MODEL, GROK5_MODEL)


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


def recommend_per_lane(
    outcomes: list[RunOutcome],
    *,
    lanes: list[str],
) -> dict[str, dict[str, Any]]:
    """Pick cheapest passing model/effort per lane; tie-break usage then builder time."""
    rec: dict[str, dict[str, Any]] = {}
    for lane in lanes:
        passed = [o for o in outcomes if o.lane == lane and o.passed]
        if not passed:
            rec[lane] = {"model": None, "effort": None, "note": "no passing replay arm"}
            continue

        def sort_key(o: RunOutcome) -> tuple:
            return (
                effort_rank(o.effort),
                model_rank(o.model),
                o.usage_delta if o.usage_delta is not None else 9999.0,
                o.builder_sec if o.builder_sec is not None else 9999.0,
            )

        best = min(passed, key=sort_key)
        rec[lane] = {
            "model": best.model,
            "effort": best.effort or "(none)",
            "task_id": best.task_id,
            "usage_delta": best.usage_delta,
            "builder_sec": best.builder_sec,
            "status": "pending-acceptance",
        }
    return rec