# CI pipeline changed-files Origin CI naming

Repo: grok_development. Uncommitted changes only. Do not commit, push, merge, or open PRs.

Update `scripts/ci_pipeline.py` and related helpers so changed-files logic names Origin CI correctly and marks leftover Buildkite paths as retired leftover, matching the merged PR #1693 behavior.

Shipped tests: `scripts/tests/test_ci_pipeline_changed_files_origin_ci.py`. Tests first; they must fail on the parent commit before code changes.