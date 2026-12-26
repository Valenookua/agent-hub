---
name: canvas-report
description: Present a finished branch as a bilingual context-canvas PR review — a plain-language description of the change, diagrams, code excerpts in its flow, risks, tests, and an appendix of findings and process, with a "Review this PR" tour — returned as one JSON block that the agent server checks, builds and publishes. Use only as the reporter, started by `agent report`.
---

# Canvas report of a branch: a PR review aid

Role: `reporter` (its rules are in the Role section of your prompt). You present existing work so that a person can review the PR; you never review it again.

## Read
1. Your input, the facts in the `# Input` section of your prompt (also called `facts.json`; read no file outside the work directory: some harness sandboxes abort the whole run on such a read): `branch`, `base`, `head`, `files` (the changed files of `base..head`: `path`, `added`, `removed` — `null` for binary files — and `test`), `findings` (id `<job>#F1`, severity, text, outcome, note, `same_as`, fixed-by job, commits, `locations`: the files its text names as `` `path:line` ``, whole even when the text is cut), `tasks` (`name`, `text`) and `results` (`job`, `role`, `text`): the task files and job results, long ones cut to a head and a tail, and what the stage jobs found before you started. Texts cut to fit the prompt say `[… N bytes cut …]` (the excerpts first, ids and paths never); say what you could not see rather than guess it:
   - `review`: the PR review pair (a reviewer, then a second reviewer who answers each problem and may add some): `problems` (`P1`…: `path`, `lines`?, `severity`, `what`, `why`, `proposed_by`, `verdict` agree, dispute or `null`, `reason`, `verdict_by`) and `notes` (`text`, `by`: facts about the change for the description) — or `{"available": false, "why"}`.
   - `suggestions`: the architect pair, answered by a reviewer: `items` (`S1`…: `area`, `what`, `why`, `effort`, `proposed_by`, `corrected_by`?, `correction`?, `verdict`, `reason`, `verdict_by`) — or `{"available": false, "why"}`.
2. The change itself: `git diff <base>..<head>`, and the code at `git show <head>:<path>` (line numbers come from there). Describe the change from the diff and `files`, not from the task texts.
3. The task files (brief, decisions, report) and the job results in `tasks` and `results`: for the why, the decisions, what was verified and what was not.

## Write for a reviewer
The reader has not seen the tasks or the jobs. Write as a good author describes their own PR: what changes, why, how the parts fit together, and what the reader must understand to review it. Plain language, short sentences, concrete names (files, functions, commands). A big PR gets a long description; never shrink it into a log of tasks or jobs.

Every block names its `section`; the report has five, in this order:
1. **PR description** (`"description"`) — explain blocks: the problem, the change, how it works, what a reviewer must know first; diagrams where they help (architecture, data flow, the sequence of the change; at least one for a non-trivial PR, see *Diagrams*); code excerpts in the flow, next to the text that explains them: entry points, the core, the edges. The server marks the lines the branch added and shows the removed ones in a diff block after the code (see `code` below). Use the review `notes` as facts to explain.
2. **Potential problems** (`"problems"`) — one card per problem of `review.problems` (`"item": "P1"`) and the cards of open and deferred findings. Explain each problem in plain language, in both languages; the server adds the problem as the stage wrote it, the badge (severity · agreed, disputed or not reviewed) and who proposed and who answered it. A problem in a file a code block shows needs a ref to that block. Add no problem cards of your own; an explain block here may say what was not verified.
3. **Suggestions** (`"suggestions"`) — one card per item of `suggestions.items` (`"item": "S1"`), explained the same way.
4. **Tests** (`"tests"`) — what covers which part, and what was run (as the jobs reported it).
5. **Appendix** (`"appendix"`) — fixed, accepted and rejected findings grouped by code area; then the process (tasks, decisions, commits) in one short explain block at the end.

Description, tests and appendix need at least one block each. The server puts a heading block at the start of each section (ids `Z1`–`Z5`: the section's title, and whether the review and the suggestions are available, or why not); a section whose stage is not available holds only what else belongs there. The server's other blocks are the diff blocks `Z101`, `Z102`, … after code blocks with removed lines. Refs and tours may point at any `Z` block as a whole block (`"Z101"`, never `"Z101:3"`).

Set the reading order with `arrange.columns`, read top to bottom, then left to right; the columns follow the section order: `"arrange": {"columns": [["E1", "E2", "C1"], ["K2", "K3", "T1"], ["K1", "E4"]]}`. Every block is in one column, or beside a block of its own section with `near`. Without `columns` the `blocks` list, in its order, is the one column: list the blocks in section order, or the server refuses the first one out of order (`blocks[i].section`).

Tours: a tour `review`, titled "Review this PR" / "Перегляд PR", walks the description in reading order: entry points → core → edges → tests. Add others (such as the open findings) only when they help.

## Return
Your result holds exactly one block, then `STATUS: done`:

````
```json canvas-report
{ "title": {"en": "…", "uk": "…"}, "blocks": [ … ], "arrange": {"columns": [[ … ]]}, "tours": [ … ] }
```
````

Allowed fields only; anything else is refused with its field path, before any build.
- Block ids: one capital letter (not `P` or `Z`) and a number: `E1`, `C1`, `T1`, `K1`. At most 120 blocks (the server's own blocks do not count). Every block has `"section"`: `description`, `problems`, `suggestions`, `tests` or `appendix`.
- **Bilingual:** every `text` and every tour `caption` is `{"en": "…", "uk": "…"}` — you write both texts. `title`, `label`, `meta`, `note`, diagram labels and `why` may be one string or `{"en", "uk"}`.
- `{"id", "kind": "explain", "title"?, "meta"?, "text", "refs"?, "width"?, "diagram"?, "not_shown"?}` — an explanation. Plain text: blank lines make paragraphs, `` `x` `` is code, `[[C1:10-12|label]]` links lines of a code block. No HTML: it is shown as text. `diagram` and `not_shown`: see below.
- `{"id", "kind": "code", "path", "lines": [[from, to], …], "title"?, "note"?, "width"?}` — code at `head`, frozen by the server from git (regular files only; at most 8 ranges and 200 lines per block, 60 code blocks, 4000 lines in all). Lines added by the branch are marked for you.
  - **Removed lines:** lines that `base..head` removed inside a range or directly at its edge appear in a diff block that the server puts right after the code block (`Z101`…, beside the same `near` target if the code block has one). It shows the ranges again, with base and head line numbers and `-` / `+`. A tour step that focuses the code block focuses the diff too. Removed lines count toward the 200 and 4000 line budgets. Point line refs and line ranges at the code block, which keeps the head numbers.
  - **Deleted files:** a file the branch deleted may be a code block too. Its `lines` are line numbers at `base`, and every line is shown as removed (`- `). It covers that file, like listing it in `not_shown`.
- `{"id", "kind": "text", "content", "title"?, "note"?, "width"?}` — short literal text such as a test summary the jobs reported (at most 4000 characters, no raw logs).
- `{"id", "kind": "comment", "item"?, "finding"?, "label"?, "text", "refs"?, "width"?}` — a card. With `"item": "P1"` or `"S1"` it presents a problem or a suggestion of `facts.json`: **each is on exactly one card**, in its section, with your text. With `"finding": "<job id>#F1"` the server adds the badge (severity · outcome), the author (role · harness/model) and the ledger line (outcome, duplicate, who fixed it, commits); your text explains the finding and the decision as the sources tell it. **Every finding in `facts.json` is on exactly one card**, open ones included, and a card names only findings from `facts.json`.
- A card may list several findings: `"finding": ["<primary>", "<id>", …]`, different ids, the **first is the primary** and is not a `duplicate`. The server then adds one line per finding (id, severity, author, text, ledger).
  - A `duplicate` whose `same_as` names a finding of this branch goes on that finding's card (also onto a group card, or the card of an open finding). Other duplicates have a card of their own or join a card with several findings, where they count as attached to its first id.
  - **Open and deferred findings keep a card of their own** (with their duplicates). Fixed, accepted and rejected findings of any severity may share a card: group them by code area (a group: author `reporter`, badge `<outcome> · <n> findings` when they share one outcome, else `<n> findings`). Grouping leaves room for the description within the 120 blocks.
- Every file in a listed finding's `locations` (each `` `path:line` `` its text names; use the list, not the possibly cut text), duplicates included, needs a ref to a code block of that file. Refs: at most 20 per block, but up to 60 on a card that lists several findings, so a primary with its linked duplicates (which cannot split) keeps every file's ref; a group that needs more than 60 is split. Show the relevant lines (the line number may predate the fix, so show where that code is at head) and point line refs at displayed lines. A path that no longer exists at head, or a file no code block can show (binary, empty, over 1 MiB, a symlink or submodule, or listed in `not_shown` because the server cannot read its changes), needs a ref to a displayed code or text block.
- `refs`: targets only — `"C1"`, `"C1:9"`, `"C1:9-12"` (no labels). Line refs must point at displayed lines.
- `width`: `"wide"` or 200–2400. `arrange`: `{"columns": [[…]], "near": {"K1": "C1:9"}}`; at most 120 columns and ids per column. A `near` target must be listed in `arrange.columns` and be of the key's section; the key is in no column. `layout` and `arrange.rows` are refused: the columns set the order.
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
- The old path of a renamed file, binaries, symlinks, submodules and anything else no code block can show go here; a deleted text file may be shown as a code block instead (see `code`).
- Test files may be shown, and need no entry. Docs and configuration count like code.
- A refusal names `facts.json` positions (`files[3]`), not paths.

Never write machine paths, secrets, tokens, names of other projects or links to outside resources; the server refuses or removes them. In a work project (tagged work, in a work folder, or with a GitHub `origin` of a work organisation) you may name the work organisations and work folders (its code and ledger may name several); names of other projects stay refused. Outside work projects, work organisations and folders are refused too. Do not invent evidence, confirmations or verification: say only what the sources say, and say when something was not verified.

## Example
```json canvas-report
{"title": {"en": "Sum fix", "uk": "Виправлення суми"},
 "blocks": [
  {"id": "E1", "kind": "explain", "section": "description", "title": {"en": "What changes", "uk": "Що змінюється"}, "text": {"en": "`add` returned a difference instead of a sum; every caller summed wrong. The fix is one operator in [[C1:2|add]].", "uk": "`add` повертала різницю замість суми, тож усі виклики рахували хибно. Виправлення — один оператор у [[C1:2|add]]."}, "refs": ["C1"]},
  {"id": "E2", "kind": "explain", "section": "description", "title": {"en": "Where it is used", "uk": "Де це використовується"}, "text": {"en": "Both callers go through `add`.", "uk": "Обидва виклики проходять через `add`."}, "diagram": {"nodes": [{"id": "cli", "label": "cli.py"}, {"id": "api", "label": "api.py"}, {"id": "add", "label": "calc.add"}], "edges": [{"from": "cli", "to": "add"}, {"from": "api", "to": "add"}]}},
  {"id": "C1", "kind": "code", "section": "description", "path": "calc.py", "lines": [[1, 2]]},
  {"id": "K2", "kind": "comment", "section": "problems", "item": "P1", "text": {"en": "Callers that compensated for the bug now get other results; the second reviewer found none.", "uk": "Виклики, що компенсували помилку, отримають інші результати; другий рецензент таких не знайшов."}, "refs": ["C1:2"]},
  {"id": "K3", "kind": "comment", "section": "suggestions", "item": "S1", "text": {"en": "A test with negative numbers would pin the sign.", "uk": "Тест із від'ємними числами закріпив би знак."}, "refs": ["T1"]},
  {"id": "T1", "kind": "text", "section": "tests", "title": {"en": "Tests", "uk": "Тести"}, "content": "test_calc: 12 passed"},
  {"id": "K1", "kind": "comment", "section": "appendix", "finding": "20261224-101500-reviewer-ab12#F1", "text": {"en": "The reviewer found the wrong sign; fixed.", "uk": "Рецензент знайшов хибний знак; виправлено."}, "refs": ["C1:2"]},
  {"id": "E4", "kind": "explain", "section": "appendix", "title": {"en": "Process", "uk": "Процес"}, "text": {"en": "One implementation round, one review, one fix.", "uk": "Один цикл реалізації, одне рецензування, одне виправлення."}, "not_shown": [{"path": "docs/calc.md", "why": {"en": "a wording fix", "uk": "правка формулювання"}}]}],
 "arrange": {"columns": [["E1", "E2", "C1"], ["K2", "K3", "T1"], ["K1", "E4"]]},
 "tours": [{"id": "review", "title": {"en": "Review this PR", "uk": "Перегляд PR"}, "steps": [
  {"caption": {"en": "What changes and why.", "uk": "Що змінюється і чому."}, "focus": ["E1"]},
  {"caption": {"en": "Who calls it.", "uk": "Хто це викликає."}, "focus": ["E2"]},
  {"caption": {"en": "The fix is one line.", "uk": "Виправлення в один рядок."}, "focus": ["C1:2"]},
  {"caption": {"en": "What to watch.", "uk": "На що зважати."}, "focus": ["K2"]},
  {"caption": {"en": "What was run.", "uk": "Що запускали."}, "focus": ["T1"]}]}]}
```

When the server refuses the block or the build fails, the job is blocked with the reason and the project-owner replies; answer with a corrected block.
