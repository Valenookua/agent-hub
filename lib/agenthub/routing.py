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


def family_name(word):
    """A family as `family()` names it, from that name or a model prefix: claude → anthropic, gemini → google."""
    w = word.strip().lower()
    names = {f for _, f in FAMILIES} | {"other"}
    if w not in names and w not in dict(FAMILIES):
        raise ValueError(f"unknown model family {word!r}; one of {', '.join(p for p, _ in FAMILIES)} "
                         f"(or {', '.join(sorted(names))})")
    return w if w in names else dict(FAMILIES)[w]


def parse_families(prefer, avoid):
    """--prefer / --avoid values (`claude`, `implementer=gpt`, comma-separated, repeatable) →
    {"prefer": {"*" | role: [family, …]}, "avoid": {…}}; ValueError on unknown names or a contradiction."""
    out = {}
    for kind, specs in (("prefer", prefer), ("avoid", avoid)):
        for item in (x for s in specs or [] for x in re.split(r"[,\s]+", s.strip()) if x):
            role, _, word = item.rpartition("=")
            if role and role not in ROLES:
                raise ValueError(f"unknown role {role!r} in {item!r}")
            fams = out.setdefault(kind, {}).setdefault(role or "*", [])
            if family_name(word) not in fams:
                fams.append(family_name(word))
    for who, fams in (out.get("prefer") or {}).items():
        both = set(fams) & set((out.get("avoid") or {}).get(who) or [])
        if both:
            raise ValueError(f"{', '.join(sorted(both))} is both preferred and avoided"
                             + (f" for {who}" if who != "*" else ""))
    return out


def families_text(f):
    """`prefer anthropic, avoid google; implementer: prefer openai` — for wait, the UI and the task file."""
    f = f if isinstance(f, dict) else {}
    by_role = {}
    for kind in ("prefer", "avoid"):
        entries = f.get(kind)
        if not isinstance(entries, dict):
            continue
        for role, names in entries.items():
            if isinstance(names, list) and (role == "*" or role in ROLES):
                text = ", ".join(name for name in names if isinstance(name, str))
                if text:
                    by_role.setdefault(role, []).append(f"{kind} {text}")
    return "; ".join(("" if role == "*" else f"{role}: ") + ", ".join(by_role[role]) for role in sorted(by_role))


def family_pref(job):
    """(prefer, avoid) families for this job's role. A role's own entries replace the task-wide ones of the same
    kind, and a family the role names itself wins over the task-wide other kind. job.json is writable by agents:
    anything malformed counts as no preference."""
    f = job.get("families") if isinstance(job.get("families"), dict) else {}

    def side(kind):
        v = f.get(kind) if isinstance(f.get(kind), dict) else {}
        own = job.get("role") in v
        fams = v.get(job.get("role")) if own else v.get("*")
        return {x for x in fams if isinstance(x, str)} if isinstance(fams, list) else set(), own
    (prefer, own_p), (avoid, own_a) = side("prefer"), side("avoid")
    if own_p and not own_a:
        avoid -= prefer
    elif own_a and not own_p:
        prefer -= avoid
    return prefer, avoid - prefer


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


def run_model(run, routed=None):
    """The model (canonical id) one run counts as: the primary model its harness reported (the one that ran the
    session, see usage.run_usage), else its routed model. Never token volume: a helper such as Haiku inside an Opus
    run can write more tokens than the reviewer itself; its usage stays in the per-model accounting."""
    return canonical_model(run.get("primary_model")) or canonical_model(run.get("model") or routed)


def job_model(job, status=None):
    """The one model (canonical id) a job counts as in every distinctness rule: what its latest successful run on the
    current route ran (run_model), else the routed model. A done job only uses the run for its completed turn."""
    route = (job.get("harness"), job.get("model"), job.get("effort"))
    turn, started = job.get("turn"), job.get("started")
    for r in reversed(job.get("runs") or []):
        if not isinstance(r, dict) or r.get("status") != "done" \
                or (r.get("harness"), r.get("model") or job.get("model"), r.get("effort")) != route:
            continue
        if status == "done" and ((turn is not None and r.get("turn") != turn)
                                 or (started and r.get("started") and r["started"] != started)):
            continue
        return run_model(r, job.get("model"))
    return canonical_model(job.get("model"))


def can_continue(job, status):
    """Whether a job can still run a turn on its route: queued, running or interrupted, or finished in a way `agent
    reply` continues (done, blocked, failed or timeout, with its agent session or held before it started)."""
    if status not in FINAL:
        return True
    return status not in ("rejected", "cancelled") and bool(job.get("session") or job.get("not_started"))


def bound_models(job, status):
    """Models a sibling job holds: the one it counts as (job_model) and, while it can still run a turn (can_continue),
    the model it is routed to: a reply or recovery runs the route, whatever an earlier turn ran. A forced job that
    never ran (blocked before its first turn, or its harness CLI could not start) and cannot continue holds none."""
    resumable = can_continue(job, status)
    if (job.get("route") or {}).get("forced") and not job.get("runs") and not resumable:
        return set()
    out = {job_model(job, status)}
    if resumable:
        out.add(canonical_model(job.get("model")))
    return out


def sibling_models(job, role, slot):
    """Models (bound_models) already bound to other jobs of the same parent and branch in role.slot (or the latest
    implementer that holds one: a forced writer that never ran keeps the one before it)."""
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
        status = read(c.parent / "status").strip()
        if role in ("implementer", "researcher"):  # the latest one of that slot on this branch (explicit jobs count as main)
            if job.get("branch") and o.get("branch") == job["branch"]:
                out = bound_models(o, status) or out
            continue
        if o.get("parent") == job.get("parent") and o.get("branch") == job.get("branch"):
            out |= bound_models(o, status)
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
    route.pop("by_preference", None); route.pop("preference_note", None)  # from an earlier pick (before a fallback)
    busy = lambda h: sum(x["job"]["harness"] == h and x["job"]["role"] != "orchestrator" for x in running) \
        >= harness_limit(h)
    listed, usable, skipped = candidates(job["role"], route.get("slot", "main"), cfg["name"]), [], []
    for c in listed:
        why = ("tried" if ckey(c) in tried else None) or harness_refusal(c["harness"], cfg, job["role"]) \
            or (f"down: {is_down(c, marks)['reason'][:80]}" if is_down(c, marks) else None) or route_problems(job, c)
        (skipped if why else usable).append((c, why))
    low = [(c, w) for c, _ in usable if (w := quota_low(c))]
    if low and len(low) < len(usable):  # prefer candidates with quota left; if none has, try anyway
        usable = [(c, w) for c, w in usable if c not in [x for x, _ in low]]
        skipped += low
    # family preference of the task: only reorders what every rule above left usable (stable sort keeps the
    # routing.json order inside each group): preferred first, avoided last
    prefer, avoid = family_pref(job)
    rank = lambda c: 0 if family(c["model"]) in prefer else 2 if family(c["model"]) in avoid else 1
    if not usable:
        never = "no usable candidate: " + "; ".join(f"{ckey(c)} ({w})" for c, w in skipped) if skipped \
            else f"no candidates for {job['role']}.{route.get('slot', 'main')} in routing.json"
        note = (prefer or avoid) and preference_note(job, None, listed, {ckey(c): w for c, w in skipped},
                                                     prefer, avoid, rank)
        return None, never + (f"; family preference {note}" if note else "")
    normal = [c for c, _ in usable]
    when_busy = routing().get("when_busy")

    def choose(ordered):  # the busy policy on either order; avoided families come last, so they are reached last
        first = ordered[0]
        if job["role"] == "orchestrator" or not busy(first["harness"]):
            return first
        if when_busy == "next_subscription":
            return next((c for c in ordered[1:] if c["harness"] not in METERED and not busy(c["harness"])), None)
        return None

    if not (prefer or avoid):
        return choose(normal), None
    ordered = sorted(normal, key=rank)
    chosen = choose(ordered)
    if chosen:
        why = {ckey(c): w for c, w in skipped}
        if chosen != ordered[0]:
            why.update((ckey(c), "metered fallback disabled") for c in ordered[1:] if c["harness"] in METERED)
        route.update(by_preference=chosen != choose(normal),
                     preference_note=preference_note(job, chosen, listed, why, prefer, avoid, rank))
    return chosen, None


def preference_note(job, chosen, listed, why, prefer, avoid, rank):
    """Which family preference this pick did not honour and why (the rule that kept it), or None.
    chosen is None when nothing can run: then only a preferred family can have been missed."""
    where, out = f"{job['role']}.{(job.get('route') or {}).get('slot', 'main')}", []
    reasons = lambda group: "; ".join(f"{ckey(c)} ({why.get(ckey(c), 'busy')})" for c in group)
    got = rank(chosen) if chosen else 1
    better = [c for c in listed if rank(c) == 0]
    if prefer and got != 0 and better:  # a slot without such a candidate has nothing to reorder
        out.append(f"prefer {', '.join(sorted(prefer))} not honoured for {where}: {reasons(better)}")
    if got == 2:
        better = [c for c in listed if rank(c) < 2]
        out.append(f"avoid {', '.join(sorted(avoid))} not honoured for {where}: "
                   + (reasons(better) if better else "no candidate of another family in routing.json"))
    return "; ".join(out) or None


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
