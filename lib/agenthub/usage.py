"""Resource accounting: tokens and cost per harness run, time per role and model, totals per task."""
import datetime as dt
import json
import re
from pathlib import Path

from .config import *  # noqa: F401,F403
from .harness import *  # noqa: F401,F403
from .jobs import *  # noqa: F401,F403
from .projects import *  # noqa: F401,F403
from .prompts import *  # noqa: F401,F403
from .routing import *  # noqa: F401,F403
from .util import *  # noqa: F401,F403

PROVIDERS = {"codex": "OpenAI (ChatGPT plan)", "agy": "Google (AI plan)", "opencode": (OPENCODE.get("label") or "OpenCode") + (" (metered)" if OPENCODE.get("metered") else ""),
             "claude-code": "Anthropic (Claude plan)"}
TOKENS = ("input", "cached", "output")


def _events(raw):
    dec = json.JSONDecoder(strict=False)
    for l in raw.splitlines():
        try:
            e = dec.decode(l)
        except ValueError:
            continue
        if isinstance(e, dict):
            yield e


def run_usage(harness, raw, session=None):
    """Tokens of one harness run from its stdout. input = not cached, cached = cache reads, output incl. reasoning.
    cost_usd: what the harness reports (opencode: billed credits; claude-code: notional, the plan pays).
    models: the same numbers per model id as the harness reported it (agy's init event, Claude's per-result usage,
    opencode steps by the model their own event or their message names; None = no model named); absent when it names
    no model (codex): the run then counts to its routed model.
    primary_model: the model the harness says ran the session itself (Claude's init event, agy's init event; opencode:
    the model of the message whose text is the collected result, in `session` for a resumed turn, else in the first
    session its events name, so a switch inside the session counts as the model that answered), absent when it
    names none: the run then counts as routed. It is the run's identity in the distinctness rules (routing.run_model);
    helper models keep their tokens and cost in `models` but never become the identity.
    OpenCode usage comes from `opencode run --format json`. A named model takes precedence over the route; its
    providerID is kept apart in `provider` (modelID is never split: OpenRouter's x-ai/grok-4.7 is one model id).
    A model without providerID uses the route's provider. A step without model metadata uses the route passed via `-m`.
    Model switches are visible only when the events report them. Current versions print no model in these events
    (checked 2026-12-23), so in practice an opencode run counts to its route; opencode's session storage and exports
    are never read (they hold the conversation)."""
    u = {"input": 0, "cached": 0, "output": 0, "cost_usd": 0.0}
    models = {}

    def per_model(mid, i, c, o, cost=0.0, provider=None):
        m = models.setdefault((mid, provider), {"model": mid, **({"provider": provider} if harness == "opencode" else {}),
                                                "input": 0, "cached": 0, "output": 0, "cost_usd": 0.0})
        m["input"] += i; m["cached"] += c; m["output"] += o; m["cost_usd"] += cost

    if harness == "codex":
        for e in _events(raw):
            x = e.get("usage") if e.get("type") == "turn.completed" else None
            if x:
                cached = x.get("cached_input_tokens") or 0
                u["input"] += max((x.get("input_tokens") or 0) - cached, 0)
                u["cached"] += cached
                u["output"] += x.get("output_tokens") or 0
    elif harness == "agy":
        steps = {"input": 0, "cached": 0, "output": 0}
        final = reported = None
        for e in _events(raw):
            if e.get("event") == "init":
                reported = (e.get("init") or {}).get("model") or reported
            if e.get("event") == "result":
                final = (e.get("result") or {}).get("usage")
            x = (e.get("step_update") or {}).get("usage")
            if x and (e.get("step_update") or {}).get("state") == "DONE":
                steps["input"] += x.get("input_tokens") or 0
                steps["cached"] += x.get("cache_read_tokens") or 0
                steps["output"] += x.get("output_tokens") or 0
        if final:
            u.update(input=final.get("input_tokens") or 0, cached=final.get("cache_read_tokens") or 0,
                     output=final.get("output_tokens") or 0)
        else:  # still running, or an old run without the final event
            u.update(steps)
        if reported:
            per_model(reported, u["input"], u["cached"], u["output"])
            u["primary_model"] = reported
    elif harness == "opencode":
        events, named, texts, main = list(_events(raw)), {}, {}, session  # a resumed turn's session is known
        own = lambda e, p: (p.get("modelID") or e.get("modelID"), p.get("providerID") or e.get("providerID"))
        for e in events:  # the model behind each message, from any event naming both (a step may name none itself)
            p = e.get("part") or {}
            key = opencode_message(e, p)
            main = main or key[0]
            mid, provider = own(e, p)
            if key[1] and mid:
                old_model, old_provider = named.get(key, (None, None))
                named[key] = mid, provider or (old_provider if mid == old_model else None)
            if e.get("type") == "text":
                texts[key] = None
        final = opencode_answer(texts, main)
        if final in named:
            u["primary_model"] = named[final][0]
        for e in events:
            p = e.get("part") or {}
            if p.get("type") == "step-finish":
                key = opencode_message(e, p)
                t = p.get("tokens") or {}
                step = (t.get("input") or 0, (t.get("cache") or {}).get("read") or 0,
                        (t.get("output") or 0) + (t.get("reasoning") or 0), p.get("cost") or 0)
                u["input"] += step[0]; u["cached"] += step[1]; u["output"] += step[2]; u["cost_usd"] += step[3]
                mid, provider = own(e, p)
                message_model, message_provider = named.get(key, (None, None))
                mid = mid or message_model
                provider = provider or (message_provider if mid == message_model else None)
                # kept apart: an OpenRouter modelID such as x-ai/grok-4.7 names no provider
                per_model(mid, *step, provider=provider)
    elif harness == "claude-code":
        for e in _events(raw):
            if e.get("type") == "system" and e.get("subtype") == "init" and e.get("model"):
                u.setdefault("primary_model", e["model"])  # the session's model; helpers (Haiku) never start one
            if e.get("type") == "result":
                x = e.get("usage") or {}
                u["input"] += (x.get("input_tokens") or 0) + (x.get("cache_creation_input_tokens") or 0)
                u["cached"] += x.get("cache_read_input_tokens") or 0
                u["output"] += x.get("output_tokens") or 0
                u["cost_usd"] += claude_result_cost(e)
                reported = e.get("model_usage_since_last_result")
                if not isinstance(reported, dict):
                    reported = e.get("modelUsage") or {}
                for mid, m in reported.items():
                    if isinstance(m, dict):
                        per_model(mid, (m.get("inputTokens") or 0) + (m.get("cacheCreationInputTokens") or 0),
                                  m.get("cacheReadInputTokens") or 0, m.get("outputTokens") or 0, m.get("costUSD") or 0)
    u["cost_usd"] = round(u["cost_usd"], 4)
    if any(m["model"] for m in models.values()):  # at least one model id reported
        u["models"] = list(models.values())
    return u


def _secs(a, b):
    try:
        return max(int((dt.datetime.fromisoformat(b) - dt.datetime.fromisoformat(a)).total_seconds()), 0)
    except (TypeError, ValueError):
        return 0


def run_record(d, job, status, usage=True):
    """One entry for job.json `runs`: who ran, how long, what it used (usage=False: no stdout parsing)."""
    t1 = now().isoformat(timespec="seconds")
    h, model = job.get("harness"), job.get("model")
    return {"turn": job.get("turn"), "harness": h, "model": model, "provider": model_key(h, model)[1],
            "effort": job.get("effort"), "started": job.get("started"), "finished": t1,
            "seconds": _secs(job.get("started"), t1), "status": status,
            # kept per run: a fallback clears the route's attribution, the attempt it replaced keeps it (stats)
            **({"by_preference": True} if (job.get("route") or {}).get("by_preference") else {}),
            # the branch the attempt started on (start_job); None: detached HEAD; absent on older records
            **({"branch": job["turn_branch"] or None} if "turn_branch" in job else {}),
            **(run_usage(job.get("harness"), read(d / "stdout.log"), job.get("session")) if usage else {})}


def job_runs(d, job, status, usage=True):
    """Recorded runs; a running job adds its live run; jobs from before accounting get one partial entry."""
    runs = list(job.get("runs") or [])
    recorded = any(attempt_key(x) == attempt_key(job) for x in runs)
    if status == "running" and job.get("started") and not recorded:  # reap() saves the run before the status
        r = run_record(d, job, "running", usage)
        runs.append(r)
    elif not runs and job.get("started") and job.get("harness") not in (None, "auto"):
        r = run_record(d, job, status, usage)
        r.update(finished=job.get("finished") or r["finished"], partial=True,
                 seconds=_secs(job.get("started"), job.get("finished") or r["finished"]))
        runs.append(r)
    return runs


def branch_views(d, job, status):
    """A job per branch, from its attempts (job_runs, no stdout parsing): branches (first seen), latest (the last
    attempt's), on = {branch: [one view per turn, from that turn's runs there only]}. `last` marks the view holding
    the job's latest attempt (its result.md, status line, preference note); `first` is the summary of the result the
    view owns (the last attempt of its turn). A job that never started has no branches."""
    runs = job_runs(d, job, status, usage=False)
    brs, on = branches_of(runs, job), {}
    owner = {r.get("turn"): i for i, r in enumerate(runs)}
    for i, (r, b) in enumerate(zip(runs, brs, strict=True)):
        n = r.get("turn")
        v = next((x for x in on.setdefault(b, []) if x["n"] == n), None)
        if v is None:
            v = {"n": n, "seconds": 0, "tokens": 0, "cost": 0.0, "start": r.get("started"), "first": ""}
            on[b].append(v)
        v.update(harness=r.get("harness"), model=r.get("model"), effort=r.get("effort"), status=r.get("status"),
                 by_preference=bool(r.get("by_preference")), last=i == len(runs) - 1)
        v["seconds"] += r.get("seconds") or 0
        v["tokens"] += sum(r.get(k) or 0 for k in TOKENS)
        v["cost"] = round(v["cost"] + (r.get("cost_usd") or 0), 4)
        if owner[n] == i:
            v["first"] = summary_line(read(d / "result.md" if n == job.get("turn") else
                                           d / "history" / f"turn-{n}-result.md"))[:200]
    return {"branches": list(dict.fromkeys(brs)), "latest": brs[-1] if brs else None, "on": on}


def history_branch(name, runs, branches):
    """The branch of the attempt a history file belongs to: fallbackK-* to the K-th first-turn attempt, turn-N-* to
    the last attempt of turn N (it overwrites the turn's result); None when no such run is recorded."""
    m = re.match(r"(fallback|turn-)(\d+)-", name)
    if not m:
        return None
    k, fb = int(m.group(2)), m.group(1) == "fallback"
    idx = [i for i, r in enumerate(runs) if r.get("turn") == (1 if fb else k)]
    i = (idx[k - 1] if k <= len(idx) else None) if fb else (idx[-1] if idx else None)
    return None if i is None else branches[i]


def since_ok(job, days):
    if not days:
        return True
    try:
        return dt.datetime.fromisoformat(job.get("created")) >= now() - dt.timedelta(days=days)
    except (TypeError, ValueError):
        return False


def runs_on(d, job, status, branch=None):
    """job_runs limited to the runs that started on `branch` (branches_of; None: all)."""
    runs = job_runs(d, job, status)
    return runs if branch is None else [r for r, b in zip(runs, branches_of(runs, job), strict=True) if b == branch]


def on_branch(d, job, branch):
    """True if some attempt of the job ran on `branch` (None: any job, also one that never started)."""
    return branch is None or branch in branches_of(job_runs(d, job, read(d / "status").strip(), usage=False), job)


def project_jobs(project, days=None, branch=None):
    """[(dir, job)] of a project in id order: created in the last `days`, with an attempt on `branch`."""
    out = []
    for f in sorted((JOBS / project).glob("*/job.json")):
        job = load_job(f.parent)
        if job is not None and since_ok(job, days) and on_branch(f.parent, job, branch):
            out.append((f.parent, job))
    return out


def _load(project):
    jobs = {}
    for f in sorted((JOBS / project).glob("*/job.json")):
        try:
            jobs[f.parent.name] = json.loads(f.read_text())
        except ValueError:
            pass
    return jobs


def task_groups(project):
    """{task file: [(dir, job)]} for every task file of the project, with task_jobs' membership (a job naming two
    task files is in both); loaded once, before any period or branch filter."""
    jobs, pdir = _load(project), JOBS / project
    return {f.name: [(pdir / i, jobs[i]) for i in _members(project, jobs, None, f.name)]
            for f in sorted((LOGS / project / "tasks").glob("*.md")) if TASK_NAME.match(f.name)}


def task_jobs(project, root=None, task=None):
    """Jobs of one task: the root job (or every job naming the task file) and all their descendants."""
    jobs = _load(project)
    return [(JOBS / project / i, jobs[i]) for i in _members(project, jobs, root, task)]


def _members(project, jobs, root, task):
    tasks_dir = LOGS / project / "tasks"
    if root:
        seeds = {root} & set(jobs)
    else:
        seeds = {i for i, j in jobs.items()
                 if any(Path(x).parent == tasks_dir and Path(x).name == task for x in j.get("inputs") or [])}
    keep, grew = set(seeds), True
    while grew:
        grew = False
        for i, j in jobs.items():
            if i not in keep and j.get("parent") in keep:
                keep.add(i); grew = True
    return sorted(keep)


HARNESS_PROVIDER = {"codex": "openai", "agy": "google", "claude-code": "anthropic"}


def default_provider(harness):
    """Who serves a harness's models when the model id names no provider: the subscription's company, or
    opencode's default_provider from local.json."""
    if harness == "opencode":
        return OPENCODE.get("default_provider") or "opencode"
    return HARNESS_PROVIDER.get(harness, harness or "?")


def model_key(harness, model, provider=None):
    """(harness, provider, canonical model): the row a run's usage goes to. The same model through two harnesses
    stays two rows; effort variants and provider-prefixed ids of one model on one harness are one row."""
    m = (model or "").strip()
    provider = m.split("/", 1)[0] if "/" in m else provider or default_provider(harness)
    return (harness or "?", provider.lower(), canonical_model(m) or "?")


def model_label(key):
    h, p, m = key
    return f"{h}/{m}" if p == default_provider(h) else f"{h}/{p}/{m}"


def _split(total, weights):
    """Divide whole units by largest remainder, using equal shares when all weights are zero."""
    w = weights if sum(weights) > 0 else [1] * len(weights)
    raw = [total * x / sum(w) for x in w]
    out = [int(x) for x in raw]
    for i in sorted(range(len(w)), key=lambda i: out[i] - raw[i])[:int(total - sum(out))]:
        out[i] += 1
    return out


def run_parts(r, job=None):
    """One run's usage per model: [(model_key, part)], part = seconds, tokens, cost and the model ids as reported;
    the parts add up to the run exactly. The model is what the harness reported for the run (`models`, see
    run_usage); runs without it (codex, records from before per-model accounting, jobs from before accounting)
    count wholly to the run's routed model, else the job's.
    Time allocation: a run's seconds are one wall-clock span that the harness does not split, so a run that used
    several models gives each a share by its output tokens (generation dominates the time), by all its tokens when
    none were output, else equal shares — an estimate. Tokens and cost follow the reported numbers, scaled to the
    run's totals (the same numbers whenever the harness reports both)."""
    job = job or {}
    h, routed = r.get("harness") or job.get("harness"), r.get("model") or job.get("model")
    routed_key = model_key(h, routed, r.get("provider"))
    whole = {"seconds": r.get("seconds") or 0, **{k: r.get(k) or 0 for k in TOKENS}, "cost_usd": r.get("cost_usd") or 0.0}
    reported = [m for m in r.get("models") or [] if isinstance(m, dict)]
    if not reported:
        return [(routed_key, dict(whole, ids=[routed] if routed else []))]
    groups = {}  # reported ids of one model (effort variants, snapshots) are one part
    for m in reported:
        # a reported id is never split at "/" (OpenRouter's x-ai/grok-4.7 is a model, not provider x-ai): the provider
        # is the one reported with it (opencode records it, None when the event named none), else the route's
        mid = m.get("model")
        key = (routed_key[0], (m.get("provider") or routed_key[1]).lower(), canonical_model(mid) or "?") if mid \
            else routed_key
        mid = mid or routed
        g = groups.setdefault(key, {"ids": [], **{k: 0 for k in (*TOKENS, "cost_usd")}})
        g["ids"] += [mid] if mid and mid not in g["ids"] else []
        for k in (*TOKENS, "cost_usd"):
            g[k] += m.get(k) or 0
    gs = list(groups.values())
    w = lambda k: [g[k] for g in gs]
    tok = [sum(g[k] for k in TOKENS) for g in gs]
    pick = lambda *ws: next((x for x in ws if sum(x) > 0), ws[-1])
    shares = {"seconds": _split(whole["seconds"], pick(w("output"), tok)),
              **{k: _split(whole[k], pick(w(k), tok)) for k in TOKENS},
              "cost_usd": [units / 10000 for units in _split(round(whole["cost_usd"] * 10000), pick(w("cost_usd"), tok))]}
    return [(key, {"ids": g["ids"], **{k: v[i] for k, v in shares.items()}}) for i, (key, g) in enumerate(groups.items())]


def model_row(key):
    h, p, m = key
    return {"harness": h, "provider": p, "model": m, "label": model_label(key), "ids": [], "runs": 0, "seconds": 0,
            **{k: 0 for k in TOKENS}, "tokens": 0, "cost_usd": 0.0, "billed_usd": 0.0, "plan_usd": 0.0}


def add_part(row, part, runs=1):
    """Add one run's part (run_parts) or another row to a per-model row; the cost is billed or plan-covered by the
    row's harness, as in the totals."""
    row["runs"] += runs
    row["seconds"] += part.get("seconds") or 0
    for k in TOKENS:
        row[k] += part.get(k) or 0
    row["tokens"] += sum(part.get(k) or 0 for k in TOKENS)
    for k in ("cost_usd", "billed_usd" if row["harness"] in METERED else "plan_usd"):
        row[k] = round(row[k] + (part.get("cost_usd") or 0), 4)
    row["ids"] += [i for i in part.get("ids") or [] if i not in row["ids"]]
    return row


def by_model_order(rows):
    return sorted(rows, key=lambda m: (m["harness"], -m["cost_usd"], -m["seconds"], m["model"]))


def role_label(job):
    """The role a job reports under in usage and stats: role, or role.slot for any slot but main."""
    slot = (job.get("route") or {}).get("slot", "main")
    return job.get("role") + ("" if slot == "main" else f".{slot}")


def summarize(pairs, branch=None):
    """Resources of these jobs' runs; with `branch`, only of the runs that started on it (runs_on)."""
    by_h, by_m, by_role, t0, t1, n, split = {}, {}, {}, None, None, 0, False
    for d, job in pairs:
        status = read(d / "status").strip()
        for r in runs_on(d, job, status, branch):
            n += 1
            h = r.get("harness") or job.get("harness") or "?"
            a = by_h.setdefault(h, {"provider": PROVIDERS.get(h, h), "runs": 0, "seconds": 0,
                                    **{k: 0 for k in TOKENS}, "cost_usd": 0.0, "partial": False})
            a["runs"] += 1; a["seconds"] += r.get("seconds") or 0
            for k in TOKENS:
                a[k] += r.get(k) or 0
            a["cost_usd"] = round(a["cost_usd"] + (r.get("cost_usd") or 0), 4)
            a["partial"] |= bool(r.get("partial"))
            parts = run_parts(r, job)
            split |= len(parts) > 1
            for key, p in parts:  # the same attribution as agent stats: per model, then per role and model
                add_part(by_m.setdefault(key, model_row(key)), p)
                rk = (role_label(job), model_label(key))  # the same role.slot label as agent stats
                b = by_role.setdefault(rk, {"role": rk[0], "model": rk[1], "runs": 0, "seconds": 0,
                                            "tokens": 0, "billed_usd": 0.0, "plan_usd": 0.0, "running": False})
                b["runs"] += 1; b["seconds"] += p["seconds"]
                b["tokens"] += sum(p[k] for k in TOKENS)
                cost = "billed_usd" if key[0] in METERED else "plan_usd"  # as add_part splits it per model
                b[cost] = round(b[cost] + (p.get("cost_usd") or 0), 4)
                b["running"] |= r.get("status") == "running"
            if r.get("started"):
                t0 = min(t0 or r["started"], r["started"])
            if r.get("finished"):
                t1 = max(t1 or r["finished"], r["finished"])
    tot = {"agent_seconds": sum(a["seconds"] for a in by_h.values()),
           **{k: sum(a[k] for a in by_h.values()) for k in TOKENS},
           "billed_usd": round(sum(a["cost_usd"] for h, a in by_h.items() if h in METERED), 4),
           "plan_usd": round(sum(a["cost_usd"] for h, a in by_h.items() if h not in METERED), 4),
           "running": any(b["running"] for b in by_role.values())}
    tot["tokens"] = sum(tot[k] for k in TOKENS)
    return {"runs": n, "wall_seconds": _secs(t0, t1) if t0 and t1 else 0, "started": t0, "finished": t1,
            "totals": tot,
            "by_provider": list(by_h.values()) and [dict(harness=h, **v) for h, v in by_h.items()],
            "by_model": by_model_order(by_m.values()), "time_split": split,
            "by_role": sorted(by_role.values(), key=lambda x: -x["seconds"])}


def fmt_tokens(n):
    return f"{n / 1e6:.2f}M" if n >= 1e6 else f"{n / 1e3:.0f}K" if n >= 1e3 else str(n)


def fmt_usd(x, plan=False):
    """A cost at the 4 decimals it is accounted in (run_usage, run_parts): rows then add up to their totals as
    shown, and the CLI and the web UI (toFixed(4)) print the same digits."""
    return f"{'≈' if plan else ''}${x:.4f}"


TIME_SPLIT_NOTE = "agent time of a run that used several models is split by their output tokens (an estimate)"


def model_table(rows):
    """Markdown table of per-model rows (summarize's by_model, stats' per_model); ids as the harness named them."""
    out = ["| Harness | Provider | Model | Runs | Agent time | Tokens | Billed | Plan-covered |",
           "|---|---|---|---|---|---|---|---|"]
    for m in rows:
        other = [i for i in m["ids"] if i != m["model"]]
        out.append(f"| {m['harness']} | {m['provider']} | {m['model']}{' (' + ', '.join(other) + ')' if other else ''} "
                   f"| {m['runs']} | {fmt_secs(m['seconds'])} | {fmt_tokens(m['tokens'])} "
                   f"| {fmt_usd(m['billed_usd']) if m['billed_usd'] else '—'} "
                   f"| {fmt_usd(m['plan_usd'], plan=True) if m['plan_usd'] else '—'} |")
    return out


def usage_text(s):
    if not s["runs"]:
        return "no runs yet"
    t = s["totals"]
    out = [f"Wall time {fmt_secs(s['wall_seconds'])} ({s['started']} → {s['finished']}), {s['runs']} run(s)",
           f"Total: agent time {fmt_secs(t['agent_seconds'])}, tokens {fmt_tokens(t['tokens'])} "
           f"(input {fmt_tokens(t['input'])}, cached {fmt_tokens(t['cached'])}, output {fmt_tokens(t['output'])}), "
           f"billed {fmt_usd(t['billed_usd'])}" + (f", plan-covered {fmt_usd(t['plan_usd'], plan=True)}"
                                                    if t["plan_usd"] else ""), "",
           "| Provider | Runs | Agent time | Input | Cached | Output | Cost |", "|---|---|---|---|---|---|---|"]
    for p in s["by_provider"]:
        cost = fmt_usd(p['cost_usd']) + (" (billed)" if p["harness"] in METERED else " (plan)" if p["cost_usd"] else "")
        out.append(f"| {p['harness']} — {p['provider']} | {p['runs']} | {fmt_secs(p['seconds'])} | {fmt_tokens(p['input'])} "
                   f"| {fmt_tokens(p['cached'])} | {fmt_tokens(p['output'])} | {cost if p['cost_usd'] else '—'}"
                   f"{' *' if p['partial'] else ''} |")
    out += ["", *model_table(s["by_model"])]
    out += ["", "| Role | Harness/model | Runs | Time | Tokens |", "|---|---|---|---|---|"]
    for r in s["by_role"]:
        out.append(f"| {r['role']} | {r['model']} | {r['runs']}{' (running)' if r['running'] else ''} "
                   f"| {fmt_secs(r['seconds'])} | {fmt_tokens(r['tokens'])} |")
    if any(p["partial"] for p in s["by_provider"]):
        out.append("\n* includes jobs from before accounting: only their last turn is counted")
    if s.get("time_split"):
        out.append(f"\nPer model: {TIME_SPLIT_NOTE}.")
    return "\n".join(out)
