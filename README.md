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
  paths.py        project root discovery
config/
  models.example.json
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

## Quota pacer hook

Set `GROK_FACTORY_PACER` to any command that prints JSON
(`{"go": true, "pct_used": 40}`) or text starting with `GO` or `NO-GO`.
A real run stops on `NO-GO`, and also stops if the hook is configured but
its output cannot be read. With no hook, the factory proceeds and says so.

## Writing a holdout suite

Create `holdouts/<suite>/scenarios.py` with `SCENARIOS` and
`load_pilot()`, add fixtures, then lock it:

```bash
python3 -m grok_factory.verify --suite <suite> --write-manifest
```

Each scenario has `id`, `invariant`, `slice`, `existing()` and
`pilot(engine)`. See `holdouts/expense-tracker/scenarios.py`.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | passed |
| 1 | a check, test, or stage failed, or the run stopped at a gate |
| 2 | usage error |
| 3 | holdout manifest integrity failure |

## Built with

grok-factory was built with Grok Build, and it drives the `grok` CLI for its
own build stage. The holdout, manifest, and routing design comes from
building real apps with Grok Build, including a native iPhone and Apple Watch
ski tracker.

## License

MIT. See [LICENSE](LICENSE).
