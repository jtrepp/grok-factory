"""Model registry and SQLite run ledger tests."""

from __future__ import annotations

import os
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from grok_factory import factory, ledger, registry

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "config" / "model_registry.json"
SRC = ROOT / "src"


def load() -> dict:
    return json.loads(REGISTRY.read_text())


def cli(*args: str, cwd: Path = ROOT, env: dict[str, str] | None = None):
    import os
    import subprocess
    import sys
    full_env = dict(os.environ, PYTHONPATH=str(SRC), PYTHONDONTWRITEBYTECODE="1")
    full_env.pop("GROK_FACTORY_PACER", None)
    full_env.pop("GROK_FACTORY_LEDGER", None)
    full_env.update(env or {})
    return subprocess.run([sys.executable, "-m", *args], cwd=str(cwd), env=full_env,
                          capture_output=True, text=True, timeout=300)


# --- validation ---------------------------------------------------------------

def test_shipped_registry_is_valid_and_covers_tiers_and_lanes():
    data = load()
    assert registry.validate_registry(data) == []
    tiers = {m["tier"] for m in data["models"].values()}
    assert tiers == {"included", "frontier", "local"}
    assert {
        "grok-4.7",
        "grok-4.6",
        "grok-4.5",
        "grok-5-beta",
        "composer-2.5",
        "gpt-6.3-astra",
        "claude-opus-5.6",
        "local-fast",
    } <= set(data["models"])
    assert set(data["lanes"]) == {"spec", "build", "ui", "high_stakes_review", "triage", "local_background"}
    for mid, m in data["models"].items():
        if m["tier"] == "frontier":
            assert m["requires_approval"] is True, mid
            assert m["guardrails"], mid
        else:
            assert m["cost_per_slice_usd_est"] == 0.0


@pytest.mark.parametrize("mutate, needle", [
    (lambda d: d["models"]["grok-4.7"].update(tier="premium"), "unknown tier".replace("unknown tier", "tier is 'premium'")),
    (lambda d: d["lanes"]["build"].update(primary="missing-model"), "not defined in models"),
    (lambda d: d["lanes"]["ui"].update(fallback="local-fast"), "lacks capability 'ui'"),
    (lambda d: d["models"]["gpt-6.3-astra"].update(requires_approval=False), "frontier models must require approval"),
    (lambda d: d["lanes"]["build"]["default_effort_by_size"].update(L="max"), "does not support"),
    (lambda d: d["lanes"]["spec"].pop("default_effort_by_size"), "must set exactly S, M and L"),
    (lambda d: d["promotion_policy"].update(min_holdout_pass_rate=1.5), "between 0 and 1"),
    (lambda d: d["promotion_policy"].update(min_runs=0), "min_runs"),
    (lambda d: d.update(version="1"), "version must be a positive integer"),
    (lambda d: d["lanes"]["build"].update(fallback="composer-2.5"), "fallback must differ from primary"),
    (lambda d: d["models"]["grok-4.7"].update(capabilities=[]), "capabilities must be a non-empty list"),
])
def test_validator_reports_each_schema_problem(mutate, needle):
    data = load()
    mutate(data)
    errors = registry.validate_registry(data)
    assert errors, "expected a validation error"
    assert any(needle in e for e in errors), errors


def test_validate_cli_exit_codes(tmp_path):
    ok = cli("grok_factory", "registry", "validate")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "registry: OK" in ok.stdout

    bad = load()
    bad["lanes"]["build"]["primary"] = "ghost"
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(bad))
    proc = cli("grok_factory.registry", "validate", "--registry", str(path), "--json")
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert any("ghost" in e for e in data["errors"])

    missing = cli("grok_factory", "registry", "validate", "--registry", str(tmp_path / "nope.json"))
    assert missing.returncode == 1
    assert "registry not found" in missing.stderr


# --- routing ------------------------------------------------------------------

def test_resolve_included_lanes_and_effort_by_size():
    data = load()
    build = registry.resolve_route("build", "S", registry=data)
    assert build["model"] == "composer-2.5"
    assert build["tier"] == "included"
    assert build["effort"] == ""
    assert build["supports_effort"] is False
    assert build["needs_approval"] is False
    assert build["fallback"] == "grok-4.7"
    assert registry.resolve_route("spec", "L", registry=data)["effort"] == "high"
    spec = registry.resolve_route("spec", "M", registry=data)
    assert spec["model"] == "grok-4.7"


def test_frontier_lane_falls_back_to_included_without_approval():
    data = load()
    ui = registry.resolve_route("ui", "M", registry=data)
    assert ui["requested_model"] == "gpt-6.3-astra"
    assert ui["downgraded_from"] == "gpt-6.3-astra"
    assert ui["model"] == "grok-4.7"
    assert ui["tier"] == "included"
    assert ui["needs_approval"] is False
    assert "not approved" in ui["reason"]


def test_frontier_allowed_returns_guardrails():
    data = load()
    ui = registry.resolve_route("ui", "L", allow_frontier=True, registry=data)
    assert ui["model"] == "gpt-6.3-astra"
    assert ui["tier"] == "frontier"
    assert ui["downgraded_from"] is None
    assert ui["guardrails"] == data["models"]["gpt-6.3-astra"]["guardrails"]
    assert ui["guardrails"]
    review = registry.resolve_route("high_stakes_review", "M", allow_frontier=True, registry=data)
    assert review["model"] == "gpt-6.3-astra"
    assert review["effort"] == "high"


def test_frontier_without_included_alternative_flags_approval():
    data = load()
    # Remove every included model that can do UI review-style work for the ui lane.
    for m in data["models"].values():
        if m["tier"] == "included":
            m["capabilities"] = [c for c in m["capabilities"] if c != "ui"]
    data["lanes"]["ui"]["fallback"] = "gpt-6.3-astra"  # invalid on purpose? fallback must differ
    # keep fallback different but not included-capable
    data["lanes"]["ui"]["fallback"] = "claude-opus-5.6"
    data["models"]["claude-opus-5.6"]["capabilities"].append("ui")
    # validator requires fallback capability ui, which we just added
    assert registry.validate_registry(data) == []
    ui = registry.resolve_route("ui", "M", registry=data)
    assert ui["model"] == "gpt-6.3-astra"
    assert ui["needs_approval"] is True
    assert ui["downgraded_from"] is None


def test_prefer_local_picks_local_model_and_fits_effort():
    data = load()
    bg = registry.resolve_route("local_background", "M", registry=data)
    assert bg["model"] == "local-fast"
    triage = registry.resolve_route("triage", "L", prefer_local=True, registry=data)
    assert triage["model"] == "local-fast"
    assert triage["tier"] == "local"
    assert triage["effort"] in data["models"]["local-fast"]["effort_levels"]
    assert triage["guardrails"]
    ui = registry.resolve_route("ui", "M", prefer_local=True, registry=data)
    assert ui["model"] != "local-fast"  # local-fast has no ui capability
    assert "no local model" in ui["reason"]


def test_resolve_unknown_lane_or_size():
    data = load()
    with pytest.raises(ValueError, match="unknown lane"):
        registry.resolve_route("deploy", "M", registry=data)
    with pytest.raises(ValueError, match="unknown size"):
        registry.resolve_route("build", "XL", registry=data)


def test_resolve_and_list_cli():
    listed = cli("grok_factory", "registry", "list")
    assert listed.returncode == 0, listed.stderr
    assert "grok-4.7" in listed.stdout and "claude-opus-5.6" in listed.stdout
    assert "local_background" in listed.stdout

    proc = cli("grok_factory", "registry", "resolve", "--lane", "ui", "--size", "M", "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["model"] == "grok-4.7" and data["downgraded_from"] == "gpt-6.3-astra"

    approved = cli("grok_factory.factory", "registry", "resolve", "--lane", "ui", "--size", "M", "--allow-frontier")
    assert approved.returncode == 0, approved.stderr
    assert "model: gpt-6.3-astra" in approved.stdout
    assert "guardrails:" in approved.stdout

    bad = cli("grok_factory", "registry", "resolve", "--lane", "deploy")
    assert bad.returncode == 2


# --- ledger -------------------------------------------------------------------

def test_ledger_schema_insert_and_validation(tmp_path):
    db = tmp_path / "nested" / "runs.db"
    run_id = ledger.record_run(db, model_id="grok-4.7", lane="build", holdout_passed=True,
                               scenarios_passed=10, scenarios_total=10, duration_sec=12.5)
    assert run_id == 1
    with closing(sqlite3.connect(db)) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(runs)")]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        row = conn.execute("SELECT recorded_at_utc, holdout_passed, model_id FROM runs").fetchone()
    assert "repo" in cols and "pr_url" in cols and "usage_before_pct" in cols
    assert version == ledger.SCHEMA_VERSION
    assert row[0].endswith("Z") and row[1] == 1 and row[2] == "grok-4.7"
    with pytest.raises(ValueError):
        ledger.record_run(db, model_id="grok-4.7", holdout_passed=True, scenarios_passed=3, scenarios_total=2)
    with pytest.raises(ValueError):
        ledger.record_run(db, model_id="", holdout_passed=True)


def test_model_stats_and_promotion_gate(tmp_path):
    db = tmp_path / "runs.db"
    assert ledger.model_stats(db) == []
    assert not db.exists()
    policy = {"min_runs": 8, "min_holdout_pass_rate": 0.9, "max_avg_retries": 1.0}
    # composer: 9 passes, 1 fail -> 90%, retries low -> eligible
    for i in range(9):
        ledger.record_run(db, model_id="composer-2.5", lane="build", holdout_passed=True, retries=0,
                          duration_sec=10, estimated_cost_usd=0.0)
    ledger.record_run(db, model_id="composer-2.5", lane="build", holdout_passed=False, retries=1,
                      duration_sec=20, estimated_cost_usd=0.0)
    # grok: 4 runs only -> blocked on min_runs
    for i in range(4):
        ledger.record_run(db, model_id="grok-4.7", lane="build", holdout_passed=True, retries=0)
    # astra: 8 runs, 6 passes -> 75%, and expensive failures count toward cost per pass
    for i in range(6):
        ledger.record_run(db, model_id="gpt-6.3-astra", lane="ui", holdout_passed=True, estimated_cost_usd=0.5)
    for i in range(2):
        ledger.record_run(db, model_id="gpt-6.3-astra", lane="ui", holdout_passed=False, retries=3,
                          estimated_cost_usd=0.5)

    stats = {(s["model_id"], s["lane"]): s for s in ledger.model_stats(db, policy)}
    comp = stats[("composer-2.5", "build")]
    assert comp["runs"] == 10 and comp["passed"] == 9
    assert comp["holdout_pass_rate"] == pytest.approx(0.9)
    assert comp["avg_retries"] == pytest.approx(0.1)
    assert comp["avg_duration_sec"] == pytest.approx(11.0)
    assert comp["promotion_eligible"] is True
    assert comp["promotion_blockers"] == []

    grok = stats[("grok-4.7", "build")]
    assert grok["promotion_eligible"] is False
    assert any("min_runs" in b for b in grok["promotion_blockers"])

    astra = stats[("gpt-6.3-astra", "ui")]
    assert astra["holdout_pass_rate"] == pytest.approx(0.75)
    assert astra["cost_per_passing_slice_usd"] == pytest.approx(4.0 / 6.0)
    assert astra["promotion_eligible"] is False
    assert any("pass rate" in b for b in astra["promotion_blockers"])

    no_policy = ledger.model_stats(db)
    assert all(s["promotion_eligible"] is None for s in no_policy)


def test_stats_and_record_cli(tmp_path):
    db = tmp_path / "runs.db"
    empty = cli("grok_factory", "registry", "stats", "--db", str(db))
    assert empty.returncode == 0, empty.stderr
    assert "no runs recorded yet" in empty.stdout
    assert not db.exists()

    rec = cli("grok_factory", "registry", "record", "--db", str(db), "--model", "grok-4.7",
              "--lane", "build", "--passed", "--scenarios-passed", "10", "--scenarios-total", "10",
              "--duration", "8.2", "--json")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    assert json.loads(rec.stdout)["id"] == 1

    fail = cli("grok_factory", "registry", "record", "--db", str(db), "--model", "composer-2.5",
               "--lane", "build", "--failed", "--retries", "2")
    assert fail.returncode == 0, fail.stderr

    stats = cli("grok_factory", "registry", "stats", "--db", str(db), "--json")
    assert stats.returncode == 0, stats.stderr
    rows = json.loads(stats.stdout)["stats"]
    assert {r["model_id"] for r in rows} == {"grok-4.7", "composer-2.5"}
    grok = next(r for r in rows if r["model_id"] == "grok-4.7")
    assert grok["holdout_pass_rate"] == 1.0
    assert grok["promotion_eligible"] is False

    text = cli("grok_factory", "registry", "stats", "--db", str(db))
    assert "promotion gate" in text.stdout
    assert "composer-2.5" in text.stdout


def test_ledger_path_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv("GROK_FACTORY_LEDGER_DB", raising=False)
    assert ledger.db_path(root=tmp_path) == tmp_path / ".grok-factory" / "runs.db"
    monkeypatch.setenv("GROK_FACTORY_LEDGER_DB", str(tmp_path / "env.db"))
    assert ledger.db_path(root=tmp_path) == tmp_path / "env.db"
    assert ledger.db_path(tmp_path / "flag.db", root=tmp_path) == tmp_path / "flag.db"
    assert ".grok-factory/" in (ROOT / ".gitignore").read_text()


@pytest.mark.skipif(os.environ.get("GROK_FACTORY_INNER") == "1", reason="nested inside a factory verify run")
def test_factory_verify_records_to_ledger_when_enabled(tmp_path):
    db = tmp_path / "runs.db"
    off = cli("grok_factory", "verify", "--suite", "expense-tracker", "--db", str(db))
    assert off.returncode == 0, off.stdout + off.stderr
    assert not db.exists()

    on = cli("grok_factory", "verify", "--suite", "expense-tracker", "--ledger", "--db", str(db),
             "--model", "grok-4.7", "--json")
    assert on.returncode == 0, on.stdout + on.stderr
    data = json.loads(on.stdout)
    assert data["ledger"]["recorded"] is True
    rows = ledger.model_stats(db)
    assert len(rows) == 1
    assert rows[0]["model_id"] == "grok-4.7"
    assert rows[0]["scenarios_total"] >= 10
    assert rows[0]["holdout_pass_rate"] == 1.0

    env_on = cli("grok_factory", "verify", "--suite", "expense-tracker", "--db", str(db),
                 env={"GROK_FACTORY_LEDGER": "1"})
    assert env_on.returncode == 0, env_on.stdout + env_on.stderr
    assert "ledger: recorded run 2" in env_on.stdout


def test_dry_run_does_not_write_ledger(tmp_path):
    db = tmp_path / "runs.db"
    log, code = factory.run_slice(ROOT / "examples" / "expense-tracker" / "spec.md", "1", dry_run=True,
                                  root=ROOT, runs_dir=tmp_path / "runs", record=True, db=db)
    assert code == 0
    assert "ledger" not in log
    assert not db.exists()


def test_grok5_pending_not_used_by_resolve_or_included_fallback():
    data = load()
    g5 = data["models"]["grok-5-beta"]
    assert g5.get("status") == "pending-acceptance"
    assert g5["effort_acceptance"]["high"] == "pending-acceptance"
    scratch = json.loads(json.dumps(data))
    scratch["lanes"]["build"]["primary"] = "grok-5-beta"
    route = registry.resolve_route("build", "M", registry=scratch)
    assert route["model"] != "grok-5-beta"
    assert route["model"] in ("composer-2.5", "grok-4.7")
    assert registry.model_routable(g5) is False
    assert registry.model_routable(g5, allow_pending=True) is True


def test_registry_rejects_invalid_model_status(tmp_path):
    bad = load()
    bad["models"]["grok-4.7"]["status"] = "experimental"
    errors = registry.validate_registry(bad)
    assert any("status" in e for e in errors)


def test_legacy_models_example_still_routes():
    from grok_factory import router
    cfg, source = router.load_config(ROOT / "config" / "models.example.json")
    assert router.route("build", "M", "normal", False, cfg)["model"] == "grok-4.7"
    notes = " ".join(json.loads((ROOT / "config" / "models.example.json").read_text()).get("notes", []))
    assert "model_registry.json" in notes
