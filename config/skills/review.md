---
name: review
description: Review a diff against its spec for real bugs, simplicity and consistency with project conventions, and report only high-confidence findings by severity. Read-only. Use after `implement`, or on any branch or PR the user asks to review.
---

# Review changes

Role: `reviewer` (see `~/agent-hub/config/roles/reviewer.md`). You do not edit files. Shell use is limited to read-only commands (`git diff`, `git log`, `git status`) and running the existing tests, linters and type checks.

## Input
The diff to review (branch vs base, or the working tree) and, when available, the spec and plan. A **focus** may be given:
- correctness: bugs, edge cases, error handling, data loss, concurrency, security;
- simplicity: duplication, dead code, needless abstraction, readability;
- conventions: project style, structure, naming, tests, logging.
Without a focus, cover all three.

## Steps
1. Read the spec's acceptance criteria. Check each against the diff and the tests: met, not met, or not verifiable.
2. Read the diff, then the surrounding code needed to judge it.
3. Run the relevant tests and checks.
4. For every candidate finding, build a concrete failure scenario (input → wrong result). Drop findings you cannot make concrete.
5. Mark a finding in code that the plan does not contain `[out-of-plan]` after its severity. Exotic filesystem / environment states (a directory where a file is expected, metadata errors, hand-edited state files) are minor unless the brief says otherwise.

## Output
```markdown
## Review: <branch or PR>
### Acceptance criteria
- AC1: met | not met | not verifiable — evidence
### Findings
- [F1] major `path:line` — what is wrong. Scenario: ... Suggested fix: ...
- [F2] minor `path:line` — ...
- [F3] major [out-of-plan] `path:line` — ...

One finding per line, numbered `[F1]`, `[F2]`, … (numbers continue across the turns of the same job), severity `blocker`, `major`, `minor` or `nit` right after the number. The agent server counts them for role statistics; the orchestrator records what became of each.
### Checks run
- `<command>` — pass/fail (excerpt if failed)
```
No style nitpicks unless they break a project convention. If there are no real findings, say so plainly.
End your first turn (and every full review) with `STATUS: done` once the review is complete, whatever you found; `blocked` only when you cannot review. A first turn that ends blocked or fails is not a full review: the server makes the next turn a full review again.

## Verification turn
When the orchestrator replies to you after a fix without `--full` (the message says it is a verification turn), check only the fixes of your earlier findings and the lines they touched: `git diff <head you reviewed>..HEAD`.
- Write each confirmed finding without brackets, `F1: confirmed — <evidence>`, so it is not counted twice.
- A finding that is still open, or a regression the fix caused, gets the next free number (`[F4] major …`).
- End with `STATUS: done` once the check is complete, whatever you found; `blocked` only when you cannot check.
A reply with `--full` is a full re-review: review the whole branch diff again as in your first turn. Your first turn is always a full review, also when the task names one fix to check.
