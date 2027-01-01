# Update weekly backlog PR #1678 to today's state

Current directory is the branch for grok_development PR #1678, already merged with current origin/main.
Leave changes uncommitted. Do not commit, push, merge, or open PRs. Do not touch financial-advisor/, health/, family files, or docs/grok-build-features.md. You may edit root HANDOFF.md only in the sections this PR already changes, because the user explicitly asked to fix stale lines in this weekly PR. Do not change the Last updated cell, add a This session block, or edit the ready list.

## Tests failing
scripts/tests and home-lab/scripts/tests: 2 failed, 3704 passed, 1 skipped.
- scripts/tests/test_surprise_reset_origin_ci.py::test_shipped_since_buildkite_retirement_last_updated_and_ready_pointer_stay
- scripts/tests/test_surprise_reset_origin_ci.py::test_origin_ci_surprise_reset_playbook_holds_under_the_host_timezone
The PR replaced the Dec 15 shipped paragraph that recorded Buildkite retirement. Fix this while preserving the new weekly summary and the fact that Origin CI replaced Buildkite. Prefer updating the test to check the current shipped summary and to keep asserting that Buildkite is retired and Origin CI is the sole merge gate, rather than restoring a duplicate old paragraph. Add that fact to the current shipped summary if needed.

## Today's state: Thursday 2026-12-31, about 7:20 PM PT
Review the entire diff against origin/main and update stale lines, especially "Suggested next focus" and "This week's order".
- JT upgraded to Ultra on Dec 31. Usage at 7:16 PM PT was 3.47% used, and the pacer was GO (max slice L). Builds are no longer paused for usage. Next reset Monday 2027-01-04 18:53 PT. Replace statements that the build loop is paused or that usage is over pace.
- Software factory upgrades are done: grok-factory PRs https://github.com/jtrepp/grok-factory/pull/1 , https://github.com/jtrepp/grok-factory/pull/2 , and https://github.com/jtrepp/grok-factory/pull/3 , plus grok_development #1698, #1699, and #1700.
- jtrepp.com is live.
- RF cleanup is merged.
- Whiteout is waiting on Apple Developer enrollment; Apple support will call back on Jan 2, 2027.
- Record the completed factory upgrades, jtrepp.com, and RF cleanup as completed/shipped, and make sure none of them appears as pending in the ordered list.
- Keep Mini home lab dashboard first (JT 2026-12-28), without the condition of waiting for usage. No merged Mini home lab dashboard commit was found since Dec 28. Keep the other actionable entries in their current relative order.
- Move Whiteout below the actionable entries, at the end of the numbered list, because its further progress waits on Apple enrollment. Renumber consistently. Remove wording that asks JT to retry Apple Developer enrollment himself; say it is waiting on Apple support's Jan 2, 2027 callback.
- Open PRs now: #1678 (this PR), #1647, #1610, #1609, plus Finance draft #856.
- Lord Hill 50K is 2027-02-20, which is 51 days from 2026-12-31. Update or remove the stale day counts.
- Label the section as the 2026-12-29 pass, refreshed 2026-12-31.

## Verification
Run:
python3 scripts/mini_jobs_check.py
python3 scripts/mini_runbook_check.py
git diff origin/main...HEAD >/tmp/unused 2>/dev/null || true
env -i HOME=$HOME PATH=$PATH /Users/jtrepp/grok_development/home-lab/.venv/bin/python -m pytest -q -p no:cacheprovider scripts/tests home-lab/scripts/tests

Report the final order and test counts.
