# Brief: fix merge-gate item 334 and invariant I1 timing

Repo: grok_development, current directory. Leave all changes uncommitted. Do not commit, push, merge, or open PRs.
Do not touch financial-advisor/, health/, family files, or root HANDOFF.md.
Tests: /Users/jtrepp/grok_development/home-lab/.venv/bin/python -m pytest -q
Only read the live factory ledger if needed; never write to it. Never run invariant_check.py with --alert.

## 1. Item 334
Read docs/handoff/ready/334-missing-origin-ci-behind.md and implement that fix exactly, following its failing-test-first instructions.
scripts/merge_gate.py currently refuses a head with no Origin CI check before considering whether the head contains current main.
- Missing Origin CI check and head behind main -> behind.
- Missing Origin CI check and head contains current main -> rerun.
- A missing check must never pass or merge. Real CI failures remain refused.
- Leave Finance LGTM, overrides, and cancelled-run rules unchanged.
- New test file: scripts/tests/test_merge_gate_missing_origin_ci.py. Run it under TZ=UTC and TZ=America/Los_Angeles with GROK_* unset. Do not call Origin from tests.
Check that scripts/merge_queue.py actually handles both results for this case. Verify the missing-check path cannot loop forever on every drain (for example, inspect how the drain treats reruns); report what you find, but keep the merge-gate change within the card's scope.

## 2. I1 timing in home-lab/scripts/invariant_check.py
Problems:
a) I1 treats every row in meter-readings.csv as a build-loop run. A launch clears a reading only when the launch falls between 30 minutes before that reading and the next reading. On Dec 31 there were 117 meter readings, median gap 1 minute, whereas earlier days had roughly 3-hour gaps. Consequently three meter readings about 30 minutes after a launch reopen I1 even though work is still going on.
b) The grok-factory runner writes its ledger row only at build end, so a running build is invisible. A separate change in grok-factory will add lifecycle columns. Implement the reader side here.

Agreed factory ledger contract (schema v3, additive; existing columns remain):
- status TEXT: 'running', 'completed', 'failed', 'refused'. Legacy rows are '' or NULL.
- heartbeat_at_utc TEXT: updated by the runner while running.
- runner_pid INTEGER (optional).
Existing columns: started_at_utc, ended_at_utc, recorded_at_utc (UTC, trailing Z). The checker must remain read-only and compatible with v1 and v2 databases, and with a missing or unreadable ledger.

Design:
- Represent each slice as an activity interval. A factory row runs from started_at_utc (fallback recorded_at_utc) to ended_at_utc. A 'running' row is in flight while its heartbeat is fresh. If the heartbeat is stale, treat the row as abandoned: its activity ends at the last heartbeat.
- Heartbeat staleness: 5 minutes, because the runner will write a heartbeat every 60 seconds; five missed beats allows transient SQLite contention and is far below the hourly alert cadence.
- Rows with status 'refused' never launched and must not count as launches.
- Legacy csv and jsonl launches remain point events at their timestamp.
- Change I1 to elapsed time so its sensitivity does not depend on how often the meter is read. An in-flight build means the system is not idle. After a build ends (or after a point launch), the idle period starts. Alert only when GO readings have continued with no build active for at least 3 hours. NO-GO still ends a GO streak. Keep a useful violation message.
- Justification for 3 hours: HANDOFF item 139 records that the build loop routine is hourly. The existing I1 limit (--max-go-runs 2) alerts after more than two consecutive GO loop runs, i.e. the third hourly opportunity: 3 x 1 hour = 3 hours. Among 542 daytime (06:00-22:00 PT) same-day gaps between recorded launches in slice-costs.csv and starts.jsonl, 93.9% were within 180 minutes, while only 57.2% were within 30 minutes. Recorded build-loop digest rows on earlier days were a median of about 182 minutes apart. Three hours also leaves room for review, CI, and merge after the builder exits (the Dec 31 factory upgrade merged its second PR 12 minutes after its last builder run ended). It remains earlier than the existing 8-hour no-slice-start drain check and the 12-hour I3.
- You may derive the 3 hours as (max_go_runs + 1) x 1 hour so the existing flag still scales it. If you find a better-supported threshold or design, use it and explain why.
- Consider I3 too: an in-flight build should count as activity there. Keep I2's meaning of a slice start unchanged unless a small change is clearly needed.
- Document the threshold and its justification in the script docstring and in home-lab/docs if there is an existing doc for these invariants.
- Add behavioral tests: dense one-minute meter readings during a long in-flight build do not alert; a build that ran 60 minutes is covered until 3 hours after its end; a real idle period longer than 3 hours alerts; stale heartbeat stops covering; refused rows do not count; v1/v2 ledgers still work. Update existing tests only where behavior intentionally changes.

## 3. Small docs
Refresh the top table of docs/grok-build-features.md: checked 2026-12-31, grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified], latest according to grok update --check, plan Ultra, usage 2.39% at 17:22 PT. Do this only as a small edit.

Run these tests at the end:
/Users/jtrepp/grok_development/home-lab/.venv/bin/python -m pytest -q scripts/tests/test_merge_gate.py scripts/tests/test_merge_gate_missing_origin_ci.py home-lab/scripts/tests/test_invariant_check.py home-lab/scripts/tests/test_invariant_check_naive_stamp.py home-lab/scripts/tests/test_invariant_string_problems.py
Baseline before changes: 133 passed (without the new test file).

Report the initial failing merge-gate test output, final test counts, and the design choices.
