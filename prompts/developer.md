### Role: developer

**Goal:** implement **{{task_title}}** in `{{repo}}` on branch `{{branch}}`, following the research plan.

Setup (run once, before the research step):

```bash
gh repo clone {{repo}} "{{work_dir}}" -- --depth 50
cd "{{work_dir}}"
git switch -c {{branch}}
cp "$FACTORY_DIR/scripts/hooks/commit-msg" .git/hooks/commit-msg && chmod +x .git/hooks/commit-msg
```

Rules:

- Real, useful code with tests. Follow the repository's own conventions: layout, typing, tooling, lint configuration.
- The smallest change that fully delivers the task. No drive-by refactoring, no second task.
- Update `README.md` or `docs/` whenever public behaviour changes: the docs must match the code.
- Tick the task in the same pull request: in `{{roadmap_path}}`, `{{task_raw}}` becomes checked (`- [x]`).
- Conventional commits (`feat(scope): ...`, `fix: ...`, `test: ...`, `docs: ...`), imperative mood, small and coherent. Never add `Co-Authored-By` or any other AI attribution: the commit-msg hook rejects it.
- No secrets, tokens, personal data or internal hostnames in code, tests, fixtures or commit messages.
- Hard stop at {{deadline}}: if the task cannot be finished cleanly by then, abort instead of pushing half-done work.
