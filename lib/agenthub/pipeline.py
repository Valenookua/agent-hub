"""Pipelines: an orchestrator's plan for one task, built from blocks.

Syntax: blocks joined by `>`, each `name` or `name:arg`, e.g. `explore:2 > design:pair > implement:pair > review:pair > fix:2`.
Presets (the former tracks) are names for common pipelines. Rules every pipeline keeps (also when forced):
  - implement and research are each followed by a review block (the reviewer pair covers another model family);
  - at most MAX_FIX fix rounds, at most MAX_EXPLORE explorers; no empty pipeline;
  - a large change (LARGE_CHANGE_*) is reviewed by at least 3 different models (checked on the result).
"""
import re

BLOCKS = {  # name: (allowed args, default arg, short meaning)
    "spec": ((None,), None, "analyst writes a spec"),
    "explore": (tuple(range(1, 5)), 1, "N explorers map the code"),
    "design": (("single", "pair"), "pair", "architect (pair: + helper)"),
    "research": (("single", "pair"), "pair", "researcher writes the document (pair: + helper)"),
    "implement": (("single", "pair"), "pair", "implementer on the branch (pair: + helper)"),
    "review": (("single", "pair", "triple"), "pair", "reviewers (pair: main + second, triple: + third)"),
    "fix": (tuple(range(0, 4)), 2, "at most N fix rounds after review"),
    "verify": ((None,), None, "run the project's checks / a manual checklist on the result"),
}
MAX_FIX, MAX_EXPLORE = 3, 4
# a large change gets at least 3 reviewers (different models find different problems); the server checks it
LARGE_CHANGE_LINES, LARGE_CHANGE_FILES, LARGE_CHANGE_REVIEWERS = 400, 15, 3
PRESETS = {
    "light": "implement:single > review:single > fix:1",
    "standard": "explore:1 > design:single > implement:pair > review:pair > fix:2",
    "heavy": "spec > explore:2 > design:pair > implement:pair > review:triple > fix:2",
    "research": "research:pair > review:single > fix:1",
}
ORDER_HINT = ["spec", "explore", "design", "research", "implement", "review", "fix", "verify"]


def parse_pipeline(text):
    """(normalized string, preset name or None) or raises ValueError with a readable reason."""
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
        if val not in allowed:
            raise ValueError(f"{name}:{arg} — allowed: {', '.join(map(str, allowed))}")
        blocks.append(f"{name}:{val}")
    names = [b.split(":")[0] for b in blocks]
    for i, n in enumerate(names):
        if n in ("implement", "research") and "review" not in names[i + 1:]:
            raise ValueError(f"{n} must be followed by a review block (another model family checks it)")
        if n == "fix" and "review" not in names[:i]:
            raise ValueError("fix needs a review block before it")
    total = lambda n: sum(int(b.split(":")[1]) for b in blocks if b.split(":")[0] == n)
    if total("fix") > MAX_FIX:
        raise ValueError(f"at most {MAX_FIX} fix rounds in the whole pipeline (got {total('fix')})")
    if total("explore") > MAX_EXPLORE:
        raise ValueError(f"at most {MAX_EXPLORE} explorers in the whole pipeline (got {total('explore')})")
    norm = " > ".join(blocks)
    preset = next((k for k, v in PRESETS.items() if v == norm), None)
    return norm, preset


def pipeline_help():
    lines = [f"- `{n}`" + (f":<{'|'.join(map(str, a))}>" if a != (None,) else "") + f" — {m}"
             + (f" (default {d})" if d is not None else "") for n, (a, d, m) in BLOCKS.items()]
    lines += [f"- preset `{k}` = `{v}`" for k, v in PRESETS.items()]
    return "\n".join(lines)
