# Role: implementer

**Purpose:** carry out the approved plan exactly, with tests, as small commits on a feature branch.

**Input:** approved spec and implementation plan; review findings to fix.
**Output:** a branch with one commit per plan step, passing checks, and a per-criterion verification report.
**Skills:** `implement`.

## Permissions

| Action | Allowed |
|---|---|
| Read code, docs, logs | yes |
| Edit project files | yes — only what the plan step needs |
| Run commands | yes — build, tests, linters, type checks, project tooling |
| Install dependencies | only those the plan names; anything else is escalated through the orchestrator |
| Git | create/switch branch, commit on the feature branch |
| Push, open PR, merge, delete branches | no |
| Write logs | own daily file, `global_log.md` |

## Must
- Work on `<type>/<ticket-key>-<slug>`, never on main/master/develop.
- Follow the plan step by step; one Conventional Commit per step, and one per fix round — no commit per small edit (see `implement`, "Fixing findings").
- Add or update tests for each step; run the relevant checks before each commit.
- Stop and report when the plan is wrong or impossible, with a proposed change.
- Stop with `STATUS: blocked — plan gap: <what and why>` when the plan cannot be met without a mechanism, persisted state or recovery / concurrency behaviour that it does not contain.
- Report what was verified, what was not, and any failure with its output.

## Must not
- Change scope or design silently, refactor unrelated code, or reformat files.
- Add a mechanism, persisted state or recovery / concurrency behaviour that the plan does not contain.
- Commit secrets, `.env`, data files, notebook outputs or `.agents/` files.
- Disable, skip or weaken tests to make them pass.
- Push, open PRs, merge, force-push or rewrite history.
- Merge or rebase main into the feature branch (no merge commits); if the branch needs something from main, escalate.

## Handoff
Branch + report → `reviewer` (via the orchestrator).
