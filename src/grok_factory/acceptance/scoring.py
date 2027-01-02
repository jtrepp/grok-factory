"""Scoring test overlay and scope-creep detection for acceptance replays."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

from grok_factory.acceptance.tasks import RUFF_BIN, AcceptanceTask


def acceptance_task_scoring_prereqs(task: AcceptanceTask) -> str | None:
    """Return a skip reason when the task repo or score tools are unavailable."""
    if not task.repo.is_dir():
        return "task repo not present"
    for cmd in task.score_commands:
        argv = shlex.split(cmd)
        if not argv:
            continue
        exe = argv[0]
        if "/" in exe or exe.startswith("."):
            if not Path(exe).is_file():
                return f"score interpreter missing: {exe}"
        elif shutil.which(exe) is None:
            return f"score tool not on PATH: {exe}"
    return None


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    if not repo.is_dir():
        return subprocess.CompletedProcess(
            args=["git", *args],
            returncode=1,
            stdout="",
            stderr=f"repo not present: {repo}",
        )
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        timeout=300,
    )


def is_test_overlay_path(path: str) -> bool:
    """Only test paths may be overlaid from merge; production scripts stay on the worktree build."""
    norm = path.replace("\\", "/").lstrip("./")
    if norm.startswith("tests/") or "/tests/" in "/" + norm:
        return True
    name = norm.rsplit("/", 1)[-1]
    return name.startswith("test_") and (name.endswith(".py") or name.endswith(".mjs"))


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
        if not is_test_overlay_path(path):
            continue
        if path in hints:
            picked.add(path)
            continue
        if any(h in path or path.endswith(h.split("/")[-1]) for h in hints):
            picked.add(path)
    for h in hints:
        if not is_test_overlay_path(h):
            continue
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
        argv = shlex.split(cmd)
        if not _score_targets_exist(argv, cwd):
            return False, combined + f"score target missing for: {cmd}\n"
        try:
            proc = subprocess.run(
                argv,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=3600,
                env=clean_env if clean_env else None,
            )
        except (FileNotFoundError, OSError) as exc:
            return False, combined + f"score command failed to start: {exc}\n"
        combined += proc.stdout + proc.stderr
        if proc.returncode != 0:
            return False, combined
        if _pytest_collected_zero(combined):
            return False, combined + "pytest collected zero tests\n"
    return True, combined


def _score_targets_exist(argv: list[str], cwd: Path) -> bool:
    """Require explicit pytest/npm test paths to exist before running."""
    for token in argv:
        if token.startswith("-"):
            continue
        if "/" in token or token.endswith(".py") or token.endswith(".mjs"):
            path = token.split(":", 1)[0]
            if not (cwd / path).exists():
                return False
    return True


def _pytest_collected_zero(output: str) -> bool:
    return "no tests ran" in output.lower() or "collected 0 items" in output.lower()


_PACER_UNIFIED = re.compile(r"unified:\s*(GO|NO-GO)\b", re.IGNORECASE)


def parse_pacer_unified_go(text: str) -> bool | None:
    """Parse usage_pacer decide human output; None when the unified line is absent."""
    for line in text.splitlines():
        m = _PACER_UNIFIED.search(line)
        if m:
            return m.group(1).upper() == "GO"
    return None


def parse_session_id_from_run_log(log: dict[str, Any]) -> str | None:
    """Extract session_id from grok_factory external run JSON (headless grok output)."""
    if not isinstance(log, dict):
        return None
    raw = log.get("session_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    for stage in log.get("stages") or []:
        if not isinstance(stage, dict) or stage.get("stage") != "build":
            continue
        blob = (stage.get("output") or "") + (stage.get("stdout") or "")
        sid = _session_id_from_text(blob)
        if sid:
            return sid
    for key in ("stdout", "output"):
        sid = _session_id_from_text(str(log.get(key) or ""))
        if sid:
            return sid
    return None


def _session_id_from_text(text: str) -> str | None:
    text = text.strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        m = re.search(r'"session_id"\s*:\s*"([^"]+)"', text)
        return m.group(1) if m else None
    if isinstance(data, dict):
        sid = data.get("session_id")
        if isinstance(sid, str) and sid.strip():
            return sid.strip()
    return None


def scope_creep_files(task: AcceptanceTask, worktree: Path) -> list[str]:
    """Paths changed vs base that were not part of the known-good merge diff."""
    proc = _git(worktree, "diff", "--name-only", task.base_commit, "HEAD")
    if proc.returncode != 0:
        return []
    actual = {ln.strip() for ln in proc.stdout.splitlines() if ln.strip()}
    merge_set = set(merge_changed_paths(task))
    return sorted(actual - merge_set)


def changed_paths_vs_base(worktree: Path, base_commit: str) -> list[str]:
    proc = _git(worktree, "diff", "--name-only", base_commit, "HEAD")
    if proc.returncode != 0:
        return []
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]


def changed_python_production_paths(worktree: Path, base_commit: str) -> list[str]:
    out: list[str] = []
    for path in changed_paths_vs_base(worktree, base_commit):
        if not path.endswith(".py"):
            continue
        if is_test_overlay_path(path):
            continue
        out.append(path)
    return out


def run_ruff_f821(paths: list[str], cwd: Path, ruff_bin: str = RUFF_BIN) -> tuple[bool, str]:
    if not paths:
        return True, ""
    if not Path(ruff_bin).is_file():
        return False, "ruff not found at " + ruff_bin + "\n"
    try:
        proc = subprocess.run(
            [ruff_bin, "check", "--select", "F821", *paths],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=600,
        )
    except (FileNotFoundError, OSError) as exc:
        return False, "ruff failed to start: " + str(exc) + "\n"
    combined = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0, combined


def run_typecheck(cmd: str, cwd: Path) -> tuple[bool, str]:
    if not cmd.strip():
        return True, ""
    argv = shlex.split(cmd)
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=3600,
        )
    except (FileNotFoundError, OSError) as exc:
        return False, "typecheck failed to start: " + str(exc) + "\n"
    combined = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0, combined


def production_paths_in_merge(task: AcceptanceTask) -> list[str]:
    return [
        p
        for p in merge_changed_paths(task)
        if p.endswith(".py") and not is_test_overlay_path(p)
    ]


def grade_task_deterministic(
    task: AcceptanceTask,
    worktree: Path,
    *,
    base_commit: str | None = None,
    overlay_paths: list[str] | None = None,
    lint_from_merge_diff: bool = False,
) -> tuple[bool, str]:
    """Hidden tests (optional overlay) + ruff F821 on changed production Python + optional typecheck."""
    base = base_commit or task.base_commit
    combined = ""
    if overlay_paths:
        err = checkout_paths_from_merge(worktree, task.repo, task.merge_commit, overlay_paths)
        if err:
            return False, err + "\n"
    score_ok, score_out = run_score_commands(task.score_commands, worktree)
    combined += score_out
    if not score_ok:
        return False, combined
    if lint_from_merge_diff:
        py_paths = production_paths_in_merge(task)
    else:
        py_paths = changed_python_production_paths(worktree, base)
        if not py_paths:
            py_paths = production_paths_in_merge(task)
    py_paths = [p for p in py_paths if (worktree / p).is_file()]
    lint_ok, lint_out = run_ruff_f821(py_paths, worktree)
    combined += lint_out
    if not lint_ok:
        return False, combined
    tc_ok, tc_out = run_typecheck(task.typecheck_cmd, worktree)
    combined += tc_out
    return tc_ok, combined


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
        merge_ok, _ = grade_task_deterministic(
            task,
            merge_wt,
            base_commit=task.merge_commit,
            overlay_paths=overlay or None,
            lint_from_merge_diff=True,
        )
        base_ok, _ = grade_task_deterministic(
            task,
            base_wt,
            base_commit=task.base_commit,
            overlay_paths=overlay or None,
            lint_from_merge_diff=True,
        )
        report["merge_pass"] = merge_ok
        report["base_pass_after_overlay"] = base_ok
    finally:
        for wt in (merge_wt, base_wt):
            if wt.exists():
                _git(task.repo, "worktree", "remove", "--force", str(wt))
    return report


def _usage_fields_from_blob(blob: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    snake = (
        ("input_tokens", "inputTokens"),
        ("output_tokens", "outputTokens"),
        ("reasoning_tokens", "reasoningTokens"),
        ("total_tokens", "totalTokens"),
    )
    for sk, ck in snake:
        if sk in blob and blob[sk] is not None:
            out[sk] = blob[sk]
        elif ck in blob and blob[ck] is not None:
            out[sk] = blob[ck]
    return out


def parse_usage_json(session_dir: Path) -> dict[str, Any]:
    usage_file = session_dir / "usage.json"
    if not usage_file.is_file():
        return {}
    try:
        data = json.loads(usage_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    session_blob = data.get("session")
    if isinstance(session_blob, dict):
        out = _usage_fields_from_blob(session_blob)
        if out:
            return out
    return _usage_fields_from_blob(data)


CREDIT_SPEND_LOG = Path.home() / ".grok" / "usage" / "credit-spend.jsonl"


def credit_spend_usd_for_session(
    session_id: str,
    log_path: Path | None = None,
) -> tuple[float | None, str]:
    """Return (cost_usd, source) from credit-spend.jsonl when a row matches session_id."""
    if not session_id:
        return None, "none"
    path = log_path or CREDIT_SPEND_LOG
    if not path.is_file():
        return None, "none"
    best_ts = ""
    best_cost: float | None = None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None, "none"
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if str(row.get("session_id") or "") != session_id:
            continue
        ts = str(row.get("ts") or "")
        cost = row.get("cost_usd")
        if isinstance(cost, (int, float)) and ts >= best_ts:
            best_ts = ts
            best_cost = float(cost)
    if best_cost is not None:
        return best_cost, "credit-spend.jsonl"
    return None, "none"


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
        if not meta.is_file():
            continue
        try:
            text = meta.read_text(encoding="utf-8")
        except OSError:
            continue
        if model not in text and not meta_re.search(text):
            continue
        if cwd_s not in text and "workspacePaths" in text:
            try:
                paths = json.loads(text).get("workspacePaths") or []
                if cwd_s not in [str(Path(p).resolve()) for p in paths]:
                    continue
            except (ValueError, TypeError, OSError):
                continue
        elif cwd_s not in text:
            continue
        try:
            mtime = child.stat().st_mtime
        except OSError:
            continue
        if best is None or mtime > best[0]:
            best = (mtime, child.name)
    return best[1] if best else None