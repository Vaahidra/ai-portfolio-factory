# Daily brief - 2026-12-22

Run `20261222-0954`. Mode `claude_code_session` (Claude Max subscription quota, no API billing). Model `claude-sonnet-5-5`.

| Field | Value |
|---|---|
| Project | `llm-evaluation-benchmark` (evaluation, benchmarks, llm-as-judge, regression-testing, metrics) |
| Repository | `Vaahidra/llm-evaluation-benchmark` (base `main`) |
| Task | Async runner with bounded concurrency and a per-provider rate limit |
| Roadmap | `ROADMAP.md` line 16, phase 2, P1 |
| Branch | `factory/2026-12-22-async-runner-with-bounded-concurrency-and-a-per` |
| Deadline | 2026-12-22 10:39 CET (45 min budget) |

## Why this project and this task

- Score 0.803 = priority 0.320 + roadmap 0.233 + recency 0.250 - penalty 0.000.
- Roadmap progress: 6/18 tasks done (33%).
- Next open tasks (not today): On-disk response cache keyed by a hash of provider, model, prompt and parameters; Bootstrap 95% confidence intervals for EM/F1 and latency, shown in the leaderboard; Retries with exponential backoff and timeout/error classification in item results.
- Other candidates: ai-engineering-lab (0.799), secure-agent (0.796), foundation-models-chemistry (0.693), agentic-workflow-engine (-99.206), advanced-rag-engine (-99.231).

### Role: researcher

**Goal:** understand just enough to deliver **Async runner with bounded concurrency and a per-provider rate limit** in `Vaahidra/llm-evaluation-benchmark` within the time box. Write no code in this step.

Read, in this order, and nothing more unless it is strictly needed:

1. `ROADMAP.md` around line 16 (section: Phase 2 - Speed and statistical rigour).
2. `git log --oneline -10` of the target repository.
3. `README.md`, then only the modules the task touches: locate them with `rg`, read line ranges rather than whole files.
4. `$FACTORY_DIR/state/watch.md`: keep a release only if it changes how this task should be done.

**Output:** a plan of at most 12 lines:

- the files to create or change, one line each with the reason;
- the tests to add (unit tests first, no network, no paid API);
- the main risk. If something blocks the task (missing access, unclear scope, broken environment), stop and record the run as `aborted`.

Project themes, to stay on topic: evaluation, benchmarks, llm-as-judge, regression-testing, metrics.

### Role: developer

**Goal:** implement **Async runner with bounded concurrency and a per-provider rate limit** in `Vaahidra/llm-evaluation-benchmark` on branch `factory/2026-12-22-async-runner-with-bounded-concurrency-and-a-per`, following the research plan.

Setup (run once, before the research step):

The session has no GraphQL access, so never use `gh repo clone`: use plain `git`. Reuse the sibling checkout `/home/user/llm-evaluation-benchmark` when it exists, otherwise clone over HTTPS.

```bash
if [ -d "/home/user/llm-evaluation-benchmark/.git" ]; then
  git clone --quiet "/home/user/llm-evaluation-benchmark" "$FACTORY_DIR/.work/llm-evaluation-benchmark"
  git -C "$FACTORY_DIR/.work/llm-evaluation-benchmark" remote set-url origin "https://github.com/Vaahidra/llm-evaluation-benchmark.git"
  git -C "$FACTORY_DIR/.work/llm-evaluation-benchmark" fetch origin
else
  git clone --depth 50 "https://github.com/Vaahidra/llm-evaluation-benchmark.git" "$FACTORY_DIR/.work/llm-evaluation-benchmark"
fi
cd "$FACTORY_DIR/.work/llm-evaluation-benchmark"
git config user.name "Vaahidra"
git config user.email "84381284+Vaahidra@users.noreply.github.com"
git switch -c factory/2026-12-22-async-runner-with-bounded-concurrency-and-a-per origin/main
cp "$FACTORY_DIR/scripts/hooks/commit-msg" .git/hooks/commit-msg && chmod +x .git/hooks/commit-msg
```

Rules:

- Real, useful code with tests. Follow the repository's own conventions: layout, typing, tooling, lint configuration.
- The smallest change that fully delivers the task. No drive-by refactoring, no second task.
- Update `README.md` or `docs/` whenever public behaviour changes: the docs must match the code.
- Tick the task in the same pull request: in `ROADMAP.md`, `- [ ] Async runner with bounded concurrency and a per-provider rate limit (P1)` becomes checked (`- [x]`).
- Conventional commits (`feat(scope): ...`, `fix: ...`, `test: ...`, `docs: ...`), imperative mood, small and coherent. Never add `Co-Authored-By`, `Claude-Session:` or any other AI attribution: the commit-msg hook rejects it.
- No secrets, tokens, personal data or internal hostnames in code, tests, fixtures or commit messages.
- Hard stop at 2026-12-22 10:39 CET: if the task cannot be finished cleanly by then, abort instead of pushing half-done work.

### Role: reviewer

**Goal:** review your own diff as a strict senior engineer, then open the pull request. Never merge.

Quality gate, from `$FACTORY_DIR/.work/llm-evaluation-benchmark`. Every step must pass; if the repository does not use uv, run the equivalent commands of its own tooling:

```bash
uv run ruff check . && uv run ruff format --check .
uv run pytest -q
uv export --frozen --format requirements-txt --no-hashes --no-emit-project \
  -o "$FACTORY_DIR/.work/requirements-audit.txt" \
  && uvx pip-audit --no-deps --disable-pip -r "$FACTORY_DIR/.work/requirements-audit.txt"
git diff origin/main...HEAD | grep -nE '(sk-ant-|sk-proj-|ghp_|gho_|ghs_|github_pat_|xox[abprs]-|AKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY)' \
  && echo "POSSIBLE SECRET: fix before pushing" || echo "secret scan: clean"
git log --format=%B origin/main..HEAD | grep -niE 'co-authored-by|generated with' \
  && echo "AI ATTRIBUTION FOUND: rewrite the commits" || echo "attribution check: clean"
```

- `git diff origin/main...HEAD` serves **Async runner with bounded concurrency and a per-provider rate limit** and nothing else.
- Public behaviour changed? `README.md` and `docs/` describe the new behaviour accurately.
- A check fails: fix it (at most two attempts), otherwise stop and record the run as `failed`.

Pull request:

```bash
git push -u origin factory/2026-12-22-async-runner-with-bounded-concurrency-and-a-per
# Write the body to $FACTORY_DIR/.work/pr-body.md, then validate it (sections, no AI attribution):
uv run --project "$FACTORY_DIR" python -m orchestrator lint-pr "$FACTORY_DIR/.work/pr-body.md"
# GraphQL is unavailable in this session: use the REST API only (no gh pr create / list).
existing=$(gh api "repos/Vaahidra/llm-evaluation-benchmark/pulls?state=open&head=Vaahidra:factory/2026-12-22-async-runner-with-bounded-concurrency-and-a-per" --jq 'length')
[ "$existing" = "0" ] || { echo "a pull request is already open for factory/2026-12-22-async-runner-with-bounded-concurrency-and-a-per"; exit 1; }
gh api --method POST repos/Vaahidra/llm-evaluation-benchmark/pulls \
  -f title="<type(scope): summary>" -f head=factory/2026-12-22-async-runner-with-bounded-concurrency-and-a-per -f base=main \
  -F body=@"$FACTORY_DIR/.work/pr-body.md" --jq .html_url
```

The printed `html_url` is the pull request URL to record. No `Co-Authored-By`, `Claude-Session:` trailer or claude.ai session link in commits or body.

The body uses exactly these `##` headings, in this order, each with real content:

- `## What was implemented?`
- `## Why does it matter?`
- `## Architecture`
- `## Key technical decisions`
- `## What should I understand?`
- `## How to test?`
- `## Files changed`
- `## Tests run (real output)`

"Files changed" lists every file with one line on why it changed. "Tests run (real output)" pastes the real tail of the test, lint and audit output (in code blocks), never a paraphrase. Never merge, never enable auto-merge, never push to `main`.
