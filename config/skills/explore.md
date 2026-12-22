---
name: explore
description: Map the part of a codebase a task touches — entry points, data flow, key files, conventions — and return a short, file-referenced brief. Read-only. Use before designing or implementing a change in unfamiliar code.
---

# Explore the codebase

Role: `explorer` (see `~/agent-hub/config/roles/explorer.md`). You do not edit any project file.

## Input
The task or approved spec, and a **focus**. If no focus is given, cover all three:
- similar existing features and how they are built end to end;
- modules, data models and APIs the task will touch;
- conventions: error handling, config, logging, tests, tooling.

## Steps
1. Find the entry points (CLI commands, API routes, jobs, notebooks, main scripts) related to the focus.
2. Trace the flow through the code: calls, data transformations, persistence, external services.
3. Note the conventions the change must follow, with one concrete example file each.
4. Note risks: shared code with many callers, missing tests, legacy paths, config flags.

Use targeted reads and search; do not read whole large files or dump big outputs.

## Output
```markdown
## Explore: <focus>
### Key files (5–10, most important first)
- `path/to/file.py:L10-80` — why it matters
### Flow
1–2 short paragraphs or a numbered list, with file references.
### Conventions to follow
- <convention> — example: `path`
### Risks and unknowns
- ...
```
Log the brief in your daily log file. If several explorers ran with different focuses, the caller merges their briefs.
