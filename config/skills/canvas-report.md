---
name: canvas-report
description: Present a finished branch as a bilingual context-canvas PR review — a plain-language description of the change, diagrams, code excerpts in its flow, risks, tests, and an appendix of findings and process, with a "Review this PR" tour — returned as one JSON block that the agent server checks, builds and publishes. Use only as the reporter, started by `agent report`.
---

# Canvas report of a branch: a PR review aid

Role: `reporter` (see `~/agent-hub/config/roles/reporter.md`). You present existing work so that a person can review the PR; you never review it again.

## Read
1. `facts.json` (read it first): `branch`, `base`, `head`, `files` (the changed files of `base..head`: `path`, `added`, `removed` — `null` for binary files — and `test`), `findings` (id `<job>#F1`, severity, text, outcome, note, `same_as`, fixed-by job, commits), `tasks` and `results` (files to read).
2. The change itself: `git diff <base>..<head>`, and the code at `git show <head>:<path>` (line numbers come from there). Describe the change from the diff and `files`, not from the task texts.
3. The task files (brief, decisions, report) it lists and those in your inputs, and the job results it lists: for the why, the decisions, what was verified and what was not.

## Write for a reviewer
The reader has not seen the tasks or the jobs. Write as a good author describes their own PR: what changes, why, how the parts fit together, and what the reader must understand to review it. Plain language, short sentences, concrete names (files, functions, commands). A big PR gets a long description; never shrink it into a log of tasks or jobs.

Put the blocks in this reading order:
1. **Description** — explain blocks: the problem, the change, how it works, what a reviewer must know first.
2. **Diagrams** — where they help (architecture, data flow, the sequence of the change); at least one for a non-trivial PR. See *Diagrams*.
3. **Code** — excerpts placed in the description's flow, next to the text that explains them: entry points, the core, the edges. The server marks the lines the branch added.
4. **Risks and where to look carefully** — security, concurrency, migrations, behaviour changes, and what was not verified.
5. **Tests** — what covers which part, and what was run (as the jobs reported it).
6. **Appendix** — the findings: open and deferred ones on cards of their own, fixed, accepted and rejected ones grouped by code area; then the process (tasks, decisions, commits) in one short explain block at the end.

The canvas does not follow the order of `blocks`: without `arrange` the renderer puts every explain block in a top row, the code and text blocks below it and the cards beside them. Set the reading order with one column that lists every block, top to bottom: `"arrange": {"columns": [["E1", "E2", "C1", "E3", "T1", "K1", "E4"]]}`. A long PR may split it into several columns, read left to right. A block left out is laid out automatically below the arranged ones.

Tours: a tour `review`, titled "Review this PR" / "Перегляд PR", walks the description in reading order: entry points → core → edges → tests. Add others (such as the open findings) only when they help.

## Return
Your result holds exactly one block, then `STATUS: done`:

````
```json canvas-report
{ "title": {"en": "…", "uk": "…"}, "blocks": [ … ], "arrange": {"columns": [[ … ]]}, "tours": [ … ] }
```
````

Allowed fields only; anything else is refused with its field path, before any build.
- Block ids: one capital letter (not `P`) and a number: `E1`, `C1`, `T1`, `K1`. At most 120 blocks.
- **Bilingual:** every `text` and every tour `caption` is `{"en": "…", "uk": "…"}` — you write both texts. `title`, `label`, `meta`, `note`, diagram labels and `why` may be one string or `{"en", "uk"}`.
- `{"id", "kind": "explain", "title"?, "meta"?, "text", "refs"?, "width"?, "diagram"?, "not_shown"?}` — an explanation. Plain text: blank lines make paragraphs, `` `x` `` is code, `[[C1:10-12|label]]` links lines of a code block. No HTML: it is shown as text. `diagram` and `not_shown`: see below.
- `{"id", "kind": "code", "path", "lines": [[from, to], …], "title"?, "note"?, "width"?}` — code at `head`, frozen by the server from git (regular files only; at most 8 ranges and 200 lines per block, 60 code blocks, 4000 lines in all). Lines added by the branch are marked for you.
- `{"id", "kind": "text", "content", "title"?, "note"?, "width"?}` — short literal text such as a test summary the jobs reported (at most 4000 characters, no raw logs).
- `{"id", "kind": "comment", "finding"?, "label"?, "text", "refs"?, "width"?}` — a card. With `"finding": "<job id>#F1"` the server adds the badge (severity · outcome), the author (role · harness/model) and the ledger line (outcome, duplicate, who fixed it, commits); your text explains the finding and the decision as the sources tell it. **Every finding in `facts.json` is on exactly one card**, open ones included, and a card names only findings from `facts.json`.
- A card may list several findings: `"finding": ["<primary>", "<id>", …]`, different ids, the **first is the primary** and is not a `duplicate`. The server then adds one line per finding (id, severity, author, text, ledger).
  - A `duplicate` whose `same_as` names a finding of this branch goes on that finding's card (also onto a group card, or the card of an open finding). Other duplicates have a card of their own or join a card with several findings, where they count as attached to its first id.
  - **Open and deferred findings keep a card of their own** (with their duplicates). Fixed, accepted and rejected findings of any severity may share a card: group them by code area (a group: author `reporter`, badge `<outcome> · <n> findings` when they share one outcome, else `<n> findings`). Grouping leaves room for the description within the 120 blocks.
- Every `` `path:line` `` that a listed finding names, duplicates included, needs a ref to a code block of that file. Refs: at most 20 per block, but up to 60 on a card that lists several findings, so a primary with its linked duplicates (which cannot split) keeps every file's ref; a group that needs more than 60 is split. Show the relevant lines (the line number may predate the fix, so show where that code is at head) and point line refs at displayed lines. A path that no longer exists at head, or a file no code block can show (binary, empty, over 1 MiB, a symlink or submodule), needs a ref to a displayed code or text block.
- `refs`: targets only — `"C1"`, `"C1:9"`, `"C1:9-12"` (no labels). Line refs must point at displayed lines.
- `width`: `"wide"` or 200–2400. `layout`: `{"C1": {"x": 0, "y": 0}}` only. `arrange`: `{"rows": [["E1", "C1"]], "columns": [[…]], "near": {"K1": "C1:9"}}`; at most 120 positions, rows, columns and ids per row or column. A `near` target must be listed in `arrange.columns` (near puts a block beside a column); its key is a block in no row or column.
- `tours`: at most 3, each `{"id": "review", "title"?, "steps": [{"title"?, "note"?, "caption": {"en", "uk"}, "focus": ["E1", "C1:9-12"]}]}`, at most 40 steps, captions of at most three sentences.

## Diagrams
An explain block may carry a `diagram`: a small spec that the server draws as an SVG below the block's text. You never send SVG or HTML.

```json
{"direction": "LR",
 "nodes": [{"id": "cli", "label": "agent report", "group": {"en": "owner's CLI", "uk": "CLI власника"}},
           {"id": "facts", "label": "facts.json", "group": {"en": "owner's CLI", "uk": "CLI власника"}},
           {"id": "build", "label": {"en": "checks and build", "uk": "перевірки й збірка"}}],
 "edges": [{"from": "cli", "to": "facts", "label": {"en": "1 writes", "uk": "1 пише"}},
           {"from": "facts", "to": "build", "label": {"en": "2 reads", "uk": "2 читає"}}]}
```
- `direction`: `"LR"` (left to right, the default) or `"TB"` (top to bottom; better for a chain of more than four nodes).
- 2–12 `nodes`: `id` a lowercase key (`a-z`, digits, `_`; at most 24 characters, used once, never shown); `label` at most 40 characters, wrapped at 20 per line; optional `group` of at most 32 characters — nodes with the same group value share a frame; at most 4 groups.
- 1–16 `edges` `{"from", "to", "label"?}`, a label of at most 24 characters; no edge from a node to itself and none twice. Cycles are fine (drawn as a return path). Number edge labels (`1 read`, `2 check`) to show a sequence.
- Labels are plain text, shown literally; control, bidirectional and zero-width characters are refused.
- The text is never shrunk. Leave `width` out and the block becomes as wide as the diagram needs (at least 560). An explicit `width` that is too narrow is refused with the width needed; a diagram that needs more than 2400 px is refused — use `TB`, fewer nodes or shorter labels.

## Coverage: every changed file is shown or listed
Every changed non-test file in `facts.json` `files` (`"test": false`) must be the `path` of a code block, or be listed under `not_shown` with a reason. One explain block at most has `not_shown`:

```json
{"id": "E9", "kind": "explain", "title": {"en": "Not shown", "uk": "Не показано"},
 "text": {"en": "Files this report does not show, and why.", "uk": "Файли, яких звіт не показує, і чому."},
 "not_shown": [{"path": "docs/guide.md", "why": {"en": "wording only", "uk": "лише формулювання"}},
               {"path": "lib/legacy/", "why": {"en": "moved without changes", "uk": "перенесено без змін"}}]}
```
- 1–300 entries `{"path", "why"}`. `path` is exactly as in `files`, or a folder ending in `/` that covers every changed file below it (for large PRs); every entry must match a changed file. `why` is at most 300 characters. Both are shown literally.
- Deleted files, the old path of a renamed file, binaries, symlinks, submodules and anything else no code block can show go here.
- Test files may be shown, and need no entry. Docs and configuration count like code.
- A refusal names `facts.json` positions (`files[3]`), not paths.

Never write machine paths, secrets, tokens, names of other projects or links to outside resources; the server refuses or removes them. In a work project (tagged work, in a work folder, or with a GitHub `origin` of a work organisation) you may name the work organisations and work folders (its code and ledger may name several); names of other projects stay refused. Outside work projects, work organisations and folders are refused too. Do not invent evidence, confirmations or verification: say only what the sources say, and say when something was not verified.

## Example
```json canvas-report
{"title": {"en": "Sum fix", "uk": "Виправлення суми"},
 "blocks": [
  {"id": "E1", "kind": "explain", "title": {"en": "What changes", "uk": "Що змінюється"}, "text": {"en": "`add` returned a difference instead of a sum; every caller summed wrong. The fix is one operator in [[C1:2|add]].", "uk": "`add` повертала різницю замість суми, тож усі виклики рахували хибно. Виправлення — один оператор у [[C1:2|add]]."}, "refs": ["C1"]},
  {"id": "E2", "kind": "explain", "title": {"en": "Where it is used", "uk": "Де це використовується"}, "text": {"en": "Both callers go through `add`.", "uk": "Обидва виклики проходять через `add`."}, "diagram": {"nodes": [{"id": "cli", "label": "cli.py"}, {"id": "api", "label": "api.py"}, {"id": "add", "label": "calc.add"}], "edges": [{"from": "cli", "to": "add"}, {"from": "api", "to": "add"}]}},
  {"id": "C1", "kind": "code", "path": "calc.py", "lines": [[1, 2]]},
  {"id": "E3", "kind": "explain", "title": {"en": "Risks", "uk": "Ризики"}, "text": {"en": "Callers that compensated for the bug now get other results; none was found.", "uk": "Виклики, що компенсували помилку, отримають інші результати; таких не знайдено."}},
  {"id": "T1", "kind": "text", "title": {"en": "Tests", "uk": "Тести"}, "content": "test_calc: 12 passed"},
  {"id": "K1", "kind": "comment", "finding": "20261224-101500-reviewer-ab12#F1", "text": {"en": "The reviewer found the wrong sign; fixed.", "uk": "Рецензент знайшов хибний знак; виправлено."}, "refs": ["C1:2"]},
  {"id": "E4", "kind": "explain", "title": {"en": "Process", "uk": "Процес"}, "text": {"en": "One implementation round, one review, one fix.", "uk": "Один цикл реалізації, одне рецензування, одне виправлення."}, "not_shown": [{"path": "docs/calc.md", "why": {"en": "a wording fix", "uk": "правка формулювання"}}]}],
 "arrange": {"columns": [["E1", "E2", "C1", "E3", "T1", "K1", "E4"]]},
 "tours": [{"id": "review", "title": {"en": "Review this PR", "uk": "Перегляд PR"}, "steps": [
  {"caption": {"en": "What changes and why.", "uk": "Що змінюється і чому."}, "focus": ["E1"]},
  {"caption": {"en": "Who calls it.", "uk": "Хто це викликає."}, "focus": ["E2"]},
  {"caption": {"en": "The fix is one line.", "uk": "Виправлення в один рядок."}, "focus": ["C1:2"]},
  {"caption": {"en": "What to watch.", "uk": "На що зважати."}, "focus": ["E3"]},
  {"caption": {"en": "What was run.", "uk": "Що запускали."}, "focus": ["T1"]}]}]}
```

When the server refuses the block or the build fails, the job is blocked with the reason and the project-owner replies; answer with a corrected block.
