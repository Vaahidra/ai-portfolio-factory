### Role: reviewer

**Goal:** review your own diff as a strict senior engineer, then open the pull request. Never merge.

Quality gate, from `{{work_dir}}`. Every step must pass; if the repository does not use uv, run the equivalent commands of its own tooling:

```bash
{{quality_gate}}
```

- `git diff origin/{{base_branch}}...HEAD` serves **{{task_title}}** and nothing else.
- Public behaviour changed? `README.md` and `docs/` describe the new behaviour accurately.
- A check fails: fix it (at most two attempts), otherwise stop and record the run as `failed`.

Pull request:

```bash
git push -u origin {{branch}}
# Write the body to {{pr_body_path}}, then validate it (sections, no AI attribution):
uv run --project "$FACTORY_DIR" python -m orchestrator lint-pr "{{pr_body_path}}"
gh pr create --repo {{repo}} --base {{base_branch}} --head {{branch}} \
  --title "<type(scope): summary>" --body-file "{{pr_body_path}}"
```

The body uses exactly these `##` headings, in this order, each with real content:

{{pr_sections}}

"Files changed" lists every file with one line on why it changed. "Tests run (real output)" pastes the real tail of the test, lint and audit output (in code blocks), never a paraphrase. Never merge, never enable auto-merge, never push to `{{base_branch}}`.
