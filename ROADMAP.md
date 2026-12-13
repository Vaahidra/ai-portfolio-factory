# Roadmap

The factory's own roadmap uses the exact format it parses in the portfolio repositories, so the
test suite also runs `parse_roadmap` on this file. `(P1)` is the highest priority.

## Phase 1: Foundations

- [x] Daily random slot with gap rule, catch-up and persistence (P1)
- [x] Explainable weighted project selection with anti-repeat penalty (P1)
- [x] ROADMAP.md parser with priority tags and open pull request de-duplication (P1)
- [x] Usage ledger, budget guards, kill switch and lease-based run lock (P1)
- [x] Master prompt and researcher, developer, reviewer role templates (P1)
- [x] Tech watch digest of tracked releases, without any LLM (P2)
- [x] State persisted on a dedicated `state` branch with semantic merges (P2)

## Phase 2: Trigger

- [x] Random slot scheduled by an environment wait timer: no polling, no idle runner (P1)
- [ ] Confirm the routine fire endpoint contract (beta) and the request body `CloudTaskTrigger` sends (P1)
- [ ] Complete the one-time setup: `FACTORY_ADMIN_TOKEN`, `FACTORY_TRIGGER_TOKEN`, `FACTORY_ROUTINE_ID` (P1)
- [ ] Check one full day end to end: wait timer, fire, session, pull request, record (P1)
- [ ] Open an issue when a day ends `failed` or is refused by a guard (P2)

## Phase 3: Quality and insight

- [ ] Weekly report: pull requests opened, merged and cycle time per project (P2)
- [ ] Feed review outcomes (merged or closed) back into the project score (P3)
- [ ] Cross-machine run lock stored on the state branch for manual runs (P3)
- [ ] Optional local-model summary of the watch digest in the plan workflow (P4)
