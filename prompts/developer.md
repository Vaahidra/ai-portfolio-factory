### Role: developer

**Goal:** implement **{{task_title}}** in `{{repo}}` on branch `{{branch}}`, following the research plan.

Setup (run once, before the research step):

The session has no GraphQL access, so never use `gh repo clone`: use plain `git`. Reuse the sibling checkout `/home/user/{{repo_name}}` when it exists, otherwise clone over HTTPS.

```bash
if [ -d "/home/user/{{repo_name}}/.git" ]; then
  git clone --quiet "/home/user/{{repo_name}}" "{{work_dir}}"
  git -C "{{work_dir}}" remote set-url origin "https://github.com/{{repo}}.git"
  git -C "{{work_dir}}" fetch origin
else
  git clone --depth 50 "https://github.com/{{repo}}.git" "{{work_dir}}"
fi
cd "{{work_dir}}"
git config user.name "Vaahidra"
git config user.email "84381284+Vaahidra@users.noreply.github.com"
git switch -c {{branch}} origin/{{base_branch}}
cp "$FACTORY_DIR/scripts/hooks/commit-msg" .git/hooks/commit-msg && chmod +x .git/hooks/commit-msg
```

Rules:

- Real, useful code with tests. Follow the repository's own conventions: layout, typing, tooling, lint configuration.
- The smallest change that fully delivers the task. No drive-by refactoring, no second task.
- Update `README.md` or `docs/` whenever public behaviour changes: the docs must match the code.
- Tick the task in the same pull request: in `{{roadmap_path}}`, `{{task_raw}}` becomes checked (`- [x]`).
- Conventional commits (`feat(scope): ...`, `fix: ...`, `test: ...`, `docs: ...`), imperative mood, small and coherent. Never add `Co-Authored-By`, `Claude-Session:` or any other AI attribution: the commit-msg hook rejects it.
- No secrets, tokens, personal data or internal hostnames in code, tests, fixtures or commit messages.
- Hard stop at {{deadline}}: if the task cannot be finished cleanly by then, abort instead of pushing half-done work.
