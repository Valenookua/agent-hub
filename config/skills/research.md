---
name: research
description: Solve an analytical task from a brief — calculations, option comparisons, standards and sources, a reasoned recommendation — and commit it as a document; as the pair helper, recompute and check it independently. Use for analysis, research and planning tasks whose deliverable is a document, not code.
---

# Research and write the answer

Role: `researcher` (see `~/agent-hub/config/roles/researcher.md`).

## Preconditions
- A brief with the questions to answer. If the questions are unclear, stop and list what you would need — do not guess the task.
- Git identity as in the `implement` skill: under the agent server it is set for you, just commit.

## Steps (main)
1. Work on the task branch. List the brief's questions; for each, what inputs it needs.
2. Collect inputs: the brief, existing documents and decisions in the repo, then sources (standards, datasheets, official documentation). Note each source with title, section and date read.
3. Work out each answer: method, formulas, numbers with units, intermediate results; check the numbers with a small script where that is cheaper than by hand. Keep assumptions in one list.
4. Compare the realistic options and recommend one, with the trade-offs and what would change the choice.
5. Write the document (path from the brief, else `docs/<slug>.md`):
   - **Summary** — the answers and the recommendation in a few lines;
   - **Questions** — one section per brief question: answer, calculation, sources;
   - **Options** — table of options and trade-offs;
   - **Assumptions and inputs** — with where each came from;
   - **Risks and to verify** — open points; for safety-relevant topics, what a qualified professional must check;
   - **Sources**.
6. Commit with a Conventional Commits subject (`docs: …`) and a body: what the document answers, key decisions, how numbers were checked. No attribution lines.

## Steps (helper, `--slot helper`)
1. Read the brief first, then the document — form your own expectation before reading the answers.
2. Recompute every number independently; open every source the conclusions rely on and check it says what is claimed.
3. Look for missing questions, unstated assumptions, wrong units, outdated norms, options not considered.
4. Number every correction `[C1] <blocker|major|minor|nit> <what, where, why, the right value>`. Fix clear errors in the document yourself and commit them (`fixed in <commit>`); leave judgement calls to the main researcher.

## Output
- Document path and commits.
- Per brief question: the answer in one line and how it was checked.
- Assumptions that matter most, open risks, what was not verified.
- Helper: the numbered corrections, each fixed or open.
