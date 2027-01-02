"""Thin gray-factory runner: plan, verify and run one spec slice.

    python3 -m grok_factory.factory plan --spec examples/expense-tracker/spec.md
    python3 -m grok_factory.factory verify --suite expense-tracker [--mode full]
    python3 -m grok_factory.factory run --spec examples/expense-tracker/spec.md --slice 1 [--dry-run]

Stages: optional quota pacer hook, model routing, isolated git worktree,
headless Grok Build (grok -p), hash-locked holdout verification, pytest under
UTC and the local time zone, then a stop for cross-model review and a human
merge decision.

Gray factory means the loop runs on its own but stops at human gates: it never
commits to main, never pushes, never merges, and never edits holdouts/.
Each run writes a structured JSON stage log under .factory-runs/ (gitignored).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from grok_factory import ledger
from grok_factory import registry as model_registry
from grok_factory import router as model_router
from grok_factory import verify as holdouts
from grok_factory.paths import find_root

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2


def _run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None, timeout: int = 1800) -> dict[str, Any]:
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout)
        return {"cmd": cmd, "exit": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"cmd": cmd, "exit": 127, "stdout": "", "stderr": type(exc).__name__ + ": " + str(exc)}


def _tail(text: str, lines: int = 15) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def local_timezone() -> str:
    """IANA name of the local zone, from TZ, /etc/localtime, or the UTC offset."""
    tz = os.environ.get("TZ", "").lstrip(":")
    if tz:
        return tz
    try:
        link = os.readlink("/etc/localtime")
        if "zoneinfo/" in link:
            return link.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    offset = -(time.altzone if time.daylight and time.localtime().tm_isdst else time.timezone)
    hours, rem = divmod(abs(offset), 3600)
    sign = "-" if offset >= 0 else "+"  # POSIX Etc zones invert the sign
    return "Etc/GMT" + sign + str(hours) if rem == 0 else "UTC"


def timezones() -> tuple[str, ...]:
    local = local_timezone()
    return ("UTC",) if local == "UTC" else ("UTC", local)


# --- spec parsing -------------------------------------------------------------

SLICE_RE = re.compile(r"^###\s+Slice\s+(\d+)\s*[:.-]\s*(.+?)\s*$", re.MULTILINE)
FIELD_RE = re.compile(
    r"^-\s+(Suite|Size|Stakes|Visual|Gates|UI|App|Pilot|Tests)\s*:\s*(.+?)\s*$", re.MULTILINE
)


def parse_spec(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    title = next((ln[2:].strip() for ln in text.splitlines() if ln.startswith("# ")), path.stem)
    matches = list(SLICE_RE.finditer(text))
    slices = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[m.end():end]
        fields = {k.lower(): v for k, v in FIELD_RE.findall(body)}
        slices.append({
            "id": m.group(1),
            "title": m.group(2),
            "suite": fields.get("suite", ""),
            "size": fields.get("size", "M").upper(),
            "stakes": fields.get("stakes", "normal").lower(),
            "visual": fields.get("visual", "no").lower().startswith("yes"),
            "ui": fields.get("ui", "no").lower().startswith("yes"),
            "app": fields.get("app", ""),
            "pilot": fields.get("pilot", ""),
            "tests": fields.get("tests", ""),
            "gates": [g.strip() for g in fields.get("gates", "").split(";") if g.strip()],
        })
    return {"path": str(path), "title": title, "slices": slices}


def find_slice(spec: dict[str, Any], slice_id: str) -> dict[str, Any] | None:
    want = slice_id.lower().removeprefix("slice").strip(" -")
    for s in spec["slices"]:
        if s["id"] == want:
            return s
    return None


# --- pacer and router hooks ---------------------------------------------------

def pacer_status(root: Path) -> dict[str, Any]:
    """Optional quota hook.

    Set GROK_FACTORY_PACER to a command that prints JSON:
        {"go": true, "pct_used": 40, "room": 60, "max_slice": "L", "reset": "..."}
    or plain text whose first word is GO or NO-GO. With no hook configured the
    factory proceeds and says so.
    """
    hook = os.environ.get("GROK_FACTORY_PACER", "").strip()
    if not hook:
        return {"configured": False, "read": True, "go": True, "detail": "no pacer configured; proceeding"}
    res = _run(shlex.split(hook), cwd=root, timeout=120)
    out = res["stdout"].strip()
    try:
        data = json.loads(out)
        if isinstance(data, dict) and "pools" in data:
            data = (data.get("pools") or {}).get("unified") or {}
        if isinstance(data, dict) and "go" in data:
            return {
                "configured": True, "read": True, "go": bool(data["go"]),
                "pct_used": data.get("pct_used"), "room": data.get("room"),
                "max_slice": data.get("max_slice"), "reset": data.get("reset"),
            }
    except ValueError:
        pass
    first = out.split()[0].upper() if out.split() else ""
    if res["exit"] == 0 and first in ("GO", "NO-GO"):
        return {"configured": True, "read": True, "go": first == "GO", "detail": out.splitlines()[0]}
    return {"configured": True, "read": False, "go": None,
            "detail": "meter unread: " + _tail(res["stderr"] or out, 3)}


def route_model(root: Path, sl: dict[str, Any], task: str = "build") -> dict[str, Any]:
    try:
        cfg, source = model_router.load_config(root=root)
        result = model_router.route(task, sl["size"], sl["stakes"], sl["ui"] if task == "build" else False, cfg)
    except (OSError, ValueError) as exc:
        return {"model": model_router.DEFAULT_CONFIG["models"]["included_build"], "ok": False,
                "reason": "router config error, using included default: " + str(exc), "effort": "medium"}
    result["ok"] = True
    result["config"] = source
    return result


def _rel(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path)


def stage_plan(root: Path, spec: dict[str, Any], sl: dict[str, Any], pacer: dict[str, Any],
               route: dict[str, Any]) -> dict[str, Any]:
    suite = sl["suite"] or "default"
    branch = "factory/" + suite + "-slice" + sl["id"]
    worktree = root / ".factory-worktrees" / branch.replace("/", "-")
    spec_rel = _rel(Path(spec["path"]), root)
    py = sys.executable
    stages: list[dict[str, Any]] = [
        {"stage": "pacer", "tool": "GROK_FACTORY_PACER hook (optional)", "rule": "stop on NO-GO"},
        {"stage": "route", "tool": "grok_factory.router", "model": route["model"], "tier": route.get("tier"),
         "note": "included models for spec and build; frontier models only for new UI or high-stakes review"},
        {"stage": "worktree", "cmd": ["git", "worktree", "add", "-b", branch, str(worktree), "HEAD"]},
        {"stage": "build", "cmd": ["grok", "-p", "<slice prompt>", "-m", route["model"], "--cwd", str(worktree),
                                   "--permission-mode", "acceptEdits", "--deny", "Edit(holdouts/**)",
                                   "--output-format", "json"]},
        {"stage": "verify", "cmd": [py, "-m", "grok_factory.verify", "--suite", suite,
                                    "--check-manifest", "--mode", "full"]},
        {"stage": "tests", "cmd": "pytest under " + " and ".join("TZ=" + tz for tz in timezones())},
        {"stage": "review", "note": "cross-model review of the diff against the spec and holdout report"},
        {"stage": "pr", "note": "human reviews the branch, pushes it and opens a PR; the factory never merges"},
    ]
    gates = list(sl["gates"])
    if route.get("needs_approval"):
        gates.append("approve frontier model " + route["model"] + " before the build")
    gates.append("merge: CI green on the exact head, human approval")
    return {
        "spec": spec_rel,
        "slice": sl,
        "pacer": pacer,
        "route": route,
        "branch": branch,
        "worktree": str(worktree),
        "stages": stages,
        "human_gates": gates,
    }


# --- verify -------------------------------------------------------------------

def pytest_python(root: Path) -> str | None:
    """Interpreter that can import pytest: this one, a project venv, or python3 on PATH."""
    candidates = [sys.executable]
    for venv in (".venv", "venv"):
        candidates.append(str(root / venv / "bin" / "python"))
        candidates.append(str(root / venv / "Scripts" / "python.exe"))
    found = shutil.which("python3")
    if found:
        candidates.append(found)
    for candidate in candidates:
        if not Path(candidate).exists():
            continue
        probe = subprocess.run([candidate, "-c", "import pytest"], capture_output=True, check=False)
        if probe.returncode == 0:
            return candidate
    return None


def pytest_dirs(root: Path, tests: str = "") -> list[str]:
    if tests:
        return [t for t in tests.split() if (root / t).exists()]
    return ["tests"] if (root / "tests").is_dir() else []


def run_verify(root: Path, suite: str, mode: str, tests: str = "") -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    report, code = holdouts.verify(suite, mode, root / "holdouts")
    steps.append({"step": "holdouts (" + mode + ")", "exit": code,
                  "output": _tail(json.dumps(report.get("manifest")) + "\n" + str(report.get("counts", "")))})
    dirs = pytest_dirs(root, tests)
    py = pytest_python(root) if dirs else None
    if not dirs:
        steps.append({"step": "pytest", "exit": 0, "output": "no test folder found; skipped"})
    elif py is None:
        steps.append({"step": "pytest", "exit": 1,
                      "output": "pytest not found; install it with: python3 -m pip install pytest"})
    for tz in timezones():
        if not dirs or py is None:
            break
        # Mark nested runs so a project's own tests can skip re-entering the factory.
        env = dict(os.environ, TZ=tz, PYTHONDONTWRITEBYTECODE="1", GROK_FACTORY_INNER="1")
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (str(root / "src"), str(root), env.get("PYTHONPATH", "")) if p
        )
        res = _run([py, "-m", "pytest", "-q", "-p", "no:cacheprovider", *dirs], cwd=root, env=env)
        steps.append({"step": "pytest TZ=" + tz + " " + " ".join(dirs), "exit": res["exit"],
                      "output": _tail(res["stdout"] + res["stderr"], 3)})
    passed, total = ledger.scenario_counts(report)
    return {"ok": all(s["exit"] == 0 for s in steps), "steps": steps,
            "holdouts": {"ok": code == 0, "scenarios_passed": passed, "scenarios_total": total}}


def record_ledger(root: Path, db: Path | None, **fields: Any) -> dict[str, Any]:
    """Append one row to the run ledger. A ledger error is reported, never fatal."""
    path = ledger.db_path(db, root)
    try:
        run_id = ledger.record_run(path, **fields)
        return {"recorded": True, "id": run_id, "db": _rel(path, root)}
    except (OSError, ValueError, sqlite3.Error) as exc:
        return {"recorded": False, "db": _rel(path, root), "error": type(exc).__name__ + ": " + str(exc)}


def lane_for_slice(sl: dict[str, Any]) -> str:
    return "ui" if sl.get("ui") else "build"


def estimated_cost(root: Path, model: str) -> float:
    try:
        data, _ = model_registry.load_valid_registry(root=root)
        return float(data["models"].get(model, {}).get("cost_per_slice_usd_est", 0.0))
    except (model_registry.RegistryError, TypeError, ValueError):
        return 0.0


# --- run ----------------------------------------------------------------------

def builder_prompt(spec_rel: str, sl: dict[str, Any]) -> str:
    from grok_factory import build_guidance

    suite = sl["suite"] or "default"
    target = (" Build it in " + sl["pilot"] + ".") if sl["pilot"] else ""
    core = (
        "Build slice " + sl["id"] + " (" + sl["title"] + ") from " + spec_rel + "." + target + " "
        "Never edit holdouts/ or any MANIFEST.sha256. Use synthetic data only. "
        "Do not commit to main, push, or merge. "
        "Finish by running: python3 -m grok_factory.verify --suite " + suite + " --mode full"
    )
    return build_guidance.apply_build_guidance(core, arm=build_guidance.resolve_guidance_arm())


def write_log(log: dict[str, Any], runs_dir: Path) -> Path:
    runs_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = runs_dir / (stamp + "-slice" + str(log.get("slice", {}).get("id", "x")) + ".json")
    n = 1
    while path.exists():
        path = runs_dir / (stamp + "-slice" + str(log.get("slice", {}).get("id", "x")) + "-" + str(n) + ".json")
        n += 1
    path.write_text(json.dumps(log, indent=2) + "\n", encoding="utf-8")
    return path


def run_slice(spec_path: Path, slice_id: str, dry_run: bool, root: Path | None = None,
              runs_dir: Path | None = None, record: bool = False,
              db: Path | None = None, permission_mode: str = "") -> tuple[dict[str, Any], int]:
    root = (root or find_root()).resolve()
    runs_dir = runs_dir or root / ".factory-runs"
    spec = parse_spec(spec_path)
    sl = find_slice(spec, slice_id)
    if sl is None:
        return {"error": "slice " + slice_id + " not found in " + str(spec_path)}, EXIT_USAGE
    pacer = pacer_status(root)
    route = route_model(root, sl)
    plan = stage_plan(root, spec, sl, pacer, route)
    started = time.monotonic()
    log: dict[str, Any] = {"dry_run": dry_run, "slice": sl, "plan": plan, "stages": []}
    log["stages"].append({"stage": "pacer", "result": pacer})
    log["stages"].append({"stage": "route", "result": route})

    def finish(status: str, code: int) -> tuple[dict[str, Any], int]:
        log["status"] = status
        log["log_path"] = str(write_log(log, runs_dir))
        return log, code

    if dry_run:
        for stage in plan["stages"][2:]:
            log["stages"].append({"stage": stage["stage"], "status": "planned",
                                  "detail": stage.get("cmd") or stage.get("note")})
        return finish("dry-run", EXIT_OK)
    if not pacer["read"]:
        return finish("stopped: meter unread; rerun plan and decide one slice by hand", EXIT_FAILED)
    if not pacer["go"]:
        return finish("stopped: pacer NO-GO", EXIT_FAILED)
    if route.get("needs_approval") and os.environ.get("GROK_FACTORY_APPROVE_FRONTIER") != "1":
        return finish("stopped: frontier model needs approval (set GROK_FACTORY_APPROVE_FRONTIER=1)", EXIT_FAILED)

    worktree = Path(plan["worktree"])
    if worktree.exists():
        log["stages"].append({"stage": "worktree", "exit": 1, "output": "worktree already exists: " + str(worktree)})
        return finish("failed: worktree", EXIT_FAILED)
    worktree.parent.mkdir(parents=True, exist_ok=True)
    res = _run(plan["stages"][2]["cmd"], cwd=root, timeout=300)
    log["stages"].append({"stage": "worktree", "exit": res["exit"], "output": _tail(res["stderr"] or res["stdout"], 3)})
    if res["exit"] != 0:
        return finish("failed: worktree", EXIT_FAILED)

    from grok_factory import external

    try:
        permission = external.resolve_permission_mode(permission_mode)
    except ValueError as exc:
        return finish("failed: " + str(exc), EXIT_USAGE)

    lane = lane_for_slice(sl)
    effort, supports = model_registry.grok_effort_for_model(
        route["model"], lane, sl["size"], root=root, fallback_effort=str(route.get("effort", "medium")),
    )
    build_cmd = external.build_grok_command(
        prompt=builder_prompt(plan["spec"], sl),
        model=route["model"],
        effort=effort,
        cwd=worktree,
        supports_effort=supports,
        deny=["Edit(holdouts/**)"],
        permission_mode=permission,
    )
    started_wall = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ledger_path = ledger.db_path(db, root)
    session: ledger.RunSession | None = None
    if ledger.ledger_enabled(record):
        session = ledger.RunSession(ledger_path)
        from grok_factory import build_guidance as _bg

        session.start(
            spec_name=Path(spec["path"]).stem,
            slice_id=sl["id"],
            lane=lane,
            size=sl["size"],
            model_id=route["model"],
            effort=effort,
            started_at_utc=started_wall,
            recorded_at_utc=started_wall,
            estimated_cost_usd=estimated_cost(root, route["model"]),
            notes="factory spec run",
            guidance_arm=_bg.ledger_guidance_arm(_bg.resolve_guidance_arm()),
        )

    res = _run(build_cmd, cwd=worktree, timeout=3600)
    perm_denied = external.grok_headless_permission_denied(res["stdout"], res["stderr"])
    log["stages"].append({"stage": "build", "exit": res["exit"], "output": _tail(res["stdout"] + res["stderr"], 5)})

    verdict = run_verify(worktree, sl["suite"] or "default", "full", sl["tests"])
    log["stages"].append({"stage": "verify", "result": verdict})
    log["next"] = "review the diff in " + str(worktree) + "; human gates: " + "; ".join(plan["human_gates"])
    build_ok = res["exit"] == 0 and not perm_denied
    ok = verdict["ok"] and build_ok
    ended_wall = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if session is not None:
        counts = verdict.get("holdouts") or {}
        note = "factory run: " + ("verified" if ok else "verify failed")
        if perm_denied:
            note += "; grok headless permission denied"
        log["ledger"] = session.finish(
            status=ledger.RUN_STATUS_COMPLETED if ok else ledger.RUN_STATUS_FAILED,
            holdout_passed=bool(counts.get("ok")) and build_ok,
            scenarios_passed=int(counts.get("scenarios_passed", 0)),
            scenarios_total=int(counts.get("scenarios_total", 0)),
            notes=note,
            ended_at_utc=ended_wall,
            recorded_at_utc=ended_wall,
            duration_sec=round(time.monotonic() - started, 3),
        )
    elif ledger.ledger_enabled(record):
        counts = verdict.get("holdouts") or {}
        log["ledger"] = record_ledger(
            root, db,
            spec_name=Path(spec["path"]).stem,
            slice_id=sl["id"],
            lane=lane_for_slice(sl),
            size=sl["size"],
            model_id=route["model"],
            effort=effort,
            holdout_passed=bool(counts.get("ok")) and build_ok,
            scenarios_passed=int(counts.get("scenarios_passed", 0)),
            scenarios_total=int(counts.get("scenarios_total", 0)),
            retries=0,
            duration_sec=round(time.monotonic() - started, 3),
            estimated_cost_usd=estimated_cost(root, route["model"]),
            notes="factory run: " + ("verified" if ok else "verify failed"),
        )
    return finish("verified" if ok else "verify failed", EXIT_OK if ok else EXIT_FAILED)


# --- CLI ----------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=None, help="project root (default: auto-detected)")
    sub = parser.add_subparsers(dest="command", required=True)
    p_plan = sub.add_parser("plan", help="print the stage plan for a spec")
    p_plan.add_argument("--spec", type=Path, required=True)
    p_plan.add_argument("--slice", help="limit the plan to one slice")
    p_plan.add_argument("--json", action="store_true")
    p_verify = sub.add_parser("verify", help="holdouts plus pytest under UTC and the local time zone")
    p_verify.add_argument("--suite", required=True)
    p_verify.add_argument("--mode", choices=("contract", "full"), default="contract")
    p_verify.add_argument("--tests", default="", help="test paths for pytest (default: tests/)")
    p_verify.add_argument("--json", action="store_true")
    p_verify.add_argument("--ledger", action="store_true",
                          help="record this verification in the run ledger (or set GROK_FACTORY_LEDGER=1)")
    p_verify.add_argument("--db", type=Path, default=None, help="ledger path (default: .grok-factory/runs.db)")
    p_verify.add_argument("--model", default="", help="model that produced the code under test (for the ledger)")
    p_verify.add_argument("--lane", default="build", help="lane to record (default: build)")
    p_verify.add_argument("--effort", default="", help="effort level to record")
    p_run = sub.add_parser("run", help="run one spec slice or an external-repo build slice")
    run_mode = p_run.add_mutually_exclusive_group(required=True)
    run_mode.add_argument("--spec", type=Path, help="factory spec with ### Slice headings")
    run_mode.add_argument("--repo", type=Path, help="external git checkout for a standalone slice")
    p_run.add_argument(
        "--slice",
        help="slice id for --spec, or ledger slice name for --repo (default: branch name)",
    )
    p_run.add_argument("--branch", help="git branch in --repo (created from HEAD if missing)")
    p_run.add_argument("--lane", help="registry lane when using --repo (e.g. ui, build)")
    p_run.add_argument("--size", choices=model_registry.SIZES, help="slice size S, M or L for --repo")
    p_run.add_argument("--brief", type=Path, help="prompt file for --repo")
    p_run.add_argument("--test-cmd", default="", help="shell command to run before and after the build")
    p_run.add_argument("--allow-frontier", action="store_true", help="allow frontier models for --repo")
    p_run.add_argument("--effort", default="", help="override registry effort (external run)")
    p_run.add_argument(
        "--permission-mode",
        default="",
        help="grok permission mode (acceptEdits, auto, dontAsk, bypassPermissions);"
        " default acceptEdits or GROK_FACTORY_PERMISSION_MODE",
    )
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--json", action="store_true")
    p_run.add_argument("--ledger", action="store_true",
                       help="record the verified run in the run ledger (or set GROK_FACTORY_LEDGER=1)")
    p_run.add_argument("--db", type=Path, default=None, help="ledger path (default: .grok-factory/runs.db)")
    sub.add_parser("registry", help="model registry and run ledger (validate, list, resolve, stats, record)",
                   add_help=False)
    argv = list(sys.argv[1:] if argv is None else argv)
    if "registry" in argv and not any(a in ("-h", "--help") for a in argv[:argv.index("registry")]):
        idx = argv.index("registry")
        pre = argv[:idx]
        root_arg = None
        if len(pre) == 2 and pre[0] == "--root":
            root_arg = pre[1]
        elif len(pre) == 1 and pre[0].startswith("--root="):
            root_arg = pre[0].split("=", 1)[1]
        elif not pre:
            pass
        else:
            root_arg = False
        if root_arg is not False:
            rest = argv[idx + 1:]
            if root_arg is not None and "--root" not in rest:
                rest = ["--root", root_arg, *rest]
            return model_registry.main(rest)
    args = parser.parse_args(argv)
    root = (args.root or find_root()).resolve()

    if args.command == "plan":
        if not args.spec.is_file():
            print("spec not found: " + str(args.spec), file=sys.stderr)
            return EXIT_USAGE
        spec = parse_spec(args.spec)
        chosen = spec["slices"]
        if args.slice:
            one = find_slice(spec, args.slice)
            if one is None:
                print("slice not found: " + args.slice, file=sys.stderr)
                return EXIT_USAGE
            chosen = [one]
        if not chosen:
            print("no slices found in " + str(args.spec), file=sys.stderr)
            return EXIT_USAGE
        pacer = pacer_status(root)
        plans = [stage_plan(root, spec, sl, pacer, route_model(root, sl)) for sl in chosen]
        if args.json:
            print(json.dumps({"spec": spec["title"], "plans": plans}, indent=2))
            return EXIT_OK
        print("spec: " + spec["title"])
        if not pacer.get("configured"):
            print("pacer: " + pacer["detail"])
        elif pacer["read"]:
            print("pacer: " + ("GO" if pacer["go"] else "NO-GO")
                  + ("" if pacer.get("pct_used") is None else "  meter " + str(pacer["pct_used"]) + "%"))
        else:
            print("pacer: " + pacer["detail"])
        for plan in plans:
            sl = plan["slice"]
            print("")
            print("Slice " + sl["id"] + ": " + sl["title"])
            print("  model: " + plan["route"]["model"] + "  size " + sl["size"] + "  stakes " + sl["stakes"])
            print("  worktree: " + plan["worktree"] + "  branch " + plan["branch"])
            print("  holdout suite: " + (sl["suite"] or "(none)"))
            print("  stages: " + " -> ".join(s["stage"] for s in plan["stages"]))
            print("  human gates: " + "; ".join(plan["human_gates"]))
        return EXIT_OK

    if args.command == "verify":
        started = time.monotonic()
        result = run_verify(root, args.suite, args.mode, args.tests)
        if ledger.ledger_enabled(args.ledger):
            counts = result.get("holdouts") or {}
            result["ledger"] = record_ledger(
                root, args.db,
                spec_name=args.suite,
                lane=args.lane,
                model_id=args.model or "unspecified",
                effort=args.effort,
                holdout_passed=bool(counts.get("ok")),
                scenarios_passed=int(counts.get("scenarios_passed", 0)),
                scenarios_total=int(counts.get("scenarios_total", 0)),
                duration_sec=round(time.monotonic() - started, 3),
                estimated_cost_usd=estimated_cost(root, args.model) if args.model else 0.0,
                notes="factory verify --mode " + args.mode,
            )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            for step in result["steps"]:
                print(("PASS " if step["exit"] == 0 else "FAIL ") + step["step"] + " (exit " + str(step["exit"]) + ")")
            if result.get("ledger"):
                led = result["ledger"]
                print(("ledger: recorded run " + str(led["id"]) + " in " + led["db"]) if led["recorded"]
                      else "ledger: not recorded: " + led["error"])
                if step["exit"] != 0:
                    print("    " + step["output"].replace("\n", "\n    "))
                elif step["output"]:
                    print("    " + step["output"].splitlines()[-1])
        if not result["ok"]:
            codes = [s["exit"] for s in result["steps"] if s["step"].startswith("holdouts")]
            if codes and codes[0] == holdouts.EXIT_MANIFEST:
                return holdouts.EXIT_MANIFEST
        return EXIT_OK if result["ok"] else EXIT_FAILED

    if args.repo is not None:
        missing = [name for name, val in (
            ("--branch", args.branch), ("--lane", args.lane), ("--size", args.size), ("--brief", args.brief),
        ) if not val]
        if missing:
            print("external run requires: " + ", ".join(missing), file=sys.stderr)
            return EXIT_USAGE
        from grok_factory import external

        log, code = external.run_external_repo(
            repo=args.repo,
            branch=args.branch,
            lane=args.lane,
            size=args.size,
            brief=args.brief,
            slice_id=args.slice or "",
            test_cmd=args.test_cmd or None,
            dry_run=args.dry_run,
            allow_frontier=args.allow_frontier,
            effort_override=args.effort,
            factory_root=root,
            db=args.db,
            permission_mode=args.permission_mode,
        )
        if args.json:
            print(json.dumps(log, indent=2))
        elif log.get("error"):
            print(log["error"], file=sys.stderr)
        else:
            route = log.get("route") or {}
            effort = route.get("effort") or "(none)"
            print("repo: " + log["repo"])
            print("branch: " + log["branch"])
            print("model: " + route.get("model", "?") + "  effort=" + effort)
            print("reason: " + route.get("reason", ""))
            print("pacer: " + log.get("pacer_message", ""))
            if log.get("pacer_warning"):
                print("pacer warning: " + log["pacer_warning"])
            print("ledger: " + log["ledger_db"])
            print("grok: " + " ".join(shlex.quote(p) for p in log["grok_cmd"]))
            if args.dry_run:
                print("status: dry-run (no git or grok commands run)")
            else:
                print("status: " + log.get("status", "done"))
                if log.get("ledger"):
                    led = log["ledger"]
                    if led.get("recorded"):
                        print("ledger: recorded run " + str(led["id"]))
        return code

    if not args.slice:
        print("run with --spec requires --slice", file=sys.stderr)
        return EXIT_USAGE
    if not args.spec.is_file():
        print("spec not found: " + str(args.spec), file=sys.stderr)
        return EXIT_USAGE
    log, code = run_slice(
        args.spec, args.slice, args.dry_run, root,
        record=args.ledger, db=args.db, permission_mode=args.permission_mode,
    )
    if args.json:
        print(json.dumps(log, indent=2))
    elif log.get("error"):
        print(log["error"])
    else:
        print("status: " + log["status"])
        for stage in log["stages"]:
            print("  " + stage["stage"] + ": " + str(stage.get("status") or stage.get("exit", "done")))
        print("log: " + log["log_path"])
        if log.get("ledger"):
            led = log["ledger"]
            print(("ledger: recorded run " + str(led["id"]) + " in " + led["db"]) if led["recorded"]
                  else "ledger: not recorded: " + led["error"])
    return code


if __name__ == "__main__":
    sys.exit(main())
