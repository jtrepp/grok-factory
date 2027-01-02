# grok-factory

A small, dependency-free toolkit for running a **gray software factory** with
[Grok Build](https://x.ai) and its `grok` CLI.

You write the spec and the acceptance scenarios. The factory plans the work,
routes each stage to a model, builds in an isolated git worktree, and checks
the result against holdout scenarios the builder is not allowed to touch. It
then stops and hands the branch back to you. It never commits to `main`,
never pushes, and never merges.

## Why a gray factory

StrongDM's [Software Factory](https://factory.strongdm.ai/) and Dan Shapiro's
[five levels of AI coding](https://www.danshapiro.com/blog/2026/01/the-five-levels-from-spicy-autocomplete-to-the-software-factory/)
describe a "dark factory": no human writes or reviews the code. That only
holds up when acceptance checks live outside the codebase, where the coding
agent cannot see or edit them.

Most solo builders and small teams are not there, and skipping review without
those outside checks tends to produce reward hacking (tests edited until they
pass) and runaway work in progress. Level 4, the gray factory, is the
practical middle:

- **Humans own** the spec, the holdout scenarios, UI judgment, and merges.
- **Agents own** the loop in between: build, verify, test, and report.

grok-factory is that loop, packaged so it runs the same way every time.

## How hash-locked holdouts prevent reward hacking

A coding agent that can edit its own tests can make any change "pass".
Holdouts close that door:

1. Acceptance scenarios and their fixtures are written **before** the build
   and stored in `holdouts/<suite>/`, separate from the app code.
2. `MANIFEST.sha256` records the SHA-256 of every file in the suite.
3. Before any scenario runs, the verifier checks that every listed file still
   matches its hash and that no file was added or removed. Any difference
   stops the run with **exit code 3**, before a single scenario executes.
4. The builder is also launched with `--deny "Edit(holdouts/**)"`, so the
   CLI refuses those edits in the first place. The manifest is the backstop
   if that guard is bypassed.
5. Changing a holdout is a human decision: edit it, then run
   `--write-manifest` yourself.

Two modes:

- `contract`: manifest check, suite loads, and baseline checks against code
  that already exists.
- `full`: contract checks plus the pilot acceptance checks for the code
  being built. A pilot check whose engine does not exist yet is reported as
  `not_implemented` and counts as a failure.

## Architecture

```mermaid
flowchart LR
    spec[Spec with slices] --> plan[plan]
    plan --> pacer{Pacer hook<br/>optional}
    pacer -- GO --> route[router:<br/>task + stakes]
    pacer -- NO-GO --> stop1[stop]
    route --> wt[git worktree<br/>new branch]
    wt --> build[grok -p<br/>headless builder]
    build --> verify{holdouts<br/>manifest ok?}
    verify -- edited, added<br/>or removed --> tamper[exit 3]
    verify -- ok --> checks[scenarios:<br/>contract or full]
    checks --> tests[pytest<br/>UTC + local TZ]
    tests --> review[cross-model review]
    review --> human[human gate:<br/>review, PR, merge]
    holdouts[(holdouts/<br/>MANIFEST.sha256)] -. locked .-> verify
```

```
spec.md ──> plan ──> pacer ──> route ──> worktree ──> grok -p ──> holdouts ──> pytest ──> review ──> you
                                                         ^            |
                                                         |            v
                                              deny Edit(holdouts/**)  exit 3 on tamper
```

## Layout

```
src/grok_factory/
  factory.py      plan, verify, run --spec <path> --slice <id> [--dry-run]
  verify.py       hash-locked holdout verifier
  router.py       model routing by task type, size and stakes
  registry.py     schema-validated model registry and registry CLI
  ledger.py       local SQLite run ledger and promotion stats
  paths.py        project root discovery
config/
  models.example.json
  model_registry.json
examples/expense-tracker/
  spec.md         two-slice pilot spec
  app.py          baseline app the contract checks run against
holdouts/expense-tracker/
  scenarios.py
  fixtures/
  MANIFEST.sha256
tests/test_factory.py
```

## Quick start

Requires Python 3.10+ and pytest for the tests. The package itself uses only
the standard library. Real builds also need the `grok` CLI, installed and
signed in.

```bash
git clone <this repo> grok-factory
cd grok-factory
python3 -m pip install -e ".[test]"

# tests
python3 -m pytest

# holdouts: manifest intact, baseline checks pass
python3 -m grok_factory.verify --suite expense-tracker --check-manifest

# full mode before the pilot is built: pilot checks are not_implemented (exit 1)
python3 -m grok_factory.verify --suite expense-tracker --mode full

# plan every slice in a spec
python3 -m grok_factory.factory plan --spec examples/expense-tracker/spec.md

# holdouts plus pytest under UTC and your local time zone
python3 -m grok_factory.factory verify --suite expense-tracker

# rehearse one slice without touching git or calling grok
python3 -m grok_factory.factory run --spec examples/expense-tracker/spec.md --slice 1 --dry-run

# build one slice for real, in a new worktree under .factory-worktrees/
python3 -m grok_factory.factory run --spec examples/expense-tracker/spec.md --slice 1

# external repo: branch + brief, ledger written in this checkout
python3 -m grok_factory run --repo /path/to/other-repo --branch cos/slice-name \
  --lane ui --size S --brief slice-brief.md --test-cmd "npm test" --dry-run
```

Without installing, prefix commands with `PYTHONPATH=src`.

Each run writes a JSON stage log to `.factory-runs/`. Worktrees go to
`.factory-worktrees/`. Both are gitignored.

## Spec format

A spec is Markdown. Each slice is a `### Slice N: title` heading followed by
optional fields:

```markdown
### Slice 1: Budget pacing
- Suite: expense-tracker
- Size: S            # S, M or L
- Stakes: normal     # low, normal or high
- UI: no             # yes routes the build to the frontier UI model
- Pilot: examples/expense-tracker/pilot.py
- Gates: human reviews the diff and the holdout report
```

## Model routing

`config/models.example.json` sets the policy:

| Stage | Model |
| --- | --- |
| Spec drafting, builds, routine review | included coding model (`grok-4.7`, or `composer-2.5`) |
| New UI a human will judge | `gpt-6.3-astra` |
| High-stakes review, ideally by a different model family than the builder | `gpt-6.3-astra` |

Frontier routes are marked `needs_approval`. A real run that routes to a
frontier model stops unless `GROK_FACTORY_APPROVE_FRONTIER=1` is set. Copy
the example to `config/models.json` to change model names without editing
code, or point `GROK_FACTORY_MODELS` at another file.

```bash
python3 -m grok_factory.router --task review --stakes high --json
```

## Model Registry & Empirical Run Ledger

Hardcoded model names drift as soon as a new model ships, and a hosted
database makes a small CLI harder to clone and run. grok-factory splits the
problem in two:

- **Routing policy is data in git.** `config/model_registry.json` declares
  every model (tier, capabilities, effort levels, approval flag, prompt
  guardrails, estimated cost per slice), every lane (`spec`, `build`, `ui`,
  `high_stakes_review`, `triage`, `local_background`) with a primary,
  fallback and effort by slice size, and a `promotion_policy`. Changes are
  reviewed in pull requests like any other code.
- **Outcomes are data on disk.** A local SQLite ledger
  (`.grok-factory/runs.db`, gitignored, Python's built-in `sqlite3`) records
  each holdout run: model, lane, size, effort, pass or fail, scenario counts,
  retries, duration and estimated cost. `registry stats` turns it into a
  leaderboard and marks which model and lane pairs meet the promotion policy.

```
config/model_registry.json ──> validate ──> resolve(lane, size) ──> model + effort + guardrails
                                                     │
                          holdout run / verify ──────┴──> .grok-factory/runs.db ──> stats ──> promotion gate
```

```bash
python3 -m grok_factory registry validate
# registry: OK (config/model_registry.json)  5 models, 6 lanes

python3 -m grok_factory registry list
```

```
model            tier      capabilities                     effort                 approval  est/slice  guardrails
---------------  --------  -------------------------------  ---------------------  --------  ---------  ----------
grok-4.7         included  spec, build, review, ui, triage  low/medium/high        no        $0.00      0
composer-2.5     included  spec, build, review, triage      low/medium/high        no        $0.00      0
gpt-6.3-astra    frontier  spec, build, review, ui          low/medium/high/xhigh  yes       $0.45      3
claude-opus-5.6  frontier  spec, build, review              low/medium/high/xhigh  yes       $0.30      4
local-fast       local     build, triage                    low/medium             no        $0.00      2

lane                primary        fallback      effort S/M/L        approval
------------------  -------------  ------------  ------------------  --------
spec                grok-4.7       composer-2.5  medium/medium/high  no
build               composer-2.5   grok-4.7      medium/medium/high  no
ui                  gpt-6.3-astra  grok-4.7      medium/medium/high  yes
high_stakes_review  gpt-6.3-astra  grok-4.7      high/high/high      yes
triage              grok-4.7       composer-2.5  medium/medium/high  no
local_background    local-fast     grok-4.7      medium/medium/medium  no
```

### Reasoning effort by slice size

Registry defaults follow a measured cost trade-off on the seven-task workflow
benchmark (factory ledger `benchmark_results`, one retry on failures):

| Setting | First attempt | Either attempt | Meter Δ (pts) | Pts / pass | Builder min |
| ------- | ------------- | -------------- | ------------- | ---------- | ----------- |
| grok-4.7 high | 4/7 | 4/7 | 1.749 | 0.437 | 48.1 |
| grok-4.7 medium | 4/7 | 5/7 | 0.989 | 0.198 | 41.2 |

With only seven tasks, one extra pass is about 14 points of pass rate and fits
noise; medium used roughly 57% of high's meter points at no worse pass rate.
Policy:

- **S and M** use **medium**; **L** uses **high**.
- **High-stakes review** (`high_stakes_review` lane and legacy `router` when
  `stakes=high`) always uses **high**, including on S and M.
- **`max` is never a lane default.** Use `max` only when a caller passes
  `--effort max` on `grok_factory run` (validated against the model's
  `effort_levels`).
- `local_background` **L** stays **medium** because `local-fast` supports only
  `low` and `medium` (registry validation requires both primary and fallback to
  list each lane default).

`validate` exits 1 and names every problem: an unknown tier, a lane whose
primary or fallback is not registered, a model that lacks the lane's
capability, an effort level the model does not support, or a frontier model
that does not require approval.

Frontier models are used only when the caller approves them. Without
`--allow-frontier`, a frontier lane falls back to an included model that can
do the work. If no included model can, the route keeps the frontier model and
reports `approval=required`.

Models that do not accept a Grok `--effort` flag set `"supports_effort": false`
and `"effort_levels": []` in the registry (for example `composer-2.5`).
`registry resolve` returns an empty effort for them; external runs omit
`--effort` on the `grok` command. Models with `supports_effort` true (the
default) pass the lane's effort level through to `grok --effort`.

```bash
python3 -m grok_factory registry resolve --lane ui --size M
```

```
model: grok-4.7  tier=included  effort=medium  approval=no
fallback: gpt-6.3-astra
downgraded from: gpt-6.3-astra (frontier, not approved)
reason: lane ui primary is gpt-6.3-astra; grok-4.7 replaces frontier model gpt-6.3-astra because frontier use was not approved (pass --allow-frontier to use it)
guardrails: none
```

```bash
python3 -m grok_factory registry resolve --lane ui --size L --allow-frontier
```

```
model: gpt-6.3-astra  tier=frontier  effort=high  approval=no
fallback: grok-4.7
reason: lane ui primary is gpt-6.3-astra; frontier model approved by caller
guardrails:
  - Prefer a small, reviewable diff over a broad rewrite.
  - For new UI, state each layout and interaction decision explicitly so a human can judge it.
  - Do not commit, push, merge, or edit holdouts/.
```

`--prefer-local` picks a local-tier model when one has the lane's capability,
and lowers the effort if the local model does not support the lane default.
Add `--json` to `list`, `resolve`, `stats` or `record` for machine-readable output.

### Recording runs

Logging is opt-in, so ordinary checks leave no database behind:

```bash
# record a verification (holdouts decide pass or fail)
python3 -m grok_factory verify --suite expense-tracker --ledger --model grok-4.7

# record a real slice run with the model the router chose
python3 -m grok_factory run --spec examples/expense-tracker/spec.md --slice 1 --ledger

# or enable it for every run and verify with GROK_FACTORY_LEDGER=1
# record or replay a run by hand (including slices launched outside the runner)
python3 -m grok_factory registry record --model composer-2.5 --lane build --size M --passed \
  --scenarios-passed 20 --scenarios-total 20 --retries 0 --duration 41.5 \
  --repo /path/to/repo --started 2026-01-01T12:00:00Z --ended 2026-01-01T12:10:00Z \
  --tests-before "143 passed" --tests-after "143 passed" --usage-before 43.2 --usage-after 44.1

# after review: fill in PR, merge SHA, retries, retro path, tests after
python3 -m grok_factory registry update --id 9 --pr-url https://github.com/org/repo/pull/3 \
  --merge-sha 20f70e0 --retries 0 --retro-path retros/pr3.md --tests-after "181 passed"
```

Dry runs never write to the ledger. External runs insert a `running` row right
after the target branch is ready and before baseline tests or `grok`, refresh
`heartbeat_at_utc` about every
60 seconds while the build runs, then update that same row to `completed` or
`failed` when the run ends. Branch checkout refusals record `refused` without
starting a build. Rows with `status=running` are excluded from `registry
stats` so an in-flight build is not counted as a failure. `--db PATH` or
`GROK_FACTORY_LEDGER_DB` moves the database.

```bash
python3 -m grok_factory registry stats
```

```
model          lane   runs  holdout pass  avg retries  avg sec  cost/pass  promotion
-------------  -----  ----  ------------  -----------  -------  ---------  ---------
grok-4.7       spec   4     100.0%        0.00         18.0     $0.000     not yet
composer-2.5   build  10    90.0%         0.10         41.5     $0.000     eligible
gpt-6.3-astra  ui     8     75.0%         0.75         75.0     $0.600     not yet

promotion gate: runs >= 8, holdout pass >= 90.0%, avg retries <= 1.00
  grok-4.7 / spec: runs 4 < min_runs 8
  gpt-6.3-astra / ui: holdout pass rate 75.0% < 90.0%
```

Cost per passing slice divides a model's total estimated cost by its passing
runs, so failed attempts count against it. An empty ledger prints
`no runs recorded yet` and exits 0. Promotion stays a human edit to the
registry; the ledger only shows whether the evidence meets the bar.

`config/models.example.json` still drives `grok_factory.router` for backward
compatibility. New setups should edit `config/model_registry.json`, or point
`GROK_FACTORY_REGISTRY` at another file.

## Quota pacer hook

Set `GROK_FACTORY_PACER` to any command that prints JSON
(`{"go": true, "pct_used": 40}`) or text starting with `GO` or `NO-GO`.
Spec-based runs stop on `NO-GO`, and also stop if the hook is configured but
its output cannot be read. External-repo runs use the same hook before touching
the target branch: `NO-GO` leaves the repo unchanged and writes no launched
run. If the meter cannot be read on an external run, the factory proceeds for
one slice and prints a clear warning. With no hook, the factory proceeds and
says so.

## Grok permission mode (external and spec runs)

`grok` headless builds need an explicit permission mode when you want
unattended writes. External and spec runs accept `--permission-mode`
(`acceptEdits`, `auto`, `dontAsk`, `bypassPermissions`) with default
`acceptEdits`, or set `GROK_FACTORY_PERMISSION_MODE`. If `grok` prints
`permission required:` and `headless run cannot ask for approval`, the run is
marked failed even when the CLI exits 0.

## Writing a holdout suite

Create `holdouts/<suite>/scenarios.py` with `SCENARIOS` and
`load_pilot()`, add fixtures, then lock it:

```bash
python3 -m grok_factory.verify --suite <suite> --write-manifest
```

Each scenario has `id`, `invariant`, `slice`, `existing()` and
`pilot(engine)`. See `holdouts/expense-tracker/scenarios.py`.

## Standard Grok Build brief (Grok 5 guidance)

Factory spec runs (`builder_prompt` in `src/grok_factory/factory.py`) and
external runs (`python3 -m grok_factory run --repo … --brief …`) prepend the
standard Grok 5 build guidance unless the brief already contains it. Single
source of truth: `src/grok_factory/templates/grok-build-brief.md` (the two
poteto paragraphs, verbatim). A separate scope sentence in the composed prompt
states that the guidance applies only to the **code being built**, not to
grok-factory safety caps (usage pacer, the $25 third-party spend cap, merge
gate).

Grok 5 acceptance and workflow benchmarks default to **not** injecting this
guidance (legacy comparisons stay valid). Use `--guidance-arm` on
`scripts/grok5_acceptance.py` to compare arms:

| `--guidance-arm` | Behavior |
| --- | --- |
| `off` (default) | Task briefs unchanged; runner sets `GROK_FACTORY_GUIDANCE_ARM=off` so default guidance is not added. |
| `on` | Prepends the two template paragraphs to each task brief; results under `<results-dir>/guidance-on/`. |
| `both` | Runs `off` then `on` sequentially (separate staged-effort sweeps, reports, and ledger `guidance_arm` rows). |

Rerun guards apply per arm: a completed arm is skipped unless `--force`.
`--guidance-arm both` after only `off` finished runs just the `on` arm; if both
arms already completed, the harness exits **4** (`already completed`). Dry runs
always print every selected arm.

`--budget-pct` caps meter usage for the whole harness invocation. A single
`off` or `on` run uses the full cap. With `--guidance-arm both`, both arms share
one meter baseline and the same cap (not two independent budgets). Separate CLI
invocations each get their own budget.

Example dry-run sweeps (no models):

```bash
python3 scripts/grok5_acceptance.py --dry-run --guidance-arm off
python3 scripts/grok5_acceptance.py --dry-run --guidance-arm on \
  --simulate tests/fixtures/grok5_sweep_simulate.json
python3 scripts/grok5_acceptance.py --dry-run --guidance-arm both \
  --simulate tests/fixtures/grok5_sweep_simulate.json
python3 scripts/grok5_acceptance.py --workflow-benchmark --dry-run --guidance-arm both
```

Live Grok 5 acceptance (requires `grok-5-beta` on `grok models`):

```bash
python3 scripts/grok5_acceptance.py --guidance-arm off
python3 scripts/grok5_acceptance.py --guidance-arm on
python3 scripts/grok5_acceptance.py --guidance-arm both
```

Ledger and `benchmark_results` rows include `guidance_arm` (`off` for historical
rows after migration, `on` for the guidance benchmark arm, `standard` for normal
factory builds that receive the default template).

## Grok 5 acceptance (day-one)

`grok-5-beta` is registered in `config/model_registry.json` with
`status: pending-acceptance` (including `effort_acceptance` for **high** and
**max**). While pending, normal routing and included-tier fallbacks never pick
it; acceptance replays override the lane primary via a scratch registry and
`GROK_FACTORY_ACCEPTANCE=1`.

Full acceptance (pacer, served-model probe, six replay tasks, staged effort
sweep, ledger rows tagged `grok5-accept-*` in `slice_id`):

```bash
python3 scripts/grok5_acceptance.py
```

**Watch routine** (safe every 30 minutes; exits 0 when the model is absent or
already finished; uses a lock so two runs never overlap):

```bash
python3 scripts/grok5_acceptance.py --if-available --quiet
```

Dry-run the sweep logic (no models, worktrees, or ledger) with `grok-4.7` as
the effort under test:

```bash
python3 scripts/grok5_acceptance.py --dry-run --candidate grok-4.7 \
  --simulate tests/fixtures/grok5_sweep_simulate_g47.json
```

Dry-run the full **grok-5-beta** staged plan (no `--candidate`; does not
require the model to be installed). A plain `--dry-run` loads the built-in
fixture `tests/fixtures/grok5_sweep_simulate.json` automatically; override
with `--simulate` when needed:

```bash
python3 scripts/grok5_acceptance.py --dry-run
```

Defaults: `--budget-pct 5` weekly meter points for the whole harness (up to
~42 replay arms at 6 tasks × 7 model/effort arms when every high pass steps
down; at the recent composer average of ~0.08 points per arm that is ~3.4
points, and with Grok 5 max runs costing roughly 2.3× high a generous worst
case is ~5–6 points, so 5 points caps a full sweep without funding a runaway),
and a **2 point** per-run stop if a single replay moves the meter more than
that. Replays use `--permission-mode bypassPermissions` (same as real build
slices).
Results land under `.grok-factory/grok5-acceptance/` (gitignored). Replay
worktrees default to `/Users/jtrepp/grok_wt/g5-acceptance/`.

Scoring uses the test files from each task's **merge** commit overlaid onto the
post-build worktree so pass/fail matches the known-good PR tests, not whatever
new tests the model added.

Acceptance ledger rows look like ordinary factory slice launches to home-lab
`invariant_check` (it counts every row in `runs.db` by timestamp). Each replay
uses `slice_id` prefixed with `grok5-accept-` so you can tell them apart; the
builder stage runs `--test-cmd true` and pass/fail is scored separately after
overlaying merge tests. `tests_after` in the ledger reflects that stub, not the
acceptance pytest commands.

| Exit | Meaning |
| --- | --- |
| 3 | `grok-5-beta` not on `grok models` |
| 4 | already completed (use `--force`) |
| 5 | lock held |
| 6 | usage pacer NO-GO |
| 7 | meter budget stop |

## Workflow benchmark (registry steering)

Deterministic replay benchmark on **grok_development** tasks (hidden tests overlaid
from the merge commit, plus **ruff** `F821` on changed production Python — the same
undefined-name check grok_development CI uses; there is no repo-wide type checker in
CI). A task may set `typecheck_cmd`; when non-empty it runs during grading. Tasks
pass only when hidden tests, ruff, and any configured typecheck all pass.

One harness: `scripts/grok5_acceptance.py` with `--workflow-benchmark`. Grok 5
acceptance without that flag is unchanged.

The `grok` CLI has **no `--temperature` flag** (checked via `grok --help`); pinning
uses **model**, **`--effort high`** (reference level; `composer-2.5` omits effort),
and **`--permission-mode bypassPermissions`**.

```bash
# Plan only (no models, no spend)
python3 scripts/grok5_acceptance.py --workflow-benchmark --dry-run

# Validate pinned tasks: merge PASS, parent+overlay FAIL
python3 scripts/grok5_acceptance.py --validate-tasks

# Results table from ledger
python3 scripts/grok5_acceptance.py --benchmark-table --benchmark-db .grok-factory/runs.db

# Align runs.holdout_passed with graded benchmark_results (idempotent backfill)
python3 scripts/grok5_acceptance.py --sync-benchmark-holdouts --benchmark-db .grok-factory/runs.db

# Included pool run (weekly meter; refuses paid models)
python3 scripts/grok5_acceptance.py --workflow-benchmark --force

# Paid frontier candidate later (<$3/model cap; prepaid credit; that model only)
python3 scripts/grok5_acceptance.py --workflow-benchmark --allow-paid \
  --new-candidate gpt-6.3-astra --force
```

Rows live in **`benchmark_results`** beside `runs` in `.grok-factory/runs.db`
(schema v4). They are not counted as factory slice builds. Override rule:
`python3 -m grok_factory registry benchmark-summary` — real holdout runs override
**real factory holdout runs** in `runs` (excluding `grok5-accept-*` and
`workflow-benchmark-*` slices) reach **n ≥ 10 per benchmark task type** — then
measured real-run stats override `benchmark_results` for registry steering (see
`workflow_benchmark` in `config/model_registry.json`). `registry benchmark-summary`
shows both counts.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | passed |
| 1 | a check, test, or stage failed, or the run stopped at a gate |
| 2 | usage error |
| 3 | holdout manifest integrity failure (verify) or grok-5 unavailable (acceptance script) |

## Built with

grok-factory was built with Grok Build, and it drives the `grok` CLI for its
own build stage. The holdout, manifest, and routing design comes from
building real apps with Grok Build, including a native iPhone and Apple Watch
ski tracker.

## License

MIT. See [LICENSE](LICENSE).
