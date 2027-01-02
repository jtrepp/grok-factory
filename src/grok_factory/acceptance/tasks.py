"""Known-good replay tasks for Grok 5 acceptance and workflow benchmark."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AcceptanceTask:
    id: str
    repo: Path
    base_commit: str
    merge_commit: str
    lane: str
    size: str
    brief_name: str
    score_commands: tuple[str, ...]
    """Commands run after overlaying merge scoring tests (fair check against shipped tests)."""
    task_type: str = ""
    """Workflow benchmark grouping (build-infra, docs, ui, …). Defaults to lane when empty."""
    typecheck_cmd: str = ""
    """Optional project typecheck; skipped when empty."""

    @property
    def benchmark_type(self) -> str:
        return self.task_type or self.lane

    def brief_path_for(self, factory_root: Path) -> Path:
        return factory_root / "acceptance" / "grok5" / self.brief_name


def _task(
    id: str,
    repo: str,
    base: str,
    merge: str,
    lane: str,
    brief: str,
    *score_commands: str,
    size: str = "M",
    task_type: str = "",
    typecheck_cmd: str = "",
) -> AcceptanceTask:
    return AcceptanceTask(
        id=id,
        repo=Path(repo),
        base_commit=base,
        merge_commit=merge,
        lane=lane,
        size=size,
        brief_name=brief,
        score_commands=tuple(score_commands),
        task_type=task_type or lane,
        typecheck_cmd=typecheck_cmd,
    )


HOME = "/Users/jtrepp/grok_development"
RF = "/Users/jtrepp/public-staging/rf-calculators"
VENV_PY = HOME + "/home-lab/.venv/bin/python"
RUFF_BIN = HOME + "/home-lab/.venv/bin/ruff"

ACCEPTANCE_TASKS: tuple[AcceptanceTask, ...] = (
    _task(
        "rf8",
        RF,
        "ab758ea4efe633cd05a7c2d2d0751e94ce74250c",
        "198b3b2d6e40b9ac4c296d2d3a66c84a198e1bca",
        "ui",
        "rf8-cleanup.md",
        "node tests/run-tests.mjs",
        task_type="ui",
    ),
    _task(
        "gd1700",
        HOME,
        "6b86a2f377e9da53c9b89a4fdb580c9b92cbcda9",
        "4c4549dbb6a86a92e7c3f84b48862797809c5d87",
        "build-infra",
        "gd1700-rerun-guard.md",
        VENV_PY + " -m pytest -q -p no:cacheprovider scripts/tests/test_merge_gate_rerun_guard.py",
    ),
    _task(
        "gd1699",
        HOME,
        "bba8b5933899e66eb65eeb8d41d778fa6e585c36",
        "6b86a2f377e9da53c9b89a4fdb580c9b92cbcda9",
        "build-infra",
        "gd1699-merge-gate-i1.md",
        VENV_PY + " -m pytest -q -p no:cacheprovider scripts/tests/test_merge_gate_missing_origin_ci.py",
        VENV_PY + " -m pytest -q -p no:cacheprovider home-lab/scripts/tests/test_invariant_check.py",
    ),
    _task(
        "gd1696",
        HOME,
        "a4d2d998cde93158f8733289a530f053ac46f377",
        "bbdfa799faa2702763d7a2ef6b8a576400dfbe76",
        "build-infra",
        "gd1696-usage-meter.md",
        VENV_PY + " -m pytest -q -p no:cacheprovider home-lab/scripts/tests/test_usage_cli_meter.py",
        VENV_PY + " -m pytest -q -p no:cacheprovider home-lab/scripts/tests/test_usage_pacer.py",
    ),
    _task(
        "gd1698",
        HOME,
        "8e4b8ecb5c72b4856ecab0e90d1c5f2cc2693793",
        "bba8b5933899e66eb65eeb8d41d778fa6e585c36",
        "build-infra",
        "gd1698-invariant-ledger.md",
        VENV_PY + " -m pytest -q -p no:cacheprovider home-lab/scripts/tests/test_invariant_check.py",
    ),
    _task(
        "gd1678",
        HOME,
        "4c4549dbb6a86a92e7c3f84b48862797809c5d87",
        "7b7426802c75d1cbbd7d5c720d8f73b3c0def66c",
        "docs",
        "gd1678-weekly-docs.md",
        VENV_PY + " -m pytest -q -p no:cacheprovider scripts/tests/test_surprise_reset_origin_ci.py",
        "python3 scripts/mini_runbook_check.py",
        task_type="docs",
    ),
)

_EXTRA_BENCHMARK_TASKS: tuple[AcceptanceTask, ...] = (
    _task(
        "gd1694",
        HOME,
        "9df00ec3375dd66661bf9d2726be9532e22fe134",
        "1087771697a58cd6bcb48fb76f4dc1e2c6146699",
        "build-infra",
        "gd1694-handoff-bk-branch.md",
        VENV_PY + " -m pytest -q -p no:cacheprovider "
        "scripts/tests/test_handoff_conflict_check_buildkite_branch_origin_ci.py",
    ),
    _task(
        "gd1693",
        HOME,
        "d57483310b84202d7a4bf6d3cdc7ee380e5fa4f7",
        "9df00ec3375dd66661bf9d2726be9532e22fe134",
        "build-infra",
        "gd1693-ci-changed-files.md",
        VENV_PY + " -m pytest -q -p no:cacheprovider "
        "scripts/tests/test_ci_pipeline_changed_files_origin_ci.py",
    ),
)

_GD_ACCEPTANCE = tuple(t for t in ACCEPTANCE_TASKS if t.repo == Path(HOME))

BENCHMARK_TASKS: tuple[AcceptanceTask, ...] = _GD_ACCEPTANCE + _EXTRA_BENCHMARK_TASKS


def task_by_id(task_id: str) -> AcceptanceTask | None:
    seen: set[str] = set()
    for t in ACCEPTANCE_TASKS + BENCHMARK_TASKS:
        if t.id in seen:
            continue
        seen.add(t.id)
        if t.id == task_id:
            return t
    return None