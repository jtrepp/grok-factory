# Handoff conflict: mark leftover Buildkite branch as retired

Repo: grok_development. Uncommitted changes only. Do not commit, push, merge, or open PRs.

Update `scripts/handoff_conflict_check.py` so `_on_main` does not treat `BUILDKITE_BRANCH` as the live main-branch check. Name Origin CI as the live check and mark leftover Buildkite branch as retired leftover.

Shipped tests: `scripts/tests/test_handoff_conflict_check_buildkite_branch_origin_ci.py`. Write or adjust tests first so they fail on current main before production edits.