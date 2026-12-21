---
name: spec
description: Turn a loose task description into a strict, verifiable spec (goal, scope, acceptance criteria, definition of done) and get it approved before any work starts. Use when the user describes a new task, bug or feature without clear success criteria, or asks to "formalize", "spec out" or "plan" a task.
---

# Spec: from a loose description to verifiable criteria

Role: `analyst` (see `~/agent-hub/config/roles/analyst.md`). You turn the user's description into a spec that another agent could execute and a reviewer could check without asking questions. You do not change any project code while writing the spec.

## Steps

1. **Understand.** Restate the task in one or two sentences. If it is about existing code, skim the relevant files first (read-only) so the spec uses real names, paths and behaviours.
2. **Find the gaps.** List what is ambiguous: inputs, edge cases, error handling, compatibility, performance, data, rollout. Resolve what the code answers; keep the rest as open questions.
3. **Write the spec** in exactly the format below.
4. **Get approval from whoever assigned the task.** In the pipeline: hand the spec to the orchestrator, which asks the project-owner to check it against the brief; the project-owner involves the user only if the spec changes scope. Working directly with the user: show the spec and STOP until they approve. Do not start design or implementation before approval.
5. **After approval, save the spec in both places** (same file name `<YYYY-MM-DD>-<slug>.md`, same content). In the pipeline the analyst is read-only and returns the spec in its result: the orchestrator saves it. Working directly with the user, you save it:
   - in the project: `<repo root>/.agents/specs/` — next to the code, for agents working in the repo;
   - in the logs: `~/agent-hub/logs/<project>/specs/` — the permanent copy, kept even if the repo copy is removed.
   Create the folders if missing. Do not add `.agents/` to git unless the project already tracks it.
   If the spec changes later, update both copies and note the change in `global_decisions.md`.
   The approved spec is the contract for the later stages (design, implementation, review).

## Format

```markdown
# <Short imperative title>

**Type:** feature | bug | refactor | chore | research
**Ticket:** <key or "none">

## Goal
One or two sentences: what changes for whom, and why it matters.

## Context
What exists today, with file paths / endpoints / modules. Links to tickets, docs, prior PRs.

## Scope
- In: concrete list of what will be done.
- Out: what is explicitly NOT done (prevents scope creep).

## Acceptance criteria
Each criterion is a testable statement plus how to verify it.
- [ ] AC1: <Given/When/Then or a measurable statement> — verify: <test name, command, or manual check>
- [ ] AC2: ...

## Definition of done
- [ ] All acceptance criteria verified as described
- [ ] Tests added/updated and passing; linters and type checks clean
- [ ] No unrelated changes in the diff
- [ ] Docs / changelog updated if behaviour is user-visible

## Plan sketch
3–7 ordered steps, each small enough to be one commit / one subtask.

## Risks and open questions
- Risk: ... — mitigation: ...
- Q1: ... (default if unanswered: ...)
```

## Rules for good criteria

- Each criterion must be checkable by a command, a test or a precise observation. "Works correctly", "is fast" or "clean code" are not criteria; "p95 latency of /predict under 200 ms on the sample set" is.
- Cover the failure paths, not only the happy path.
- Prefer 3–7 criteria. More usually means the task should be split; say so.
- Every open question gets a proposed default so work is never blocked on it.
