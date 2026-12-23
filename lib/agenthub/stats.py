"""Role statistics: what each role/model found and how much of it held up, success rates, rework, cost per result."""
import json
import re

from .config import *  # noqa: F401,F403
from .harness import *  # noqa: F401,F403
from .jobs import *  # noqa: F401,F403
from .projects import *  # noqa: F401,F403
from .prompts import *  # noqa: F401,F403
from .routing import *  # noqa: F401,F403
from .usage import *  # noqa: F401,F403
from .util import *  # noqa: F401,F403

ITEM = re.compile(r"^\s*(?:[-*]|\d+\.)?\s*\**\[(F|C)(\d+)\]\**\s*\**(blocker|major|minor|nit)\b", re.I | re.M)
SEVERITIES = ("blocker", "major", "minor", "nit")
VALID = {"fixed", "accepted", "deferred"}


def raised(text):
    """Numbered findings [F1] / corrections [C1] in a result: {ref_suffix: severity}."""
    return {f"{m.group(1).upper()}{m.group(2)}": m.group(3).lower() for m in ITEM.finditer(text or "")}


def turn_results(d):
    """history/turn-N-result.md in turn order (turn-10 after turn-9, not after turn-1)."""
    hist = d / "history"
    files = hist.glob("turn-*-result.md") if hist.exists() else []
    return sorted(files, key=lambda f: int(re.search(r"turn-(\d+)-", f.name).group(1)))


def job_items(d):
    """Items raised by a job over all its turns (a later turn may re-raise the same number: last one wins)."""
    out = {}
    for f in turn_results(d):
        out.update(raised(read(f)))
    out.update(raised(read(d / "result.md")))
    return out


ITEM_LINE = re.compile(r"^\s*(?:[-*]|\d+\.)?\s*\**\[(F|C)(\d+)\]\**\s*\**(blocker|major|minor|nit)\b\**[\s:—–-]*(.*)$",
                       re.I | re.M)
ITEM_ROLES = ("reviewer", "architect", "implementer", "researcher")


def items_with_text(d):
    out = {}
    for f in [*turn_results(d), d / "result.md"]:
        for m in ITEM_LINE.finditer(read(f)):
            out[f"{m.group(1).upper()}{m.group(2)}"] = (m.group(3).lower(), m.group(4).strip()[:400])
    return out


SHA = re.compile(r"[0-9a-f]{7,40}")
FIXED_IN = re.compile(r"fixed in ((?:`?\b[0-9a-f]{7,40}\b`?(?:\s*,\s*|\s+and\s+)?)+)", re.I)


def commit_list(repo, revs):
    """[{sha, subject}] for commits or a range; unknown ones are left out."""
    if not repo or not revs:
        return []
    r = git(repo, "log", "--no-walk=unsorted" if ".." not in revs[0] else "--reverse", "--format=%h %s", *revs)
    if r.returncode != 0:
        return []
    return [{"sha": l.split(" ", 1)[0], "subject": l.split(" ", 1)[1] if " " in l else ""}
            for l in r.stdout.splitlines() if l.strip()][:20]


def fix_commits(project, repo, o, text):
    """Commits that fixed a finding: named in the ledger ("commits") or in the finding (`fixed in <sha>`) — exact;
    else every commit of the job that fixed it ("by") — the fixer's work, not tied to this one finding."""
    # only hex ids reach git: the ledger is written by agents
    named = [c for c in (o.get("commits") or []) if isinstance(c, str) and SHA.fullmatch(c)] or [s for m in FIXED_IN.findall(text or "") for s in SHA.findall(m)]
    if named:
        return commit_list(repo, named), True
    by = o.get("by") if isinstance(o.get("by"), str) and "/" not in o.get("by") else None
    try:
        fixer = json.loads(read(JOBS / project / by / "job.json", "{}")) if by else {}
    except ValueError:
        fixer = {}
    base, tip = fixer.get("head_first") or fixer.get("head_before"), fixer.get("head_after")
    if base and tip and base != tip and SHA.fullmatch(base) and SHA.fullmatch(tip):
        return commit_list(repo, [f"{base}..{tip}"]), False
    return [], False


def item_owners(d, job, runs):
    """{ref: index in runs or None}: the last attempt of the turn whose result raised the item last (job_items'
    last-wins order: history turn results, then result.md for the current turn)."""
    turn_of = {}
    for f in turn_results(d):
        turn_of.update(dict.fromkeys(raised(read(f)), int(re.search(r"turn-(\d+)-", f.name).group(1))))
    turn_of.update(dict.fromkeys(raised(read(d / "result.md")), job.get("turn")))
    last = {r.get("turn"): i for i, r in enumerate(runs)}
    return {ref: last.get(n) for ref, n in turn_of.items()}


def task_findings(project, pairs, branch=None):
    """Every numbered finding / correction of a task's jobs with its outcome from outcomes.jsonl; the model is the
    owning run's (item_owners); with `branch`, only items whose owner ran on it."""
    led, out = outcomes(project), []
    repo = (load_project(project) or {}).get("repo")
    for d, j in pairs:
        if j.get("role") not in ITEM_ROLES:
            continue
        runs = job_runs(d, j, read(d / "status").strip(), usage=False)
        brs, owners = branches_of(runs, j), item_owners(d, j, runs)
        for ref, (sev, text) in items_with_text(d).items():
            i = owners.get(ref)
            if branch is not None and (i is None or brs[i] != branch):
                continue
            r = runs[i] if i is not None else j
            o = led.get(f"{j['id']}#{ref}") or {}
            commits, exact = fix_commits(project, repo, o, text) if o.get("outcome") == "fixed" or FIXED_IN.search(text) \
                else ([], False)
            out.append({"commits": commits, "commits_exact": exact,"ref": ref, "job": j["id"], "role": j.get("role"), "slot": (j.get("route") or {}).get("slot", "main"),
                        "model": f"{r.get('harness') or j.get('harness')}/{r.get('model') or j.get('model')}", "severity": sev, "text": text,
                        "outcome": o.get("outcome"), "note": o.get("note"), "by": o.get("by"), "same_as": o.get("same_as")})
    return out


def outcomes(project):
    led = {}
    for f in (JOBS / project).glob("*/outcomes.jsonl"):
        for l in read(f).splitlines():
            try:
                o = json.loads(l)
            except ValueError:
                continue
            if isinstance(o, dict) and o.get("ref"):
                led[o["ref"]] = o
    return led


def new_row(rows, role, key):
    """One row per role and model (usage.model_key): job counters, plus runs, time, tokens and cost accounted the
    way agent usage does (add_part)."""
    return rows.setdefault((role, key), {
        **model_row(key), "role": role, "model": model_label(key), "key": list(key),
        "jobs": 0, "done": 0, "blocked": 0, "failed": 0, "running": 0, "turns": 0, "fallbacks": 0, "by_preference": 0,
        "raised": {s: 0 for s in SEVERITIES}, "valid": 0, "rejected": 0, "deferred": 0, "unresolved": 0,
        "confirmed": 0, "against": {s: 0 for s in SEVERITIES}, "against_valid": 0})


def job_model_key(job):
    """Key of the current job route, using its recorded provider when the run has finished."""
    h, model = job.get("harness"), job.get("model")
    started = job.get("started")
    for r in reversed(job.get("runs") or []):
        if started and r.get("started") == started and r.get("turn") == job.get("turn") \
                and (r.get("harness"), r.get("model")) == (h, model):
            return model_key(h, model, r.get("provider"))
    return model_key(h, model)


def per_model(rows):
    """Role rows summed per model (harness, provider, model): agent stats' per-model table."""
    out = {}
    for r in rows:
        if r["runs"]:
            add_part(out.setdefault(tuple(r["key"]), model_row(tuple(r["key"]))), r, runs=r["runs"])
    return by_model_order(out.values())


def collect(projects, days=None, branch=None):
    """Role rows over the projects' jobs (project_jobs: period, branch). With a branch, runs and findings count only
    where they ran (runs_on, item_owners); job counters (jobs, done, turns, fallbacks) stay whole-job."""
    rows = {}
    for project in projects:
        led = outcomes(project)
        jobs = {d.name: (d, j) for d, j in project_jobs(project, days, branch)}
        for jid, (d, j) in jobs.items():
            status = read(d / "status").strip()
            role = role_label(j)
            job_key = job_model_key(j)
            row = new_row(rows, role, job_key)
            row["jobs"] += 1
            key = {"done": "done", "blocked": "blocked", "running": "running", "queued": "running",
                   "interrupted": "running"}.get(status, "failed")
            row[key] += 1
            row["turns"] += j.get("turn") or 0
            row["fallbacks"] += len((j.get("route") or {}).get("fallbacks") or [])
            # the task's family preference changed the candidate the scheduler would have started: once per model
            # the job was routed to (each fallback attempt is its own pick; later turns of one attempt are not)
            picked = {job_key} if (j.get("route") or {}).get("by_preference") else set()
            runs = job_runs(d, j, status)
            brs = branches_of(runs, j)
            owners = item_owners(d, j, runs)
            for r, b in zip(runs, brs, strict=True):  # each run on the model(s) it ran on (fallbacks ran elsewhere), as in usage
                if branch is not None and b != branch:
                    continue
                if r.get("by_preference") and r.get("harness"):
                    picked.add(model_key(r["harness"], r.get("model") or j.get("model"), r.get("provider")))  # the routed model
                for mk, p in run_parts(r, j):
                    add_part(new_row(rows, role, mk), p)
            for mk in picked:
                new_row(rows, role, mk)["by_preference"] += 1
            items = job_items(d) if j.get("role") in ("reviewer", "architect", "implementer", "researcher") else {}
            target = None
            if j.get("role") == "reviewer" and j.get("branch"):  # findings count against the branch's main implementer
                target = next(((o["role"], job_model_key(o)) for _, (od, o) in sorted(jobs.items(), reverse=True)
                               if o.get("role") in ("implementer", "researcher") and o.get("branch") == j["branch"]
                               and (o.get("route") or {}).get("slot", "main") == "main"
                               and (o.get("created") or "") <= (j.get("created") or "")), None)
            for suffix, sev in items.items():
                i = owners.get(suffix)  # the run that raised it last: its row, and with a branch only if it ran there
                if branch is not None and (i is None or brs[i] != branch):
                    continue
                r = runs[i] if i is not None else None
                row = new_row(rows, role, model_key(r.get("harness") or j.get("harness"), r.get("model") or j.get("model"),
                                                    r.get("provider")) if r else job_key)
                row["raised"][sev] += 1
                o = led.get(f"{jid}#{suffix}") or {}
                out = o.get("outcome")
                if out in VALID:
                    row["valid"] += 1
                    row["deferred"] += out == "deferred"
                elif out == "rejected":
                    row["rejected"] += 1
                elif out == "duplicate":
                    row["valid"] += 1  # the same problem as another valid finding: it holds up, and confirms it
                    row["confirmed"] += 1
                else:
                    row["unresolved"] += 1
                if o.get("same_as") and out != "duplicate":
                    row["confirmed"] += 1
                if target and out not in ("rejected", "duplicate"):  # the same problem counts once
                    t = rows.get(target)
                    if t is not None:
                        t["against"][sev] += 1
                        t["against_valid"] += out in VALID
    return sorted(rows.values(), key=lambda r: (r["role"], -r["jobs"]))


def pct(a, b):
    return f"{100 * a / b:.0f}%" if b else "—"


def findings_table(rows):
    """The findings section of agent stats (lines; empty when no row raised anything): also the project overview's."""
    finders = [r for r in rows if sum(r["raised"].values())]
    if not finders:
        return []
    out = ["## Findings and corrections (reviewers, helpers)",
           "Precision = held up / (held up + rejected); unresolved = no outcome recorded by the orchestrator.", "",
           "| Role | Harness/model | Raised B/M/m/n | Held up | Rejected | Precision | Confirmed by another | Unresolved | Tokens per held-up |",
           "|---|---|---|---|---|---|---|---|---|"]
    for r in finders:
        rs = r["raised"]
        out.append(f"| {r['role']} | {r['model']} | {rs['blocker']}/{rs['major']}/{rs['minor']}/{rs['nit']} | {r['valid']} "
                   f"| {r['rejected']} | {pct(r['valid'], r['valid'] + r['rejected'])} | {r['confirmed']} | {r['unresolved']} "
                   f"| {fmt_tokens(r['tokens'] // r['valid']) if r['valid'] else '—'} |")
    return out


def stats_text(rows, title, models=True):
    """models: include the per-model table (the web UI shows it as its own collapsible table)."""
    if not rows:
        return "no jobs"
    out = [f"# Role statistics — {title}", "",
           "## Reliability and cost", "By preference counts jobs whose family preference changed which candidate "
           "started under the same routing rules and runner availability.", "",
           "| Role | Harness/model | Jobs | Done | Blocked | Failed | Fallbacks | By preference | Avg turns | Agent time | Tokens | Cost |",
           "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        fin = r["jobs"] - r["running"]
        out.append(f"| {r['role']} | {r['model']} | {r['jobs']} | {pct(r['done'], fin)} | {pct(r['blocked'], fin)} "
                   f"| {pct(r['failed'], fin)} | {r['fallbacks']} | {r['by_preference'] or '—'} "
                   f"| {'%.1f' % (r['turns'] / r['jobs']) if r['jobs'] else '—'} | {fmt_secs(r['seconds'])} "
                   f"| {fmt_tokens(r['tokens'])} | {fmt_usd(r['cost_usd']) if r['cost_usd'] else '—'} |")
    if models:
        out += ["", "## Per model (all roles)", f"Accounted as in `agent usage`; {TIME_SPLIT_NOTE}.", "",
                *model_table(per_model(rows))]
    found = findings_table(rows)
    if found:
        out += ["", *found]
    impl = [r for r in rows if r["role"] == "implementer" and r["jobs"]]
    if impl:
        out += ["", "## Implementers: problems reviewers found in their work",
                "| Harness/model | Jobs | Found B/M/m/n | Held up | Avg turns (rework) |", "|---|---|---|---|---|"]
        for r in impl:
            a = r["against"]
            out.append(f"| {r['model']} | {r['jobs']} | {a['blocker']}/{a['major']}/{a['minor']}/{a['nit']} | {r['against_valid']} "
                       f"| {r['turns'] / r['jobs']:.1f} |")
    return "\n".join(out)
