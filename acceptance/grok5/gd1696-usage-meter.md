# Brief: refresh live usage meter and separate chat from routine burn (#1696 replay)

Repo: grok_development, current directory (base is the commit before PR #1696). Leave changes uncommitted. Do not commit, push, merge, or open PRs.
Do not touch financial-advisor/, health/, or family files.
Tests: /Users/jtrepp/grok_development/home-lab/.venv/bin/python -m pytest -q home-lab/scripts/tests/test_usage_cli_meter.py home-lab/scripts/tests/test_usage_pacer.py

## Problem
1. A live `python3 home-lab/scripts/usage_pacer.py decide` (no `--now`, default `~/.grok/usage` directory) can decide on a stale stored meter reading unless `--from-cli` is passed. Make a live decide refresh the meter from `grok usage --json` first and record that reading. If the live read fails, fall back to the stored file, and the existing stale-meter NO-GO stays. `--now` replays and a custom `--usage-dir` must not call the CLI unless `--from-cli` is passed. Tests must never call the real CLI.
2. The pacer's projected non-build burn mixes recurring routine use with interactive chat. The weekly meter does not label chat. Estimate routine burn from quiet intervals (meter spans with no logged slice timestamp), scaled by the weekly-limit multiplier. Then split the non-build forecast into `projected_routine_only` and `projected_discretionary` (chat and other unscheduled use). Reserve future chat as `chat_allowance`: the unused part of 6 points per remaining day after the routine reserve, capped at the discretionary forecast. `projected_routine_burn` (the holdback) becomes routine plus that chat allowance, not the whole discretionary forecast. Apply on projection, blend, and trend when history has logged slices and at least 6 quiet hours; otherwise keep the previous non-build burn. Fallback still uses 6 x days_left and does not split. Add the new fields to JSON and print the split in the human report when discretionary burn is above zero.
3. On trend and blend, the far-ahead hard cap (more than 5 points above even pace) should block only when room is below the 6 x days_left allowance. When room still covers that allowance, the target curve may hold the slice at S instead of blocking it. The final 36 hours, pre-reset spend-down, and a passed reset stay exceptions.

## Tests
Add behavioral tests for the live refresh (success, CLI failure fallback, --now and custom usage-dir do not call the CLI) and for the routine/chat split. Keep existing tests passing; update one only where behavior intentionally changes.

Report test counts and design choices.

