"""Known-good replay tasks for Grok 5 acceptance."""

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
    )


HOME = "/Users/jtrepp/grok_development"
RF = "/Users/jtrepp/public-staging/rf-calculators"
VENV_PY = HOME + "/home-lab/.venv/bin/python"

ACCEPTANCE_TASKS: tuple[AcceptanceTask, ...] = (
    _task(
        "rf8",
        RF,
        "ab758ea4efe633cd05a7c2d2d0751e94ce74250c",
        "198b3b2d6e40b9ac4c296d2d3a66c84a198e1bca",
        "ui",
        "rf8-cleanup.md",
        "node tests/run-tests.mjs",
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
    ),
)


def task_by_id(task_id: str) -> AcceptanceTask | None:
    for t in ACCEPTANCE_TASKS:
        if t.id == task_id:
            return t
    return None