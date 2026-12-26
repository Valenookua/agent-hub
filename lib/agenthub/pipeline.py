"""Pipelines: an orchestrator's plan for one task, built from blocks.

Syntax: blocks joined by `>`, each `name` or `name:arg`, e.g. `explore:2 > design:pair > implement:pair > review:pair > fix:2`.
Presets (the former tracks) are names for common pipelines. Rules every pipeline keeps (also when forced):
  - implement and research are each followed by a review block: at least two reviewers of another model family
    than the writer (both reviewer.main and reviewer.second are routed that way);
  - conform (the architect's plan-conformance check of the diff), where a pipeline has it, comes after an
    implement block and before the review of that implementation;
  - at most MAX_FIX fix rounds, at most MAX_EXPLORE explorers; no empty pipeline;
  - a fix round is a review → writer cycle (owner work does not count); the orchestrator counts its rounds
    against fix:N (the server checks only the parsed limit above, not the rounds that ran);
  - a large change (LARGE_CHANGE_*) is reviewed by at least 3 models of another family (checked on the result);
  - after a later write, a targeted re-review is enough up to TARGETED_REREVIEW_LINES lines of code since the last
    head a foreign pair fully reviewed and no added path outside the plan (checked on the result);
  - an implementer branch whose code lines (tests and docs not counted) exceed SIZE_BUDGET_FACTOR × the upper bound
    of the task file's `Size:` line is flagged; the orchestrator escalates it (checked on the result).
"""
import re

BLOCKS = {  # name: (allowed args, default arg, short meaning)
    "spec": ((None,), None, "analyst writes a spec"),
    "explore": (tuple(range(1, 5)), 1, "N explorers map the code"),
    "design": (("single", "pair"), "pair", "architect (pair: + helper)"),
    "research": (("single", "pair"), "pair", "researcher writes the document (pair: + helper)"),
    "implement": (("single", "pair"), "pair", "implementer on the branch (pair: + helper)"),
    "conform": ((None,), None, "architect compares the diff with the approved plan and lists unplanned code [P1]…"),
    "review": (("pair", "triple"), "pair", "reviewers (pair: main + second, triple: + third); at least 2 of another family than the writer"),
    "fix": (tuple(range(0, 4)), 2, "at most N fix rounds after review"),
    "verify": ((None,), None, "run the project's checks / a manual checklist on the result"),
}
MAX_FIX, MAX_EXPLORE = 3, 4
MIN_FOREIGN_REVIEWERS = 2  # reviewers of another model family than the writer, checked on the result
# a large change gets at least 3 reviewers of another family (different models find different problems); the
# server checks it
LARGE_CHANGE_LINES, LARGE_CHANGE_FILES, LARGE_CHANGE_REVIEWERS = 400, 15, 3
SIZE_BUDGET_FACTOR = 1.5  # a branch may grow to 1.5 × the brief's `Size:` bound before the server flags it
TARGETED_REREVIEW_LINES = 80
PRESETS = {
    "light": "implement:single > review:pair > fix:1",
    "standard": "explore:1 > design:single > implement:single > review:pair > fix:2",
    "heavy": "spec > explore:2 > design:pair > implement:pair > conform > review:triple > fix:2",
    "research": "research:pair > review:pair > fix:1",
}
ORDER_HINT = ["spec", "explore", "design", "research", "implement", "conform", "review", "fix", "verify"]


def parse_pipeline(text, legacy=False):
    """(normalized string, preset name or None) or raises ValueError with a readable reason.
    legacy: also accept review:single, which older task files name (for showing them, never for new runs)."""
    t = (text or "").strip()
    if not t:
        raise ValueError("empty pipeline")
    if t in PRESETS:
        return PRESETS[t], t
    blocks = []
    for raw in re.split(r"\s*>\s*", t):
        name, _, arg = raw.strip().partition(":")
        name = name.strip().lower()
        if name not in BLOCKS:
            raise ValueError(f"unknown block {name!r}; blocks: {', '.join(BLOCKS)}; presets: {', '.join(PRESETS)}")
        allowed, default, _ = BLOCKS[name]
        if allowed == (None,):
            if arg:
                raise ValueError(f"block {name} takes no argument")
            blocks.append(name)
            continue
        val = default if not arg else (int(arg) if arg.isdigit() else arg.strip().lower())
        if val not in allowed and not (legacy and name == "review" and val == "single"):
            raise ValueError(f"{name}:{arg} — allowed: {', '.join(map(str, allowed))}")
        blocks.append(f"{name}:{val}")
    names = [b.split(":")[0] for b in blocks]
    for i, n in enumerate(names):
        if n in ("implement", "research") and "review" not in names[i + 1:]:
            raise ValueError(f"{n} must be followed by a review block (another model family checks it)")
        if n == "fix" and "review" not in names[:i]:
            raise ValueError("fix needs a review block before it")
        last_impl = max((j for j in range(i) if names[j] == "implement"), default=None)
        if n == "conform" and (last_impl is None or "review" in names[last_impl + 1:i]):
            raise ValueError("conform goes after an implement block and before its review (it checks the diff "
                             "against the plan before reviewers see it)")
    total = lambda n: sum(int(b.split(":")[1]) for b in blocks if b.split(":")[0] == n)
    if total("fix") > MAX_FIX:
        raise ValueError(f"at most {MAX_FIX} fix rounds in the whole pipeline (got {total('fix')})")
    if total("explore") > MAX_EXPLORE:
        raise ValueError(f"at most {MAX_EXPLORE} explorers in the whole pipeline (got {total('explore')})")
    norm = " > ".join(blocks)
    preset = next((k for k, v in PRESETS.items() if v == norm), None)
    return norm, preset


def strength(norm):
    """{block: weight} of a normalized pipeline: N for explore and fix, single 1 < pair 2 < triple 3, else 1; summed."""
    out = {}
    for b in norm.split(" > "):
        name, _, arg = b.partition(":")
        out[name] = out.get(name, 0) + (int(arg) if arg.isdigit() else {"pair": 2, "triple": 3}.get(arg, 1))
    return out


def heavier(a, b):
    """Blocks of normalized pipeline a that weigh more than the same block in b; empty when a is not heavier."""
    sa, sb = strength(a), strength(b)
    return list(dict.fromkeys(x for x in a.split(" > ") if sa[x.split(":")[0]] > sb.get(x.split(":")[0], 0)))


def pipeline_hint(text):
    """The normalized pipeline of the first `Pipeline hint:` line (a preset or blocks, then an optional reason in
    parentheses, after a dash, comma or semicolon, or after a preset's name), or None; invalid blocks are never cut
    down to a valid first block."""
    m = re.search(r"^[*_\s-]*Pipeline hint[*_]*:[*_]*(.*)$", text or "", re.M | re.I)
    hint = re.split(r"[(,;]|\s[—–-]\s", m.group(1).replace("`", "").replace("*", ""))[0].strip() if m else ""
    word = hint.split(" ")[0]
    try:
        return parse_pipeline(hint if ">" in hint or word not in PRESETS else word)[0]
    except ValueError:
        return None


def pipeline_help():
    lines = [f"- `{n}`" + (f":<{'|'.join(map(str, a))}>" if a != (None,) else "") + f" — {m}"
             + (f" (default {d})" if d is not None else "") for n, (a, d, m) in BLOCKS.items()]
    lines += [f"- preset `{k}` = `{v}`" for k, v in PRESETS.items()]
    return "\n".join(lines)
