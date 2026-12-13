# AI Portfolio Factory

[![ci](https://github.com/Vaahidra/ai-portfolio-factory/actions/workflows/ci.yml/badge.svg)](https://github.com/Vaahidra/ai-portfolio-factory/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.11-blue)
![license](https://img.shields.io/badge/license-MIT-green)

An orchestrator that ships **one roadmap task per day** to one of six AI engineering portfolio
repositories, at a **random time between 08:00 and 18:00 (Europe/Paris)**.

The orchestration is plain, deterministic Python: no LLM decides when to run, which project to
work on or which task to pick. The actual engineering is handed, as a precise brief, to a
**Claude Code cloud session running on the Claude Max subscription** (no API billing). The
session implements the task on a branch, runs the quality gate and opens a pull request. The
factory never merges anything.

| Project | Focus |
|---|---|
| [agentic-workflow-engine](https://github.com/Vaahidra/agentic-workflow-engine) | agents, orchestration, tool calling |
| [advanced-rag-engine](https://github.com/Vaahidra/advanced-rag-engine) | hybrid search, reranking, retrieval evaluation |
| [secure-agent](https://github.com/Vaahidra/secure-agent) | prompt injection, sandboxing, guardrails |
| [llm-evaluation-benchmark](https://github.com/Vaahidra/llm-evaluation-benchmark) | benchmarks, LLM-as-judge, regression testing |
| [foundation-models-chemistry](https://github.com/Vaahidra/foundation-models-chemistry) | molecular representations, property prediction |
| [ai-engineering-lab](https://github.com/Vaahidra/ai-engineering-lab) | inference, serving, fine-tuning experiments |

## Architecture

```mermaid
flowchart LR
    subgraph GA["GitHub Actions"]
        plan["plan.yml, once a day (05:05 UTC)<br/>draw slot, set wait timer, dispatch"]
        fire["fire.yml, environment factory-slot<br/>waits for the timer (no runner), guards"]
    end
    subgraph ST["state branch"]
        state[("schedule.json<br/>history.json<br/>usage.jsonl<br/>watch.md")]
    end
    subgraph CS["Claude Code routine session (Claude Max)"]
        master["prompts/daily_run.md"]
        next["orchestrator next<br/>guards, selector, task manager"]
        brief["state/brief.md<br/>researcher, developer, reviewer"]
        work["clone, branch, implement,<br/>quality gate"]
        record["orchestrator record<br/>+ sync push"]
    end
    repos["6 portfolio repositories<br/>ROADMAP.md, open PRs"]
    pr["Pull request<br/>(human review, never auto-merged)"]

    plan <-->|sync| state
    plan -->|dispatch| fire
    fire <-->|sync| state
    fire -->|at the slot: POST, beta API| api["Routine API trigger<br/>(claude.ai/code/routines)"]
    api --> master --> next --> brief --> work --> pr
    next -->|gh api, gh pr list| repos
    work --> repos
    record -->|sync| state
```

One day, end to end:

1. **Plan** (`plan.yml`, no LLM). Once a day at 05:05 UTC (before the window), `schedule` draws the
   slot, pushes it to the `state` branch, sets the wait timer of the `factory-slot` environment to
   the minutes left before it, and dispatches `fire.yml`.
2. **Wait** (GitHub). The `fire` job is held by the environment's wait timer until the slot. It does
   not occupy a runner.
3. **Fire** (`fire.yml`, no LLM). `fire` applies the guards (kill switch, run already started or
   done today, daily limit, mode and budget), reserves the run on the `state` branch, then calls the
   routine's fire endpoint once.
4. **Select** (`next`, no LLM). Inside the session, the orchestrator applies the guards, reads every
   `ROADMAP.md` and the open pull requests, scores the projects, picks the task and renders
   `state/brief.md`. The session pushes this claim to the `state` branch right away.
5. **Build** (the only LLM work). Following [`prompts/daily_run.md`](prompts/daily_run.md), the
   session clones the target repository, creates `factory/<yyyy-mm-dd>-<task-slug>`, implements
   the task with tests, ticks the roadmap checkbox and runs the quality gate.
6. **Review**. Conventional commits (a commit-msg hook rejects AI attribution trailers), then a pull
   request with fixed sections, validated by `orchestrator lint-pr`.
7. **Record** (`record`, no LLM). Ledger, history and schedule are updated, the lock is released,
   tomorrow's slot is drawn and everything is pushed to the `state` branch.

## How the randomness works

- **Draw**: one minute, uniformly in `[08:00, 18:00)`, from `secrets.SystemRandom` (the OS
  CSPRNG), so the schedule cannot be inferred from previous days.
- **Idempotent per date**: the slot is stored in `state/schedule.json` and never redrawn,
  whoever asks (workflow run, session, human).
- **Gap rule**: today's time of day must be at least 90 minutes away from yesterday's, otherwise
  the minute is redrawn. Redrawing until the rule holds is a uniform draw over the allowed
  minutes; a bounded loop falls back to that explicit draw, so it always terminates. If the
  remaining window cannot satisfy the rule, it is relaxed (reported as `gap_relaxed`) rather than
  skipping the day.
- **Late start**: drawn during the window, the slot uses only the remaining part of it. Asked for
  after 18:00 with no run yet, `plan` returns the reason `catch_up`.
- **Reservation**: `fire` reserves today's run before calling the routine. A reservation that no
  session has claimed yet is taken over by `next`, not redrawn.
- **Tested**: bounds, a chi-square uniformity check over 20,000 draws, the gap rule, idempotence,
  catch-up and the DST change (`tests/test_randomizer.py`).

The wait timer is computed when `plan.yml` runs, so the slot is measured from that moment. The
session start-up time comes on top of the slot.

## Choosing the project and the task

The score of each eligible project is transparent and printed in the brief:

| Component | Formula | Default weight |
|---|---|---|
| Priority | `(6 - priority) / 5` (priority 1 = 1.0, priority 5 = 0.2) | 0.40 |
| Roadmap | `1 - done / total` (unfinished roadmaps first) | 0.35 |
| Recency | `min(days since last run, 14) / 14`, never worked = 1.0 | 0.25 |
| Anti-repeat | `-100` if the project was worked in one of the last 2 runs | hard rule |

Ties are broken by a shuffle seeded with the date: stable within a day, different across days.
A project is eligible only if its roadmap has an open task without an open pull request.

Inside the chosen roadmap, the task is the open checkbox with the best `(P1)`..`(P5)` tag
(untagged = P3), then the earliest in the file. A task is skipped when an open pull request's
branch contains its slug, so a task is never worked twice in parallel.

```markdown
## Phase 2: Retrieval
- [x] Chunking strategies
- [ ] Hybrid BM25 + dense retrieval (P1)
- [ ] Cross-encoder reranking
```

## Claude Max subscription vs API billing

- The **Claude Max subscription** includes Claude Code usage within the plan's usage limits.
  Work done in a Claude Code session consumes that quota; it is not billed per token.
- The **Anthropic API** is billed separately, per input and output token.

The factory is built to stay on the subscription: the default mode is `claude_code_session`,
both API budgets are `0` EUR and API mode is refused while they are. The
`AnthropicAPIProvider` is prepared but only runs if the budgets are above 0, prices are
configured and `ANTHROPIC_API_KEY` is set; its SDK is an optional extra (`uv sync --extra api`).
An optional `OllamaProvider` can pre-filter the watch digest with a free local model.

## Budget model and guard rails

| Guard | Default | Effect |
|---|---|---|
| Kill switch | `enabled: true` | `false` (or the `FACTORY_ENABLED=false` variable) stops `plan`, `fire` and `next` |
| Runs per day | `max_runs_per_day: 1` | `next` refuses a second run |
| Runtime | `max_runtime_minutes: 45` | deadline in the brief; overruns are flagged by `record` |
| API budget | `api_daily_eur: 0`, `api_monthly_eur: 0` | API mode refused; above 0, spending is checked against the ledger |
| Run lock | `state/lock` | a lease taken by `next` and released by `record`; expires after runtime + 15 minutes |
| Scope | one task per run | the brief and the master prompt forbid a second task |
| Merge | never | pull requests only; the factory has no merge code path |
| Attribution | none | commit-msg hook + `lint-pr` reject AI attribution |
| State | `state` branch | `sync push` refuses `main`, `master` and other protected names |

Every run, skipped day and metered call is appended to `logs/usage.jsonl` (timestamp, project,
mode, tokens if known, `est_cost_eur`, duration, outcome).

## How to run

Requirements: [uv](https://docs.astral.sh/uv/), Python 3.11 (installed by uv) and an
authenticated [GitHub CLI](https://cli.github.com/) for commands that read GitHub.

```bash
uv sync                                    # install
uv run python -m orchestrator plan         # draw or show today's slot
uv run python -m orchestrator status       # schedule, lock, budget, recent runs
uv run python -m orchestrator watch        # refresh state/watch.md (releases, no LLM)
uv run python -m orchestrator next         # select project + task, write state/brief.md
uv run python -m orchestrator record --outcome success --pr-url https://github.com/...
```

| Command | Purpose | Exit codes |
|---|---|---|
| `plan [--date YYYY-MM-DD]` | draw or show a slot | 0 |
| `next [--force]` | guards, selection, brief, lock (`--force` ignores the slot time only) | 0 ready, 3 nothing to do, 4 refused |
| `record --outcome success\|failed\|aborted\|skipped` | ledger, history, schedule, lock, tomorrow's slot | 0, 1 on bad input |
| `watch [--max-age-hours H]` | release digest, at most 40 lines | 0 |
| `status` | read-only overview | 0 |
| `schedule [--dry-run]` | plan workflow: wait timer and dispatch of `fire.yml` | 0, 3 nothing to dispatch, 1 on error |
| `fire --date YYYY-MM-DD [--dry-run] [--sync]` | fire workflow: guards, reservation, routine call | 0, 3 nothing to fire, 4 refused, 1 on error |
| `sync pull\|push` | merge with / publish to the `state` branch | 0, 1 on git errors |
| `lint-pr FILE` | check pull request sections and attribution | 0 valid, 1 invalid |

Every command prints one JSON document. `--now 2026-12-11T14:30` simulates any moment, which
makes it easy to replay a day:

```bash
uv run python -m orchestrator --now 2026-12-11T07:00 plan
uv run python -m orchestrator --now 2026-12-11T19:30 fire --date 2026-12-11 --dry-run
```

For offline work, set `local_roadmap: path/to/ROADMAP.md` on a project in
`configs/projects.yaml`: the roadmap is read from disk and open pull requests are not checked.

### Setup (one-time)

The daily run needs three values. Until they are set, the factory runs in a degraded mode
described below.

1. **Admin token (wait timer).** Create a fine-grained personal access token limited to this
   repository, with `Administration: write`. Store it as the repository secret
   `FACTORY_ADMIN_TOKEN`. It is only used by `plan.yml` to set the wait timer of the
   `factory-slot` environment.
2. **Routine trigger token.** On [claude.ai/code/routines](https://claude.ai/code/routines), edit
   the routine that runs `prompts/daily_run.md` on this repository, add an API trigger, generate
   its token and store it as the secret `FACTORY_TRIGGER_TOKEN`. Storing it as a secret of the
   `factory-slot` environment is the safest choice: only the `fire` job can read it.
3. **Routine id.** Store the routine id as the repository variable `FACTORY_ROUTINE_ID` (a secret
   of the same name also works).

What happens when a value is missing:

| Missing | Behaviour |
|---|---|
| `FACTORY_ADMIN_TOKEN` | No wait timer can be set. `trigger.fallback` in `configs/settings.yaml` decides: `dispatch` (default) starts `fire.yml` right away, so the run is not at a random time that day; `skip` does not run that day. A warning is shown either way. |
| `FACTORY_TRIGGER_TOKEN` or `FACTORY_ROUTINE_ID` | `fire.yml` runs as a dry run: a warning is shown, nothing is sent to the routine endpoint and no session starts. The job still pushes the state. |
| `FACTORY_ENABLED=false` | Kill switch, no commit needed. The guards refuse the run. |

The routine endpoint is `POST https://api.anthropic.com/v1/claude_code/routines/{id}/fire`,
sent with the `experimental-cc-routine-2026-04-01` beta header. It is a beta API and may change
without notice: the request is built in [`orchestrator/trigger.py`](orchestrator/trigger.py), so
an endpoint change is fixed there. The request carries a short text context, and the session
runs the stored prompt `prompts/daily_run.md`.

Runs use the Claude subscription usage limits (Claude Max), not API billing.

> **Status:** the scheduling and the fire path are implemented. They have not yet been proven by
> a full run in production. NOTE: to complete once observed: date and result of the first
> end-to-end run.

## State

| File | Content | Where |
|---|---|---|
| `state/schedule.json` | date -> time, status (`planned`, `running`, `done`, `skipped`, `failed`), trigger info | `state` branch |
| `state/history.json` | one entry per run (project, task, branch, PR, outcome, duration) | `state` branch |
| `logs/usage.jsonl` | append-only ledger | `state` branch |
| `state/watch.md`, `state/watch.json` | release digest and the latest tag per repository | `state` branch |
| `state/brief.md` | the latest brief | `state` branch |
| `state/current_run.json`, `state/lock` | the run in progress | local only |

`sync` merges instead of overwriting: a schedule entry keeps its most advanced status, history and
ledger are unions. The plan workflow and the session can push in any order without losing data.

## Repository layout

```text
orchestrator/        LLM-free core
  randomizer.py        daily slot: draw, gap rule, catch-up, wait delay
  project_selector.py  weighted, explainable project scoring (pure functions)
  task_manager.py      ROADMAP.md parser, task choice, open-PR de-duplication
  budget.py            usage ledger, guards, lease-based run lock
  watch.py             release digest of tracked projects
  brief.py             renders state/brief.md from the role templates
  execution_manager.py plan / schedule / fire / next / record / status / watch
  state_sync.py        state branch pull/push with semantic merges
  trigger.py           wait timer and fire.yml dispatch (schedule_next), routine fire call
  gh.py, storage.py, config.py, cli.py
agents/              roles (researcher, developer, reviewer) and providers
prompts/             daily_run.md (master prompt) and the role templates
configs/             settings.yaml, projects.yaml
scripts/hooks/       commit-msg hook installed in target clones
docs/DECISIONS.md    architecture decision records
tests/               unit and integration tests (no network, no paid API)
```

## Development

```bash
uv sync
uv run ruff check . && uv run ruff format --check .
uv run mypy          # strict
uv run pytest
```

CI runs the same commands on every push to `main` and every pull request. Design choices are
documented in [docs/DECISIONS.md](docs/DECISIONS.md) and upcoming work in [ROADMAP.md](ROADMAP.md).

## License

[MIT](LICENSE)
