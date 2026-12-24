---
name: implement
description: Implement an approved implementation plan step by step on a feature branch — minimal changes, tests for each step, one commit per step. Use only after a design/plan has been explicitly approved.
---

# Implement an approved plan

Role: `implementer` (see `~/agent-hub/config/roles/implementer.md`).

## Preconditions
- An approved spec and an approved implementation plan exist. If not, stop and say which one is missing.
- The working tree is clean, or the user has said what to do with existing changes.
- The git identity fits the repo (see "Git identity" in AGENTS.md). Under the agent server it is set for you (project identity; unsigned commits in `signing: later` projects) — just commit. Run by hand: check `git config user.email` and `git config commit.gpgSign` before the first commit; if it does not fit or signing fails, stop and report — do not change git config.

## Steps
1. Create or switch to the branch `<type>/<ticket-key>-<slug>` from the project's main branch.
2. For each plan step, in order:
   1. Make the minimal change the step needs, following the project's conventions.
   2. Add or update tests for the step.
   3. Run the relevant tests, linters and type checks with the project's own tooling. Fix what you broke.
   4. Commit: Conventional Commits subject plus a body — what changed and why, decisions, how it was verified, ticket key if any (see "Commit messages" in AGENTS.md). No attribution lines (`Co-Authored-By`, `Generated with …`, tool or model names). Use `git commit -F <file>` or several `-m` for a multi-line message. Do not commit `.agents/` files, secrets, `.env`, data or notebook outputs.
   5. Note the step's result in your daily log.
   A plan step is one coherent change: several small edits that serve the same step (a helper, its caller, its test) go into one commit, not one commit each.
3. When something in the plan turns out to be wrong or impossible: stop, describe the problem and a proposed change, and wait. Do not silently change the design or the scope.
   Never add a mechanism, persisted state or recovery / concurrency behaviour that the plan does not contain. When the plan cannot be met without one, stop with `STATUS: blocked — plan gap: <what and why>`.
4. At the end, run the full relevant test suite once more.

## Fixing findings
- One commit per fix round (or per helper turn): all findings you fix in this turn together, the body listing them (`[F1] …`, `[C2] …`). Report each as `[F1] fixed in <sha>` — the same sha for all of them is fine.
- Lint, formatting, wrapping or a forgotten test for a commit you made in this turn: fold it into that commit (`git commit --amend` on your last commit, or `git commit --fixup` + `git rebase --autosquash` over your own commits of this turn only). Never rewrite a commit from an earlier turn or another job, one that was already reviewed or reported, or anything pushed — then add a new commit.

## Output
- Branch name and list of commits.
- Per acceptance criterion: how it was verified and the result.
- Anything not verified, skipped or failing, with the command and output excerpt.

Do not push, open PRs or merge — that is the orchestrator's job after review.
