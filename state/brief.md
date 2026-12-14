# Daily brief - 2026-12-14

Run `20261214-1210`. Mode `claude_code_session` (Claude Max subscription quota, no API billing). Model `claude-sonnet-5-5`.

| Field | Value |
|---|---|
| Project | `advanced-rag-engine` (rag, hybrid-search, reranking, vector-databases, retrieval-evaluation) |
| Repository | `Vaahidra/advanced-rag-engine` (base `main`) |
| Task | Add a `docker-compose.yml` for Qdrant and a CI integration job that indexes the bundled corpus against a real server |
| Roadmap | `ROADMAP.md` line 16, phase 2, P1 |
| Branch | `factory/2026-12-14-add-a-docker-compose-yml-for-qdrant-and-a-ci` |
| Deadline | 2026-12-14 12:55 CET (45 min budget) |

## Why this project and this task

- Score 0.876 = priority 0.400 + roadmap 0.226 + recency 0.250 - penalty 0.000.
- Roadmap progress: 6/17 tasks done (35%).
- Next open tasks (not today): Cross-encoder reranker (`sentence-transformers` CrossEncoder) behind the `Reranker` protocol, benchmarked against the lexical reranker; Benchmark `all-MiniLM-L6-v2` against the hashing embedder on the bundled set and publish the results table; PDF ingestion with `pypdf`, keeping page numbers in chunk metadata.
- Other candidates: llm-evaluation-benchmark (0.803), ai-engineering-lab (0.799), secure-agent (0.796), foundation-models-chemistry (0.693), agentic-workflow-engine (-99.349).

### Role: researcher

**Goal:** understand just enough to deliver **Add a `docker-compose.yml` for Qdrant and a CI integration job that indexes the bundled corpus against a real server** in `Vaahidra/advanced-rag-engine` within the time box. Write no code in this step.

Read, in this order, and nothing more unless it is strictly needed:

1. `ROADMAP.md` around line 16 (section: Phase 2: Production-grade retrieval).
2. `git log --oneline -10` of the target repository.
3. `README.md`, then only the modules the task touches: locate them with `rg`, read line ranges rather than whole files.
4. `$FACTORY_DIR/state/watch.md`: keep a release only if it changes how this task should be done.

**Output:** a plan of at most 12 lines:

- the files to create or change, one line each with the reason;
- the tests to add (unit tests first, no network, no paid API);
- the main risk. If something blocks the task (missing access, unclear scope, broken environment), stop and record the run as `aborted`.

Project themes, to stay on topic: rag, hybrid-search, reranking, vector-databases, retrieval-evaluation.

### Role: developer

**Goal:** implement **Add a `docker-compose.yml` for Qdrant and a CI integration job that indexes the bundled corpus against a real server** in `Vaahidra/advanced-rag-engine` on branch `factory/2026-12-14-add-a-docker-compose-yml-for-qdrant-and-a-ci`, following the research plan.

Setup (run once, before the research step):

The session has no GraphQL access, so never use `gh repo clone`: use plain `git`. Reuse the sibling checkout `/home/user/advanced-rag-engine` when it exists, otherwise clone over HTTPS.

```bash
if [ -d "/home/user/advanced-rag-engine/.git" ]; then
  git clone --quiet "/home/user/advanced-rag-engine" "$FACTORY_DIR/.work/advanced-rag-engine"
  git -C "$FACTORY_DIR/.work/advanced-rag-engine" remote set-url origin "https://github.com/Vaahidra/advanced-rag-engine.git"
  git -C "$FACTORY_DIR/.work/advanced-rag-engine" fetch origin
else
  git clone --depth 50 "https://github.com/Vaahidra/advanced-rag-engine.git" "$FACTORY_DIR/.work/advanced-rag-engine"
fi
cd "$FACTORY_DIR/.work/advanced-rag-engine"
git config user.name "Vaahidra"
git config user.email "84381284+Vaahidra@users.noreply.github.com"
git switch -c factory/2026-12-14-add-a-docker-compose-yml-for-qdrant-and-a-ci origin/main
cp "$FACTORY_DIR/scripts/hooks/commit-msg" .git/hooks/commit-msg && chmod +x .git/hooks/commit-msg
```

Rules:

- Real, useful code with tests. Follow the repository's own conventions: layout, typing, tooling, lint configuration.
- The smallest change that fully delivers the task. No drive-by refactoring, no second task.
- Update `README.md` or `docs/` whenever public behaviour changes: the docs must match the code.
- Tick the task in the same pull request: in `ROADMAP.md`, `- [ ] Add a `docker-compose.yml` for Qdrant and a CI integration job that indexes the bundled corpus against a real server (P1)` becomes checked (`- [x]`).
- Conventional commits (`feat(scope): ...`, `fix: ...`, `test: ...`, `docs: ...`), imperative mood, small and coherent. Never add `Co-Authored-By`, `Claude-Session:` or any other AI attribution: the commit-msg hook rejects it.
- No secrets, tokens, personal data or internal hostnames in code, tests, fixtures or commit messages.
- Hard stop at 2026-12-14 12:55 CET: if the task cannot be finished cleanly by then, abort instead of pushing half-done work.

### Role: reviewer

**Goal:** review your own diff as a strict senior engineer, then open the pull request. Never merge.

Quality gate, from `$FACTORY_DIR/.work/advanced-rag-engine`. Every step must pass; if the repository does not use uv, run the equivalent commands of its own tooling:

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

- `git diff origin/main...HEAD` serves **Add a `docker-compose.yml` for Qdrant and a CI integration job that indexes the bundled corpus against a real server** and nothing else.
- Public behaviour changed? `README.md` and `docs/` describe the new behaviour accurately.
- A check fails: fix it (at most two attempts), otherwise stop and record the run as `failed`.

Pull request:

```bash
git push -u origin factory/2026-12-14-add-a-docker-compose-yml-for-qdrant-and-a-ci
# Write the body to $FACTORY_DIR/.work/pr-body.md, then validate it (sections, no AI attribution):
uv run --project "$FACTORY_DIR" python -m orchestrator lint-pr "$FACTORY_DIR/.work/pr-body.md"
# GraphQL is unavailable in this session: use the REST API only (no gh pr create / list).
existing=$(gh api "repos/Vaahidra/advanced-rag-engine/pulls?state=open&head=Vaahidra:factory/2026-12-14-add-a-docker-compose-yml-for-qdrant-and-a-ci" --jq 'length')
[ "$existing" = "0" ] || { echo "a pull request is already open for factory/2026-12-14-add-a-docker-compose-yml-for-qdrant-and-a-ci"; exit 1; }
gh api --method POST repos/Vaahidra/advanced-rag-engine/pulls \
  -f title="<type(scope): summary>" -f head=factory/2026-12-14-add-a-docker-compose-yml-for-qdrant-and-a-ci -f base=main \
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
