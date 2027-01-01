# Bound repeated merge-gate reruns when Origin CI is missing

Repo: grok_development, current directory. Leave changes uncommitted. Do not commit, push, merge, or open PRs. Do not touch financial-advisor/, health/, family files, root HANDOFF.md, or docs/grok-build-features.md. Tests must not call Origin. Do not delete GROK_* from os.environ at test module import time.

## Problem
Since PR #1699, scripts/merge_gate.py returns "rerun" when a PR head contains current main and has no Origin CI check. rerun_ci() pushes an empty commit. If Origin CI still does not appear, every drain poll (default 60 seconds; recent drain runs had a median gap of 1.32 minutes) pushes another empty rerun commit. Bound this loop.

## Required behavior
1. Use git history as the durable count; no separate state file.
2. When Origin CI is missing and the head contains current main:
   - If there is no previous rerun commit in the current chain, keep returning "rerun".
   - If one rerun commit already exists, push no more rerun commits.
   - After that rerun, while the latest commit on the head is less than 15 minutes old, return "wait".
   - After 15 minutes with still no Origin CI, return a refusal whose reason says "blocked: needs attention", names the head, and explains that Origin CI is still missing after one rerun. The queue must display this reason and skip that PR so later PRs can proceed.
3. Count rerun commits by walking the first-parent chain from the PR head. Recognize commits whose subject starts with "ci: re-run Origin CI" (the current automatic rerun is "ci: re-run Origin CI (previous build was cancelled)"; older manual ones also used this prefix). Also optionally verify the rerun commit is empty, i.e. has the same tree as its first parent.
   - Look only through the PR's own first-parent history not contained in the base branch.
   - Stop at a normal developer commit, so a new developer commit allows a fresh rerun.
   - If the gate merged main into the PR branch after a missing-CI rerun, continue along the first parent through that merge commit so the limit cannot be reset merely by main moving. A merge commit updates main and triggers CI itself; give the newest head the same 15-minute grace period.
   - Prefer a simple, reliable implementation. If you choose a slightly different traversal, explain it.
4. If the head is behind main and CI is missing, keep "behind" exactly as now. Green CI still passes only when the head contains main. Actual CI checks (pending, success, failure, cancelled) keep their existing behavior. Do not change Finance LGTM or override behavior. Never merge without green Origin CI.
5. Apply the same decision in both scripts/merge_gate.py main() (including --check-only and --dry-run) and scripts/merge_queue.py judge(), and any other local caller that evaluates PRs from git. A pure evaluate() can keep its default behavior for callers that pass only synthetic PRs, as long as all real entry points enforce the guard.
6. Do not make the blocked refusal a sticky skip that prevents recovery if CI appears late on the same head. The queue should recompute it each poll from the current checks. If CI later becomes green, the PR can merge.
7. If reading git history fails, fail closed: do not push another rerun commit.

## Justification to document
Put this justification in a comment or docstring and update docs/merge-gate.md briefly if it describes missing CI.
- Limit of one automatic rerun: the original head was already pushed once to start CI, and the empty rerun is a second trigger with exactly the same tree. A third identical trigger does not fix a CI system that is still not registering the commit. Counting git history survives process restarts and works across the gate and the queue.
- 15-minute grace period: on 2026-12-31, Origin CI appeared 7 seconds after commit f6af055e was created, but took 6 minutes 36 seconds after commit 9116761b (6:40:04 PM to 6:46:40 PM PT). Five other open/historical commits registered Origin CI within about 10 seconds. 15 minutes is a little more than twice the longest observed delay, avoids blocking a PR before a delayed check registers, and is far below the existing 3-hour merge-queue stall threshold.

## Tests
Write scripts/tests/test_merge_gate_rerun_guard.py first, using a temporary local git repository and mocked Origin calls. Run it before changing production code and record that it fails because the current code pushes or requests another rerun, not because of an import error.
Cover:
- first missing check -> rerun;
- repeated polls after one rerun -> no additional rerun commit;
- grace period -> wait;
- after grace -> blocked needs attention, and merge queue skips the PR and selects another PR;
- a new developer commit resets the count;
- merging main does not reset the count;
- a late green CI check passes;
- cancelled CI keeps existing behavior;
- behind main keeps behind.

Then run the full scripts/tests and home-lab/scripts/tests suites with GROK_* unset:
env -i HOME=$HOME PATH=$PATH /Users/jtrepp/grok_development/home-lab/.venv/bin/python -m pytest -q -p no:cacheprovider scripts/tests home-lab/scripts/tests
Baseline expectation from the previous merge: 3694 passed, 1 skipped.
Update existing tests only if they need to reflect this intended change.

Report the initial failing output, final counts, and design.
