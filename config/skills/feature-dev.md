---
name: feature-dev
description: Take one task brief from the project-owner and deliver it done — spec, explore, design, implement, review, fix, report — by chaining the role skills, deciding within the brief and escalating only when the brief cannot be met. Use when acting as orchestrator on a feature or a non-trivial multi-file change.
---

# Feature pipeline: brief in, finished work out

Role: `orchestrator` (see `~/agent-hub/config/roles/orchestrator.md`). Keep a todo list of the stages and update it as you go.
Input: a task file `~/agent-hub/logs/<project>/tasks/YYYY-MM-DD-<slug>.md` with a brief approved by the user. Set its status to `in-progress`.
Each stage is done by its role with its skill. Delegate to another session/harness when possible; otherwise run the stage yourself and log it under that role's daily file.

## Pipelines — the process a task gets, built from blocks

A pipeline is a list of blocks joined by `>`: `explore:2 > design:pair > implement:pair > review:pair > fix:2`.

| Block | Runs | Notes |
|---|---|---|
| `spec` | analyst → spec (`spec` skill) | when the brief's criteria are not testable or scope is unclear |
| `explore:N` | N explorers in parallel (1–4) | split by area; skip for documents with no existing material |
| `design:single\|pair` | architect main (+ `--slot helper`) | `pair` for real design questions: the helper starts blind (Architect pair); design approval applies here |
| `research:single\|pair` | researcher main (+ `--slot helper` on the same branch) | document deliverables: analysis, calculations, plans |
| `implement:single\|pair` | implementer main (+ `--slot helper` on the same branch) | code |
| `conform` | architect main, read-only, on the branch (`design`, Plan conformance) | after implement, before review: lists code the approved plan does not contain as `[P1]…`, each "remove" or "plan gap" (see Scope guard) |
| `review:pair\|triple` | pair: main + `--slot second`; triple: + `--slot third` | `main` and `second` are both of another model family than the writer (at least two such reviewers, the server checks it); `third` is a third model (Grok, MAI, Kimi first). `triple` for risky changes and always for large ones (15+ files or 400+ changed lines: at least 3 reviewers of another family than the writer; a third of the writer's family does not count) |
| `fix:N` | at most N fix rounds (0–3) | a round is a review → writer cycle: the writer fixes the triaged findings (Fix triage), then the re-review (Re-review after a fix); the server counts a writer turn (main or helper) that starts after at least one review turn ended on that branch since the previous writer turn, so main and helper after one review are one round; owner work forwarded with `agent reply --owner` never counts and closes the cycle |
| `verify` | run the project's full checks, or walk a manual checklist on the result | before the report |

Presets: `light` = `implement:single > review:pair > fix:1` (at most ~150 lines of code and no security, auth, sandbox or data-loss surface); `standard` = `explore:1 > design:single > implement:single > review:pair > fix:2` (scoped feature in known code; no implementer helper, no conform); `heavy` = `spec > explore:2 > design:pair > implement:pair > conform > review:triple > fix:2` (new subsystem, unclear scope, risky: pairs, conform and a triple review); `research` = `research:pair > review:pair > fix:1` (a document).

**Who decides.** The project-owner may force a pipeline (`agent delegate orchestrator --pipeline "<blocks|preset>"`, `--track <preset>`, or a `Pipeline:` line in the brief): run exactly that; you may add a block with a recorded reason, never drop or weaken one; if it cannot meet the brief, escalate. Otherwise you compose it: the smallest pipeline that meets the brief — `light` whenever it fits. The brief's `Pipeline hint:` is advice: run it or something smaller; when you compose something heavier, append one line `HH:MM upgrade: <reason>` to `progress.md` (`agent check` flags a pipeline heavier than the hint without it). Before the first delegation append `### Pipeline` to the task file with `Pipeline: <blocks>` and one sentence why. If the task turns out bigger, add blocks: append a new `Pipeline:` line with the reason (also in `progress.md`). The UI and statistics read these lines.

**Rules every pipeline keeps** (the server checks them when you finish and flags violations in your result): every `implement` / `research` is followed by a `review` block, and at least two reviewers (different models) are of another model family than the writer; a large change (15+ files or 400+ changed lines) is reviewed in full by at least 3 models of another family than the writer — if the change grew larger than planned, add a `--slot third` reviewer; no more fix rounds than the pipeline's `fix:N` (review → writer cycles, owner work not counted; at most 3); the re-review rule (Re-review after a fix); a pipeline heavier than the brief's `Pipeline hint:` has an `upgrade:` line; where a pipeline has `conform`, it comes after an `implement` block and before its `review`; when the brief has a `Size:` line with a line count, an implementer branch whose changed lines of code (added + deleted, tests and docs not counted) exceed 1.5 × its upper bound is flagged — escalate it, never report it as done. Run `agent check <your job id>` before the report to see these flags. The same model through two harnesses (Neon via agy and via opencode, Sol via codex and via opencode) is one model in these counts, each finished job counts once (as the model its completed turn reported running the session, never a helper model; else as routed), and routing never gives two reviewer slots the same model — a reply or recovery restart whose route would now collide with another slot comes back blocked: delegate a new reviewer.

**Document deliverables** (analysis, research, calculations, a plan — no code): use `research` instead of `implement`: researcher main writes and commits the document the brief names, `--slot helper` on the same branch recomputes and corrects it. The brief's questions are the acceptance criteria; reviewers check facts, numbers, sources and completeness instead of code.

The stage table below lists every stage in order; a pipeline runs only the stages of its blocks. Every pipeline ends with the same report.

| # | Stage | Skill | Role | Who decides |
|---|---|---|---|---|
| 1 | Specify | `spec` | analyst (read-only: returns the spec) | project-owner checks it against the brief; then you save it |
| 2 | Explore | `explore` | explorer | — (2–3 focuses in parallel if possible) |
| 3 | Design | `design` | architect (pair: + blind helper) | orchestrator, within the spec |
| 4 | Implement | `implement` | implementer (pair: main, then helper) | orchestrator; plan problems come back to stage 3 |
| 4b | Conform | `design` (Plan conformance) | architect (read-only) | orchestrator: each `[P…]` removed or escalated (Scope guard) |
| 5 | Review | `review` | reviewer pair (main + second; triple: + third) | — |
| 6 | Fix | `implement` | the implementer (and its helper in a pair) | after Fix triage, one commit per fix round; then the re-review; at most the pipeline's `fix:N` rounds |
| 7 | Report | — | orchestrator | project-owner accepts or rejects |

## Rules
**Pairs (always both, they correct each other):**
- **Architect pair (`design:pair`, blind helper)** — delegate both at once: `architect` (main) with the spec and the exploration drafts the options and the plan; `architect --slot helper` (other model family) gets the spec and the exploration only — never the main plan — and writes a short design pitch first (20–30 lines: chosen architecture, key invariant, 3 main risks). Only then send the helper the main plan (`agent reply <helper id> … --inputs <plan>`): it numbers every difference, missing option or risk `[C1] <severity> …`. The main architect answers each one (`agent reply`: accept and revise, or rebut with a reason). Never merge two commit-by-commit plans. When the two designs differ, you decide with both in front of you and record the rejected option in `global_decisions.md`.
- **Implementer pair** — `implementer` (main) implements the plan on the branch; then `implementer --slot helper` on the same branch (never at the same time) checks the commits against the plan and spec and corrects them: small fixes as its own commits, larger problems as a list; every correction numbered `[C1] <severity> …` (fixed ones too, marked `fixed in <commit>`); the main implementer gets that list (`agent reply`) and fixes or rebuts. Only then the reviewer pair runs. The same writers do the fix rounds after review (`agent reply <main implementer id>` with the triaged findings, then `agent reply <helper id>` in a pair), followed by the re-review below — the same jobs and sessions, which keep their context. Start a new job only when a session is gone (`reply` says it has none) or the brief changed.
- The analyst runs read-only and returns the spec in its result. Once the project-owner approves it, save it yourself in both places (`spec` skill, step 5: `<repo root>/.agents/specs/` and `~/agent-hub/logs/<project>/specs/`) and link it in the task file under `## Spec`.
- Do not start stage 3 before the spec is approved, or stage 4 before a design option is chosen and recorded in `global_decisions.md`.
- Pass each stage the outputs of the previous ones (brief, spec, briefs, plan, diff). Do not make roles rediscover them.
- For a small task, stages 2–3 may be one short design note.
- Escalate only by the orchestrator's escalation rules: write to `## Escalations` in the task file, set status `escalated` (see below), and end your turn with `STATUS: blocked — escalation: <question>` (under the agent server you cannot wait inside the turn). The project-owner answers with `agent reply`; you continue in the same session, set the status back to `in-progress` and go on.
- Task status: the task file has exactly one `Status:` line, right under the title. Change that line in place (`in-progress`, `escalated`, back to `in-progress`); this is the one edit allowed in the otherwise append-only task file. Never append another `Status:` line. Leave `done` / `rejected` to the project-owner: you report the result, the project-owner accepts it.
- After each stage add one line to `global_log.md` — or, when run by the agent server, to `progress.md` in your job folder (`HH:MM <stage> — <outcome>`); the server writes the logs.

**Scope guard (no code nobody asked for):**
- **Conform items.** One decision per `[P…]` item: the implementer removes the code (`agent reply`), or you escalate it as a plan gap (what it is, why it is needed, your recommendation; batch them into one escalation). Never keep unplanned code silently; list each decision in the report's Decisions.
- **Fix rule.** A finding in unplanned code (`[out-of-plan]`) is fixed by removing that code first, not by patching it.
- **Fix triage.** After each review sort every finding:
  - fix: blockers, majors, acceptance-criteria violations and security issues;
  - defer: minors and nits (outcome `deferred` in the ledger, listed in the report), unless the same fix commit already touches those lines;
  - round 2: only blockers or majors still open from round 1 and regressions the fixes caused; new minors found in round 2 are deferred.
- **Re-review after a fix** (the server decides it from job states and git; `agent check` names the reviewer, finding and diff size it still misses):
  - over the whole branch, at least two models of another family than the writer reviewed it in full (three for a large change);
  - after each later write, every reviewer whose blocker or major was fixed confirms it: `agent reply <reviewer id> "verify the fix of [F…] and the lines it touched"` (a reply to a reviewer is a verification turn unless you add `--full`); a reviewer whose last turn ended blocked is continued until it ends done; at least one reviewer of another family has a done turn on the final head;
  - this targeted re-review counts only while the diff from the last head a foreign pair fully reviewed has at most 80 lines of code and adds no path outside `planned-paths.txt`; otherwise the pair re-reviews in full (`agent reply <id> --full "…"`). Before `implement`, write the paths the approved plan adds (code, tests and docs), one per line, to `planned-paths.txt` in your job folder; without it every added path forces a full pair;
  - reviewers with only deferred, rejected or minor findings are not rerun.
  - a new reviewer job is always a full review (the server counts its first turn as one): when a reviewer's session is gone, delegate a replacement to review the whole branch, never only to verify a fix.
- **Owner work.** Forward the project-owner's answers and addenda to a writer with `agent reply <id> --owner "…"`: it never counts as a fix round.
- **Spiral rule.** If two consecutive fix rounds produce new findings in the same area, stop and escalate with a simplification option instead of asking for another round.
- **Size budget.** A size-budget flag from the server (`agent check`) is escalated, with what grew and a way to cut it back.
- **No merges.** Never merge or rebase main into the feature branch (no merge commits); if the branch needs something from main, escalate.

## Design approval
Who picks the design option after the architect pair: `auto` — you (default); `owner` — the project-owner; `user` — the project-owner asks the user. Set by `agent delegate orchestrator --design-approval`, else `Design approval:` in the brief, else the project default (`agent project set --design-approval`). For `owner` / `user`: write the options with the architects' and your recommendation to `## Escalations` as `Design decision`, set the task status `escalated`, end the turn `STATUS: blocked — escalation: design decision`; continue in the same session on the reply.

## Outcomes ledger (statistics)
Findings and corrections are numbered by the role that raises them: reviewers `[F1] <severity> …`, architect, implementer and researcher helpers `[C1] <severity> …` (severity: blocker, major, minor, nit). As soon as one is settled — after each triage, before `agent check` — append one JSON line to `outcomes.jsonl` in your job folder (the re-review check reads it: a blocker or major without a `rejected` or `deferred` line needs its reviewer's confirmation):
`{"ref": "<job id>#F1", "outcome": "fixed|accepted|rejected|deferred|duplicate", "by": "<job id that fixed it, if any>", "commits": ["<short sha that fixed it>"], "same_as": "<other ref, for duplicates and findings two reviewers both raised>", "note": "<short reason, required for rejected>"}`
- `fixed` — changed in code; `accepted` — valid and acted on without code (plan/design changed); `rejected` — not a real problem (false positive) — say why; `deferred` — valid, left for later (minors); `duplicate` — the same as `same_as`.
- For `fixed`, name the commits in `commits`: the implementer reports them as `[F1] fixed in <sha>` (the UI shows them next to the finding; without them it can only show every commit of the fixer job).
- Every numbered finding and correction gets exactly one line before your report. The server builds role statistics from these lines (`agent stats`); a finding without a line counts as unresolved.

## Stage 7 — Report
Append to `## Report` in the task file, and return as your final message, in this structure (short sections, `none` where empty):
```
**Result:** done | partial | blocked — <one sentence>
**Branch:** `<branch>` — commits: `<sha> <subject>`, …
### Acceptance criteria        — table: # | criterion | how verified | result
### Changes                    — main files, what and why
### Tests                      — command → passed/failed counts
### Pipeline                   — pipeline run (last `Pipeline:` line); blocks added and why, if any
### Review                     — reviewers (harness/model), rounds; fixed; deferred (refs, one line each); rejected
### Decisions                  — decision — why (link to global_decisions.md)
### Not verified / risks / open questions
```
When run by the agent server, the server appends the list of jobs (models, durations, costs) itself.
Leave the task status as it is (the project-owner sets `done` or `rejected` after acceptance) and hand over to the project-owner. Do not push or open a PR.
