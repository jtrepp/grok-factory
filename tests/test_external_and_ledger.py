"""External-repo runner, effort passthrough, ledger migration and update."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from grok_factory import external, factory, ledger, registry

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SPEC = ROOT / "examples" / "expense-tracker" / "spec.md"
NOOP_TEST_CMD = sys.executable + ' -c "pass"'


def cli(*args: str, cwd: Path = ROOT, env: dict[str, str] | None = None):
    full_env = dict(os.environ, PYTHONPATH=str(SRC), PYTHONDONTWRITEBYTECODE="1")
    full_env.pop("GROK_FACTORY_PACER", None)
    full_env.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", *args], cwd=str(cwd), env=full_env,
        capture_output=True, text=True, timeout=300,
    )


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        cwd=str(cwd), check=True, capture_output=True, text=True,
    )


V1_COLUMNS = [
    "id", "recorded_at_utc", "spec_name", "slice_id", "lane", "size", "model_id", "effort",
    "holdout_passed", "scenarios_passed", "scenarios_total", "retries", "duration_sec",
    "estimated_cost_usd", "notes",
]


def test_composer_resolve_has_no_effort():
    data = json.loads((ROOT / "config" / "model_registry.json").read_text())
    build = registry.resolve_route("build", "M", registry=data)
    assert build["model"] == "composer-2.5"
    assert build["effort"] == ""
    assert build["supports_effort"] is False


def test_grok_resolve_has_registry_effort():
    data = json.loads((ROOT / "config" / "model_registry.json").read_text())
    spec = registry.resolve_route("spec", "L", registry=data)
    assert spec["model"] == "grok-4.7"
    assert spec["effort"] == "high"
    assert spec["supports_effort"] is True


@pytest.mark.parametrize("size,expected", [("S", "medium"), ("M", "medium"), ("L", "high")])
def test_spec_lane_grok_command_effort_by_size(tmp_path, size, expected):
    route = external.resolve_for_external(ROOT, "spec", size, allow_frontier=False, effort_override="")
    cmd = external.build_grok_command(
        prompt="hello",
        model=route["model"],
        effort=route["effort"],
        cwd=tmp_path,
        supports_effort=route["supports_effort"],
    )
    assert route["model"] == "grok-4.7"
    assert cmd[cmd.index("--effort") + 1] == expected


@pytest.mark.parametrize("size", ["S", "M", "L"])
def test_high_stakes_review_effort_high_all_sizes(tmp_path, size):
    route = external.resolve_for_external(
        ROOT, "high_stakes_review", size, allow_frontier=False, effort_override="",
    )
    assert route["model"] == "grok-4.7"
    cmd = external.build_grok_command(
        prompt="review",
        model=route["model"],
        effort=route["effort"],
        cwd=tmp_path,
        supports_effort=route["supports_effort"],
    )
    assert cmd[cmd.index("--effort") + 1] == "high"


def test_effort_override_wins_over_size_default():
    route = external.resolve_for_external(ROOT, "spec", "L", allow_frontier=False, effort_override="low")
    assert route["effort"] == "low"


def test_no_lane_default_effort_is_max():
    data = json.loads((ROOT / "config" / "model_registry.json").read_text())
    for lane_cfg in data["lanes"].values():
        for effort in lane_cfg["default_effort_by_size"].values():
            assert effort != "max"


def test_workflow_benchmark_slices_excluded_from_model_stats(tmp_path):
    db = tmp_path / "runs.db"
    prefixes = ledger.BENCHMARK_SLICE_PREFIXES_DEFAULT
    ledger.record_run(
        db, model_id="grok-4.7", lane="build", holdout_passed=True, slice_id="factory-real-slice",
    )
    ledger.record_run(
        db,
        model_id="grok-4.7",
        lane="build",
        holdout_passed=True,
        slice_id="workflow-benchmark-grok-4.7-build-infra",
    )
    stats = ledger.model_stats(db, exclude_slice_prefixes=prefixes)
    assert len(stats) == 1
    assert stats[0]["runs"] == 1
    assert stats[0]["passed"] == 1


def test_grok_command_omits_effort_for_composer(tmp_path):
    cmd = external.build_grok_command(
        prompt="hello", model="composer-2.5", effort="", cwd=tmp_path, supports_effort=False,
    )
    assert "--effort" not in cmd
    assert "-m" in cmd and "composer-2.5" in cmd


def test_grok_command_includes_effort_for_grok(tmp_path):
    cmd = external.build_grok_command(
        prompt="hello", model="grok-4.7", effort="high", cwd=tmp_path, supports_effort=True,
    )
    assert cmd[cmd.index("--effort") + 1] == "high"


def test_spec_slice_build_uses_registry_effort_for_routed_model(tmp_path):
    spec = factory.parse_spec(SPEC)
    sl = factory.find_slice(spec, "1")
    route = factory.route_model(ROOT, sl)
    effort, supports = registry.grok_effort_for_model(
        route["model"], factory.lane_for_slice(sl), sl["size"], root=ROOT, fallback_effort=route["effort"],
    )
    cmd = external.build_grok_command(
        prompt="build", model=route["model"], effort=effort, cwd=tmp_path, supports_effort=supports,
        deny=["Edit(holdouts/**)"],
    )
    assert route["model"] == "grok-4.7"
    assert "--effort" in cmd
    assert cmd[cmd.index("--effort") + 1] == effort


@pytest.fixture
def minimal_external_repo(tmp_path):
    repo = tmp_path / "target"
    repo.mkdir()
    (repo / "README.md").write_text("target repo\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "start")
    return repo


@pytest.fixture
def external_repo_with_pytest(tmp_path):
    repo = tmp_path / "target"
    repo.mkdir()
    (repo / "tests").mkdir()
    (repo / "tests" / "test_sample.py").write_text("def test_ok(): pass\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "start")
    return repo


def test_external_run_dry_run_prints_command(external_repo_with_pytest, tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("Build the thing.\n")
    log, code = external.run_external_repo(
        repo=external_repo_with_pytest,
        branch="cos/test-slice",
        lane="build",
        size="S",
        brief=brief,
        dry_run=True,
        factory_root=ROOT,
        db=tmp_path / "runs.db",
    )
    assert code == 0
    assert "composer-2.5" in log["grok_cmd"]
    assert "--effort" not in log["grok_cmd"]
    assert str(external_repo_with_pytest) in log["grok_cmd"]
    assert log["test_cmd"] == sys.executable + " -m pytest -q"


def test_external_run_executes_fake_grok(minimal_external_repo, tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("noop\n")
    db = tmp_path / "runs.db"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log_file = tmp_path / "grok.log"
    fake = fake_bin / "grok"
    fake.write_text(
        "#!/bin/sh\n"
        "echo \"$@\" >> " + str(log_file) + "\n"
        "echo ok\n"
    )
    fake.chmod(0o755)
    env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))

    proc = subprocess.run(
        [sys.executable, "-m", "grok_factory.factory", "run",
         "--repo", str(minimal_external_repo), "--branch", "cos/ext-run",
         "--lane", "spec", "--size", "M", "--brief", str(brief),
         "--slice", "slice-42",
         "--test-cmd", sys.executable + " -c \"print(1)\"",
         "--db", str(db),
         "--json"],
        cwd=str(ROOT),
        env=dict(env, PYTHONPATH=str(SRC)),
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["route"]["model"] == "grok-4.7"
    assert data["ledger"]["recorded"] is True
    assert data["slice_id"] == "slice-42"
    invoc = log_file.read_text()
    assert "grok-4.7" in invoc
    assert "--effort" in invoc and "medium" in invoc
    assert str(minimal_external_repo) in invoc
    branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=str(minimal_external_repo),
        capture_output=True, text=True, check=True,
    )
    assert branch.stdout.strip() == "cos/ext-run"
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute("SELECT slice_id FROM runs WHERE id = 1").fetchone()
        assert row[0] == "slice-42"
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1


def test_failed_build_still_records_ledger_row(minimal_external_repo, tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("fail\n")
    db = tmp_path / "runs.db"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "grok"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))
    proc = subprocess.run(
        [sys.executable, "-m", "grok_factory.factory", "run",
         "--repo", str(minimal_external_repo), "--branch", "cos/fail",
         "--lane", "build", "--size", "S", "--brief", str(brief),
         "--test-cmd", NOOP_TEST_CMD,
         "--db", str(db), "--json"],
        cwd=str(ROOT),
        env=dict(env, PYTHONPATH=str(SRC)),
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["ledger"]["recorded"] is True
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute("SELECT holdout_passed, notes FROM runs WHERE id = 1").fetchone()
    assert row[0] == 0
    assert "grok build exit" in row[1]


def test_prepare_external_refuses_dirty_tree_before_checkout(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "base.txt").write_text("ok\n")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "cos/x")
    (repo / "dirty.txt").write_text("dirty\n")
    err, code = external.prepare_external_branch(repo, "cos/x")
    assert code == external.EXIT_FAILED
    assert err and "uncommitted" in err
    cur = subprocess.run(
        ["git", "branch", "--show-current"], cwd=str(repo), capture_output=True, text=True, check=True,
    )
    assert cur.stdout.strip() == "main"
    co = subprocess.run(
        ["git", "show", "cos/x:base.txt"], cwd=str(repo), capture_output=True, text=True,
    )
    assert co.returncode == 0


def test_prepare_external_accepts_git_linked_worktree(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    (main / "README.md").write_text("hi\n")
    _git(main, "add", "README.md")
    _git(main, "commit", "-q", "-m", "init")
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", str(linked), "-b", "cos/linked")
    assert external.is_git_repository(linked)
    err, code = external.prepare_external_branch(linked, "cos/linked")
    assert err is None and code == 0


def test_detect_prefers_node_run_tests_mjs(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "run-tests.mjs").write_text("console.log('372 passed, 0 failed')\n")
    (repo / "tests" / "test_sample.py").write_text("def test_x(): pass\n")

    def fake_which(name: str):
        if name == "node":
            return "/usr/bin/node"
        return shutil.which(name)

    monkeypatch.setattr(external.shutil, "which", fake_which)
    assert external.detect_test_command(repo) == "node tests/run-tests.mjs"


def test_tests_unknown_when_pytest_not_runnable(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_x.py").write_text("def test_x(): pass\n")
    monkeypatch.setattr(external, "pytest_importable", lambda _py: False)
    assert external.detect_test_command(repo) is None
    ran, exit_code, summary = external.run_test_command("python3 -m pytest -q", repo)
    assert not ran
    assert summary == external.UNKNOWN_TESTS
    assert exit_code == 0


def test_run_cancellable_drains_large_stdout_and_stderr(tmp_path):
    script = tmp_path / "big_output.py"
    script.write_text(
        "import sys\n"
        "sys.stdout.write('o' * 200000)\n"
        "sys.stderr.write('e' * 200000)\n"
    )
    active: list[subprocess.Popen[str] | None] = [None]
    res = external._run_cancellable(
        [sys.executable, str(script)],
        tmp_path,
        None,
        30,
        active=active,
    )
    assert res["exit"] == 0
    assert len(res["stdout"]) == 200000
    assert len(res["stderr"]) == 200000


def test_run_cancellable_staged_flush_stdout_stderr(tmp_path):
    script = tmp_path / "staged_output.py"
    script.write_text(
        "import sys, time\n"
        "sys.stdout.write('abc')\n"
        "sys.stdout.flush()\n"
        "time.sleep(0.2)\n"
        "sys.stdout.write('def')\n"
        "sys.stdout.flush()\n"
        "sys.stderr.write('12')\n"
        "sys.stderr.flush()\n"
        "time.sleep(0.2)\n"
        "sys.stderr.write('34')\n"
        "sys.stderr.flush()\n"
    )
    active: list[subprocess.Popen[str] | None] = [None]
    res = external._run_cancellable(
        [sys.executable, str(script)],
        tmp_path,
        None,
        30,
        active=active,
    )
    assert res["exit"] == 0
    assert res["stdout"] == "abcdef"
    assert res["stderr"] == "1234"


def test_run_cancellable_timeout_returns_127(tmp_path):
    script = tmp_path / "slow.py"
    script.write_text("import time\ntime.sleep(10)\n")
    active: list[subprocess.Popen[str] | None] = [None]
    res = external._run_cancellable(
        [sys.executable, str(script)],
        tmp_path,
        None,
        1,
        active=active,
    )
    assert res["exit"] == 127
    assert res["stderr"] == "TimeoutExpired: command timed out"


def test_migration_idempotent_and_preserves_v1_rows(tmp_path):
    db = tmp_path / "runs.db"
    ledger.create_v1_database(db)
    rows_in = [
        ("2026-01-01T00:00:00Z", "spec-a", "1", "build", "S", "grok-4.7", "high",
         1, 10, 10, 0, 12.5, 0.0, "note"),
        ("2026-01-02T00:00:00Z", "spec-b", "2", "ui", "M", "composer-2.5", "",
         0, 0, 10, 1, 8.0, 0.0, "fail"),
    ]
    with closing(sqlite3.connect(db)) as conn:
        for row in rows_in:
            conn.execute(
                "INSERT INTO runs (recorded_at_utc, spec_name, slice_id, lane, size, model_id, effort,"
                " holdout_passed, scenarios_passed, scenarios_total, retries, duration_sec,"
                " estimated_cost_usd, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                row,
            )
        conn.commit()

    ledger.connect(db)
    ledger.connect(db)
    with closing(sqlite3.connect(db)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        cols = [r[1] for r in conn.execute("PRAGMA table_info(runs)")]
        out = conn.execute(
            "SELECT " + ", ".join(V1_COLUMNS) + " FROM runs ORDER BY id"
        ).fetchall()
    assert version == ledger.SCHEMA_VERSION
    assert "repo" in cols and "pr_url" in cols
    assert out == [(i + 1, *r) for i, r in enumerate(rows_in)]


def test_live_style_v1_migration_keeps_eight_rows_intact(tmp_path):
    db = tmp_path / "runs.db"
    ledger.create_v1_database(db)
    sample_notes = "backfill PR #2"
    with closing(sqlite3.connect(db)) as conn:
        for i in range(1, 9):
            conn.execute(
                "INSERT INTO runs (recorded_at_utc, spec_name, slice_id, lane, size, model_id, effort,"
                " holdout_passed, scenarios_passed, scenarios_total, retries, duration_sec,"
                " estimated_cost_usd, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "2026-12-31T18:59:28Z", "rf-calculators", "pr" + str(i), "build", "S",
                    "grok-4.7", "high", 1, 100 + i, 100 + i, 0, float(i * 10), 0.0, sample_notes + str(i),
                ),
            )
        conn.commit()
        before = {
            rid: conn.execute(
                "SELECT " + ", ".join(V1_COLUMNS) + " FROM runs WHERE id = ?", (rid,)
            ).fetchone()
            for rid in range(1, 9)
        }
    ledger.connect(db)
    with closing(sqlite3.connect(db)) as conn:
        for rid in range(1, 9):
            after = conn.execute(
                "SELECT " + ", ".join(V1_COLUMNS) + " FROM runs WHERE id = ?", (rid,)
            ).fetchone()
            assert after == before[rid]


def test_ledger_db_uses_main_checkout_not_linked_worktree(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    (main / "holdouts").mkdir()
    (main / "pyproject.toml").write_text("[project]\nname='factory'\n")
    _git(main, "add", "-A")
    _git(main, "commit", "-q", "-m", "init")
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", str(linked), "-b", "dev")
    db_main = ledger.db_path(root=main)
    db_linked = ledger.db_path(root=linked)
    assert db_main == main / ".grok-factory" / "runs.db"
    assert db_linked == db_main


def test_ledger_update_command(tmp_path):
    db = tmp_path / "runs.db"
    run_id = ledger.record_run(db, model_id="grok-4.7", lane="build", holdout_passed=True)
    proc = cli(
        "grok_factory", "registry", "update", "--db", str(db), "--id", str(run_id),
        "--pr-url", "https://github.com/org/repo/pull/1", "--merge-sha", "abc1234",
        "--retries", "1", "--tests-after", "20 passed", "--retro-path", "/tmp/retro.md",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT pr_url, merge_sha, retries, tests_after, retro_path FROM runs WHERE id = ?",
            (run_id,),
        ).fetchone()
    assert row == (
        "https://github.com/org/repo/pull/1", "abc1234", 1, "20 passed", "/tmp/retro.md",
    )

    bad = cli("grok_factory", "registry", "update", "--db", str(db), "--id", str(run_id),
              "--pr-url", "not-a-url")
    assert bad.returncode == 2


def test_migration_v2_database_preserves_rows(tmp_path):
    db = tmp_path / "runs.db"
    ledger.create_v1_database(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO runs (recorded_at_utc, spec_name, slice_id, lane, size, model_id, effort,"
            " holdout_passed, scenarios_passed, scenarios_total, retries, duration_sec,"
            " estimated_cost_usd, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-01-01T00:00:00Z", "s", "1", "build", "S", "grok-4.7", "", 1, 1, 1, 0, 1.0, 0.0, "ok"),
        )
        conn.commit()
    ledger.connect(db)
    with closing(sqlite3.connect(db)) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
        row = conn.execute("SELECT status, notes FROM runs WHERE id = 1").fetchone()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert "status" in cols and "heartbeat_at_utc" in cols and "runner_pid" in cols
    assert row[0] == "" and row[1] == "ok"
    assert version == ledger.SCHEMA_VERSION


def _fake_grok_script(tmp_path, body: str) -> Path:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "grok"
    usage_stub = (
        '#!/bin/sh\n'
        'if [ "$1" = "usage" ]; then echo \'{"usedPercent": 1}\'; exit 0; fi\n'
        + body
        + "\n"
    )
    fake.write_text(usage_stub)
    fake.chmod(0o755)
    return fake_bin


def test_ledger_running_row_during_grok_then_finalized(minimal_external_repo, tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("work\n")
    db = tmp_path / "runs.db"
    check_py = tmp_path / "check_running.py"
    check_py.write_text(
        "import sqlite3, sys\n"
        "db = sys.argv[1]\n"
        "row = sqlite3.connect('file:' + db + '?mode=ro', uri=True).execute("
        "'SELECT status FROM runs ORDER BY id DESC LIMIT 1').fetchone()\n"
        "if row and row[0] == 'running':\n"
        "    print('saw-running')\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n"
    )
    fake_bin = _fake_grok_script(
        tmp_path,
        sys.executable + " " + str(check_py) + " " + str(db) + "\necho done",
    )
    env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))
    proc = subprocess.run(
        [sys.executable, "-m", "grok_factory.factory", "run",
         "--repo", str(minimal_external_repo), "--branch", "cos/lifecycle",
         "--lane", "build", "--size", "S", "--brief", str(brief),
         "--test-cmd", NOOP_TEST_CMD,
         "--db", str(db), "--json"],
        cwd=str(ROOT), env=dict(env, PYTHONPATH=str(SRC)),
        capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "saw-running" in (proc.stdout + proc.stderr)
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute("SELECT status, holdout_passed FROM runs WHERE id = 1").fetchone()
        count = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    assert row[0] == ledger.RUN_STATUS_COMPLETED
    assert row[1] == 1
    assert count == 1


def test_heartbeat_updates_while_running(minimal_external_repo, tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "HEARTBEAT_INTERVAL_SEC", 0.05)
    brief = tmp_path / "brief.md"
    brief.write_text("hb\n")
    db = tmp_path / "runs.db"
    fake_bin = _fake_grok_script(tmp_path, "sleep 0.25\necho ok")
    env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))
    proc = subprocess.run(
        [sys.executable, "-m", "grok_factory.factory", "run",
         "--repo", str(minimal_external_repo), "--branch", "cos/hb",
         "--lane", "build", "--size", "S", "--brief", str(brief),
         "--test-cmd", NOOP_TEST_CMD,
         "--db", str(db), "--json"],
        cwd=str(ROOT), env=dict(env, PYTHONPATH=str(SRC)),
        capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    with closing(sqlite3.connect(db)) as conn:
        started, heartbeat = conn.execute(
            "SELECT started_at_utc, heartbeat_at_utc FROM runs WHERE id = 1"
        ).fetchone()
    assert started and heartbeat and heartbeat >= started


def test_pacer_no_go_skips_repo_and_ledger(minimal_external_repo, tmp_path, monkeypatch):
    hook = tmp_path / "no_go.py"
    hook.write_text("import json\nprint(json.dumps({'go': False}))\n")
    monkeypatch.setenv("GROK_FACTORY_PACER", sys.executable + " " + str(hook))
    brief = tmp_path / "brief.md"
    brief.write_text("nope\n")
    db = tmp_path / "runs.db"
    before = subprocess.run(
        ["git", "branch", "--show-current"], cwd=str(minimal_external_repo),
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    log, code = external.run_external_repo(
        repo=minimal_external_repo,
        branch="cos/pacer-stop",
        lane="build",
        size="S",
        brief=brief,
        factory_root=ROOT,
        db=db,
    )
    assert code == external.EXIT_FAILED
    assert "NO-GO" in log.get("pacer_message", "")
    after = subprocess.run(
        ["git", "branch", "--show-current"], cwd=str(minimal_external_repo),
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert after == before
    assert not db.is_file()


def test_pacer_go_proceeds(minimal_external_repo, tmp_path, monkeypatch):
    hook = tmp_path / "go.py"
    hook.write_text("import json\nprint(json.dumps({'go': True, 'pct_used': 10}))\n")
    monkeypatch.setenv("GROK_FACTORY_PACER", sys.executable + " " + str(hook))
    brief = tmp_path / "brief.md"
    brief.write_text("go\n")
    db = tmp_path / "runs.db"
    fake_bin = _fake_grok_script(tmp_path, "echo ok")
    env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))
    proc = subprocess.run(
        [sys.executable, "-m", "grok_factory.factory", "run",
         "--repo", str(minimal_external_repo), "--branch", "cos/pacer-go",
         "--lane", "build", "--size", "S", "--brief", str(brief),
         "--test-cmd", NOOP_TEST_CMD,
         "--db", str(db), "--json"],
        cwd=str(ROOT), env=dict(env, PYTHONPATH=str(SRC)),
        capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert "GO" in data.get("pacer_message", "")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1


def test_permission_denied_output_fails_despite_exit_zero(minimal_external_repo, tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("perm\n")
    db = tmp_path / "runs.db"
    msg = 'permission required: Write foo was not run, as a headless run cannot ask for approval'
    fake_bin = _fake_grok_script(tmp_path, "echo '" + msg + "'\nexit 0")
    env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))
    proc = subprocess.run(
        [sys.executable, "-m", "grok_factory.factory", "run",
         "--repo", str(minimal_external_repo), "--branch", "cos/perm",
         "--lane", "build", "--size", "S", "--brief", str(brief),
         "--test-cmd", NOOP_TEST_CMD,
         "--db", str(db), "--json"],
        cwd=str(ROOT), env=dict(env, PYTHONPATH=str(SRC)),
        capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    with closing(sqlite3.connect(db)) as conn:
        status, notes = conn.execute("SELECT status, notes FROM runs WHERE id = 1").fetchone()
    assert status == ledger.RUN_STATUS_FAILED
    assert "permission" in notes.lower()


def test_dirty_tree_refused_records_status_refused(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "f.txt").write_text("x\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", "c")
    (repo / "dirty.txt").write_text("d\n")
    brief = tmp_path / "brief.md"
    brief.write_text("brief\n")
    db = tmp_path / "runs.db"
    log, code = external.run_external_repo(
        repo=repo,
        branch="cos/new",
        lane="build",
        size="S",
        brief=brief,
        factory_root=ROOT,
        db=db,
    )
    assert code == external.EXIT_FAILED
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute("SELECT status, notes FROM runs WHERE id = 1").fetchone()
    assert row[0] == ledger.RUN_STATUS_REFUSED
    assert "uncommitted" in row[1]


def test_running_rows_excluded_from_model_stats(tmp_path):
    db = tmp_path / "runs.db"
    ledger.start_run(db, model_id="grok-4.7", lane="build", started_at_utc="2026-01-01T00:00:00Z")
    ledger.record_run(db, model_id="grok-4.7", lane="build", holdout_passed=False,
                      status=ledger.RUN_STATUS_FAILED)
    stats = ledger.model_stats(db)
    assert len(stats) == 1
    assert stats[0]["runs"] == 1


def test_ledger_running_row_during_baseline_tests(minimal_external_repo, tmp_path, monkeypatch):
    brief = tmp_path / "brief.md"
    brief.write_text("baseline\n")
    db = tmp_path / "runs.db"
    obs = tmp_path / "ledger_obs.jsonl"
    snap = tmp_path / "snap_ledger.py"
    snap.write_text(
        "import json, sqlite3, sys\n"
        "from pathlib import Path\n"
        "db, out = sys.argv[1], Path(sys.argv[2])\n"
        "conn = sqlite3.connect('file:' + db + '?mode=ro', uri=True)\n"
        "rows = [\n"
        "    {'status': r[0], 'heartbeat_at_utc': r[1]}\n"
        "    for r in conn.execute(\n"
        "        'SELECT status, heartbeat_at_utc FROM runs ORDER BY id'\n"
        "    ).fetchall()\n"
        "]\n"
        "conn.close()\n"
        "with out.open('a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(rows) + '\\n')\n"
    )
    test_cmd = sys.executable + " " + str(snap) + " " + str(db) + " " + str(obs)
    fake_bin = _fake_grok_script(tmp_path, "echo ok")
    env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("GROK_FACTORY_PACER", "")
    proc = subprocess.run(
        [sys.executable, "-m", "grok_factory.factory", "run",
         "--repo", str(minimal_external_repo), "--branch", "cos/baseline-visible",
         "--lane", "build", "--size", "S", "--brief", str(brief),
         "--test-cmd", test_cmd,
         "--db", str(db), "--json"],
        cwd=str(ROOT), env=dict(env, PYTHONPATH=str(SRC)),
        capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = [ln for ln in obs.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2, "test-cmd should run before and after the build"
    before_rows = json.loads(lines[0])
    after_rows = json.loads(lines[1])
    assert any(r["status"] == ledger.RUN_STATUS_RUNNING for r in before_rows), (
        "ledger row was not running during baseline tests"
    )
    assert any(r["status"] == ledger.RUN_STATUS_RUNNING for r in after_rows), (
        "ledger row was not running during post-build tests"
    )


def test_sigterm_terminates_runner_promptly(minimal_external_repo, tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("sigterm\n")
    db = tmp_path / "runs.db"
    pid_file = tmp_path / "grok_child.pid"
    fake_bin = _fake_grok_script(tmp_path, "echo $$ > " + str(pid_file) + "\nsleep 300")
    env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))
    proc = subprocess.Popen(
        [sys.executable, "-m", "grok_factory.factory", "run",
         "--repo", str(minimal_external_repo), "--branch", "cos/sigterm",
         "--lane", "build", "--size", "S", "--brief", str(brief),
         "--test-cmd", NOOP_TEST_CMD,
         "--db", str(db), "--json"],
        cwd=str(ROOT), env=dict(env, PYTHONPATH=str(SRC)),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True,
    )
    try:
        for _ in range(200):
            if pid_file.is_file():
                break
            time.sleep(0.05)
        else:
            raise AssertionError("grok build did not start before SIGTERM")

        proc.send_signal(signal.SIGTERM)
        t0 = time.monotonic()
        stdout, stderr = proc.communicate(timeout=5)
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, "runner did not exit promptly after SIGTERM"
        assert proc.returncode in (128 + signal.SIGTERM, -signal.SIGTERM, 1)
        combined = stdout + stderr
        assert combined or proc.returncode == 128 + signal.SIGTERM

        with closing(sqlite3.connect(db)) as conn:
            status, notes = conn.execute("SELECT status, notes FROM runs WHERE id = 1").fetchone()
        assert status == ledger.RUN_STATUS_FAILED
        assert "SIGTERM" in notes

        assert pid_file.is_file()
        child_pid = int(pid_file.read_text().strip())
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_spec_run_ledger_start_uses_grok_effort(monkeypatch, tmp_path):
    captured: dict[str, str] = {}

    def spy_start(self, **fields):  # type: ignore[no-untyped-def]
        captured.update(fields)
        self.run_id = 42
        return 42

    root = tmp_path / "proj"
    shutil.copytree(
        ROOT,
        root,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".factory-runs", ".factory-worktrees"),
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "baseline")

    monkeypatch.setattr(ledger.RunSession, "start", spy_start)
    monkeypatch.setattr(factory, "_run", lambda *args, **kwargs: {"exit": 0, "stdout": "", "stderr": ""})
    monkeypatch.setattr(
        factory,
        "run_verify",
        lambda *args, **kwargs: {
            "ok": True,
            "steps": [],
            "holdouts": {"ok": True, "scenarios_passed": 1, "scenarios_total": 1},
        },
    )
    monkeypatch.setenv("GROK_FACTORY_APPROVE_FRONTIER", "1")
    monkeypatch.setattr(
        factory,
        "pacer_status",
        lambda root: {"configured": False, "read": True, "go": True, "detail": ""},
    )

    runs_dir = tmp_path / "runs"
    log, code = factory.run_slice(
        root / "examples" / "expense-tracker" / "spec.md",
        "1",
        dry_run=False,
        root=root,
        runs_dir=runs_dir,
        record=True,
        db=tmp_path / "runs.db",
    )
    assert code in (factory.EXIT_OK, factory.EXIT_FAILED)
    assert captured.get("model_id")
    spec = factory.parse_spec(root / "examples" / "expense-tracker" / "spec.md")
    sl = factory.find_slice(spec, "1")
    effort, supports = registry.grok_effort_for_model(
        captured["model_id"],
        factory.lane_for_slice(sl),
        sl["size"],
        root=root,
        fallback_effort="medium",
    )
    assert captured.get("effort") == effort
    assert supports == (effort != "")