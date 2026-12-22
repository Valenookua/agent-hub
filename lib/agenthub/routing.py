"""config/routing.json: candidates per role and slot, harnesses marked down, failure classification."""
import json
import re
import time

from .config import *  # noqa: F401,F403
from .pipeline import *  # noqa: F401,F403
from .projects import *  # noqa: F401,F403
from .quota import *  # noqa: F401,F403
from .util import *  # noqa: F401,F403

# effort / thinking variants of one model: agy names them in the id (-high), opencode as a variant (#high)
_EFFORT_TAIL = re.compile(r"(?:[#:@](?:minimal|low|medium|high|xhigh|max|thinking)|-(?:minimal|low|medium|high|xhigh|thinking))$")
_SNAPSHOT_TAIL = re.compile(r"[-@](?:\d{8}|\d{4}-\d{2}-\d{2})$")  # dated snapshots: -20251001, -2024-08-06, @20240620


def canonical_model(model):
    """One id per model, whichever harness runs it: the key of every rule that counts distinct models (routing's
    not_same_model_as, the server's reviewer rules) and the model of usage rows. Drops a provider prefix
    (`github-copilot/gemini-4-neon`), effort / thinking suffixes (`-high`, `-xhigh`, `#high`, `:high`, `-thinking`)
    and dated snapshots, and writes version numbers with dots (`claude-opus-5-5` and `claude-opus-5.5` are one
    model). `-max` stays: it is part of model names (`…-codex-max`); as `#max` or `:max` it is an effort."""
    m, prev = (model or "").strip().lower().rsplit("/", 1)[-1], None
    while m != prev:
        prev, m = m, _SNAPSHOT_TAIL.sub("", _EFFORT_TAIL.sub("", m))
    return re.sub(r"(?<=\d)-(?=\d)", ".", m)


def family(model):
    m = canonical_model(model)
    return next((f for p, f in FAMILIES if m.startswith(p)), "other")


def routing():
    try:
        return json.loads(read(ROUTING_FILE, "{}") or "{}")
    except ValueError as e:
        raise SystemExit(f"config/routing.json is not valid JSON: {e}") from e


def candidates(role, slot, project=None):
    r = routing()
    over = ((r.get("projects") or {}).get(project or "") or {}).get(role, {})
    return list(over.get(slot) or (r.get("roles") or {}).get(role, {}).get(slot) or [])


def slots_of(role):
    return list(((routing().get("roles") or {}).get(role) or {}).keys())


def down_marks():
    try:
        marks = json.loads(read(DOWN_FILE, "{}") or "{}")
    except ValueError:
        marks = {}
    t = time.time()
    return {k: v for k, v in marks.items() if v.get("until", 0) > t}


def mark_down(key, kind, reason):
    marks = down_marks()
    minutes = (routing().get("down_minutes") or {}).get(kind, 60)
    marks[key] = {"kind": kind, "reason": reason[:300], "until": time.time() + minutes * 60,
                  "since": now().isoformat(timespec="seconds")}
    RUN.mkdir(parents=True, exist_ok=True)
    DOWN_FILE.write_text(json.dumps(marks, indent=2))
    log(f"marked down {key} ({kind}, {minutes} min): {reason[:120]}")


def is_down(c, marks=None):
    marks = down_marks() if marks is None else marks
    return marks.get(c["harness"]) or marks.get(f"{c['harness']}/{c['model']}")


def ckey(c):
    return f"{c['harness']}/{c['model']}" + (f"/{c['effort']}" if c.get("effort") else "")


def sibling_models(job, role, slot):
    """Models (canonical ids) already bound to other jobs of the same parent and branch in role.slot (or the latest
    implementer)."""
    out = set()
    pdir = JOBS / job["project"]
    for c in sorted(pdir.glob("*/job.json")):
        try:
            o = json.loads(c.read_text())
        except ValueError:
            continue
        if o.get("id") == job["id"] or o.get("role") != role or o.get("harness") == "auto":
            continue
        if (o.get("route") or {}).get("slot", "main") != slot:
            continue
        if role in ("implementer", "researcher"):  # the latest one of that slot on this branch (explicit jobs count as main)
            if job.get("branch") and o.get("branch") == job["branch"]:
                out = {canonical_model(o.get("model"))}
            continue
        if o.get("parent") == job.get("parent") and o.get("branch") == job.get("branch"):
            out.add(canonical_model(o.get("model")))
    return out


def route_problems(job, c):
    """Why candidate c may not run this routed job (constraints from routing.json), or None."""
    role, slot = job["role"], (job.get("route") or {}).get("slot", "main")
    model = canonical_model(c["model"])  # the same model through another harness is still the same model
    rule = (routing().get("constraints") or {}).get(f"{role}.{slot}") or {}
    others = rule.get("other_family_than") or []
    for ref in [others] if isinstance(others, str) else others:  # one "role.slot" or a list of them
        r2, s2 = (ref.split(".") + ["main"])[:2]
        if family(c["model"]) in {family(m) for m in sibling_models(job, r2, s2) if m}:
            return f"same model family as {ref}"
    as_list = lambda v: [v] if isinstance(v, str) else list(v or [])
    for ref in as_list(rule.get("not_same_model_as")):  # one "role.slot" or a list of them
        r2, s2 = (ref.split(".") + ["main"])[:2]
        if model in {canonical_model(m) for m in sibling_models(job, r2, s2)}:
            return f"same model as {ref}"
    # the other way round: a slot that must differ from this one may already be bound (a helper or second reviewer
    # can start first, or main falls back after it)
    me = f"{role}.{slot}"
    for other, r in (routing().get("constraints") or {}).items():
        r2, s2 = (other.split(".") + ["main"])[:2]
        if me in as_list((r or {}).get("not_same_model_as")) and \
                model in {canonical_model(m) for m in sibling_models(job, r2, s2)}:
            return f"same model as {other}"
        # family only within one role (main vs helper): a writer must not dodge the families of its reviewers
        if r2 == role and me in as_list((r or {}).get("other_family_than")) and \
                family(c["model"]) in {family(m) for m in sibling_models(job, r2, s2) if m}:
            return f"same model family as {other}"
    return None


def quota_low(c):
    """Why a candidate's subscription is (nearly) used up, from the last known quota; None if fine or unknown."""
    e = quota_view().get(c["harness"])
    min_left = routing().get("quota_min_remaining_pct", 10)
    for k, w in ((e or {}).get("windows") or {}).items():
        if w.get("status") == "rejected" or 100 - (w.get("used") or 0) < min_left:
            return f"quota: {k} window {w.get('used', 0):.0f}% used"
    return None


def pick_route(job, cfg, running):
    """(candidate, None) to start now; (None, None) to wait; (None, reason) when nothing can ever run it."""
    route = job.get("route") or {}
    marks, tried = down_marks(), set(route.get("tried") or [])
    busy = lambda h: sum(x["job"]["harness"] == h and x["job"]["role"] != "orchestrator" for x in running) \
        >= harness_limit(h)
    usable, skipped = [], []
    for c in candidates(job["role"], route.get("slot", "main"), cfg["name"]):
        why = ("tried" if ckey(c) in tried else None) or harness_refusal(c["harness"], cfg, job["role"]) \
            or (f"down: {is_down(c, marks)['reason'][:80]}" if is_down(c, marks) else None) or route_problems(job, c)
        (skipped if why else usable).append((c, why))
    low = [(c, w) for c, _ in usable if (w := quota_low(c))]
    if low and len(low) < len(usable):  # prefer candidates with quota left; if none has, try anyway
        usable = [(c, w) for c, w in usable if c not in [x for x, _ in low]]
    if not usable:
        return None, "no usable candidate: " + "; ".join(f"{ckey(c)} ({w})" for c, w in skipped) if skipped \
            else f"no candidates for {job['role']}.{route.get('slot', 'main')} in routing.json"
    first = usable[0][0]
    if job["role"] == "orchestrator" or not busy(first["harness"]):
        return first, None
    if (routing().get("when_busy") or "wait") == "next_subscription":
        for c, _ in usable[1:]:
            if c["harness"] not in METERED and not busy(c["harness"]):
                return c, None
    return None, None


def harness_failure(d, error):
    """(kind, text) when a failed run looks like the harness could not serve it (quota, licence, model)."""
    res = read(d / "result.md")
    if res.strip() and not res.lstrip().startswith("SERVER:") and "STATUS:" in res:
        return None  # the agent itself answered: not a harness failure
    # claude prints a rate_limit_event on every run, also when it is allowed: telemetry, not an error
    out = "\n".join(l for l in read(d / "stdout.log")[-20000:].splitlines() if '"rate_limit_event"' not in l)[-4000:]
    text = "\n".join(filter(None, [error or "", read(d / "run.log")[-4000:], out]))
    for kind, rx in (("quota", QUOTA_RE), ("auth", AUTH_RE), ("model", MODEL_RE)):
        m = rx.search(text)
        if m:
            line = next((l for l in text.splitlines() if m.group(0) in l), m.group(0))
            return kind, line.strip()[:300]
    return None
