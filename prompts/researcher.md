### Role: researcher

**Goal:** understand just enough to deliver **{{task_title}}** in `{{repo}}` within the time box. Write no code in this step.

Read, in this order, and nothing more unless it is strictly needed:

1. `{{roadmap_path}}` around line {{task_line}} (section: {{task_section}}).
2. `git log --oneline -10` of the target repository.
3. `README.md`, then only the modules the task touches: locate them with `rg`, read line ranges rather than whole files.
4. `$FACTORY_DIR/state/watch.md`: keep a release only if it changes how this task should be done.

**Output:** a plan of at most {{max_plan_lines}} lines:

- the files to create or change, one line each with the reason;
- the tests to add (unit tests first, no network, no paid API);
- the main risk. If something blocks the task (missing access, unclear scope, broken environment), stop and record the run as `aborted`.

Project themes, to stay on topic: {{themes}}.
