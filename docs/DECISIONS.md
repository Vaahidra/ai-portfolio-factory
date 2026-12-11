# Architecture decision records

Short records of the choices that shape the factory. Each one states the context, the decision
and what it costs.

## ADR-001: Run the engineering work in a Claude Code cloud session on the subscription

**Status:** accepted

**Context.** Implementing a roadmap task means cloning a repository, reading code, editing
several files, running tests and linters, iterating on failures and opening a pull request. That
is an agentic, tool-heavy loop. Rebuilding it on top of the raw Messages API would mean writing
and maintaining a tool-use harness (file editing, shell, git, retries) and paying for every
token of a loop that routinely reads tens of thousands of tokens.

**Decision.** The factory produces a brief and hands it to a Claude Code cloud session that runs
on the Claude Max subscription. The session already provides the tools, the sandbox and the
agent loop. The factory's own job stops at "what, where, under which constraints".

**Consequences.**
- The marginal cost of a run is subscription quota, not an invoice that grows with usage.
- The session is bounded by the plan's usage limits, so runs are capped: one task per day,
  45 minutes, token economy rules in the master prompt.
- The factory depends on the cloud session's capabilities (repository access, `gh`, `uv`).
  The master prompt checks for them and aborts cleanly instead of improvising.

## ADR-002: No LLM in the orchestration

**Status:** accepted

**Context.** Scheduling, choosing a project, parsing a checklist and enforcing budgets are
deterministic problems with clear rules. Using a model there would add cost, latency and
non-reproducible decisions to the part of the system that must be the most predictable.

**Decision.** The orchestrator is plain Python: a CSPRNG for the slot, a weighted score for the
project, a markdown parser for the task, a ledger and guards for the budget, the GitHub release
API for the tech watch. Every decision is explainable (the score breakdown is printed in the
brief) and covered by unit tests.

**Consequences.**
- Orchestration costs nothing and runs anywhere, including a GitHub Actions tick.
- A crash, a rerun or a replay with `--now` gives the same answer for the same inputs (the
  slot is persisted; the tie-break is seeded by the date).
- Judgement calls (is this release relevant? how to implement the task?) are explicitly left to
  the session, which receives the raw facts in the brief and the watch digest.

## ADR-003: Metered API budget defaults to 0 EUR

**Status:** accepted

**Context.** The Anthropic API is billed per token, separately from the subscription. An
unattended daily job with an API key and no ceiling is an open-ended liability: a retry loop or
an oversized prompt can burn money without anyone watching.

**Decision.** `budget.api_daily_eur` and `budget.api_monthly_eur` default to `0`, which makes
the guard refuse API mode outright. `AnthropicAPIProvider` exists and is tested, but it only
runs when both budgets are above 0, token prices are configured (a ceiling cannot be enforced
without them) and `ANTHROPIC_API_KEY` is set. The SDK is imported lazily, only after every guard
passed, and is an optional dependency. Tests inject fake clients and assert the SDK is never
imported on refusal paths.

**Consequences.**
- Enabling paid usage is an explicit, reviewable configuration change, never an accident.
- Even when enabled, every call is estimated before it is sent and recorded in the ledger;
  daily and monthly ceilings are checked against what was actually spent.
- The API provider is text-only: it can prepare research notes but cannot replace the session
  for tool-using roles, and `next` refuses to run in that mode.

## ADR-004: Random daily slot with a gap rule

**Status:** accepted

**Context.** A portfolio that changes at exactly the same time every day looks automated, and a
fixed schedule is easy to predict. A purely random time, on the other hand, can land twice in a
row at nearly the same hour.

**Decision.** One slot per day, uniform at minute precision in 08:00-18:00 Europe/Paris, drawn
with `secrets.SystemRandom`, persisted (idempotent per date), redrawn when it falls within 90
minutes of the previous day's time. Late calls use the remaining window; after the window closes
a missed day becomes a catch-up run.

**Consequences.**
- The time of day varies with no detectable pattern, and the rule always terminates (explicit
  draw among allowed minutes after a bounded redraw loop).
- Persisting the slot is required: the planner runs on ephemeral runners (ADR-006).

## ADR-005: Poll-based trigger from GitHub Actions

**Status:** accepted (endpoint contract provisional)

**Context.** Cloud schedulers usually offer fixed cron times, not "a random time each day".
The slot must be drawn and fired by something that runs during the day without an LLM.

**Decision.** `plan.yml` ticks every 20 minutes from 06:00 to 17:40 UTC (which covers the Paris
window in winter and summer). Each tick pulls the state, plans, and calls the Claude Code cloud
scheduled-task endpoint once when the slot is due. The claim is pushed to the `state` branch
before the call, a fired slot waits 60 minutes for the session to claim it before one retry, and
missing secrets turn every tick into a dry run. `schedule_next(slot)` remains as the interface
for a future push-style backend.

**Consequences.**
- Precision is bounded by the polling interval plus GitHub's cron delays (minutes, acceptable
  for this use).
- About 36 short ticks per day; most of them change nothing and push nothing.

## ADR-006: Factory state lives on a dedicated `state` branch

**Status:** accepted

**Context.** Both writers (GitHub Actions ticks and the cloud session) start from a fresh
checkout, so the schedule, history and ledger must be stored remotely. Committing them to `main`
would mix machine-written data with code, trigger CI on every tick and require write access to
the branch humans review.

**Decision.** `state/` and `logs/` are ignored on `main` and published to the `state` branch by
`orchestrator sync`. Commits are built in a temporary index (the working tree, the real index
and `HEAD` are never touched) and pushed with retries. Files are merged semantically: a schedule
entry keeps its most advanced status, history and ledger are unions keyed by run.
`sync` refuses `main`, `master` and other protected names.

**Consequences.**
- `main` contains only code and documentation; the run history is fully auditable on `state`.
- Concurrent pushes resolve without losing data. A cross-machine lock is not implemented: the
  local lease plus the `running` status on the `state` branch prevent duplicates in practice
  (see ROADMAP).

## ADR-007: Pull requests only, no AI attribution

**Status:** accepted

**Context.** The repositories are a public portfolio. Every change must be reviewable and
reversible, and commits must read like the work of their owner.

**Decision.** The session works on `factory/<date>-<slug>` branches and opens pull requests with
eight fixed sections (what, why, architecture, decisions, what to understand, how to test, files
changed, real test output). It never merges or enables auto-merge. A commit-msg hook installed
in every clone rejects `Co-Authored-By` and "Generated with" lines, and `orchestrator lint-pr`
rejects pull request bodies with missing sections or AI attribution.

**Consequences.**
- A human review is the only path to `main` in the portfolio repositories.
- The pull request template doubles as documentation of each increment.
