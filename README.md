# agent-hub

One source of rules, roles, skills and logs for coding agents: Claude Code, Codex, OpenCode, Antigravity CLI —
plus a local job server that lets them delegate work to each other.

Two folders:

- **this repository** — code, roles, skills, routing. Edit only here.
- **`~/agent-hub`** (or `$AGENT_HUB`) — the machine's runtime home, not in git: server state, agent logs, registered projects, private settings (`local.json`) and the `config/` built from this repository, which the harnesses read.

## Layout

```
config/                     ← you edit, agents only read (the built copy in ~/agent-hub/config)
  AGENTS.md                 global guide: harnesses, roles, how to write and read logs, conventions
  routing.json              harness/model priority per role and slot (the server's source of truth)
  models.md                 explanations, rules, a table generated from routing.json
  limits.json               parallel jobs per harness, applied without a restart
  canvas.json               the pinned Canvas renderer: context-canvas release tag, ZIP URL, sha256 of the ZIP and the renderer
  roles/<role>.md           project-owner, orchestrator, analyst, explorer, architect, researcher, implementer, reviewer, tracker, reporter
  skills/<name>.md          flat skills: project-owner, spec, explore, design, research, implement, review, feature-dev, tracker, canvas-report, canvas-pair
bin/
  agent                     entry point of the delegation server (login service); code in lib/agenthub/
  ui.html                   the web panel page
  install.sh                builds ~/agent-hub/config and links AGENTS.md and skills into the harnesses
  selftest                  server tests: bin/selftest (free), bin/selftest --live (real harnesses)
lib/agenthub/               server code, modules in dependency order (each imports only the ones above it):
  config.py                 paths, constants, environment, local.json
  util.py                   time, files, git, text
  projects.py               projects, work repositories and forbidden harnesses, git identity and signing
  quota.py                  subscription quota: 5-hour and 7-day windows of claude-code, codex, agy (agent quota)
  pipeline.py               pipelines from blocks (spec, explore, design, research, implement, conform, review, fix, verify) and presets
  routing.py                routing.json or routing.local.json: candidates, harnesses that are down, failure classification
  jobs.py                   job files, summaries, per-turn data, log lines when a job ends
  prompts.py                role prompts
  harness.py                harness command lines, work directories, collecting results
  usage.py                  resources: tokens and cost per run, totals per task (agent usage)
  stats.py                  role statistics: findings that held up, success rate, rework (agent stats)
  live.py                   readable live output (agent tail, the Live tab)
  web.py                    web panel (read-only, localhost)
  report.py                 Canvas reports: the pinned renderer, the reporter's checked input, sandboxed builds, versions
  pair.py                   Canvas report stages: the review and suggestion pairs that run before the reporter, their checked results
  server.py                 server: start, finish, fallback, recovery, scheduler, main loop
  cli.py                    commands and argparse
tests/                      offline tests with fake harnesses, CLI contract, live memory test
local.example.json          template for ~/agent-hub/local.json

~/agent-hub/                ← runtime home, not in git
  config/                   built by install.sh: .md rendered with local values, .json symlinked to the repository
    projects/<name>.json    registered projects and their settings (only here)
  local.json                private: work repositories and harnesses forbidden there, the OpenCode provider
  routing.local.json        optional, private: this machine's routing; replaces config/routing.json as a whole
  bin -> <repo>/bin         so ~/agent-hub/bin/agent keeps working
  vendor/context-canvas/<tag>/  the Canvas renderer, unpacked by install.sh after both digests matched
  state/                    ← written by the server
    jobs/<project>/<id>/    job queue
    worktrees/<project>/    agent branches
    reports/<project>/      Canvas reports: <reporter-id>/ (published once), requests/ (provenance), diagnostics/
    run/                    service pid and log
  logs/<project>/           ← journals, the agents' shared memory
    project.md              goals, architecture, priorities (kept by the project-owner)
    tasks/                  project-owner briefs and orchestrator reports
    global_log.md           date — what was done — by whom
    global_decisions.md     accepted and rejected decisions and why
    specs/                  copies of approved specs (another copy in the project's .agents/specs/)
    YYYY-MM-DD/<role>-<harness>-<model>.md   an agent's daily journal
  .backup/                  what install.sh replaced or removed
```

## Where things are linked

| What | Where |
|---|---|
| `~/agent-hub/config/AGENTS.md` (built) | `~/.codex/AGENTS.md`, `~/.config/opencode/AGENTS.md`, `~/.gemini/AGENTS.md`, `CLAUDE.md` of each Claude Code profile (`~/.cloak/profiles/<profile>/` or `~/.claude/`) |
| `~/agent-hub/config/skills/<name>.md` (built) | `<name>/SKILL.md` in `~/.agents/skills`, `~/.gemini/skills` and the Claude Code profile's `skills/` |

Roles are not linked anywhere: agents read them directly from `~/agent-hub/config/roles/`, as `AGENTS.md` says.

Harnesses read a skill only as a folder with a `SKILL.md`, so the script creates a folder per skill and links the flat file into it.

In `~/.agents/skills`, read by Codex and OpenCode, `SKILL.md` is a **hard** link: Codex ignores a symlinked file. install.sh rewrites built files in place, which keeps hard links, but editors that save by replacing the file (TextEdit and others) break them and Codex keeps the old version. So **after editing a skill, run `bin/install.sh`**: it finds and repairs broken links.

Work-only skills (`tracker`) are not installed for Claude Code when `local.json` forbids it in work repositories (`CLAUDE_EXCLUDED_SKILLS` in `bin/install.sh`).

## Private settings: `~/agent-hub/local.json`

```json
{
  "work": {"github_orgs": ["example-corp"], "paths": ["~/work-projects"], "forbidden_harnesses": ["claude-code"]},
  "opencode": {"default_provider": "github-copilot", "label": "GitHub Copilot", "metered": true}
}
```

- `work` — repositories that count as work: a remote in one of these GitHub organisations, or a path under one of these folders. `forbidden_harnesses` never run there, whatever the reason (an employer's rule, a licence, a data policy): the server refuses them and routing takes the next candidate. Work-only skills (`tracker`) are not installed for Claude Code when it is forbidden.
- `claude_config_dir` — optional: Claude Code's config folder when it is not `~/.claude` (the login service does not inherit `CLAUDE_CONFIG_DIR` from your shell).
- Tags and `tag_policies` — projects carry tags (`agent project set <name> --tags a,b | --add-tag t | --remove-tag t`, `agent project list --tag t`); `"tag_policies": {"<tag>": {"forbidden_harnesses": [...]}}` bans harnesses per tag, the bans of all a project's tags add up, work repositories always keep the tag `work`, and `work.forbidden_harnesses` is still read as `tag_policies.work`. Fail closed: while `local.json` is missing or unusable (unreadable, or a policy it cannot understand), jobs are blocked with the reason (`agent reply` starts them once it is fixed), `delegate`, `reply`, `project add` and tag changes are refused, and every other command runs with a warning; a server that started without it blocks every start until `agent server reload`.
- `opencode` — OpenCode can use any provider. `default_provider` supplies the provider for bare model IDs from `routing.json` (`gemini-4-neon` → `github-copilot/gemini-4-neon`). IDs containing `/` are used as written. With `metered: true`, routing prefers subscription harnesses and usage reports show OpenCode costs as billed. Accounting reads JSON events from stdout. If a step names a model, accounting uses that model and its provider when given. It uses the provider passed via `-m` when the step gives no provider (a model ID is never split at `/`: OpenRouter's `x-ai/grok-4.7` is one model, not provider `x-ai`), and the full route when the step omits the model ID. A switch within a run is visible only when the events report it. Current OpenCode versions print no model in these events (checked 2026-12-23), so in practice each run counts to its route; OpenCode's session storage and exports are never read.
- Provider per candidate — a routing candidate on `opencode` may name its own `"provider"` (`{"harness": "opencode", "provider": "openrouter", "model": "x-ai/grok-4.7"}` runs `-m openrouter/x-ai/grok-4.7`); without it the rules above apply. Down-marks and quota are kept per provider (see `models.md`, "How the server picks").
- Local models — models served on this machine (Ollama, LM Studio, llama-server) are used through an OpenCode provider with the id `local`, which you configure in OpenCode yourself. They have no role by default: add them as candidates in `routing.local.json` where you want them. The `local` provider is never billed (usage shows it as `local`, at $0), is not counted as metered, and a local run whose server cannot be reached is stopped as soon as OpenCode reports the connection error, marked down as a model error and routed to the next candidate.

## Machine-local routing: `~/agent-hub/routing.local.json`

Optional. When it exists and is valid it **replaces** `config/routing.json` as a whole (same format, no merge; `projects` overrides come only from it), so each machine can order harnesses and models for its own subscriptions and GPUs while the shared file stays generic. Start from a copy of the default and edit it:

```bash
cp ~/agent-hub/config/routing.json ~/agent-hub/routing.local.json && $EDITOR ~/agent-hub/routing.local.json
agent routing        # names the active file and warns about roles, slots, constraints and settings it lacks
```

The server reads it on every routing decision (no restart). A file that cannot be used (bad JSON, unknown keys, wrong types or numbers out of range) is ignored: the server keeps using `config/routing.json` and logs the problem once, and `agent routing` prints it and exits 1. Server rules outside the routing file apply unchanged: work-repository and tag bans, pipeline review rules, quota and harness limits. `agent routing --markdown` (the table in `models.md`) always shows the shared file.

The guide and skills for agents contain placeholders (`{{WORK_REPOS}}`, `{{WORK_FORBIDDEN}}`, `{{OPENCODE}}`, `{{REPO}}`); install.sh fills them from `local.json` and the repository path, so private names never get into git.

## Git: identity and signing

- Each project has its own address and name for agent commits (`--git-email`, `--git-name`); the server passes them through `GIT_AUTHOR_*`/`GIT_COMMITTER_*`, so whichever global git profile is active does not matter. Without `git_email`, implementers are held.
- `--signing block|agent|later`. `later`: agents commit unsigned (through `GIT_CONFIG_COUNT`, no config is changed); before pushing the user runs `agent resign <project> --branch <b>`, a rebase that signs. It replays the branch on a detached temporary copy, drops merge commits (linear history: feature branches are squash-merged, never merged into), and moves the branch only when the files are identical and the branch did not move meanwhile; otherwise it refuses and changes nothing (a merge that resolved conflicts or carried its own changes: rebase onto main yourself, then resign). It also refuses if the commits are already on a remote, the branch is in use by a job, or there are uncommitted changes.
- Codex: the server adds both `.git` and `.git/worktrees/<name>` to `--add-dir` (otherwise Codex cannot create `index.lock` in a worktree).
- `--local-services on`: the user runs the project's services (databases, caches) in Docker on localhost; codex jobs get loopback network access in their sandbox, and every agent is told to use them and never to run docker.

## Setup

```bash
bin/install.sh --dry-run   # show what would change
bin/install.sh             # apply; running it again changes nothing
$EDITOR ~/agent-hub/local.json && bin/install.sh   # first time only: replace the example values, rebuild
agent server install       # the login service (launchd), runs bin/agent from this repository
```

Optional, for Canvas reports: Node ≥ 22.13 (or ≥ 23.5) on `PATH` and macOS `sandbox-exec` (built in). install.sh downloads the pinned [context-canvas](https://github.com/progerzua/context-canvas) renderer (see [Canvas reports](#canvas-reports)); without network it only warns, and everything else works.

The first run creates `~/agent-hub` (or `$AGENT_HUB`) and copies `local.example.json` to `local.json` there; later runs leave it alone and stop if it is not valid JSON.

New skill: add `config/skills/<name>.md` with `name` and `description` frontmatter, run `bin/install.sh`.

`AGENTS.md` goes into the context of every request of every agent, so keep it short.

## Watching the agents

- `agent ui` — web panel at http://127.0.0.1:8765/ (read-only, local only): the job tree per project with status, model, duration and cost; per job the result, turns, prompt and a live activity log; a Branches view lists the branches jobs ran on with their tasks, time, cost and local git state (open · ahead N · signed / unsigned / mixed — signed = signature present, not verified; gone; rejected). Port: `AGENT_UI_PORT`, `0` turns it off.
  Hierarchy: project → task (brief from `logs/<project>/tasks/`, a click shows the file) → orchestrator → steps by role. Several attempts of one role (other harnesses, retries) fold into one row like `implementer ×4` with a chip per attempt. A job continued with `agent reply` appears once per turn, where that turn ran. Jobs without a brief go to "Other jobs". A job belongs to a task through a task file of the project in its inputs: an orchestrator's `--inputs tasks/<name>.md` names the project's task file unless a file of that path exists in the current folder (that file is then attached as given); an orchestrator delegated without one gets the task file its `--task` text names (`tasks/<name>.md`, or that file's full path) as its first input, else `agent delegate` warns; a reporter gets the task files of the orchestrators it reports on. A project folder or tasks folder that is a link below `logs/` holds no task files (nothing is inferred, noted or reported through it; a linked hub is fine); such a path given with `--inputs` stays a plain attachment. For orchestrators and reporters only checked inputs count, in input order: a regular file (no symlink) with a task file name in the project's own tasks folder, so a missing or odd entry listed first is not the task (the task view, `agent usage`, the task's pipeline and size budget); the `--prefer`/`--avoid` note goes to those files only and never creates one. Other roles count any input in the tasks folder, as before. A valid bare `tasks/<name>.md` in `job.json` (a hand edit) counts like the full path, for every role. Inputs edited in `job.json` while a job runs survive its later turns; `agent reply --inputs` belong to that turn only and never make a job a member of a task.
  Task view: pipeline progress, flow graph, findings, resources; needs-attention panel, search and filters, browser notifications, role statistics, quota bar. Per project a branch filter shows only the tasks and jobs on a branch (a job records one branch when it first starts: `--branch`, else the checkout; its later turns and fallbacks stay on it; older jobs fall back to their worktree or task file, else "unknown"), and a click on the project's name opens its overview: totals over its tasks for a period as `agent usage` counts them, per model and per role, with the findings table of `agent stats --project`, optionally for one branch. With a branch picked, the overview's **Canvas** tab shows the branch's report (see Canvas reports). Markdown in results, turns and prompts ("raw text" shows the plain text). The page is `bin/ui.html`, read on every request: panel edits need no restart.
- The **Live** tab — the harness's live stream (SSE): commands, their output, model messages, edits, errors; "follow" keeps the scroll at the bottom.
- `agent tail <id>` — the same in the terminal, in colour (`--new` only new lines, `--no-color`); exits when the job ends.
  Both live views (and the Activity tab) mask credential-like text first: tokens, API keys, `Authorization:` / `Bearer` values, `sk-…` / `ghp_…`-style keys, `password=`-style pairs and URL passwords become `[redacted]`.
- `agent wait <id>` for an orchestrator shows its `progress.md` and child jobs.
- `agent quota [--probe]`, `agent usage <orchestrator-id | task file>`, `agent stats [--project <p>] [--days N]`.
- `agent check <orchestrator-id>` — the pipeline rules the server flags when the orchestrator finishes: reviews and fix confirmations (after a fix, the reviewer whose blocker or major was fixed confirms it; a full pair re-reviews only when the diff since the last fully reviewed head exceeds 80 lines of code or adds a path outside the orchestrator's `planned-paths.txt`, new test files excepted), a pipeline heavier than the brief's `Pipeline hint:` without an `upgrade:` line in `progress.md`, the size budget. Fix rounds (review → writer cycles) are counted by the orchestrator against `fix:N`; the server only rejects a pipeline whose `fix` blocks add up to more than 3.
- `agent reply <id> "…" [--full]` — `--full`: a reviewer re-reviews the whole branch (without it a reply to a reviewer is a verification of its findings, once one of its full reviews has ended done; until then the server makes every turn a full review).
- Logs: every job writes a `Summary:` line (the first line of its result); the server adds status, duration, cost and the failure reason (`PROBLEM:`).

## Canvas reports

A finished branch can be presented as an interactive one-file PR review built with [context-canvas](https://github.com/progerzua/context-canvas) (MIT), in English and Ukrainian, in five sections: the PR description (plain language, diagrams the server draws, code excerpts frozen at the branch head with their removed lines, a "Review this PR" tour), potential problems (from a review pair), suggestions (from an architect pair, answered by a reviewer), tests, and an appendix with the settled findings and the process.

**Pinned version.** `config/canvas.json` fixes the renderer release: currently `v0.1.0-beta.3`, its ZIP URL, the ZIP's `sha256` and the `renderer_sha256` of `canvas-build.mjs`. `bin/install.sh` downloads that ZIP, checks both digests and unpacks it into `~/agent-hub/vendor/context-canvas/<tag>/`; nothing is vendored into this repository and npm is not used. To upgrade, change `tag`, `url` and both digests together (take them from the release's `SHA256SUMS.txt`), run `AGENT_CANVAS_ZIP=<zip> bin/selftest` and `bin/install.sh`. context-canvas is in beta: read its release notes before moving to a newer tag.

`agent report <orchestrator-id|branch>` (the project-owner, after accepting a branch; the branch form uses the project of the current folder) queues a **reporter** for the branch's current head and prints its id. There is one version per head and report format (currently 3: sections, removed lines, the review and suggestion pairs; older versions stay published and listed, and a head reported in an older format can be reported once more): asking again prints the published URL, or the id of the reporter already queued, running or blocked for it. A reporter that failed, was cancelled, timed out or was rejected, or a request that stopped before it was queued, is requested anew. Requests of a project run one at a time (a lock in `state/reports/<project>/requests/`); without that lock nothing is queued. `agent reply` to a reporter takes the same lock and is refused while another request holds that head (published or still active).

- **Review and suggestion pairs.** With the reporter, `agent report` queues five read-only stage jobs as its children; the server starts them one after another, then the reporter. They run in the repository checkout and read the recorded commits (`git diff <base> <head>`, `git show <head>:<path>`), with the `canvas-pair` skill instead of their role's; just before a stage starts, the gate computes its input, puts that into the stage's prompt and records it as `input.json`, so no stage reads a file outside the checkout (agy's sandbox aborts the whole headless run on such a read): `reviewer.main` reviews the whole PR (potential problems `P1`… and description notes); `reviewer.second` answers each problem (agree or dispute, with a reason) and may add problems and notes; `architect.main` proposes suggestions `S1`… that do not repeat the problems; `architect.helper` corrects them and may add its own; `reviewer.third` answers every suggestion and every problem the second reviewer added.
  - Routing as for any job (work-repository bans, quota, fallback), plus rules kept in code, so a `routing.local.json` cannot drop them: the recheck not on `reviewer.main`'s model; the helper and job 5 of another family than `architect.main`; job 5 not on the recheck's or the helper's model. Job 5 answers no problem of `reviewer.main`, so the file's `reviewer.third` rule against `reviewer.main` does not apply to it. The models that actually ran are checked again when the results are read.
  - A stage's result holds exactly one `canvas-pair` block, answering every listed id once. A malformed block, a broken rule, hidden characters or a private name make that stage unavailable, never the build.
  - The server writes `review` and `suggestions` into `facts.json`, with the proposing, correcting and answering models named from the jobs' records, never from model text. A failed stage does not block the report: its section says why it is not available; when job 5 fails, the second reviewer's problems show as not reviewed.
  - The stages run once per request: a reply to the reporter, a fallback or a recovery reuses their results; `agent reply` to a stage is refused; a new `agent report` runs them again. A stage starts only while its reporter is queued: `agent report` queues the stages first, so without a reporter status a stage waits while the request lock is held and is skipped once it is free (a request that stopped there, which `agent report` may then request anew). `agent cancel <reporter-id>` cancels its unfinished stages too, the running one included; finished ones keep their results. Their cost counts in `agent usage <reporter-id>` and in the web UI under the reporter. Their results never become findings of the branch.
- The reporter is read-only. Its input is `facts.json`, in its prompt (branch, base, head, the changed files of `base..head` with added and removed lines, findings with their ledger outcomes and `locations` (the files a finding's text names as `path:line`, taken from its whole text, which the build checks refs against, never cut), the stage jobs' review and suggestions, and excerpts of the task files and job results: read by `agent report` as regular files only, local paths scrubbed, cut to a head and a tail beyond 96 KiB in all). Inline input:
  - every harness gets its prompt through the command line, which with the environment must stay under `ARG_MAX` (1 MiB on macOS), so the JSON a stage or the reporter gets is held to 256 KiB (UTF-8, counted after the stage results are merged): the history excerpts are cut first, then other long texts, never ids, paths or counts, and the prompt says so. No launch fails on size: `agent report` refuses a branch whose changed files and findings would not fit half of that even with every text cut, and a gate that still could not fit an input skips that job with the reason;
  - the gate reads `facts.json` only as a regular file of its own (no link, no other hard link, bounded) and skips the reporter otherwise; it skips a stage that finds a link or anything but a regular file at `input.json`, writes `input.json` and `facts.json` (as `agent report` writes the first `facts.json`, already fitted) to a fresh temporary file renamed over the name, never through a link, and hands the prompt the JSON it produced itself, never a file read back.

  Its job lists the task files of the orchestrator given, or of the branch's orchestrators (its jobs' and their parents', this project's only), so it shows in their task with no parent job; it reads no file outside the checkout. It returns one ```` ```json canvas-report ```` block (format: `config/skills/canvas-report.md`). It writes no files.
- The server rebuilds each language's page input from that block through an allowlist, before any renderer process starts:
  - code excerpts are read from git at the recorded head (regular UTF-8 files only), with the lines the branch added marked. Lines removed inside a block's ranges or directly at their edge go into a server diff block right after it (`Z101`…: a `<pre>` of base and head line numbers, `-` / `+` and the escaped text); the code block keeps its head numbers for refs, links and tours, and a tour step on it also shows the diff. A text file the branch deleted may be a code block numbered at base, every line prefixed `- `, which covers that file. Removed lines count toward the line budgets;
  - sections: every block names one of PR description, Potential problems, Suggestions, Tests and Appendix. `arrange.columns`, read left to right, follow that order (without columns the blocks list, in its order, is the one column and must follow the sections too); `layout` and `arrange.rows` are refused, and a `near` block stays in its target's section. The server adds a heading block per section (`Z1`–`Z5`), which says when the review or the suggestions are not available;
  - every problem and suggestion is on exactly one card in its section. The server fills in the stage's text, the badge (severity or effort · agreed, disputed or not reviewed) and the model names. Open and deferred findings go to Potential problems, the others to the Appendix, and a reporter card in Potential problems or Suggestions must carry a finding or an item;
  - finding cards get their badge, author and ledger line from the ledger, and every finding, open ones included, is on exactly one card. A card may list several findings, primary first: duplicates folded into their primary's card (a duplicate whose ledger names a finding of the branch must be on that card), or fixed, accepted and rejected findings of any severity as a group (by code area); open and deferred findings keep a card of their own;
  - coverage: the server lists the changed files of `base..head` itself (bounded `git diff --numstat -z`, no renames, fail closed) and refuses a report unless every changed non-test file (the size budget's test rule) is shown in a code block or listed, with a reason, in the one `not_shown` block (an exact path, or a folder ending in `/`; every entry must match a changed file). The refusal names `facts.json` positions, not paths;
  - diagrams: an explain block may carry a small spec (LR or TB, 2–12 nodes with optional groups, 1–16 labelled edges); the server lays it out and draws the SVG itself from fixed elements with computed numbers, label text escaped (also `[` and `]`), no ids, links, styles or external references. Labels are scrubbed and checked for private names before they are wrapped. Text is never shrunk: the block widens to fit (at most 2400 px);
  - at most 120 blocks of the reporter's (the server's `Z` blocks do not count), 120 `arrange` columns and ids per column, 60 code blocks and 4000 code lines; an `arrange.near` target must be in `arrange.columns`; 20 refs per block, 60 on a card listing several findings (a primary and its linked duplicates cannot split, and every listed finding's file needs its ref);
  - model text is escaped, and local paths become `<repo>`, `<hub>` or `~`;
  - work reports stay on this machine and may name every work organisation and folder in `local.json`. A stored work tag (including legacy `"work": true`) or a repository in a work folder qualifies. An untagged repository outside those folders qualifies when its single stored `origin` URL matches Git's effective fetch URL and names a configured work organisation on `github.com` (`git@github.com:ORG/…`, `ssh://git@github.com[:port]/ORG/…`, `https://[user@]github.com/ORG/…`). Names of other registered projects are refused in every report, even when they overlap a work name. Work names are refused in non-work reports. A refusal identifies the affected field. If `local.json` cannot be read, the build is refused until it is fixed and the reporter gets `agent reply`.
- Build:
  - the renderer pinned in `config/canvas.json` is checked against its digest before every run;
  - it runs under `/usr/bin/sandbox-exec -p '(version 1)(allow default)(deny network*)'` and Node's permission model (the stable `--permission` flag: Node ≥ 22.13 or ≥ 23.5, tested with 24.10; an older node refuses the build, there is no `--experimental-permission` fallback): it may read the renderer and its staging folder and write only that folder; no child processes or workers;
  - a probe under the same sandbox checks both before every build. If `sandbox-exec` is missing or cannot apply its profile, or the probe fails, the build is refused; there is no unsandboxed fallback;
  - the environment is minimal; each run has 60 s and 64 KiB of output, the whole build 150 s;
  - the build runs in a server thread, so other jobs go on meanwhile.
- Publication:
  - the server requires a matching owner request in `state/reports/<project>/requests/` before it starts the reporter job or builds its pages;
  - a page that holds a local path (plain, JSON-escaped or percent-encoded in any form) is not published;
  - one rename into `state/reports/<project>/<reporter-id>/` (`meta.json`, `en|uk/review.json`, `en|uk/index.html`), never replaced;
  - a failed build keeps earlier versions; the job ends `blocked` with a short, scrubbed excerpt, and the full capped output goes to `diagnostics/<id>.log`;
  - `agent reply <id> "…"` lets the reporter fix its block, and the server rebuilds under the same id.
- Reading:
  - in the web panel, a branch's overview has a **Canvas** tab next to Overview. It shows the newest version in an iframe with `sandbox="allow-scripts"`, `referrerpolicy="no-referrer"` and no messages in or out;
  - the tab keeps the version you are reading: a newer one only adds an "open newest" button. The language (en / uk) is remembered;
  - "Open in new window" next to the en / uk switch opens the page the frame shows (same version and language, the same `/canvas/…` URL) in a new tab with `target="_blank"` and `rel="noopener noreferrer"`. The page keeps its own headers there, so it is still sandboxed with an opaque origin; no new route, and no tour step is carried over (the panel cannot read the frame);
  - without a report it says how to make one, or that the renderer is not installed.
- Serving:
  - `/canvas/<project>/<reporter-id>/<en|uk>/index.html` serves only published versions with a matching provenance record, through real folders and regular files; anything else is 404;
  - those pages get their own headers: a `Content-Security-Policy` that allows only inline script and style, no connections or frames, `frame-ancestors 'self'` and `sandbox allow-scripts`, plus `nosniff`, `no-referrer` and `no-store`;
  - `/api/reports?project=&branch=` lists a branch's versions;
  - every `/api/` request with a foreign `Origin` (also `null`) or cross-site `Sec-Fetch-Site` is refused; local clients without these headers still work.
- The renderer is installed by `bin/install.sh`: download, ZIP and renderer digests, plain members only. Offline or with a mismatching ZIP it only warns, and an installed good version is kept.

## Restarts and recovery

- `agent server reload` — new code without stopping jobs: the server exits, launchd starts a new one, which adopts the running harness processes. The easiest way to update.
- `agent server restart --drain` (or `stop --drain`) — starts nothing new, waits for running jobs to finish, then restarts.
- A plain `stop` or logging out: running jobs become `interrupted`; after the start they continue in the same agent session.
- Server crash: harness processes keep running; the new server adopts them (by PID and start time) or collects their result if they have finished.
- A worktree removed while its job runs: the server stops the job, which fails with a note naming the removed folder; it never recreates the worktree of a job that already ran there (`agent reply` is refused: delegate a new job on the branch).
- Rebooting the Mac: like a stop. Jobs without a saved session (agy before the end of a turn) run again once, with a note to check partial changes. At most 2 recoveries per job.

## Tests

```bash
bin/selftest          # offline (fake harnesses) + CLI contract: free, about 2 minutes
bin/selftest --live   # + live test: each harness on its cheapest model, a memory task through agent reply
```

Canvas reports:
- `AGENT_CANVAS_ZIP=<path of the pinned renderer ZIP> bin/selftest` adds the tests with the real renderer and node.
- `test_host_sandbox_exec_denies_the_network` checks the real `sandbox-exec` profile with the real probe. It is skipped inside agent sandboxes, where nested profiles are not permitted (`sandbox_apply`), so run `bin/selftest` on the host after changing it.

**After updating any harness**, run `bin/selftest`. The contract tests check that each CLI still has every flag `bin/agent` relies on and that the models named in `models.md` are still offered.

## License

MIT — see [LICENSE](LICENSE).
