"""config/routing.json (or the machine-local routing.local.json): candidates per role and slot, harnesses marked
down, failure classification."""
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


def default_routing():
    try:
        return json.loads(read(ROUTING_FILE, "{}") or "{}")
    except ValueError as e:
        raise SystemExit(f"config/routing.json is not valid JSON: {e}") from e


def _number(v, low, high, above=False):
    """A JSON number, not a boolean, NaN or infinite, in [low, high] (low itself excluded when above)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and (v > low if above else v >= low) and v <= high


def candidate_problem(c):
    if not isinstance(c, dict):
        return "a candidate must be an object"
    h, provider = c.get("harness"), c.get("provider")
    if not isinstance(h, str) or h not in OUTPUT_MODES:
        return f"unknown harness {h!r} (one of {', '.join(OUTPUT_MODES)})"
    if not isinstance(c.get("model"), str) or not c["model"].strip():
        return "model must be a non-empty string"
    if c.get("effort") is not None and not isinstance(c["effort"], str):
        return "effort must be a string or null"
    for key in ("model", "effort", "provider"):
        if isinstance(c.get(key), str) and re.search(r"[\x00\ud800-\udfff]", c[key]):
            return f"{key} contains a NUL or invalid Unicode"
    if "provider" in c and h not in MULTI_PROVIDER:
        return f"{h} has one provider: \"provider\" is for {', '.join(sorted(MULTI_PROVIDER))}"
    if "provider" in c and not (isinstance(provider, str) and re.fullmatch(r"[^\s/@#]+", provider)):
        return f"provider {provider!r} must be a provider id (no spaces, '/', '@' or '#')"
    return None


def routing_problem(r):
    """Why a routing file cannot be used, or None (routing.local.json is checked; config/routing.json is trusted).
    Every value's type is checked before it is used, so no file content can raise here or later in the server."""
    if not isinstance(r, dict):
        return "expected a JSON object"
    unknown = sorted(k for k in r if k not in ROUTING_KEYS and not k.startswith("_"))
    if unknown:
        return f"unknown key {', '.join(unknown)} (known: {', '.join(sorted(ROUTING_KEYS))}; comments start with _)"
    if not isinstance(r.get("roles"), dict) or not r["roles"]:
        return "roles must be a non-empty object: {\"<role>\": {\"<slot>\": [candidates]}}"
    if r.get("projects") is not None and not isinstance(r["projects"], dict):
        return "projects must be an object: {\"<project>\": {\"<role>\": {\"<slot>\": [candidates]}}}"
    lists = [(f"roles.{role}", role, slots) for role, slots in r["roles"].items()]
    for name, over in (r.get("projects") or {}).items():
        if not isinstance(over, dict):
            return f"projects.{name} must be an object of roles"
        lists += [(f"projects.{name}.{role}", role, slots) for role, slots in over.items()]
    for where, role, slots in lists:
        if role not in ROLES:
            return f"{where}: unknown role (one of {', '.join(ROLES)})"
        if not isinstance(slots, dict):
            return f"{where} must be an object of slots"
        for slot, cs in slots.items():
            if not isinstance(cs, list):
                return f"{where}.{slot} must be a list of candidates"
            for i, c in enumerate(cs):
                why = candidate_problem(c)
                if why:
                    return f"{where}.{slot}[{i}]: {why}"
    if r.get("constraints") is not None and not isinstance(r["constraints"], dict):
        return "constraints must be an object: {\"<role>.<slot>\": {\"other_family_than\": …}}"
    for k, rule in (r.get("constraints") or {}).items():
        if not isinstance(rule, dict):
            return f"constraints.{k} must be an object"
        for x in ("other_family_than", "not_same_model_as"):
            v = rule.get(x, [])
            if not isinstance(v, str) and not (isinstance(v, list) and all(isinstance(y, str) for y in v)):
                return f"constraints.{k}.{x} must be a \"<role>.<slot>\" or a list of them"
    minutes = r.get("down_minutes")
    if minutes is not None and (not isinstance(minutes, dict)
                                or not all(_number(v, 0, 525600, above=True) for v in minutes.values())):
        return "down_minutes must map kinds (quota, auth, model) to minutes, 0 < minutes <= 525600"
    if "quota_min_remaining_pct" in r and not _number(r["quota_min_remaining_pct"], 0, 100):
        return "quota_min_remaining_pct must be a number from 0 to 100"
    if r.get("when_busy") not in (None, "wait", "next_subscription"):
        return "when_busy must be \"wait\" or \"next_subscription\""
    return None


def local_routing():
    """(rules, None) from routing.local.json, (None, problem) when it cannot be used, (None, None) without one.
    Never raises and never logs: the server logs changes (note_routing_change), `agent routing` shows them."""
    try:
        r = json.loads(ROUTING_LOCAL_FILE.read_text())
        # Escaped lone surrogates can pass JSON decoding but cannot be written to logs or CLI output.
        json.dumps(r, ensure_ascii=False).encode()
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, RecursionError) as e:
        return None, f"{ROUTING_LOCAL_FILE} is not usable: {e}"
    why = routing_problem(r)
    return (None, f"{ROUTING_LOCAL_FILE} is not usable: {why}") if why else (r, None)


def routing():
    """The routing in effect: routing.local.json when it is usable (it replaces config/routing.json as a whole),
    else config/routing.json. Read on every call, so the server follows edits without a restart."""
    return local_routing()[0] or default_routing()


def active_routing_file():
    return ROUTING_LOCAL_FILE if local_routing()[0] else ROUTING_FILE


def routing_gaps(local, default):
    """What a machine-local routing lacks that the default has: roles, slots, constraint entries and their rules,
    settings. Warnings only: a missing role cannot be routed, missing settings take the code defaults."""
    out, roles, rules = [], local.get("roles") or {}, local.get("constraints") or {}
    for role, slots in (default.get("roles") or {}).items():
        if role not in roles:
            out.append(f"no role {role}: routed {role} jobs cannot start")
            continue
        out += [f"no slot {role}.{s}" for s in slots if s not in roles[role]]
    for k, rule in (default.get("constraints") or {}).items():
        if k not in rules:
            out.append(f"no constraints entry {k}")
            continue
        out += [f"constraints.{k} has no {x}" for x in rule if x not in rules[k]]
    out += [f"no {k}: the code default applies" for k in ("down_minutes", "quota_min_remaining_pct", "when_busy")
            if k in default and k not in local]
    if isinstance(local.get("down_minutes"), dict):
        out += [f"down_minutes has no {k}: 60 minutes apply" for k in default.get("down_minutes") or {}
                if k not in local["down_minutes"]]
    return out


_routing_noted = [(False, None)]  # (routing.local.json in use, its problem) as this process last logged it


def note_routing_change():
    """One server log line whenever the routing file in effect, or the problem of routing.local.json, changes (the
    server calls this every tick). Silent while there is no local file."""
    rules, problem = local_routing()
    state = (rules is not None, problem)
    if state != _routing_noted[0]:
        _routing_noted[0] = state
        log(f"routing: {problem}; using {ROUTING_FILE}" if problem
            else f"routing: using {ROUTING_LOCAL_FILE if rules is not None else ROUTING_FILE}")


def candidates(role, slot, project=None, rules=None):
    r = routing() if rules is None else rules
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


def provider_of(c):
    """Who serves a candidate or job on a multi-provider harness: its "provider", else its model's prefix, else
    opencode's default_provider (local.json); None on one-provider harnesses and when nothing names one."""
    if c.get("harness") not in MULTI_PROVIDER:
        return None
    m = c.get("model") or ""
    return c.get("provider") or (m.split("/", 1)[0] if "/" in m else OPENCODE.get("default_provider")) or None


def bound_provider(c):
    """The provider a routed job keeps from its candidate (job.json "provider"), so a reply or recovery after a change
    of default_provider runs, bills and marks the same one: the candidate's own, or for a bare opencode id the default
    provider when it is bound. None for a provider-prefixed id (it names its own; never prefixed twice) and on
    one-provider harnesses."""
    return c.get("provider") or ("/" not in c["model"] and provider_of(c)) or None


def is_local(provider):
    return (provider or "").lower() == LOCAL_PROVIDER


def metered(c):
    """Billed per token: a candidate on a metered harness (local.json), unless its local provider serves it."""
    return c["harness"] in METERED and not is_local(provider_of(c))


def mark_keys(c):
    """(provider key, model key) of a candidate's or job's down-marks and quota: `codex` and `codex/<model>` on
    one-provider harnesses (and opencode without a known provider); else `opencode@<provider>` and
    `opencode@<provider>/<model without its provider>`, so the bare, prefixed and explicit forms of one model share
    a key and two providers never do."""
    h, m, p = c["harness"], c["model"], provider_of(c)
    if not p:
        return h, f"{h}/{m}"
    return f"{h}@{p}", f"{h}@{p}/{m if c.get('provider') or '/' not in m else m.split('/', 1)[1]}"


def mark_label(k):
    """A mark key as shown: the default provider's `opencode@<provider>…` reads `opencode…`, as before providers
    (local keeps its name, also as the default)."""
    p = OPENCODE.get("default_provider")
    for h in MULTI_PROVIDER:
        if p and not is_local(p) and (k == f"{h}@{p}" or k.startswith(f"{h}@{p}/")):
            return h + k[len(f"{h}@{p}"):]
    return k


def is_down(c, marks=None):
    marks = down_marks() if marks is None else marks
    keys = mark_keys(c)
    if provider_of(c) and provider_of(c) == OPENCODE.get("default_provider"):  # marks written before providers
        keys += (c["harness"], f"{c['harness']}/{c['model']}")
    return next((marks[k] for k in keys if marks.get(k)), None)


def ckey(c):
    return f"{c['harness']}/" + (f"{c['provider']}/" if c.get("provider") else "") + c["model"] \
        + (f"/{c['effort']}" if c.get("effort") else "")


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


# The stages of a Canvas report request (job.report_step, pair.STEPS): their rules live here, not in a routing file, so
# a routing.local.json without them still keeps them; merged with the file's rule of the job's role and slot, less the
# slots in "drop": verdicts (reviewer.third) never answers reviewer.main's problems, so it may run on that model.
STAGE_RULES = {"recheck": {"not_same_model_as": ["reviewer.main"]},
               "correct": {"other_family_than": ["architect.main"]},
               "verdicts": {"other_family_than": ["architect.main"],
                            "not_same_model_as": ["reviewer.second", "architect.helper"], "drop": ["reviewer.main"]}}


def route_problems(job, c, rules=None):
    """Why candidate c may not run this routed job (constraints from rules, else the routing in effect, plus a report
    stage's STAGE_RULES), or None."""
    role, slot = job["role"], (job.get("route") or {}).get("slot", "main")
    model = canonical_model(c["model"])  # the same model through another harness is still the same model
    constraints = (routing() if rules is None else rules).get("constraints") or {}
    as_list = lambda v: [v] if isinstance(v, str) else list(v or [])
    file_rule, stage = constraints.get(f"{role}.{slot}") or {}, STAGE_RULES.get(job.get("report_step")) or {}
    rule = {k: [r for r in as_list(file_rule.get(k)) if r not in stage.get("drop", [])] + stage.get(k, [])
            for k in ("other_family_than", "not_same_model_as")}
    for ref in rule["other_family_than"]:  # "role.slot" each
        r2, s2 = (ref.split(".") + ["main"])[:2]
        if family(c["model"]) in {family(m) for m in sibling_models(job, r2, s2) if m}:
            return f"same model family as {ref}"
    for ref in rule["not_same_model_as"]:  # "role.slot" each
        r2, s2 = (ref.split(".") + ["main"])[:2]
        if model in {canonical_model(m) for m in sibling_models(job, r2, s2)}:
            return f"same model as {ref}"
    # the other way round: a slot that must differ from this one may already be bound (a helper or second reviewer
    # can start first, or main falls back after it)
    me = f"{role}.{slot}"
    for other, r in constraints.items():
        r2, s2 = (other.split(".") + ["main"])[:2]
        if me in as_list((r or {}).get("not_same_model_as")) and \
                model in {canonical_model(m) for m in sibling_models(job, r2, s2)}:
            return f"same model as {other}"
        # family only within one role (main vs helper): a writer must not dodge the families of its reviewers
        if r2 == role and me in as_list((r or {}).get("other_family_than")) and \
                family(c["model"]) in {family(m) for m in sibling_models(job, r2, s2) if m}:
            return f"same model family as {other}"
    return None


def quota_low(c, rules=None):
    """Why a candidate's subscription is (nearly) used up, from the last known quota of its harness, or of its
    provider on opencode (`opencode@<provider>`); None if fine or unknown. The threshold from rules, else the routing
    in effect."""
    e = quota_view().get(mark_keys(c)[0])
    min_left = (routing() if rules is None else rules).get("quota_min_remaining_pct", 10)
    for k, w in ((e or {}).get("windows") or {}).items():
        if w.get("status") == "rejected" or 100 - (w.get("used") or 0) < min_left:
            return f"quota: {k} window {w.get('used', 0):.0f}% used"
    return None


def pick_route(job, cfg, running):
    """(candidate, None) to start now; (None, None) to wait; (None, reason) when nothing can ever run it.
    The routing is read once: candidates, constraints, quota threshold and busy policy of one pick come from the same
    version of the file, also while it is being edited."""
    rules, route = routing(), job.get("route") or {}
    marks, tried = down_marks(), set(route.get("tried") or [])
    route.pop("by_preference", None); route.pop("preference_note", None)  # from an earlier pick (before a fallback)
    busy = lambda h: sum(x["job"]["harness"] == h and x["job"]["role"] != "orchestrator" for x in running) \
        >= harness_limit(h)
    listed, usable, skipped = candidates(job["role"], route.get("slot", "main"), cfg["name"], rules), [], []
    for c in listed:
        why = ("tried" if ckey(c) in tried else None) or harness_refusal(c["harness"], cfg, job["role"]) \
            or (f"down: {is_down(c, marks)['reason'][:80]}" if is_down(c, marks) else None) \
            or route_problems(job, c, rules)
        (skipped if why else usable).append((c, why))
    low = [(c, w) for c, _ in usable if (w := quota_low(c, rules))]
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
    when_busy = rules.get("when_busy")

    def choose(ordered):  # the busy policy on either order; avoided families come last, so they are reached last
        first = ordered[0]
        if job["role"] == "orchestrator" or not busy(first["harness"]):
            return first
        if when_busy == "next_subscription":
            return next((c for c in ordered[1:] if not metered(c) and not busy(c["harness"])), None)
        return None

    if not (prefer or avoid):
        return choose(normal), None
    ordered = sorted(normal, key=rank)
    chosen = choose(ordered)
    if chosen:
        why = {ckey(c): w for c, w in skipped}
        if chosen != ordered[0]:
            why.update((ckey(c), "metered fallback disabled") for c in ordered[1:] if metered(c))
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


def json_events(text):
    """The JSON objects among the lines of a harness's output; other lines (and a partly written last one) skipped."""
    out = []
    for l in text.splitlines():
        try:
            e = json.loads(l)
        except ValueError:
            continue
        if isinstance(e, dict):
            out.append(e)
    return out


def opencode_error(e):
    """Messages from an OpenCode error event, including the detail nested by the AI SDK."""
    err = e.get("error") if e.get("type") == "error" and isinstance(e.get("error"), dict) else {}
    data = err.get("data") if isinstance(err.get("data"), dict) else {}
    return "\n".join(msg for msg in (err.get("message"), data.get("message")) if isinstance(msg, str))


def turn_log(d, limit=20000):
    """The tail of run.log from the current turn's `===== turn` header (start_job writes one per turn)."""
    text = read(d / "run.log")
    return text[text.rfind("\n===== turn ") + 1:][-limit:]


def connect_reason(text):
    """A fixed reason when text says that a model server cannot be reached (CONNECT_RE), or None. Never the line
    itself: an adapter's error can carry its endpoint URL with credentials, and the reason reaches down-marks, the
    server log, fallbacks and job results. Only the matched word (one of CONNECT_RE's) is kept, as a code."""
    m = CONNECT_RE.search(text)
    return f"local model server unreachable ({m.group(0).lower()})" if m else None


def did_work(e):
    """Whether an opencode event shows the model at work: a text, tool or step-finish event."""
    part = e.get("part") if isinstance(e.get("part"), dict) else {}
    return e.get("type") in ("text", "tool", "tool_use", "step_finish", "step-finish") \
        or part.get("type") in ("text", "tool", "step-finish")


def local_connection_reason(d, events, error=None):
    return connect_reason("\n".join([error or "", turn_log(d), *map(opencode_error, events)]))


def local_unreachable(d, error=None):
    """(worked, reason) of a run on the local provider, from the complete events of its whole stdout.log (an event
    can be longer than any tail): worked once it printed a did_work event; reason (connect_reason) when its error
    events, the harness's error or this turn's run.log say that the model server cannot be reached. Only a run that
    never worked failed at startup: after that its worktree may hold its edits, so it is not retried fresh."""
    events = json_events(read(d / "stdout.log"))
    return any(map(did_work, events)), local_connection_reason(d, events, error)


def harness_failure(d, error, job=None):
    """(kind, text) when a failed run looks like the harness could not serve it (quota, licence, model). A local
    model server that cannot be reached is a model error, read from the harness's own errors only (its error
    events, error text and this turn's run.log), never from what the model wrote."""
    res = read(d / "result.md")
    if res.strip() and not res.lstrip().startswith("SERVER:") and "STATUS:" in res:
        return None  # the agent itself answered: not a harness failure
    if job and is_local(provider_of(job)):
        worked, why = local_unreachable(d, error)
        if why:  # after real work: a failed run (no down-mark, no fresh retry), `agent reply` continues it
            return None if worked else ("model", why)
    # claude prints a rate_limit_event on every run, also when it is allowed: telemetry, not an error
    raw = read(d / "stdout.log")
    out = "\n".join(l for l in raw[-20000:].splitlines() if '"rate_limit_event"' not in l)[-4000:]
    text = "\n".join(filter(None, [error or "", read(d / "run.log")[-4000:], out]))
    # auth codes (401/403) also occur as numbers in telemetry ("output_tokens":403): only error text counts for them
    errors = "\n".join(filter(None, [error or "", error_lines(turn_log(d, 10**9), 4000), error_lines(raw, 20000)]))
    for kind, rx in (("quota", QUOTA_RE), ("auth", AUTH_RE), ("model", MODEL_RE)):
        src = errors if kind == "auth" else text
        m = rx.search(src)
        if m:
            line = next((l for l in src.splitlines() if m.group(0) in l), m.group(0))
            return kind, line.strip()[:300]
    return None


def failure_text(e):
    """The error and message strings of a harness event (codex, opencode, claude, agy), never its usage numbers."""
    if not isinstance(e, dict) or e.get("type") == "rate_limit_event":
        return ""
    err, item, res = (e.get(k) if isinstance(e.get(k), dict) else {} for k in ("error", "item", "result"))
    data = err.get("data") if isinstance(err.get("data"), dict) else {}
    found = [e.get("error"), err.get("message"), err.get("type"), err.get("name"), data.get("message"), e.get("message"),
             item.get("message") if item.get("type") == "error" else None,
             e.get("result") if e.get("is_error") else None,
             *((res.get("error"), res.get("message")) if e.get("event") == "result" else ())]
    return "\n".join(x for x in found if isinstance(x, str) and x)


def error_lines(text, limit):
    """Error text of the last `limit` characters of harness output: plain lines as they are, JSON events through
    failure_text. A first line split by the cut and truncated JSON are dropped."""
    t = text[-limit:]
    if len(text) > limit and text[-limit - 1] != "\n":
        t = t.partition("\n")[2]
    out = []
    for l in t.split("\n"):  # records end at LF only: a JSON string can hold U+2028, U+0085 or a raw control character
        l = l.removesuffix("\r")
        try:
            out.append(failure_text(json.JSONDecoder(strict=False).decode(l)))
        except ValueError:
            out.append("" if l.lstrip().startswith(("{", "[")) else l)
    return "\n".join(filter(None, out))
