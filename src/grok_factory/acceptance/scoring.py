"""Scoring test overlay and scope-creep detection for acceptance replays."""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

from grok_factory.acceptance.tasks import AcceptanceTask


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        timeout=300,
    )


def paths_from_score_commands(commands: tuple[str, ...]) -> list[str]:
    """Extract file paths referenced by pytest/npm score commands."""
    paths: list[str] = []
    for cmd in commands:
        for token in shlex.split(cmd):
            if "/" in token and not token.startswith("-"):
                p = token.split(":", 1)[0]
                if p.endswith(".py") or p.endswith(".mjs") or "test" in p:
                    paths.append(p)
    return paths


def merge_changed_paths(task: AcceptanceTask) -> list[str]:
    proc = _git(task.repo, "diff", "--name-only", task.base_commit, task.merge_commit)
    if proc.returncode != 0:
        return []
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]


def overlay_paths_for_scoring(task: AcceptanceTask) -> list[str]:
    """Files from the merge commit needed to run shipped scoring tests fairly.

    We prefer paths touched in the merge that match scoring commands or look like
    tests/fixtures, so the model's own new tests in the worktree are not used for
  pass/fail when they differ from the known-good merge.
    """
    hints = set(paths_from_score_commands(task.score_commands))
    changed = merge_changed_paths(task)
    picked: set[str] = set()
    for path in changed:
        if path in hints:
            picked.add(path)
            continue
        if "test" in path.lower() or path.endswith(".mjs"):
            if any(h in path or path.endswith(h.split("/")[-1]) for h in hints):
                picked.add(path)
            elif path.startswith("scripts/tests/") or path.startswith("home-lab/scripts/tests/"):
                picked.add(path)
    for h in hints:
        if (task.repo / h).exists() or any(p.endswith(h) for p in changed):
            picked.add(h)
    return sorted(picked)


def checkout_paths_from_merge(worktree: Path, source_repo: Path, merge_commit: str, paths: list[str]) -> str | None:
    if not paths:
        return None
    proc = _git(worktree, "checkout", merge_commit, "--", *paths)
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout or "git checkout failed").strip()
    return None


def run_score_commands(commands: tuple[str, ...], cwd: Path, env: dict[str, str] | None = None) -> tuple[bool, str]:
    clean_env = dict(env or {})
    for key in list(clean_env):
        if key.startswith("GROK_"):
            clean_env.pop(key, None)
    combined = ""
    for cmd in commands:
        proc = subprocess.run(
            shlex.split(cmd),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=3600,
            env=clean_env if clean_env else None,
        )
        combined += proc.stdout + proc.stderr
        if proc.returncode != 0:
            return False, combined
    return True, combined


def scope_creep_files(task: AcceptanceTask, worktree: Path) -> list[str]:
    """Paths changed vs base that were not part of the known-good merge diff."""
    proc = _git(worktree, "diff", "--name-only", task.base_commit, "HEAD")
    if proc.returncode != 0:
        return []
    actual = {ln.strip() for ln in proc.stdout.splitlines() if ln.strip()}
    merge_set = set(merge_changed_paths(task))
    return sorted(actual - merge_set)


def verify_scoring_in_worktree(task: AcceptanceTask, worktrees_parent: Path) -> dict[str, Any]:
    overlay = overlay_paths_for_scoring(task)
    report: dict[str, Any] = {
        "task_id": task.id,
        "overlay_count": len(overlay),
        "merge_pass": None,
        "base_pass_after_overlay": None,
    }
    import uuid

    merge_wt = worktrees_parent / ("verify-merge-" + task.id + "-" + uuid.uuid4().hex[:6])
    base_wt = worktrees_parent / ("verify-base-" + task.id + "-" + uuid.uuid4().hex[:6])
    try:
        for wt, commit in ((merge_wt, task.merge_commit), (base_wt, task.base_commit)):
            wt.parent.mkdir(parents=True, exist_ok=True)
            proc = _git(task.repo, "worktree", "add", "--detach", str(wt), commit)
            if proc.returncode != 0:
                report["error"] = proc.stderr or proc.stdout
                return report
        if overlay:
            checkout_paths_from_merge(merge_wt, task.repo, task.merge_commit, overlay)
            checkout_paths_from_merge(base_wt, task.repo, task.merge_commit, overlay)
        merge_ok, _ = run_score_commands(task.score_commands, merge_wt)
        base_ok, _ = run_score_commands(task.score_commands, base_wt)
        report["merge_pass"] = merge_ok
        report["base_pass_after_overlay"] = base_ok
    finally:
        for wt in (merge_wt, base_wt):
            if wt.exists():
                _git(task.repo, "worktree", "remove", "--force", str(wt))
    return report


def parse_usage_json(session_dir: Path) -> dict[str, Any]:
    usage_file = session_dir / "usage.json"
    if not usage_file.is_file():
        return {}
    try:
        import json

        data = json.loads(usage_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("input_tokens", "output_tokens", "reasoning_tokens", "total_tokens"):
        if key in data:
            out[key] = data[key]
    return out


def find_newest_session(sessions_root: Path, *, cwd: Path, model: str) -> str | None:
    if not sessions_root.is_dir():
        return None
    best: tuple[float, str] | None = None
    cwd_s = str(cwd.resolve())
    meta_re = re.compile(r'"model"\s*:\s*"([^"]+)"')
    for child in sessions_root.iterdir():
        if not child.is_dir():
            continue
        meta = child / "meta.json"
        if meta.is_file():
            try:
                text = meta.read_text(encoding="utf-8")
            except OSError:
                continue
            if model not in text and not meta_re.search(text):
                continue
            if cwd_s not in text:
                continue
        try:
            mtime = child.stat().st_mtime
        except OSError:
            continue
        if best is None or mtime > best[0]:
            best = (mtime, child.name)
    return best[1] if best else None