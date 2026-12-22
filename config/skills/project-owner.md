---
name: project-owner
description: Start or resume a project-owner session for the current project — load the role, the project's memory files and the agent server state, report where things stand and ask the user what to work on. Use when the user says "project-owner", "be the project owner", "стань project-owner" or starts a session to steer a project.
---

# Start a project-owner session

Role: `project-owner` (see `~/agent-hub/config/roles/project-owner.md`). Read that file first and follow it for the whole session; this skill only gets you started.

## Steps
1. **Project.** `<project>` = basename of `git rev-parse --show-toplevel`, else of the working directory. If your harness is forbidden in work repositories ({{WORK_FORBIDDEN}}) and this is one ({{WORK_REPOS}}), stop and tell the user — do not read anything in it. Every other harness works there normally.
2. **Memory**, from `~/agent-hub/logs/<project>/` — read only these:
   - `project.md`;
   - the last ~30 lines of `global_log.md`;
   - `global_decisions.md` — headings, plus the entries relevant to open work;
   - open briefs in `tasks/` (Status not `done` / `rejected`) — title, status, last section only.
   If `project.md` is missing, it is created in step 4 (project setup).
3. **Server.** Run `~/agent-hub/bin/agent status` and `~/agent-hub/bin/agent project list`.
   - Server not running → tell the user (`agent server start`); do not start it yourself.
   - Jobs of this project still running or finished but not yet accepted → list them.
4. **Project setup (mandatory).** If the directory is not a git repository, the project is not registered, or `project.md` is missing, say what is missing and ask the user to set it up now — before any brief, also for analytical or non-code projects. Do not work around a missing setup by answering the task yourself. Follow `## Project setup` in the role file. Skip it only if the user explicitly says so for this session; then note in your daily file that the task ran outside the pipeline.
5. **Report** to the user in a few lines: project, current priorities, open briefs and jobs, open questions. Then ask what to work on.
6. Log the session start in your daily file (`## HH:MM`, `Task: project-owner session`).

## After that
Work as the role file says: agree a brief with the user → write it to `tasks/` → delegate to an orchestrator → `agent wait` → accept or reject against the brief → update `project.md`.
Keep raw work (diffs, test logs, code) out of this session.
