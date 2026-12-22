"""Resource accounting: tokens and cost per harness run, time per role and model, totals per task."""
import datetime as dt
import json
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


def run_usage(harness, raw):
    """Tokens of one harness run from its stdout. input = not cached, cached = cache reads, output incl. reasoning.
    cost_usd: what the harness reports (opencode: billed credits; claude-code: notional, the plan pays)."""
    u = {"input": 0, "cached": 0, "output": 0, "cost_usd": 0.0}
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
        final = None
        for e in _events(raw):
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
    elif harness == "opencode":
        for e in _events(raw):
            p = e.get("part") or {}
            if p.get("type") == "step-finish":
                t = p.get("tokens") or {}
                u["input"] += t.get("input") or 0
                u["cached"] += (t.get("cache") or {}).get("read") or 0
                u["output"] += (t.get("output") or 0) + (t.get("reasoning") or 0)
                u["cost_usd"] += p.get("cost") or 0
    elif harness == "claude-code":
        for e in _events(raw):
            if e.get("type") == "result":
                x = e.get("usage") or {}
                u["input"] += (x.get("input_tokens") or 0) + (x.get("cache_creation_input_tokens") or 0)
                u["cached"] += x.get("cache_read_input_tokens") or 0
                u["output"] += x.get("output_tokens") or 0
                u["cost_usd"] += e.get("total_cost_usd") or 0
    u["cost_usd"] = round(u["cost_usd"], 4)
    return u


def _secs(a, b):
    try:
        return max(int((dt.datetime.fromisoformat(b) - dt.datetime.fromisoformat(a)).total_seconds()), 0)
    except (TypeError, ValueError):
        return 0


def run_record(d, job, status):
    """One entry for job.json `runs`: who ran, how long, what it used."""
    t1 = now().isoformat(timespec="seconds")
    return {"turn": job.get("turn"), "harness": job.get("harness"), "model": job.get("model"),
            "effort": job.get("effort"), "started": job.get("started"), "finished": t1,
            "seconds": _secs(job.get("started"), t1), "status": status,
            # kept per run: a fallback clears the route's attribution, the attempt it replaced keeps it (stats)
            **({"by_preference": True} if (job.get("route") or {}).get("by_preference") else {}),
            **run_usage(job.get("harness"), read(d / "stdout.log"))}


def job_runs(d, job, status):
    """Recorded runs; a running job adds its live run; jobs from before accounting get one partial entry."""
    runs = list(job.get("runs") or [])
    recorded = any(x.get("turn") == job.get("turn") and x.get("started") == job.get("started") for x in runs)
    if status == "running" and job.get("started") and not recorded:  # reap() saves the run before the status
        r = run_record(d, job, "running")
        runs.append(r)
    elif not runs and job.get("started") and job.get("harness") not in (None, "auto"):
        r = run_record(d, job, status)
        r.update(finished=job.get("finished") or r["finished"], partial=True,
                 seconds=_secs(job.get("started"), job.get("finished") or r["finished"]))
        runs.append(r)
    return runs


def task_jobs(project, root=None, task=None):
    """Jobs of one task: the root job (or every job naming the task file) and all their descendants."""
    pdir = JOBS / project
    jobs = {}
    for f in sorted(pdir.glob("*/job.json")):
        try:
            jobs[f.parent.name] = json.loads(f.read_text())
        except ValueError:
            pass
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
    return [(pdir / i, jobs[i]) for i in sorted(keep)]


def summarize(pairs):
    by_h, by_role, t0, t1, n = {}, {}, None, None, 0
    for d, job in pairs:
        status = read(d / "status").strip()
        for r in job_runs(d, job, status):
            n += 1
            h = r.get("harness") or "?"
            a = by_h.setdefault(h, {"provider": PROVIDERS.get(h, h), "runs": 0, "seconds": 0,
                                    **{k: 0 for k in TOKENS}, "cost_usd": 0.0, "partial": False})
            a["runs"] += 1; a["seconds"] += r.get("seconds") or 0
            for k in TOKENS:
                a[k] += r.get(k) or 0
            a["cost_usd"] = round(a["cost_usd"] + (r.get("cost_usd") or 0), 4)
            a["partial"] |= bool(r.get("partial"))
            key = (job.get("role"), f"{h}/{r.get('model')}")
            b = by_role.setdefault(key, {"role": key[0], "model": key[1], "runs": 0, "seconds": 0,
                                         "tokens": 0, "running": False})
            b["runs"] += 1; b["seconds"] += r.get("seconds") or 0
            b["tokens"] += sum(r.get(k) or 0 for k in TOKENS)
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
            "by_role": sorted(by_role.values(), key=lambda x: -x["seconds"])}


def fmt_tokens(n):
    return f"{n / 1e6:.2f}M" if n >= 1e6 else f"{n / 1e3:.0f}K" if n >= 1e3 else str(n)


def usage_text(s):
    if not s["runs"]:
        return "no runs yet"
    t = s["totals"]
    out = [f"Wall time {fmt_secs(s['wall_seconds'])} ({s['started']} → {s['finished']}), {s['runs']} run(s)",
           f"Total: agent time {fmt_secs(t['agent_seconds'])}, tokens {fmt_tokens(t['tokens'])} "
           f"(input {fmt_tokens(t['input'])}, cached {fmt_tokens(t['cached'])}, output {fmt_tokens(t['output'])}), "
           f"billed ${t['billed_usd']:.2f}" + (f", plan-covered ≈ ${t['plan_usd']:.2f}" if t["plan_usd"] else ""), "",
           "| Provider | Runs | Agent time | Input | Cached | Output | Cost |", "|---|---|---|---|---|---|---|"]
    for p in s["by_provider"]:
        cost = f"${p['cost_usd']:.2f}" + (" (billed)" if p["harness"] in METERED else " (plan)" if p["cost_usd"] else "")
        out.append(f"| {p['harness']} — {p['provider']} | {p['runs']} | {fmt_secs(p['seconds'])} | {fmt_tokens(p['input'])} "
                   f"| {fmt_tokens(p['cached'])} | {fmt_tokens(p['output'])} | {cost if p['cost_usd'] else '—'}"
                   f"{' *' if p['partial'] else ''} |")
    out += ["", "| Role | Harness/model | Runs | Time | Tokens |", "|---|---|---|---|---|"]
    for r in s["by_role"]:
        out.append(f"| {r['role']} | {r['model']} | {r['runs']}{' (running)' if r['running'] else ''} "
                   f"| {fmt_secs(r['seconds'])} | {fmt_tokens(r['tokens'])} |")
    if any(p["partial"] for p in s["by_provider"]):
        out.append("\n* includes jobs from before accounting: only their last turn is counted")
    return "\n".join(out)
