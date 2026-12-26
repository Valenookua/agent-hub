# Models per role

Which harness and model each role runs on. The orchestrator picks from this table when it delegates.
The project-owner is not listed: it is whatever session the user starts.

Harness ids: `codex` (ChatGPT subscription), `agy` (Antigravity, subscription), `opencode` (any provider configured in OpenCode; in this routing the GitHub Copilot provider, **metered per token**: `opencode` in `local.json`), `claude-code` (Claude subscription; **standing user approval in every role of personal projects** except orchestrator). Harnesses forbidden in work repositories ({{WORK_FORBIDDEN}}) are refused there by the server. The orchestrator runs only on `codex`: it writes job files and logs outside the repository, which only the codex sandbox allows (agy and opencode are refused for it, claude-code too). **Codex** in this routing: in personal projects it ranks below Claude and agy in main slots but leads where an independent opinion from another family is wanted (`reviewer.main`, `researcher.main` after Claude, helpers when main is Claude); in work projects it takes the place of a forbidden harness, and agy keeps the slots it leads.

## Table

Source of truth: **`config/routing.json`** — an ordered priority list per role and slot; the server picks from it (`agent routing` shows it with what is down now). The table between the markers is generated from it by `bin/install.sh`; do not edit it by hand.

A machine can replace it with **`~/agent-hub/routing.local.json`** (not in the repository): when that file exists and is valid, the server uses it **instead of** `routing.json`, as a whole (same format, no merge). Start from a copy of `routing.json` and edit it. `agent routing` then names the active file and warns about roles, slots, constraint entries and settings it lacks; a file that cannot be used is ignored (the server keeps `routing.json` and logs why; `agent routing` shows the error). The table below always shows the shared `routing.json`. A candidate in either file may name its OpenCode provider, for example a model served on this machine (local models have no role by default; list them in `routing.local.json` where you want them):

```json
{"harness": "opencode", "provider": "local", "model": "qwen3-coder:30b", "effort": "high"}
```

<!-- routing:begin -->
| Role | Slot | Priority (first = preferred) |
|---|---|---|
| orchestrator | main | codex `gpt-6.3-astra` high |
| analyst | main | claude-code `claude-sonnet-5-5` high → agy `gemini-4-hydrogen-high` → codex `gpt-6.2-sol` medium → opencode `gemini-4-hydrogen` high |
| explorer | main | claude-code `claude-sonnet-5-5` high → agy `gemini-4-hydrogen-high` → codex `gpt-6-luna` medium → opencode `gemini-4-hydrogen` high |
| architect | main | claude-code `claude-opus-5-5` xhigh → agy `gemini-4-neon-high` → codex `gpt-6.3-astra` high → opencode `gemini-4-neon` high |
| architect | helper | claude-code `claude-opus-5-5` xhigh → codex `gpt-6.3-astra` high → opencode `gpt-6.2-sol` high → opencode `gemini-4-neon` high |
| implementer | main | claude-code `claude-opus-5-5` xhigh → agy `gemini-4-neon-high` → codex `gpt-6.2-sol` high → opencode `gemini-4-neon` high |
| implementer | helper | claude-code `claude-opus-5-5` xhigh → codex `gpt-6.2-sol` high → opencode `gpt-6.2-sol` high → opencode `gemini-4-neon` high |
| researcher | main | claude-code `claude-opus-5-5` high → codex `gpt-6.3-astra` high → agy `gemini-4-carbon-high` → opencode `gemini-4-carbon` high → opencode `gpt-6.2-sol` high |
| researcher | helper | agy `gemini-4-carbon-high` → codex `gpt-6.3-astra` high → opencode `gemini-4-carbon` high → opencode `grok-4.7` high |
| reviewer | main | codex `gpt-6.2-sol` high → agy `gemini-4-neon-xhigh` → opencode `gemini-4-neon` high → opencode `mai-code-2` high → opencode `kimi-k3.1-pro` high |
| reviewer | second | agy `gemini-4-neon-xhigh` → opencode `gemini-4-neon` high → claude-code `claude-opus-5-5` high → codex `gpt-6.2-sol` high → opencode `mai-code-2` high |
| reviewer | third | opencode `mai-code-2` high → opencode `kimi-k3.1-pro` high → claude-code `claude-opus-5-5` high → codex `gpt-6.2-sol` high |
| tracker | main | codex `gpt-6-luna` medium → agy `gemini-4-hydrogen-high` → opencode `mai-code-2` medium |
| reporter | main | claude-code `claude-opus-5-5` xhigh → agy `gemini-4-neon-high` → codex `gpt-6.2-sol` high → opencode `gemini-4-neon` high |

Constraints: `reviewer.main` other_family_than ['implementer.main', 'researcher.main']; `reviewer.second` other_family_than ['implementer.main', 'researcher.main'], not_same_model_as reviewer.main; `reviewer.third` not_same_model_as ['reviewer.main', 'reviewer.second']; `architect.helper` other_family_than architect.main; `implementer.helper` other_family_than implementer.main; `researcher.helper` other_family_than researcher.main
<!-- routing:end -->

**Slots (strict helpers):** `architect.helper`, `implementer.helper` and `researcher.helper` — the second half of a pair, other model family than main: Opus where Claude may run, Sol in work repos or when Claude is down; `reviewer.main` + `reviewer.second` — the review pair, both of another family than the main implementer or researcher, `second` not the same model as `main`; `reviewer.third` — a third model, neither main's nor second's: on risky changes and always on large ones (15+ files or 400+ changed lines; the server counts only reviewers of another family than the writer there, so a third of the writer's family does not satisfy it).

**Pairs (always both, they correct each other):**
- **Architect pair** — `architect` (main) drafts the options and the plan; `architect --slot helper` (another model family: main is Opus xhigh where Claude may run, else Neon; the helper is then Astra on codex (Sol on opencode), or Opus when main fell back off Claude, or Neon on opencode when main fell back to Astra where Claude may not run) starts blind: from the spec and the exploration only it writes a short design pitch (architecture, key invariant, 3 main risks), then gets the main plan and sends numbered corrections (differences, missing options, risks); the main architect answers each correction (`agent reply`: accept and revise, or rebut with a reason). The orchestrator decides with both designs in front of it and records the rejected option in `global_decisions.md`.
- **Implementer pair** — `implementer` (main) implements the plan on the branch; then `implementer --slot helper` on the same branch (never at the same time) checks the commits against the plan and spec and corrects them: small fixes as its own commits, larger problems as a list; the main implementer gets that list (`agent reply`) and fixes or rebuts. Only then the reviewer pair runs. The same pair does the fix rounds after review.
- **Researcher pair** — for document deliverables (analysis, calculations, research): `researcher` (main) writes and commits the document; then `researcher --slot helper` on the same branch recomputes the numbers and checks the sources independently, fixes clear errors and lists the rest as numbered corrections; main fixes or rebuts. Opus + Carbon where Claude may run, otherwise Carbon + Astra (high).

**How the server picks** (`agent delegate <role> [--slot <s>]` without `--harness/--model`): the first candidate that is not refused for the project (forbidden in work repositories: {{WORK_FORBIDDEN}}) and not marked down. If that harness is at its limit the job waits for it (`when_busy: wait`), it does not drop to a lower priority. A routed job that fails on its first turn with a quota, licence or model error marks that harness (or model) down for a while (`down_minutes`) and restarts on the next candidate; the result notes it (`SERVER: routed after …`). `agent routing clear [<harness>]` lifts a mark. Ahead of errors, a candidate whose last known quota (`agent quota`: 5-hour and 7-day windows of claude-code, codex, agy) has less than `quota_min_remaining_pct` (10 %) left is skipped while another candidate has quota. Explicit `--harness/--model` still work, without fallback; with `--slot <s>` the forced model fills that slot (its identity in the pair and review rules, its rows in `agent stats`) and that slot's rules still apply: a forced pick that breaks one is refused.

**Providers** (`opencode` only): a candidate's provider is its `"provider"`, else the prefix of its model id, else `default_provider` from `local.json`. Down-marks and quota are kept per provider: `opencode@<provider>` and `opencode@<provider>/<model>` (the bare, prefixed and explicit forms of one model share a mark; two providers never do). The default provider's marks are shown as before (`opencode`, `opencode/<model>`); `agent routing clear opencode` lifts every provider's marks, `clear opencode@<provider>` one provider's. The provider `local` (models served on this machine) is never billed and not metered. A local run whose model server cannot be reached is stopped as soon as OpenCode reports the connection error, before the model has answered, and counts as a model error: marked down for `down_minutes.model` (set it in `routing.local.json`, where local candidates live) and routed to the next candidate. A run that retries without printing an error ends only at its timeout.

**Family preference** (`--prefer` / `--avoid <families>` on the orchestrator, inherited by every job of the task; per role with `role=family`): among the candidates every rule above left usable, preferred families go first and avoided ones last, each group in `routing.json` order. Constraints, work-repository bans, quota and limits are never broken for it — the result (also a blocked one) then names the preference that was not honoured (`SERVER: family preference …`). The busy rule (`when_busy`) works on the reordered list, so with `next_subscription` an avoided family is the last idle subscription tried. `agent stats` counts the picks it changed (By preference), each fallback attempt on the model it started.

`agy` is on a **paid Google AI plan** (checked 2026-12-18): quota is two-level — a **5-hour** limit and a **weekly** limit — shared by every agy role. Check with `agy usage`. Quota errors move roles off agy automatically.

## Rules

- **Independent review.** At least two reviewers (different models) must come from a different model family than the implementer: `reviewer.main` and `reviewer.second` are both routed that way, and the server flags a task where fewer did. Models are compared by one canonical id, whichever harness runs them (provider prefix, effort suffixes such as `-high` / `#high` and dated snapshots dropped): `gemini-4-neon-high` on agy and `gemini-4-neon` on opencode are the same model, never two reviewers. A finished job counts once, as the model its harness reports running the session on its completed turn (never a helper model, however many tokens it wrote), or the routed model when that turn names none. While a job can still run a turn (queued, running, interrupted, or finished with a session `agent reply` can resume), routing reserves its routed model and the model from its latest successful turn; a reply or recovery restart whose route breaks a routing rule by then is not started (blocked, with the reason). Gemini family: Neon, Hydrogen, Carbon. OpenAI: Sol, Astra, Luna. Anthropic: Opus, Sonnet, Haiku. Others: MAI (Microsoft), Grok (xAI), Kimi (Moonshot). Local models by their family: Qwen (Alibaba), DeepSeek, Llama (Meta), Mistral, Gemma (Google), GLM (Zhipu), Phi (Microsoft); gpt-oss is OpenAI, so it is no other-family reviewer of a GPT implementer. With a Claude implementer the pair is Sol + Neon; with a Gemini implementer Sol + Opus (Sol + MAI in work repositories); with an OpenAI implementer Neon + Opus (Neon + MAI in work repositories). Neon runs on agy and falls back to opencode when agy is short of quota.
- **Review pair.** Main and second review the same diff independently; the orchestrator merges the findings, keeps a finding if either reviewer makes it concrete, and marks findings both raised as higher confidence.
- **Architect pair.** The architect drafts (`architect.main`); `architect.helper` writes its own blind pitch first, then corrects the main plan before the orchestrator chooses. Two families on design on purpose.
- **Canvas report stages.** `agent report` runs `reviewer.main`, `reviewer.second`, `architect.main`, `architect.helper` and `reviewer.third` as read-only stage jobs before the reporter, routed by these slots' lists and rules. Rules kept in code are added, so a `routing.local.json` cannot drop them: `reviewer.second` not the same model as `reviewer.main`; `architect.helper` of another family than `architect.main`; `reviewer.third` of another family than `architect.main` and not the same model as `reviewer.second` or `architect.helper`. The models that actually ran are checked again: a stage that broke a rule counts as not available.
- **Fallback** is automatic, in the order of `routing.json` (subscription harnesses before metered opencode in every list, except `reviewer.third`: it prefers models of other families — MAI, Kimi through OpenCode — because a third reviewer is there to find what the first two miss). A harness forbidden in work repositories ({{WORK_FORBIDDEN}}) is skipped there: the next candidate runs.
- **Cost guard for opencode.** Keep sessions under ~200K context (auto compaction is configured), one session per task step, no long idle sessions (cold cache after a pause is expensive).
- Record which model did what in the daily log file name (`<role>-<harness>-<model>.md`).

## How to start each (headless)

```bash
# codex — effort via config override; -C sets the repo
codex exec -C <repo> -m gpt-6.3-astra -c model_reasoning_effort=high "<prompt>"
codex exec -C <repo> -m gpt-6.2-sol   -c model_reasoning_effort=high "<prompt>"
codex exec -C <repo> -m gpt-6-luna "<prompt>"

# agy — the effort is part of the model id
agy -p "<prompt>" --model gemini-4-neon-high     --output-format json
agy -p "<prompt>" --model gemini-4-hydrogen-high  --output-format json
agy -p "<prompt>" --model gemini-4-hydrogen-xhigh --output-format json

# opencode — provider/model#variant; run from inside the repo (examples use the github-copilot provider)
opencode run -m github-copilot/gemini-4-neon#high --format json "<prompt>"
opencode run -m github-copilot/mai-code-2#high    --format json "<prompt>"
opencode run -m github-copilot/grok-4.7#high      --format json "<prompt>"

# claude-code — the server adds permissions: read-only roles dontAsk + read tools; implementer acceptEdits + OS sandbox
claude -p "<prompt>" --model claude-opus-5-5 --effort high --output-format json
```

Permissions (sandbox, write access to `~/agent-hub/logs`, auto-approval) are not settled yet: they belong to the delegation design.

## Available models (checked 2026-12-18)

- codex: gpt-6.3-astra, gpt-6.2-astra, gpt-6.2-sol, gpt-6.1-sol, gpt-6.1-terra, gpt-6-astra, gpt-6-sol, gpt-6-luna, gpt-5.6-luna — efforts low … max/ultra.
- agy (paid plan): gemini-4-neon-{low,medium,high,xhigh}, gemini-4-carbon-{low,medium,high}, gemini-4-hydrogen-{low,medium,high,xhigh}, gemini-pro-orchestrator, gemini-pro-orchestrator-neon.
- opencode via the GitHub Copilot provider: gemini-4-neon, gemini-4-carbon, gemini-4-hydrogen, gpt-6.2-sol, gpt-6.1-sol, gpt-6.1-terra, gpt-6-luna, gpt-5.3-codex, kimi-k3, grok-4.7, mai-code-2, mai-code-2-flash; variants low/medium/high/xhigh (+max on some). Local: halogen-qwen3.8-flash-next.
- GitHub Copilot prices per 1M tokens (input / cached / output): mai-code-2-flash 0.05/0.005/0.25, gpt-6-luna 0.1/0.01/0.5, mai-code-2 0.5/0.025/2.5, gemini-4-hydrogen 1.5/0.075/7.5, gpt-6.2-sol 2/0.1/10, grok-4.7 2/0.5/6, gemini-4-neon 3/0.15/15, gpt-6.3-astra 8/0.4/40.
