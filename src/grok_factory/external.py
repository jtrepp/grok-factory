"""Run one build slice in an external git repository.

Headless Grok Build runs in the target repo; outcomes are recorded in the
factory checkout ledger (not the target repo). The factory never pushes or merges.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from grok_factory import ledger
from grok_factory import registry as model_registry
from grok_factory.paths import find_root

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

UNKNOWN_TESTS = "unknown"

VALID_PERMISSION_MODES = frozenset({"acceptEdits", "auto", "dontAsk", "bypassPermissions"})


def resolve_permission_mode(explicit: str = "") -> str:
    mode = (explicit or os.environ.get("GROK_FACTORY_PERMISSION_MODE", "")).strip()
    if not mode:
        return "acceptEdits"
    if mode not in VALID_PERMISSION_MODES:
        raise ValueError(
            "invalid permission mode " + mode + "; use one of: " + ", ".join(sorted(VALID_PERMISSION_MODES))
        )
    return mode


def grok_headless_permission_denied(stdout: str, stderr: str) -> bool:
    combined = ((stdout or "") + (stderr or "")).lower()
    return "permission required:" in combined and "headless run cannot ask for approval" in combined


def _run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None, timeout: int = 1800) -> dict[str, Any]:
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout)
        return {"cmd": cmd, "exit": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"cmd": cmd, "exit": 127, "stdout": "", "stderr": type(exc).__name__ + ": " + str(exc)}


RunCmd = Callable[[list[str], Path, dict[str, str] | None, int], dict[str, Any]]


def effort_passed_to_grok(grok_cmd: list[str]) -> str:
    try:
        idx = grok_cmd.index("--effort")
    except ValueError:
        return ""
    return grok_cmd[idx + 1] if idx + 1 < len(grok_cmd) else ""


def _pipe_text(chunk: str | bytes | None) -> str:
    if not chunk:
        return ""
    if isinstance(chunk, bytes):
        return chunk.decode(errors="replace")
    return chunk


def _terminate_subprocess(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            proc.kill()
        proc.wait(timeout=5)


def _run_cancellable(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = 1800,
    *,
    active: list[subprocess.Popen[str] | None],
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        active[0] = proc
        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        while True:
            remaining = deadline - time.monotonic()
            rc = proc.poll()
            if rc is not None:
                try:
                    out, err = proc.communicate(timeout=max(remaining, 0.01))
                except subprocess.TimeoutExpired:
                    out, err = "", ""
                stdout_parts.append(_pipe_text(out))
                stderr_parts.append(_pipe_text(err))
                return {
                    "cmd": cmd,
                    "exit": rc,
                    "stdout": "".join(stdout_parts),
                    "stderr": "".join(stderr_parts),
                }
            if remaining <= 0:
                _terminate_subprocess(proc)
                try:
                    out, err = proc.communicate(timeout=1)
                except subprocess.TimeoutExpired as exc:
                    out, err = exc.stdout, exc.stderr
                stdout_parts.append(_pipe_text(out))
                stderr_parts.append(_pipe_text(err))
                return {
                    "cmd": cmd,
                    "exit": 127,
                    "stdout": "".join(stdout_parts),
                    "stderr": "TimeoutExpired: command timed out",
                }
            try:
                proc.communicate(timeout=min(0.05, remaining))
            except subprocess.TimeoutExpired as exc:
                stdout_parts.append(_pipe_text(exc.stdout))
                stderr_parts.append(_pipe_text(exc.stderr))
    except OSError as exc:
        if proc is not None and proc.poll() is None:
            _terminate_subprocess(proc)
        return {"cmd": cmd, "exit": 127, "stdout": "", "stderr": type(exc).__name__ + ": " + str(exc)}
    finally:
        active[0] = None


class _ExternalSigtermGuard:
    """Kill the active child on SIGTERM, fail the ledger row, and exit the runner."""

    def __init__(self, session: ledger.RunSession, base_notes: str) -> None:
        self.session = session
        self.base_notes = base_notes
        self.aborted: list[str] = []
        self.finalized = False
        self._active: list[subprocess.Popen[str] | None] = [None]
        self._prev_sigterm = signal.SIG_DFL

    def install(self) -> None:
        self._prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, self._on_sigterm)

    def restore(self) -> None:
        signal.signal(signal.SIGTERM, self._prev_sigterm)

    def run(
        self,
        cmd: list[str],
        cwd: Path,
        env: dict[str, str] | None = None,
        timeout: int = 1800,
    ) -> dict[str, Any]:
        return _run_cancellable(cmd, cwd, env, timeout, active=self._active)

    def kill_child(self) -> None:
        proc = self._active[0]
        if proc is not None:
            _terminate_subprocess(proc)

    def fail_ledger(self, reason: str, **extra: Any) -> None:
        if self.finalized or self.session.run_id is None:
            return
        self.finalized = True
        ended = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        notes = self.base_notes + "; " + reason
        self.session.finish(
            status=ledger.RUN_STATUS_FAILED,
            holdout_passed=False,
            notes=notes,
            ended_at_utc=ended,
            recorded_at_utc=ended,
            duration_sec=float(extra.get("duration_sec", 0.0)),
            builder_sec=float(extra.get("builder_sec", 0.0)),
            usage_after_pct=extra.get("usage_after_pct"),
            tests_after=extra.get("tests_after", ""),
        )

    def exit_on_signal(self, reason: str) -> None:
        self.kill_child()
        self.fail_ledger(reason)
        self.restore()
        os._exit(128 + signal.SIGTERM)

    def _on_sigterm(self, signum: int, frame: Any) -> None:
        self.aborted.append("SIGTERM")
        self.exit_on_signal("SIGTERM")


def _tail(text: str, lines: int = 15) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def read_grok_usage(run_cmd: RunCmd | None = None) -> float | None:
    """Weekly meter usedPercent from ``grok usage --json``. None if unreadable."""
    runner = run_cmd or (lambda cmd, cwd, env, timeout: _run(cmd, cwd=cwd, env=env, timeout=timeout))
    res = runner(["grok", "usage", "--json"], Path.cwd(), None, 60)
    if res["exit"] != 0:
        return None
    text = (res["stdout"] or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    pct = data.get("usedPercent")
    if pct is None:
        return None
    try:
        return float(pct)
    except (TypeError, ValueError):
        return None


def parse_test_summary(output: str) -> str:
    """Compact test summary line or empty string."""
    for line in reversed(output.splitlines()):
        line = line.strip()
        if re.search(r"\d+\s+passed", line) or "failed" in line or "error" in line:
            return line
    return ""


def _python_for_repo(repo: Path) -> str:
    for py in (repo / ".venv" / "bin" / "python", repo / "venv" / "bin" / "python"):
        if py.is_file():
            return str(py)
    if pytest_importable(sys.executable):
        return sys.executable
    found = shutil.which("python3")
    if found and pytest_importable(found):
        return found
    return sys.executable


def pytest_importable(python: str) -> bool:
    probe = subprocess.run(
        [python, "-c", "import pytest"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return probe.returncode == 0


def _has_pytest_layout(repo: Path) -> bool:
    if (repo / "pytest.ini").is_file():
        return True
    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        try:
            if "pytest" in pyproject.read_text(encoding="utf-8"):
                return True
        except OSError:
            pass
    tests = repo / "tests"
    if tests.is_dir():
        for pattern in ("test_*.py", "*_test.py"):
            if any(tests.rglob(pattern)):
                return True
    return False


def detect_test_command(repo: Path) -> str | None:
    """Best-effort test command for the target repo."""
    repo = repo.resolve()
    node = shutil.which("node")
    mjs = repo / "tests" / "run-tests.mjs"
    if mjs.is_file() and node:
        return "node tests/run-tests.mjs"
    pkg = repo / "package.json"
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
            if isinstance(data.get("scripts"), dict) and data["scripts"].get("test"):
                return "npm test"
        except (OSError, ValueError):
            pass
    if _has_pytest_layout(repo):
        py = _python_for_repo(repo)
        if pytest_importable(py):
            return py + " -m pytest -q"
    return None


def can_run_test_command(test_cmd: str, cwd: Path) -> bool:
    parts = shlex.split(test_cmd)
    if not parts:
        return False
    exe = parts[0]
    if exe in ("python", "python3") or exe.endswith("/python") or Path(exe).name.startswith("python"):
        python = exe if Path(exe).is_file() or shutil.which(exe) else _python_for_repo(cwd)
        if "-m" in parts:
            idx = parts.index("-m")
            if idx + 1 < len(parts) and parts[idx + 1] == "pytest":
                return pytest_importable(python)
        return bool(shutil.which(exe) or Path(exe).is_file())
    if exe == "node":
        return shutil.which("node") is not None and Path(cwd / parts[1]).is_file() if len(parts) > 1 else False
    if exe == "npm":
        return shutil.which("npm") is not None
    return bool(shutil.which(exe) or Path(exe).is_file())


def run_test_command(test_cmd: str, cwd: Path, run_cmd: RunCmd | None = None) -> tuple[bool, int, str]:
    """Run tests. Returns (ran, exit_code, summary). summary is 'unknown' when not run."""
    if not can_run_test_command(test_cmd, cwd):
        return False, 0, UNKNOWN_TESTS
    parts = shlex.split(test_cmd)
    runner = run_cmd or (lambda cmd, cwd, env, timeout: _run(cmd, cwd=cwd, env=env, timeout=timeout))
    res = runner(parts, cwd, None, 3600)
    combined = (res["stdout"] or "") + (res["stderr"] or "")
    summary = parse_test_summary(combined) or UNKNOWN_TESTS
    return True, res["exit"], summary


def _git(repo: Path, *args: str) -> dict[str, Any]:
    return _run(["git", *args], cwd=repo, timeout=120)


def is_git_repository(repo: Path) -> bool:
    repo = repo.resolve()
    if (repo / ".git").exists():
        return True
    return _git(repo, "rev-parse", "--git-dir")["exit"] == 0


def working_tree_dirty(repo: Path) -> bool:
    status = _git(repo, "status", "--porcelain")
    return status["exit"] == 0 and bool(status["stdout"].strip())


def prepare_external_branch(repo: Path, branch: str) -> tuple[str | None, int]:
    """Create or checkout branch. Returns (error message, exit code) or (None, 0)."""
    repo = repo.resolve()
    if not is_git_repository(repo):
        return "not a git repository: " + str(repo), EXIT_USAGE

    head = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    current = head["stdout"].strip() if head["exit"] == 0 else ""

    exists = _git(repo, "show-ref", "--verify", "--quiet", "refs/heads/" + branch)
    if exists["exit"] == 0:
        if current == branch:
            if working_tree_dirty(repo):
                return (
                    "refusing to run: uncommitted changes on branch " + branch
                    + " in " + str(repo) + "; commit or stash before running",
                    EXIT_FAILED,
                )
            return None, EXIT_OK
        if working_tree_dirty(repo):
            return (
                "refusing to run: uncommitted changes in " + str(repo)
                + " on branch " + current + "; commit or stash before checking out " + branch,
                EXIT_FAILED,
            )
        co = _git(repo, "checkout", branch)
        if co["exit"] != 0:
            return "git checkout failed: " + _tail(co["stderr"] or co["stdout"]), EXIT_FAILED
        return None, EXIT_OK

    if working_tree_dirty(repo):
        return (
            "refusing to run: uncommitted changes in " + str(repo)
            + " on branch " + current + "; commit or stash before creating branch " + branch,
            EXIT_FAILED,
        )

    create = _git(repo, "checkout", "-b", branch)
    if create["exit"] != 0:
        return "git branch create failed: " + _tail(create["stderr"] or create["stdout"]), EXIT_FAILED
    return None, EXIT_OK


def model_supports_effort(data: dict[str, Any], model_id: str) -> bool:
    m = data["models"].get(model_id) or {}
    return model_registry.model_supports_effort(m)


def resolve_for_external(
    factory_root: Path,
    lane: str,
    size: str,
    allow_frontier: bool,
    effort_override: str,
) -> dict[str, Any]:
    data, _ = model_registry.load_valid_registry(root=factory_root)
    result = model_registry.resolve_route(lane, size, allow_frontier, False, data)
    effort = result.get("effort") or ""
    if effort_override:
        if not model_supports_effort(data, result["model"]):
            raise ValueError(
                "model " + result["model"] + " does not support --effort; omit --effort"
            )
        supported = list(data["models"][result["model"]].get("effort_levels") or [])
        if effort_override not in supported:
            raise ValueError(
                "--effort " + effort_override + " not supported by " + result["model"]
                + "; supported: " + ", ".join(supported)
            )
        effort = effort_override
    elif not model_supports_effort(data, result["model"]):
        effort = ""
    return {**result, "effort": effort, "supports_effort": model_supports_effort(data, result["model"])}


def build_grok_command(
    *,
    prompt: str,
    model: str,
    effort: str,
    cwd: Path,
    supports_effort: bool,
    deny: list[str] | None = None,
    permission_mode: str = "acceptEdits",
) -> list[str]:
    cmd = [
        "grok",
        "-p",
        prompt,
        "-m",
        model,
        "--cwd",
        str(cwd),
        "--permission-mode",
        permission_mode,
        "--output-format",
        "json",
    ]
    for pattern in deny or []:
        cmd.extend(["--deny", pattern])
    if supports_effort and effort:
        cmd.extend(["--effort", effort])
    return cmd


def _external_pacer(factory_root: Path) -> dict[str, Any]:
    from grok_factory import factory as factory_mod
    return factory_mod.pacer_status(factory_root)


def _pacer_message(pacer: dict[str, Any]) -> str:
    if not pacer.get("configured"):
        return pacer.get("detail") or "no pacer configured; proceeding"
    if not pacer.get("read"):
        return pacer.get("detail") or "meter unread"
    go = "GO" if pacer.get("go") else "NO-GO"
    suffix = ""
    if pacer.get("pct_used") is not None:
        suffix = "  meter " + str(pacer["pct_used"]) + "%"
    return go + suffix


def _record_refused_external(
    ledger_path: Path,
    *,
    spec_name: str,
    slice_id: str,
    repo: str,
    lane: str,
    size: str,
    route: dict[str, Any],
    notes: str,
    started_at: str,
    ended_at: str,
) -> dict[str, Any]:
    try:
        run_id = ledger.record_refused(
            ledger_path,
            model_id=route["model"],
            spec_name=spec_name,
            slice_id=slice_id,
            repo=repo,
            lane=lane,
            size=size,
            effort=route.get("effort") or "",
            notes=notes,
            started_at_utc=started_at,
            ended_at_utc=ended_at,
            recorded_at_utc=ended_at,
            estimated_cost_usd=float(route.get("cost_per_slice_usd_est", 0.0)),
        )
        return {"recorded": True, "id": run_id, "db": str(ledger_path), "status": ledger.RUN_STATUS_REFUSED}
    except (OSError, ValueError, sqlite3.Error) as exc:
        err_type = "sqlite3.Error" if isinstance(exc, sqlite3.Error) else type(exc).__name__
        return {"recorded": False, "error": err_type + ": " + str(exc), "db": str(ledger_path)}


def run_external_repo(
    *,
    repo: Path,
    branch: str,
    lane: str,
    size: str,
    brief: Path,
    slice_id: str = "",
    test_cmd: str | None = None,
    dry_run: bool = False,
    allow_frontier: bool = False,
    effort_override: str = "",
    factory_root: Path | None = None,
    db: Path | None = None,
    spec_name: str = "",
    permission_mode: str = "",
) -> tuple[dict[str, Any], int]:
    factory_root = (factory_root or find_root()).resolve()
    repo = repo.expanduser().resolve()
    slice_name = slice_id or branch
    if not brief.is_file():
        return {"error": "brief not found: " + str(brief)}, EXIT_USAGE

    prompt = brief.read_text(encoding="utf-8").strip()
    if not prompt:
        return {"error": "brief is empty: " + str(brief)}, EXIT_USAGE

    try:
        permission = resolve_permission_mode(permission_mode)
    except ValueError as exc:
        return {"error": str(exc)}, EXIT_USAGE

    try:
        route = resolve_for_external(factory_root, lane, size, allow_frontier, effort_override)
    except (model_registry.RegistryError, ValueError) as exc:
        return {"error": str(exc)}, EXIT_USAGE

    pacer = _external_pacer(factory_root)
    pacer_msg = _pacer_message(pacer)

    if route.get("needs_approval") and not allow_frontier:
        return {
            "error": "frontier model " + route["model"] + " needs approval; pass --allow-frontier",
            "route": route,
        }, EXIT_FAILED

    detected = test_cmd or detect_test_command(repo)
    ledger_path = ledger.db_path(db, factory_root)
    grok_cmd = build_grok_command(
        prompt=prompt,
        model=route["model"],
        effort=route.get("effort") or "",
        cwd=repo,
        supports_effort=bool(route.get("supports_effort")),
        permission_mode=permission,
    )

    out: dict[str, Any] = {
        "dry_run": dry_run,
        "repo": str(repo),
        "branch": branch,
        "slice_id": slice_name,
        "lane": lane,
        "size": size,
        "route": route,
        "test_cmd": detected,
        "grok_cmd": grok_cmd,
        "ledger_db": str(ledger_path),
        "permission_mode": permission,
        "pacer": pacer,
        "pacer_message": pacer_msg,
    }

    if dry_run:
        return out, EXIT_OK

    if pacer.get("configured") and pacer.get("read") and not pacer.get("go"):
        out["error"] = "stopped: pacer NO-GO"
        out["status"] = "stopped: pacer NO-GO"
        return out, EXIT_FAILED

    pacer_warning = ""
    if pacer.get("configured") and not pacer.get("read"):
        pacer_warning = pacer.get("detail") or "meter unread; proceeding with one slice"
        out["pacer_warning"] = pacer_warning

    started_wall = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    name = spec_name or repo.name

    err, code = prepare_external_branch(repo, branch)
    if err:
        ended_wall = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        out["error"] = err
        out["ledger"] = _record_refused_external(
            ledger_path,
            spec_name=name,
            slice_id=slice_name,
            repo=str(repo),
            lane=lane,
            size=size,
            route=route,
            notes=err,
            started_at=started_wall,
            ended_at=ended_wall,
        )
        out["status"] = "refused"
        return out, code

    session = ledger.RunSession(ledger_path)
    ledger_start: dict[str, Any] = {
        "spec_name": name,
        "slice_id": slice_name,
        "repo": str(repo),
        "lane": lane,
        "size": size,
        "model_id": route["model"],
        "effort": effort_passed_to_grok(grok_cmd),
        "estimated_cost_usd": float(route.get("cost_per_slice_usd_est", 0.0)),
        "notes": "external repo run on branch " + branch,
        "started_at_utc": started_wall,
        "recorded_at_utc": started_wall,
    }
    run_id = session.start(**ledger_start)
    ledger_out: dict[str, Any] = {"db": str(ledger_path)}
    if run_id is not None:
        ledger_out["id"] = run_id
        ledger_out["recorded"] = True
    if session.start_error:
        ledger_out["start_error"] = session.start_error
        ledger_out.setdefault("recorded", False)
        ledger_out["error"] = session.start_error

    guard = _ExternalSigtermGuard(session, ledger_start["notes"])
    guard.install()
    usage_before: float | None = None
    tests_before = ""
    build: dict[str, Any] = {"exit": 0, "stdout": "", "stderr": ""}
    builder_sec = 0.0
    interrupted = False
    usage_after: float | None = None
    tests_after = ""
    tests_ok = True
    tests_ran_after = False

    def _runner(cmd: list[str], cwd: Path, env: dict[str, str] | None, timeout: int) -> dict[str, Any]:
        return guard.run(cmd, cwd, env, timeout)

    try:
        usage_before = read_grok_usage(_runner)
        if detected:
            _ran, _exit, tests_before = run_test_command(detected, repo, _runner)
        if session.run_id is not None:
            ledger.update_run(
                ledger_path,
                session.run_id,
                usage_before_pct=usage_before,
                tests_before=tests_before,
            )

        t0 = time.monotonic()
        try:
            build = guard.run(grok_cmd, repo, None, 7200)
            builder_sec = round(time.monotonic() - t0, 3)
        except KeyboardInterrupt:
            interrupted = True
            guard.aborted.append("KeyboardInterrupt")
            guard.kill_child()
            build = {"exit": 130, "stdout": "", "stderr": "KeyboardInterrupt"}
            builder_sec = round(time.monotonic() - t0, 3)

        usage_after = read_grok_usage(_runner)
        if detected:
            tests_ran_after, exit_after, tests_after = run_test_command(detected, repo, _runner)
            if tests_ran_after:
                tests_ok = exit_after == 0
    except BaseException as exc:
        if session.run_id is not None and not guard.finalized:
            guard.fail_ledger(type(exc).__name__ + ": " + str(exc), duration_sec=builder_sec, builder_sec=builder_sec)
        guard.restore()
        raise

    guard.restore()

    ended_wall = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    fail_reasons: list[str] = list(guard.aborted)
    if grok_headless_permission_denied(build.get("stdout", ""), build.get("stderr", "")):
        fail_reasons.append("grok headless permission denied")
    if build["exit"] != 0:
        fail_reasons.append("grok build exit " + str(build["exit"]))
    if tests_ran_after and not tests_ok:
        fail_reasons.append("tests after build failed")

    out["stages"] = [
        {"stage": "pacer", "result": pacer, "message": pacer_msg},
        {"stage": "branch", "branch": branch},
        {"stage": "tests_before", "summary": tests_before},
        {"stage": "build", "exit": build["exit"], "output": _tail(build["stdout"] + build["stderr"], 5)},
        {"stage": "tests_after", "summary": tests_after, "ok": tests_ok if tests_ran_after else None},
    ]
    out["usage_before_pct"] = usage_before
    out["usage_after_pct"] = usage_after

    holdout_passed = not fail_reasons
    notes = ledger_start["notes"]
    if fail_reasons:
        notes = notes + "; " + "; ".join(fail_reasons)

    final_status = ledger.RUN_STATUS_COMPLETED if holdout_passed else ledger.RUN_STATUS_FAILED

    finish_result = session.finish(
        status=final_status,
        holdout_passed=holdout_passed,
        notes=notes,
        ended_at_utc=ended_wall,
        recorded_at_utc=ended_wall,
        duration_sec=builder_sec,
        builder_sec=builder_sec,
        usage_after_pct=usage_after,
        tests_after=tests_after,
    )
    guard.finalized = True
    ledger_out.update(finish_result)
    out["ledger"] = ledger_out

    ok = holdout_passed
    out["status"] = "completed" if ok else "failed"
    if interrupted:
        raise KeyboardInterrupt
    return out, EXIT_OK if ok else EXIT_FAILED
