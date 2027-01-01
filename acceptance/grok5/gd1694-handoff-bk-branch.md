# Handoff conflict: main-branch detection must not trust BUILDKITE_BRANCH

Repo: grok_development, current directory. Leave changes uncommitted. Do not commit, push, merge, or open PRs. Do not touch financial-advisor/, health/, family files, root `HANDOFF.md`, or unrelated handoff tooling. Do not delete `GROK_*` from `os.environ` at test module import time.

## Problem

`scripts/handoff_conflict_check.py` uses `_on_main(repo)` to decide whether the working tree is on `main`. The current implementation treats `os.environ["BUILDKITE_BRANCH"] == "main"` as sufficient evidence of being on main. That is a retired Buildkite signal and can lie when leftover env vars are set on a slice branch checkout.

## Required behavior

1. Change `_on_main` so the **live** main-branch check is whether `git symbolic-ref HEAD` is `refs/heads/main` (or equivalent reliable git checkout signal). **Origin CI main-branch check is the git checkout.**
2. State in the docstring that **retired leftover Buildkite branch is not the live source** and must not be consulted for this decision.
3. Do not remove or weaken other handoff rules (Last updated cell, ready-list edits, `--against-merged-main` fetch behavior, finance exclusions). Do not edit root `HANDOFF.md` in this slice.
4. Leave unrelated helpers alone unless the shipped tests require a small import/doc tweak.

## Tests

Write `scripts/tests/test_handoff_conflict_check_buildkite_branch_origin_ci.py` first and run it before production edits. On the parent commit it must **fail** because `_on_main` still treats `BUILDKITE_BRANCH` as live, not because of import errors.

After your change, that module must pass under `pytest -q -p no:cacheprovider`. The scoring harness overlays this test file from the merge commit when grading your worktree.