"""grok-factory tests.

Hermetic: pacer hooks are stubbed through the environment, tamper checks run on
a copy of the holdout suite in tmp_path, dry runs write logs under tmp_path,
and the one real run uses a throwaway git repo with a fake grok on PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from grok_factory import factory, router, verify

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "examples" / "expense-tracker" / "spec.md"
SUITE = ROOT / "holdouts" / "expense-tracker"
SRC = ROOT / "src"


@pytest.fixture(params=["UTC", "America/Los_Angeles"])
def tz(request, monkeypatch):
    monkeypatch.setenv("TZ", request.param)
    time.tzset()
    yield request.param
    time.tzset()


def cli(*args: str, cwd: Path = ROOT, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    full_env = dict(os.environ, PYTHONPATH=str(SRC), PYTHONDONTWRITEBYTECODE="1")
    full_env.pop("GROK_FACTORY_PACER", None)
    full_env.update(env or {})
    return subprocess.run([sys.executable, "-m", *args], cwd=str(cwd), env=full_env,
                          capture_output=True, text=True, timeout=300)


# --- spec and plan ------------------------------------------------------------

def test_spec_lists_two_slices_with_fields():
    spec = factory.parse_spec(SPEC)
    assert [s["id"] for s in spec["slices"]] == ["1", "2"]
    assert all(s["suite"] == "expense-tracker" for s in spec["slices"])
    assert spec["slices"][0]["size"] == "S"
    assert spec["slices"][1]["pilot"] == "examples/expense-tracker/pilot.py"
    assert factory.find_slice(spec, "slice-2")["id"] == "2"
    assert factory.find_slice(spec, "9") is None


def test_plan_cli_prints_stages_and_gates(tz):
    proc = cli("grok_factory.factory", "plan", "--spec", str(SPEC), "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert len(data["plans"]) == 2
    stages = [s["stage"] for s in data["plans"][0]["stages"]]
    assert stages == ["pacer", "route", "worktree", "build", "verify", "tests", "review", "pr"]
    assert "Edit(holdouts/**)" in data["plans"][0]["stages"][3]["cmd"]
    assert any("merge" in g for g in data["plans"][0]["human_gates"])


def test_plan_text_and_single_slice():
    proc = cli("grok_factory.factory", "plan", "--spec", "examples/expense-tracker/spec.md", "--slice", "2")
    assert proc.returncode == 0, proc.stderr
    assert "Slice 2: Month summary" in proc.stdout
    assert "Slice 1" not in proc.stdout


def test_plan_missing_spec_is_usage_error():
    proc = cli("grok_factory.factory", "plan", "--spec", "nope.md")
    assert proc.returncode == 2


# --- dry run and pacer --------------------------------------------------------

def test_run_dry_run_plans_every_stage_and_writes_log(tmp_path):
    log, code = factory.run_slice(SPEC, "1", dry_run=True, root=ROOT, runs_dir=tmp_path)
    assert code == 0
    assert log["status"] == "dry-run"
    planned = [s["stage"] for s in log["stages"] if s.get("status") == "planned"]
    assert planned == ["worktree", "build", "verify", "tests", "review", "pr"]
    build = next(s for s in log["stages"] if s["stage"] == "build")
    assert "holdouts/**" in " ".join(build["detail"])
    saved = json.loads(Path(log["log_path"]).read_text())
    assert saved["dry_run"] is True
    assert not (ROOT / ".factory-worktrees").exists()


def test_run_dry_run_cli(tmp_path):
    root = tmp_path / "proj"
    shutil.copytree(ROOT, root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache",
                                                              ".factory-runs", ".factory-worktrees"))
    proc = cli("grok_factory.factory", "run", "--spec", "examples/expense-tracker/spec.md",
               "--slice", "1", "--dry-run", "--json", cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout)["status"] == "dry-run"
    assert list((root / ".factory-runs").glob("*-slice1.json"))


def test_run_stops_on_pacer_no_go_without_touching_git(tmp_path, monkeypatch):
    hook = tmp_path / "pacer.py"
    hook.write_text("import json\nprint(json.dumps({'go': False, 'pct_used': 95}))\n")
    monkeypatch.setenv("GROK_FACTORY_PACER", sys.executable + " " + str(hook))
    assert factory.pacer_status(ROOT)["go"] is False
    monkeypatch.setattr(factory, "pacer_status", lambda root: {"configured": True, "read": True, "go": False})

    def boom(*a, **k):
        raise AssertionError("no command may run after a pacer NO-GO")

    monkeypatch.setattr(factory, "_run", boom)
    log, code = factory.run_slice(SPEC, "2", dry_run=False, root=ROOT, runs_dir=tmp_path / "runs")
    assert code == 1
    assert log["status"] == "stopped: pacer NO-GO"


def test_pacer_text_hook_and_unread_meter(tmp_path, monkeypatch):
    monkeypatch.setenv("GROK_FACTORY_PACER", "echo NO-GO quota")
    assert factory.pacer_status(ROOT)["go"] is False
    monkeypatch.setenv("GROK_FACTORY_PACER", "echo GO")
    assert factory.pacer_status(ROOT)["go"] is True
    monkeypatch.setenv("GROK_FACTORY_PACER", "echo something else")
    status = factory.pacer_status(ROOT)
    assert status["read"] is False and status["go"] is None
    monkeypatch.delenv("GROK_FACTORY_PACER")
    assert factory.pacer_status(ROOT)["configured"] is False


def test_run_unknown_slice_is_usage_error(tmp_path):
    _log, code = factory.run_slice(SPEC, "9", dry_run=True, root=ROOT, runs_dir=tmp_path)
    assert code == 2


def test_runtime_dirs_are_gitignored():
    text = (ROOT / ".gitignore").read_text()
    assert ".factory-runs/" in text
    assert ".factory-worktrees/" in text


# --- real run with a fake builder --------------------------------------------

def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=factory-test", *args],
                   cwd=str(cwd), check=True, capture_output=True, text=True)


@pytest.mark.skipif(os.environ.get("GROK_FACTORY_INNER") == "1", reason="nested inside a factory verify run")
def test_real_run_builds_in_worktree_and_verifies(tmp_path):
    root = tmp_path / "proj"
    shutil.copytree(ROOT, root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache",
                                                              ".factory-runs", ".factory-worktrees"))
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "baseline")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "grok"
    # A fake builder that writes a correct pilot engine into its working directory.
    fake.write_text(
        "#!/bin/sh\n"
        "while [ $# -gt 0 ]; do\n"
        "  if [ \"$1\" = \"--cwd\" ]; then cd \"$2\" || exit 1; shift 2; continue; fi\n"
        "  shift\n"
        "done\n"
        "cat > examples/expense-tracker/pilot.py <<'PY'\n"
        "import calendar\n"
        "def _spent(txns, month):\n"
        "    out = {}\n"
        "    for t in txns:\n"
        "        if t['kind'] == 'transfer' or not t['date'].startswith(month):\n"
        "            continue\n"
        "        if t['amount'] < 0 or t['kind'] == 'refund':\n"
        "            out[t['category']] = out.get(t['category'], 0) - t['amount']\n"
        "    return {k: round(v, 2) for k, v in out.items()}\n"
        "def budget_status(txns, budgets, as_of):\n"
        "    month = as_of.strftime('%Y-%m')\n"
        "    spent = _spent(txns, month)\n"
        "    pace = as_of.day / calendar.monthrange(as_of.year, as_of.month)[1]\n"
        "    res = {}\n"
        "    for cat, b in budgets.items():\n"
        "        s = spent.get(cat, 0.0)\n"
        "        st = 'over' if s > b else ('under' if b == 0 or s / b <= pace else 'on_pace_to_over')\n"
        "        res[cat] = {'budget': b, 'spent': s, 'remaining': round(b - s, 2), 'pace': pace, 'status': st}\n"
        "    return res\n"
        "def month_summary(txns, budgets, month):\n"
        "    by = _spent(txns, month)\n"
        "    income = round(sum(t['amount'] for t in txns if t['kind'] == 'income' and t['date'].startswith(month)), 2)\n"
        "    spending = round(sum(by.values()), 2)\n"
        "    return {'month': month, 'income': income, 'spending': spending, 'net': round(income - spending, 2), 'by_category': by}\n"
        "PY\n"
        "echo '{\"ok\": true}'\n"
    )
    fake.chmod(0o755)
    env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))
    proc = subprocess.run(
        [sys.executable, "-m", "grok_factory.factory", "run", "--spec", "examples/expense-tracker/spec.md",
         "--slice", "1", "--json"],
        cwd=str(root), env=dict(env, PYTHONPATH=str(SRC)), capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = json.loads(proc.stdout)
    assert log["status"] == "verified"
    worktree = Path(log["plan"]["worktree"])
    assert (worktree / "examples" / "expense-tracker" / "pilot.py").is_file()
    # Main-branch HEAD must not pick up the worktree build (in-repo worktrees can mirror paths).
    assert subprocess.run(
        ["git", "show", "HEAD:examples/expense-tracker/pilot.py"],
        cwd=root,
        capture_output=True,
    ).returncode != 0
    verify_stage = next(s for s in log["stages"] if s["stage"] == "verify")
    assert verify_stage["result"]["ok"], verify_stage
    assert Path(log["log_path"]).is_file()
    branch = subprocess.run(["git", "branch", "--show-current"], cwd=str(root), capture_output=True, text=True)
    assert branch.stdout.strip() == "main"


# --- holdouts -----------------------------------------------------------------

def test_manifest_matches_shipped_suite():
    result = verify.check_manifest(SUITE)
    assert result["ok"], result["problems"]
    assert result["files"] == 3


def test_contract_mode_passes_in_both_zones(tz):
    report, code = verify.verify("expense-tracker", "contract", ROOT / "holdouts")
    assert code == 0, json.dumps(report, indent=1)
    assert report["counts"] == {"existing:pass": 10}


def test_full_mode_reports_pilot_not_implemented_until_built(tz):
    report, code = verify.verify("expense-tracker", "full", ROOT / "holdouts")
    assert len(report["scenarios"]) == 10
    if report["pilot_engine"] == "missing":
        assert code == 1
        pilot_rows = [r for r in report["scenarios"] if r["id"].startswith("pilot-")]
        assert len(pilot_rows) == 6
        assert all(r["pilot"]["status"] == "not_implemented" for r in report["scenarios"])
    else:
        assert code == 0, json.dumps(report, indent=1)


def _copy_suite(tmp_path: Path) -> Path:
    root = tmp_path / "holdouts"
    shutil.copytree(SUITE, root / "expense-tracker")
    return root


def test_tampered_scenario_fails_manifest_loudly(tmp_path):
    root = _copy_suite(tmp_path)
    target = root / "expense-tracker" / "scenarios.py"
    target.write_text(target.read_text() + "\n# edited by builder\n")
    report, code = verify.verify("expense-tracker", "contract", root)
    assert code == verify.EXIT_MANIFEST == 3
    assert "holdout file changed: scenarios.py" in report["manifest"]["problems"]
    assert report["scenarios"] == []


def test_tampered_fixture_added_and_removed_files_fail_manifest(tmp_path):
    root = _copy_suite(tmp_path)
    fixture = root / "expense-tracker" / "fixtures" / "budgets.json"
    fixture.write_text(fixture.read_text().replace("150.00", "500.00"))
    (root / "expense-tracker" / "extra.py").write_text("x = 1\n")
    (root / "expense-tracker" / "fixtures" / "transactions.csv").unlink()
    result = verify.check_manifest(root / "expense-tracker")
    assert not result["ok"]
    assert "holdout file changed: fixtures/budgets.json" in result["problems"]
    assert "unlisted file in holdout suite: extra.py" in result["problems"]
    assert "missing holdout file: fixtures/transactions.csv" in result["problems"]


def test_cli_manifest_exit_codes_and_json(tmp_path):
    ok = cli("grok_factory.verify", "--suite", "expense-tracker", "--check-manifest", "--json")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert json.loads(ok.stdout)["manifest"]["ok"] is True

    bad = cli("grok_factory.verify", "--suite", "../etc")
    assert bad.returncode == verify.EXIT_USAGE

    root = _copy_suite(tmp_path)
    (root / "expense-tracker" / "fixtures" / "budgets.json").write_text("{}\n")
    tampered = cli("grok_factory.verify", "--suite", "expense-tracker", "--holdouts-root", str(root))
    assert tampered.returncode == 3
    assert "holdout file changed" in tampered.stdout

    rewrite = cli("grok_factory.verify", "--suite", "expense-tracker", "--holdouts-root", str(root), "--write-manifest")
    assert rewrite.returncode == 0
    # The copied suite has no example app beside it, so check the manifest itself.
    assert verify.check_manifest(root / "expense-tracker")["ok"]


@pytest.mark.skipif(os.environ.get("GROK_FACTORY_INNER") == "1", reason="nested inside a factory verify run")
def test_factory_verify_command_runs_holdouts_and_pytest(tz):
    proc = cli("grok_factory.factory", "verify", "--suite", "expense-tracker", "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    steps = [s["step"] for s in json.loads(proc.stdout)["steps"]]
    assert steps[0].startswith("holdouts")
    assert any(s.startswith("pytest TZ=UTC") for s in steps)


# --- routing ------------------------------------------------------------------

def test_router_included_for_build_and_frontier_for_ui_and_high_stakes_review():
    cfg, _ = router.load_config(ROOT / "config" / "models.example.json")
    build = router.route("build", "M", "normal", False, cfg)
    assert build["tier"] == "included" and build["model"] == cfg["models"]["included_build"]
    assert build["needs_approval"] is False
    ui = router.route("build", "M", "normal", True, cfg)
    assert ui["tier"] == "frontier" and ui["model"] == cfg["models"]["frontier_ui"]
    assert ui["needs_approval"] is True
    review = router.route("review", "S", "high", False, cfg)
    assert review["model"] == cfg["models"]["frontier_review"]
    routine = router.route("review", "S", "normal", False, cfg)
    assert routine["tier"] == "included"
    assert router.route("build", "L", "normal", False, cfg)["effort"] == "high"
    assert router.route("build", "S", "high", False, cfg)["effort"] == "high"
    with pytest.raises(ValueError):
        router.route("deploy", "M", "normal", False, cfg)


def test_router_custom_config_overrides_models(tmp_path):
    cfg_path = tmp_path / "models.json"
    cfg_path.write_text(json.dumps({"models": {"included_build": "my-coder"}}))
    cfg, source = router.load_config(cfg_path)
    assert source == str(cfg_path)
    assert router.route("build", "M", "normal", False, cfg)["model"] == "my-coder"
    proc = cli("grok_factory.router", "--task", "review", "--stakes", "high", "--json")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["tier"] == "frontier"


def test_ui_slice_routes_to_frontier_and_real_run_waits_for_approval(tmp_path, monkeypatch):
    spec = tmp_path / "spec.md"
    spec.write_text("# UI spec\n\n### Slice 1: New screen\n- Suite: expense-tracker\n- UI: yes\n")
    log, code = factory.run_slice(spec, "1", dry_run=True, root=ROOT, runs_dir=tmp_path)
    assert code == 0
    assert log["plan"]["route"]["tier"] == "frontier"
    monkeypatch.delenv("GROK_FACTORY_APPROVE_FRONTIER", raising=False)
    log, code = factory.run_slice(spec, "1", dry_run=False, root=ROOT, runs_dir=tmp_path)
    assert code == 1
    assert log["status"].startswith("stopped: frontier model needs approval")
