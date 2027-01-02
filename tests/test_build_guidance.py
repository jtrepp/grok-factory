"""Standard build guidance template and harness arms."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from grok_factory import build_guidance, external, factory
from grok_factory.acceptance import harness
from grok_factory.acceptance.sweep import PlannedRun
from grok_factory.acceptance.tasks import ACCEPTANCE_TASKS

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SPEC = ROOT / "examples" / "expense-tracker" / "spec.md"

POTETO_TWO_PARAGRAPHS = (
    "Do the hard, right thing. Reject workarounds, embrace the pain, and fix root causes. "
    "Caching, timeouts, limits, caps are a crutch until the code is fast.\n"
    "\n"
    "Push to the limits of physics. On hot paths and scale, never accept the first working result. "
    "Compute hardware limits in bandwidth, cycles, cores, or frame time, iterate hard until near them, "
    "and keep only measured gains. Leave cold bugfixes simple.\n"
)


def test_template_matches_independent_literal():
    blob = build_guidance.load_guidance_block()
    assert blob == POTETO_TWO_PARAGRAPHS


def test_apply_standard_inserts_scope_and_paragraphs_once():
    core = "Build the thing."
    out = build_guidance.apply_build_guidance(core, arm=None)
    assert build_guidance.SCOPE_SENTENCE in out
    assert POTETO_TWO_PARAGRAPHS.strip() in out
    assert out.index(build_guidance.SCOPE_SENTENCE) < out.index("Do the hard")
    again = build_guidance.apply_build_guidance(out, arm=None)
    assert again.count("Do the hard, right thing.") == 1


def test_off_arm_leaves_brief_and_grok_prompt_unchanged(tmp_path):
    brief = tmp_path / "b.md"
    brief.write_text("Only the task.\n", encoding="utf-8")
    env = {"GROK_FACTORY_GUIDANCE_ARM": "off"}
    with mock.patch.dict(os.environ, env, clear=False):
        log, code = external.run_external_repo(
            repo=tmp_path,
            branch="b",
            lane="build",
            size="S",
            brief=brief,
            dry_run=True,
            factory_root=ROOT,
        )
    assert code == 0
    prompt = log["grok_cmd"][log["grok_cmd"].index("-p") + 1]
    assert prompt == "Only the task."
    assert "Do the hard" not in prompt


def test_on_arm_prepends_once(tmp_path):
    task = ACCEPTANCE_TASKS[0]
    src = task.brief_path_for(ROOT)
    scratch = tmp_path / "scratch"
    on_brief = harness.brief_path_for_guidance_arm(ROOT, task, "on", scratch)
    text = on_brief.read_text(encoding="utf-8")
    assert text.startswith(POTETO_TWO_PARAGRAPHS.splitlines()[0])
    with mock.patch.dict(os.environ, {"GROK_FACTORY_GUIDANCE_ARM": "on"}, clear=False):
        log, code = external.run_external_repo(
            repo=tmp_path,
            branch="b",
            lane=task.lane,
            size=task.size,
            brief=on_brief,
            dry_run=True,
            factory_root=ROOT,
        )
    assert code == 0
    prompt = log["grok_cmd"][log["grok_cmd"].index("-p") + 1]
    assert prompt.count("Do the hard, right thing.") == 1
    assert build_guidance.SCOPE_SENTENCE not in prompt


def test_spec_and_external_normal_builds_include_guidance(tmp_path):
    sl = factory.find_slice(factory.parse_spec(SPEC), "1")
    prompt = factory.builder_prompt("examples/expense-tracker/spec.md", sl)
    assert build_guidance.SCOPE_SENTENCE in prompt
    assert "Do the hard, right thing." in prompt

    brief = tmp_path / "brief.md"
    brief.write_text("external slice work\n", encoding="utf-8")
    log, code = external.run_external_repo(
        repo=tmp_path,
        branch="work",
        lane="build",
        size="S",
        brief=brief,
        dry_run=True,
        factory_root=ROOT,
    )
    assert code == 0
    prompt = log["grok_cmd"][log["grok_cmd"].index("-p") + 1]
    assert build_guidance.SCOPE_SENTENCE in prompt
    assert "Do the hard, right thing." in prompt


def _simulate_from_fixture(name: str) -> dict[tuple[str, str, str], bool]:
    raw = json.loads((ROOT / "tests" / "fixtures" / name).read_text(encoding="utf-8"))
    return {(p[0], p[1], p[2]): bool(v) for k, v in raw.items() if len(p := k.split("|")) == 3}


@pytest.mark.parametrize("arm", ["off", "on"])
def test_harness_dry_run_records_guidance_arm(tmp_path, arm: str):
    results = tmp_path / "results"
    code = harness.execute_acceptance(
        factory_root=ROOT,
        results_dir=results,
        worktrees_dir=tmp_path / "wt",
        dry_run=True,
        simulate=_simulate_from_fixture("grok5_sweep_simulate_g47.json"),
        candidate_replace="grok-4.7",
        guidance_arm=arm,
    )
    assert code == harness.EXIT_OK
    payload = json.loads((results / "comparison.json").read_text(encoding="utf-8"))
    assert payload["guidance_arm"] == arm
    assert all(row["guidance_arm"] == arm for row in payload["comparison"])


def test_harness_both_runs_two_arms(tmp_path):
    results = tmp_path / "results"
    code = harness.execute_acceptance(
        factory_root=ROOT,
        results_dir=results / "off-only",
        worktrees_dir=tmp_path / "wt-off",
        dry_run=True,
        simulate={("rf8", "grok-4.7", "high"): True},
        candidate_replace="grok-4.7",
        guidance_arm="off",
    )
    assert code == harness.EXIT_OK
    code2 = harness.execute_acceptance(
        factory_root=ROOT,
        results_dir=results / "guidance-on",
        worktrees_dir=tmp_path / "wt-on",
        dry_run=True,
        simulate={("rf8", "grok-4.7", "high"): True},
        candidate_replace="grok-4.7",
        guidance_arm="on",
    )
    assert code2 == harness.EXIT_OK
    assert (results / "off-only" / "comparison.json").is_file()
    assert (results / "guidance-on" / "comparison.json").is_file()


def test_fake_runner_grok_prompt_off_vs_on(tmp_path, monkeypatch):
    captured: list[dict[str, str]] = []

    def fake_run(cmd, cwd=None, capture_output=True, text=True, timeout=7200, env=None):
        out = {
            "dry_run": True,
            "grok_cmd": ["grok", "-p", "PLACEHOLDER", "-m", "grok-4.7"],
            "route": {"model": "grok-4.7"},
        }
        if "--brief" in cmd:
            brief = Path(cmd[cmd.index("--brief") + 1])
            raw = brief.read_text(encoding="utf-8")
            arm_flag = (env or {}).get("GROK_FACTORY_GUIDANCE_ARM", "")
            arm = build_guidance.resolve_guidance_arm(arm_flag) if arm_flag else None
            prompt = build_guidance.apply_build_guidance(raw, arm=arm).strip()
            captured.append({"arm": arm_flag, "prompt": prompt})
            out["grok_cmd"][2] = prompt
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

    monkeypatch.setattr(harness.subprocess, "run", fake_run)
    from grok_factory.acceptance.registry_scratch import build_scratch_registry as real_build

    task = ACCEPTANCE_TASKS[0]
    run = PlannedRun(task.id, "grok-4.7", "high")
    reg = tmp_path / "r.json"
    monkeypatch.setattr(
        "grok_factory.acceptance.harness.build_scratch_registry",
        lambda fr, lane, model_id, dest, **kw: real_build(fr, lane=lane, model_id=model_id, dest=dest),
    )
    wt = tmp_path / "wt"
    wt.mkdir()
    scratch = tmp_path / "briefs"

    harness.run_factory_arm(
        ROOT, reg, task, run, wt, "br", dry_run=True, db_path=None,
        guidance_arm="off", brief_scratch_dir=scratch,
    )
    harness.run_factory_arm(
        ROOT, reg, task, run, wt, "br", dry_run=True, db_path=None,
        guidance_arm="on", brief_scratch_dir=scratch,
    )
    assert len(captured) == 2
    off_prompt = next(c["prompt"] for c in captured if c["arm"] == "off")
    on_prompt = next(c["prompt"] for c in captured if c["arm"] == "on")
    assert "Do the hard" not in off_prompt
    assert on_prompt.startswith("Do the hard, right thing.")