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
    subgraph GA["GitHub Actions: plan.yml (every 20 min)"]
        tick["orchestrator trigger<br/>draw or check today's slot"]
    end
    subgraph ST["state branch"]
        state[("schedule.json<br/>history.json<br/>usage.jsonl<br/>watch.md")]
    end
    subgraph CS["Claude Code cloud session (Claude Max)"]
        master["prompts/daily_run.md"]
        next["orchestrator next<br/>guards, selector, task manager"]
        brief["state/brief.md<br/>researcher, developer, reviewer"]
        work["clone, branch, implement,<br/>quality gate"]
        record["orchestrator record<br/>+ sync push"]
    end
    repos["6 portfolio repositories<br/>ROADMAP.md, open PRs"]
    pr["Pull request<br/>(human review, never auto-merged)"]

    tick <-->|sync| state
    tick -->|slot due: POST| api["Cloud scheduled task<br/>API endpoint"]
    api --> master --> next --> brief --> work --> pr
    next -->|gh api, gh pr list| repos
    work --> repos
    record -->|sync| state
```

One day, end to end:

1. **Plan** (GitHub Actions, no LLM). The first tick of the day draws a random slot and pushes it
   to the `state` branch. Later ticks only check it. When the slot is due, the tick calls the
   cloud scheduled-task endpoint once.
2. **Select** (`next`, no LLM). Inside the session, the orchestrator applies the guards, reads every
   `ROADMAP.md` and the open pull requests, scores the projects, picks the task and renders
   `state/brief.md`. The session pushes this claim to the `state` branch right away.
3. **Build** (the only LLM work). Following [`prompts/daily_run.md`](prompts/daily_run.md), the
   session clones the target repository, creates `factory/<yyyy-mm-dd>-<task-slug>`, implements
   the task with tests, ticks the roadmap checkbox and runs the quality gate.
4. **Review**. Conventional commits (a commit-msg hook rejects AI attribution trailers), then a pull
   request with fixed sections, validated by `orchestrator lint-pr`.
5. **Record** (`record`, no LLM). Ledger, history and schedule are updated, the lock is released,
   tomorrow's slot is drawn and everything is pushed to the `state` branch.

## How the randomness works

- **Draw**: one minute, uniformly in `[08:00, 18:00)`, from `secrets.SystemRandom` (the OS
  CSPRNG), so the schedule cannot be inferred from previous days.
- **Idempotent per date**: the slot is stored in `state/schedule.json` and never redrawn,
  whoever asks (workflow tick, session, human).
- **Gap rule**: today's time of day must be at least 90 minutes away from yesterday's, otherwise
  the minute is redrawn. Redrawing until the rule holds is a uniform draw over the allowed
  minutes; a bounded loop falls back to that explicit draw, so it always terminates. If the
  remaining window cannot satisfy the rule, it is relaxed (reported as `gap_relaxed`) rather than
  skipping the day.
- **Late start**: drawn during the window, the slot uses only the remaining part of it. Asked for
  after 18:00 with no run yet, `plan` returns `run_now: true` with `reason: catch_up`.
- **Trigger bookkeeping**: a fired slot is not fired again unless the session has not claimed it
  after 60 minutes (at most 2 attempts). A failed call is retried at the next tick.
- **Tested**: bounds, a chi-square uniformity check over 20,000 draws, the gap rule, idempotence,
  catch-up, retriggers and the DST change (`tests/test_randomizer.py`).

GitHub cron ticks can be delayed by a few minutes, so the actual start is the slot plus up to
one polling interval (20 minutes) plus the session start-up time.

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
| Kill switch | `enabled: true` | `false` (or the `FACTORY_ENABLED=false` variable) stops `plan`, `next` and `trigger` |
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
| `trigger [--dry-run] [--sync]` | poll tick: fire the session when due | 0, 1 if the call failed |
| `sync pull\|push` | merge with / publish to the `state` branch | 0, 1 on git errors |
| `lint-pr FILE` | check pull request sections and attribution | 0 valid, 1 invalid |

Every command prints one JSON document. `--now 2026-12-11T14:30` simulates any moment, which
makes it easy to replay a day:

```bash
uv run python -m orchestrator --now 2026-12-11T07:00 plan
uv run python -m orchestrator --now 2026-12-11T19:30 trigger --dry-run   # catch-up
```

For offline work, set `local_roadmap: path/to/ROADMAP.md` on a project in
`configs/projects.yaml`: the roadmap is read from disk and open pull requests are not checked.

### Wiring the daily trigger

1. Create the Claude Code cloud scheduled task that runs `prompts/daily_run.md` in this
   repository (with access to the six portfolio repositories).
2. Add the repository secrets `FACTORY_TRIGGER_URL` and `FACTORY_TRIGGER_TOKEN`. Without them,
   `plan.yml` keeps planning and only reports what it would fire (dry run).
3. To pause everything without a commit, set the repository variable `FACTORY_ENABLED=false`.

The request body sent by `CloudTaskTrigger` is provisional until the endpoint contract is
confirmed (see [`orchestrator/trigger.py`](orchestrator/trigger.py)).
`schedule_next(slot)` is the placeholder for a push-style backend that would register one-shot
runs itself.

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
  randomizer.py        daily slot: draw, gap rule, catch-up, trigger bookkeeping
  project_selector.py  weighted, explainable project scoring (pure functions)
  task_manager.py      ROADMAP.md parser, task choice, open-PR de-duplication
  budget.py            usage ledger, guards, lease-based run lock
  watch.py             release digest of tracked projects
  brief.py             renders state/brief.md from the role templates
  execution_manager.py plan / next / record / status / watch / trigger
  state_sync.py        state branch pull/push with semantic merges
  trigger.py           cloud task trigger (poll model) and schedule_next placeholder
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
