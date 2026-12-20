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
- Orchestration costs nothing and runs anywhere, including a GitHub Actions run.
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

## ADR-005: Daily slot as a GitHub environment wait timer

**Status:** accepted (the routine fire endpoint is beta and may change); who dispatches `fire.yml`
was amended by ADR-008

**Context.** Cloud schedulers usually offer fixed cron times, not "a random time each day". The
first design polled: a workflow ran every 20 minutes and fired the session when the slot was due.
That costs about 36 workflow runs a day, most of them doing nothing. Holding a job open until the
slot on a runner was rejected too: it occupies a runner for hours.

**Decision.** `plan.yml` runs once a day at 05:05 UTC, before the 08:00-18:00 Paris window. It draws
the slot, sets the wait timer of the `factory-slot` environment to the minutes left before it
(`FACTORY_ADMIN_TOKEN`), then dispatches `fire.yml`. That workflow's job targets the same
environment, so GitHub holds it until the timer expires without using a runner. The job applies
the guards, reserves the run, and calls the routine's fire endpoint with `FACTORY_TRIGGER_TOKEN`.
The request is built in `orchestrator/trigger.py`, which is the only place to change if the
endpoint moves.

**Fallback.** Without `FACTORY_ADMIN_TOKEN` no timer can be set. `trigger.fallback` in
`configs/settings.yaml` then chooses `dispatch` (the run starts at once, with no random time that
day) or `skip` (no run that day). Without the trigger token or the routine id, `fire.yml` is a dry
run that sends nothing.

**Consequences.**
- Minute precision, with no polling and no idle runner. Actions runs twice a day at most.
- Two secrets are needed. The admin token is a fine-grained token limited to this repository, with
  `Administration: write`; it can change repository settings, so it stays out of the code and is
  never logged.
- The routine endpoint is in beta (`experimental-cc-routine-2026-04-01`). A change breaks the fire
  call, which then fails visibly in the job log. NOTE: to complete: the manual or alternative
  backend to use while the endpoint is broken.
- Runs consume the Claude subscription usage limits, not API billing.

## ADR-006: Factory state lives on a dedicated `state` branch

**Status:** accepted

**Context.** Both writers (the GitHub Actions workflows and the cloud session) start from a fresh
checkout, so the schedule, history and ledger must be stored remotely. Committing them to `main`
would mix machine-written data with code, trigger CI on every run and require write access to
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

## ADR-008: Chain the daily cycle from `fire.yml`; `plan.yml` becomes a safety net

**Status:** accepted. Amends ADR-005 (who dispatches `fire.yml`); the wait timer itself is unchanged.

**Context.** ADR-005 relied on `plan.yml` starting at 05:05 UTC. Observed in production
(2026-12-14 to 2026-12-20): GitHub delayed the scheduled run by 5 to 18 hours (it started at
10:42, 11:34, 15:54 and 22:16 UTC, and once at 01:00 the next day). The slot was then drawn in the
rest of the window, so slots landed mostly in the afternoon, or were lost. A cron is a best-effort
trigger, so a daily cycle that starts from it inherits its lateness.

**Decision.**
1. The last step of `fire.yml` (`orchestrator chain`, runs even when nothing was fired, unless the
   factory is disabled) draws tomorrow's slot, sets the wait timer to the minutes from now to that
   slot and dispatches tomorrow's `fire.yml`. The cycle no longer depends on any cron.
2. It is idempotent: a day that already has `dispatched_at` in `state/schedule.json` is left alone.
3. `plan.yml` keeps one cron a day, moved to `17 1 * * *` (an odd minute, early). It dispatches
   today only if today has no `dispatched_at` and no fire run is waiting, so it normally does
   nothing, and it restarts the chain when it broke (no admin token at the time, failed dispatch).
4. A past day whose slot never fired is closed as `skipped` with a reason: `no_trigger_token`
   (left by `fire` when the routine id or token is missing) or `slot_passed_without_fire`.
5. `clean-prs` runs in both workflows (see below).

**The wait timer is a setting of the environment, not of the run.** What we could not confirm
from GitHub's documentation is whether a job's wait duration is read when its run is queued or when
the job starts waiting at the gate. If it is read late, changing the timer while a fire job is
still waiting could move that job's start. The code does not depend on the answer:
- At most one fire job is pending. Before touching the timer, `chain` and `schedule` list the
  fire runs in `waiting`, `queued` and `pending` status and stop (`fire_pending`) if there is one.
  The run that calls `chain` is `in_progress`, and its own gate is already behind it, so the timer
  can be changed.
- The timer is set immediately before the dispatch, in the same command, and never dispatched if
  setting it failed.
- `dispatched_at` makes a second dispatch of the same day impossible without `--force`, and the
  `fire` job has `concurrency: factory` (at most one running and one pending job per group; a
  duplicate would cancel the older pending one, which is why duplicates are prevented upstream).
- Without the admin token `chain` dispatches nothing: a dispatch without a timer would start
  tomorrow's job today, hit `stale_dispatch`, and chain again.
- A fire run that is lost (cancelled by hand) is not restarted the same day. The next day's
  safety net restarts the chain, and the lost day ends `skipped`.

**Footer cleanup.** The platform appends `---` and `_Generated by [Claude Code](https://claude.ai/code)_`
to a pull request body after it was created, so the session cannot prevent it (and the
repositories forbid AI attribution, ADR-007). `clean-prs` lists open pull requests of the 6 projects,
keeps those whose head branch is `factory/*` in the same repository (never a fork, never a human's
branch), removes the footer and claude.ai links, and edits the body with a REST `PATCH` only when it
changed. It never merges, closes or comments. It needs `Pull requests: write` on the 6 projects, so
the single fine-grained token now covers 7 repositories (README, Setup); fine-grained tokens cannot
grant a different permission per repository.

**Consequences.**
- The slot is on time to the minute whenever the chain step of the previous `fire.yml` ran (it also
  runs after a failed fire). The cron delay only matters when the chain is broken.
- `fire.yml` needs `actions: write` (dispatch, list runs) and the admin token for the chain.
- The first chained day still needs one dispatch: the `plan.yml` safety net (or a manual run of it)
  starts the first link.
