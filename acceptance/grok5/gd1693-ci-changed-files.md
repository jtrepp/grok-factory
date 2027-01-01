# CI pipeline: do not treat BUILDKITE_BRANCH as the live diff branch

Repo: grok_development, current directory. Leave changes uncommitted. Do not commit, push, merge, or open PRs. Do not touch financial-advisor/, health/, family files, root `HANDOFF.md`, or unrelated CI paths. Tests must not call Buildkite. Do not delete `GROK_*` from `os.environ` at test module import time.

## Problem

`scripts/ci_pipeline.py` still reads `BUILDKITE_BRANCH` when computing which files changed for suite selection and uploads. Buildkite is retired; Origin CI drives CI. Stale Buildkite env vars must not choose the git ref we diff against.

## Required behavior

1. In `changed_files(run, env)` (and only what tests require elsewhere in this slice), stop using `BUILDKITE_BRANCH` / `env.get("BUILDKITE_BRANCH")` as the live branch source for diffs.
2. Document in the helper docstring that **Origin CI branch is the checkout**, and that **retired leftover Buildkite branch is not the live source**.
3. Keep existing behavior for:
   - `main` checkout → `git diff HEAD~1 HEAD`
   - feature branches → `diff_base(env)`, fetch `origin/<base>`, diff `origin/<base>...HEAD`, with the existing fallback to `origin/main...HEAD` when needed
4. Do not change suite-selection rules, lint wiring, `diff_base` semantics from item 391, or unrelated Buildkite upload helpers beyond what the shipped tests touch.

## Tests

Write `scripts/tests/test_ci_pipeline_changed_files_origin_ci.py` first (or ensure it exists on the tree) and run it before editing production code; it must **fail** on the parent commit because `changed_files` still references `BUILDKITE_BRANCH`, not because of import errors.

After your change, the same pytest module must pass. The scoring harness will overlay this test file from the merge commit when grading your worktree.