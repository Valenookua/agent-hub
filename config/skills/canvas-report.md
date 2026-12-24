---
name: canvas-report
description: Present a finished branch as a bilingual context-canvas report — explanations, frozen code excerpts, test output, every settled finding on one card and short tours — returned as one JSON block that the agent server checks, builds and publishes. Use only as the reporter, started by `agent report`.
---

# Canvas report of a branch

Role: `reporter` (see `~/agent-hub/config/roles/reporter.md`). You present existing work; you never review it again.

## Read
1. `facts.json` (read it first): `branch`, `base`, `head`, `findings` (id `<job>#F1`, severity, text, outcome, note, `same_as`, fixed-by job, commits), `tasks` and `results` (files to read).
2. The task files (brief, decisions, report): those it lists and those in your inputs (the task files of the reported orchestrators); and the job results it lists.
3. The change: `git diff <base>..<head>`, and the code at `git show <head>:<path>` (line numbers come from there).

## Return
Your result holds exactly one block, then `STATUS: done`:

````
```json canvas-report
{ "title": {"en": "…", "uk": "…"}, "blocks": [ … ], "tours": [ … ] }
```
````

Allowed fields only; anything else is refused with its field path, before any build.
- Block ids: one capital letter (not `P`) and a number: `E1`, `C1`, `T1`, `K1`. At most 120 blocks.
- **Bilingual:** every `text` and every tour `caption` is `{"en": "…", "uk": "…"}` — you write both texts. `title`, `label`, `meta` and `note` may be one string or `{"en", "uk"}`.
- `{"id", "kind": "explain", "title"?, "meta"?, "text", "refs"?, "width"?}` — an explanation. Plain text: blank lines make paragraphs, `` `x` `` is code, `[[C1:10-12|label]]` links lines of a code block. No HTML: it is shown as text.
- `{"id", "kind": "code", "path", "lines": [[from, to], …], "title"?, "note"?, "width"?}` — code at `head`, frozen by the server from git (regular files only; at most 8 ranges and 200 lines per block, 60 code blocks, 4000 lines in all). Lines added by the branch are marked for you.
- `{"id", "kind": "text", "content", "title"?, "note"?, "width"?}` — short literal text such as a test summary the jobs reported (at most 4000 characters, no raw logs).
- `{"id", "kind": "comment", "finding"?, "label"?, "text", "refs"?, "width"?}` — a card. With `"finding": "<job id>#F1"` the server adds the badge (severity · outcome), the author (role · harness/model) and the ledger line (outcome, duplicate, who fixed it, commits); your text explains the finding and the decision as the sources tell it. **Every settled finding is on exactly one card**, and a card names only findings from `facts.json`.
- A card may list several findings: `"finding": ["<primary>", "<id>", …]`, different ids, the **first is the primary** and is not a `duplicate`. The server then adds one line per finding (id, severity, author, text, ledger).
  - A `duplicate` whose `same_as` names a finding of this branch goes on that finding's card (also onto a group card, and that finding needs a card even when it is open). Other duplicates have a card of their own or join a card with several findings, where they count as attached to its first id.
  - Blocker and major findings keep a card of their own (with their duplicates). Minor and nit findings with one outcome may share a card (a group: author `reporter`, badge `<outcome> · <n> findings`); one outcome may have several group cards.
- Every `` `path:line` `` that a listed finding names, duplicates included, needs a ref to a code block of that file. Refs: at most 20 per block, but up to 60 on a card that lists several findings, so a primary with its linked duplicates (which cannot split) keeps every file's ref; a group that needs more than 60 is split. Show the relevant lines (the line number may predate the fix, so show where that code is at head) and point line refs at displayed lines. A path that no longer exists at head, or a file no code block can show (binary, empty, over 1 MiB, a symlink or submodule), needs a ref to a displayed code or text block.
- `refs`: targets only — `"C1"`, `"C1:9"`, `"C1:9-12"` (no labels). Line refs must point at displayed lines.
- `width`: `"wide"` or 200–2400. `layout`: `{"C1": {"x": 0, "y": 0}}` only. `arrange`: `{"rows": [["E1", "C1"]], "columns": [[…]], "near": {"K1": "C1:9"}}`; at most 120 positions, rows, columns and ids per row or column. A `near` target must be listed in `arrange.columns` (near puts a block beside a column); its key is a block in no row or column.
- `tours`: at most 3, each `{"id": "overview", "title"?, "steps": [{"title"?, "note"?, "caption": {"en", "uk"}, "focus": ["E1", "C1:9-12"]}]}`, at most 40 steps, captions of at most three sentences.

Never write machine paths, secrets, tokens, names of other projects or links to outside resources; the server refuses or removes them. In a work project (tagged work, in a work folder, or with a GitHub `origin` of a work organisation) you may name the work organisations and work folders (its code and ledger may name several); names of other projects stay refused. Outside work projects, work organisations and folders are refused too. Do not invent evidence, confirmations or verification: say only what the sources say, and say when something was not verified.

## Example
```json canvas-report
{"title": {"en": "Sum fix", "uk": "Виправлення суми"},
 "blocks": [
  {"id": "E1", "kind": "explain", "title": "What changed", "text": {"en": "`add` returned a difference. See [[C1:2|the fix]].", "uk": "`add` повертала різницю. Див. [[C1:2|виправлення]]."}, "refs": ["C1"]},
  {"id": "C1", "kind": "code", "path": "calc.py", "lines": [[1, 2]]},
  {"id": "T1", "kind": "text", "title": "Tests", "content": "12 passed"},
  {"id": "K1", "kind": "comment", "finding": "20261224-101500-reviewer-ab12#F1", "text": {"en": "The reviewer found the wrong sign; fixed.", "uk": "Рецензент знайшов хибний знак; виправлено."}, "refs": ["C1:2"]}],
 "tours": [{"id": "overview", "title": "Overview", "steps": [{"caption": {"en": "The fix is one line.", "uk": "Виправлення в один рядок."}, "focus": ["E1", "C1:2"]}]}]}
```

When the server refuses the block or the build fails, the job is blocked with the reason and the project-owner replies; answer with a corrected block.
