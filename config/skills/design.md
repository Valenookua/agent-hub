---
name: design
description: Turn an approved spec plus an exploration brief into 2–3 concrete implementation options with trade-offs, propose defaults for the remaining design questions, and have one option chosen; after implementation, check the diff against the approved plan (`conform`). Read-only. Use after `spec` and `explore`, before `implement`, and for `conform` after it.
---

# Design the implementation

Role: `architect` (see `~/agent-hub/config/roles/architect.md`). You do not edit any project file.

## Input
The approved spec and the exploration brief(s). If either is missing, say so and stop.

## Steps
1. **Design questions.** List every open question that changes the design: edge cases, error handling, backward compatibility, performance, integration points. Number them and give each a proposed default.
2. **Options.** Produce 2–3 options under different priorities:
   - minimal change, maximum reuse of existing code;
   - clean, maintainable design;
   - pragmatic middle ground.
   Drop an option if it would be identical to another.
3. **Recommend** one option and say why, in terms of the spec's acceptance criteria.
4. **Hand questions and options to the decider.** In the pipeline the orchestrator decides: it takes the recommendation unless it conflicts with `project.md` or an earlier decision, and escalates to the project-owner only per its rules. Working directly with the user: present them and STOP until the user answers and picks.
5. After the choice, record the chosen option and the rejected ones in `global_decisions.md`, and turn the chosen option into the implementation plan.

## Pair helper (`design:pair`)
As `--slot helper` you are the independent half of the pair. Your first turn gets the spec and the exploration only: do not read the main architect's options or plan, even where you could find them. Write a short design pitch (20–30 lines): the architecture you would choose, its key invariant and the 3 main risks — not a commit-by-commit plan.
When the orchestrator then sends you the main plan (`agent reply`), compare it with your pitch and number every difference, missing option or risk `[C1] <blocker|major|minor|nit> …`. The main architect answers each one; where the designs differ, the orchestrator decides with both in front of it and records the rejected option in `global_decisions.md`.

## Option format
```markdown
### Option A — <name> (<priority>)
- Changes: files/modules touched and what changes in each
- New code: modules, functions, data structures
- Tests: what is added or changed
- Trade-offs: + ... / − ...
- Risk: low | medium | high — why
```

## Implementation plan format (after approval)
Ordered steps; each step is one commit-sized unit with: what changes, which files, how it is verified (test or command), which acceptance criteria it covers.

## Plan conformance (`conform` block)
After implement, before review. Input: the approved plan (or the brief / spec the orchestrator names as the plan) and the branch. Read the diff (`git diff <base>...<branch>`) and list everything the plan does not contain: new mechanisms, new persisted state or files, behaviour changes outside the scope, recovery / concurrency changes. Do not judge code quality; that is the review.
```markdown
- [P1] `path:line` — <what is not in the plan> — remove
- [P2] `path:line` — <what> — plan gap: <why the plan cannot be met without it>
```
Changes that follow directly from an acceptance criterion (test fixtures, expected values) are in the plan; do not list them.
If everything is in the plan, say `no unplanned code`.
