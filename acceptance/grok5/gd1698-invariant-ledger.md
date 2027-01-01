# Brief: invariant check counts grok-factory ledger runs as slice launches

Repo: grok_development, this worktree, branch cos/invariant-ledger-launches.
File: home-lab/scripts/invariant_check.py (and its tests under home-lab/scripts/tests/).
Tests: /Users/jtrepp/grok_development/home-lab/.venv/bin/python -m pytest -q home-lab/scripts/tests/test_invariant_check.py home-lab/scripts/tests/test_invariant_check_naive_stamp.py home-lab/scripts/tests/test_invariant_string_problems.py
Do not commit, push, or merge. Do not edit anything under financial-advisor/, health/, or family files. Do not write to the factory ledger.

## Problem (correction C-20261231-2af1)
I1 (go-leads-to-launch) and I3 (idle-under-pace) count launched slices only from ~/.grok/usage/slice-costs.csv and ~/grok_wt/starts.jsonl.
Today's build slices ran in separate repos (jtrepp-site, rf-calculators) and were recorded only in the grok-factory run ledger at
/Users/jtrepp/public-staging/grok-factory/.grok-factory/runs.db. So the check reports "GO runs ... and 0 slices launched" even though slices ran.

## Wanted
- launches() also counts rows in the grok-factory ledger. Default path /Users/jtrepp/public-staging/grok-factory/.grok-factory/runs.db, overridable by a flag (for tests) and an environment variable.
- A ledger row counts as a launch at its start time: use started_at_utc when present, otherwise recorded_at_utc. The ledger stores UTC with a trailing Z; convert correctly (existing parse_ts handles Z).
- The ledger schema was just upgraded (schema v2) and adds started_at_utc, ended_at_utc, repo, and other columns. Older databases may not have started_at_utc yet; handle a missing column by falling back to recorded_at_utc.
- Open the database read-only (for example sqlite URI mode=ro) so the check never migrates or writes it.
- A missing ledger file, an unreadable database, or a missing table must not crash the check; behave as if there were no ledger launches.
- Keep existing behavior for the csv and jsonl sources.
- Add behavioral tests using a temporary SQLite ledger: a ledger row inside a GO streak clears I1, a ledger without started_at_utc still works, a missing ledger is ignored, and the ledger file is not modified.

## Done when
The tests pass, and running python3 home-lab/scripts/invariant_check.py --live against the real logs no longer reports I1 for the period after today's external-repo slices, or you explain exactly why it still does.
Report the test counts and the --live output.
