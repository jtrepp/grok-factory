"""Run a hash-locked holdout suite for a gray software factory.

    python3 -m grok_factory.verify --suite expense-tracker --check-manifest
    python3 -m grok_factory.verify --suite expense-tracker --mode full --json

Holdout scenarios live in holdouts/<suite>/ and are locked by MANIFEST.sha256 in
that folder. Before any scenario runs, every listed file must match its SHA-256
and no unlisted file may sit in the folder, so a builder that edits, adds or
removes a holdout fails loudly (exit 3).

A suite's scenarios.py defines SCENARIOS, a list of objects with:

    id, invariant, slice      labels shown in the report
    existing()                baseline check, run in contract and full mode
    pilot(engine)             acceptance check for the code being built, full mode only

and load_pilot(), which returns the engine under test or None when it is not
built yet. A pilot check whose engine is missing is "not_implemented" and
counts as a failure.

Modes:
  contract  manifest + suite loads + baseline checks against existing code.
  full      contract checks plus the pilot acceptance checks.

Exit codes: 0 all required checks passed, 1 a check failed, 2 usage error,
3 manifest integrity failure.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
import traceback
from pathlib import Path
from typing import Any

from grok_factory.paths import find_root

MANIFEST = "MANIFEST.sha256"
IGNORED_NAMES = {"__pycache__", ".DS_Store", ".pytest_cache"}
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_MANIFEST = 3


def default_holdouts_root() -> Path:
    return find_root() / "holdouts"


def suite_dir(suite: str, root: Path) -> Path:
    if not suite or "/" in suite or "\\" in suite or suite.startswith("."):
        raise ValueError("bad suite name: " + repr(suite))
    return root / suite


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def suite_files(folder: Path) -> list[str]:
    out = []
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder)
        if any(part in IGNORED_NAMES for part in rel.parts):
            continue
        if path.is_symlink():
            out.append(rel.as_posix())
        elif path.is_file() and rel.as_posix() != MANIFEST:
            out.append(rel.as_posix())
    return out


def write_manifest(folder: Path) -> Path:
    """Write MANIFEST.sha256 for the suite. Only run when a holdout change is approved."""
    lines = [sha256_of(folder / rel) + "  " + rel for rel in suite_files(folder)]
    target = folder / MANIFEST
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def check_manifest(folder: Path) -> dict[str, Any]:
    manifest = folder / MANIFEST
    problems: list[str] = []
    listed: dict[str, str] = {}
    if not manifest.is_file():
        return {"ok": False, "files": 0, "problems": ["missing " + MANIFEST]}
    for raw in manifest.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        digest, _, rel = line.partition("  ")
        if len(digest) != 64 or not rel:
            problems.append("bad manifest line: " + line)
            continue
        listed[rel.strip()] = digest
    present = set(suite_files(folder))
    for rel, digest in sorted(listed.items()):
        path = folder / rel
        if path.is_symlink():
            problems.append("holdout file is a symlink: " + rel)
        elif not path.is_file():
            problems.append("missing holdout file: " + rel)
        elif sha256_of(path) != digest:
            problems.append("holdout file changed: " + rel)
    for rel in sorted(present - set(listed)):
        problems.append("unlisted file in holdout suite: " + rel)
    return {"ok": not problems, "files": len(listed), "problems": problems}


def load_scenarios(folder: Path) -> Any:
    spec = importlib.util.spec_from_file_location(
        "holdout_" + folder.name.replace("-", "_"), folder / "scenarios.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("cannot load scenarios.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _run_check(fn: Any, *args: Any) -> tuple[str, str]:
    try:
        detail = fn(*args)
        return "pass", str(detail or "")
    except Exception as exc:  # a failing holdout is reported, never crashes the run
        if isinstance(exc, AssertionError):
            return "fail", str(exc)
        return "error", type(exc).__name__ + ": " + str(exc) + "\n" + traceback.format_exc(limit=3)


def verify(suite: str, mode: str, root: Path | None = None) -> tuple[dict[str, Any], int]:
    root = root if root is not None else default_holdouts_root()
    folder = suite_dir(suite, root)
    report: dict[str, Any] = {"suite": suite, "mode": mode, "manifest": None, "scenarios": []}
    if not folder.is_dir():
        report["ok"] = False
        report["error"] = "unknown suite: " + suite
        return report, EXIT_USAGE
    manifest = check_manifest(folder)
    report["manifest"] = manifest
    if not manifest["ok"]:
        report["ok"] = False
        return report, EXIT_MANIFEST
    try:
        module = load_scenarios(folder)
        scenarios = list(module.SCENARIOS)
    except Exception as exc:
        report["ok"] = False
        report["error"] = "holdout suite failed to load: " + type(exc).__name__ + ": " + str(exc)
        return report, EXIT_FAILED
    pilot = None
    if mode == "full":
        try:
            pilot = module.load_pilot()
        except Exception as exc:
            report["ok"] = False
            report["error"] = "pilot engine failed to load: " + type(exc).__name__ + ": " + str(exc)
            return report, EXIT_FAILED
    report["pilot_engine"] = "present" if pilot is not None else ("missing" if mode == "full" else "not checked")
    failed = False
    for sc in scenarios:
        status, detail = _run_check(sc.existing)
        row: dict[str, Any] = {
            "id": sc.id,
            "invariant": sc.invariant,
            "slice": sc.slice,
            "existing": {"status": status, "detail": detail},
        }
        failed = failed or status != "pass"
        if mode == "full":
            if pilot is None:
                row["pilot"] = {"status": "not_implemented", "detail": "pilot engine is not built yet"}
            else:
                pstatus, pdetail = _run_check(sc.pilot, pilot)
                row["pilot"] = {"status": pstatus, "detail": pdetail}
            failed = failed or row["pilot"]["status"] != "pass"
        report["scenarios"].append(row)
    report["ok"] = not failed
    counts: dict[str, int] = {}
    for row in report["scenarios"]:
        for key in ("existing", "pilot"):
            if key in row:
                name = key + ":" + row[key]["status"]
                counts[name] = counts.get(name, 0) + 1
    report["counts"] = counts
    return report, (EXIT_FAILED if failed else 0)


def print_text(report: dict[str, Any]) -> None:
    manifest = report.get("manifest") or {}
    if manifest:
        state = "ok" if manifest.get("ok") else "FAILED"
        print("manifest: " + state + " (" + str(manifest.get("files", 0)) + " files)")
        for problem in manifest.get("problems") or []:
            print("  " + problem)
    if report.get("error"):
        print(report["error"])
    for row in report.get("scenarios") or []:
        line = row["existing"]["status"].upper().ljust(8) + row["id"]
        if "pilot" in row:
            line += "  pilot=" + row["pilot"]["status"]
        print(line)
        if row["existing"]["status"] != "pass":
            print("    " + row["existing"]["detail"].strip().replace("\n", "\n    "))
        if "pilot" in row and row["pilot"]["status"] != "pass":
            print("    pilot: " + row["pilot"]["detail"].strip().replace("\n", "\n    "))
    if "ok" in report:
        mode = " (mode " + report["mode"] + ")" if report.get("mode") else ""
        print("result: " + ("PASS" if report["ok"] else "FAIL") + mode)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--suite", required=True, help="holdout suite under holdouts/")
    parser.add_argument("--mode", choices=("contract", "full"), default="contract")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--check-manifest", action="store_true",
                        help="check manifest integrity (always done before scenarios run)")
    parser.add_argument("--write-manifest", action="store_true",
                        help="rewrite the manifest (approved holdout changes only)")
    parser.add_argument("--holdouts-root", type=Path, default=None,
                        help="folder that contains holdout suites (default: <project>/holdouts)")
    args = parser.parse_args(argv)
    root = args.holdouts_root if args.holdouts_root is not None else default_holdouts_root()
    try:
        folder = suite_dir(args.suite, root)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    if args.write_manifest:
        if not folder.is_dir():
            print("unknown suite: " + args.suite, file=sys.stderr)
            return EXIT_USAGE
        print(write_manifest(folder))
        return EXIT_OK
    report, code = verify(args.suite, args.mode, root)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print_text(report)
    return code


if __name__ == "__main__":
    sys.exit(main())
