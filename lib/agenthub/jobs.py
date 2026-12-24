"""Job files: summaries, logs written when a job finishes, server pid."""
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import stat
from pathlib import Path

from .config import *  # noqa: F401,F403
from .projects import *  # noqa: F401,F403
from .routing import *  # noqa: F401,F403
from .util import *  # noqa: F401,F403


def find_job(job_id):
    for d in JOBS.glob(f"*/{job_id}"):
        return d
    return None


NO_BRANCH = "(no branch)"  # a job with no branch recorded or found; the space makes it an impossible git ref


def job_task_files(project, job, name=None):
    """Names of the task files a job belongs to (agent usage's membership), in input order: for orchestrators and
    reporters its inputs that pass project_task_file, for other roles (legacy) its inputs in the tasks folder and its
    valid bare `tasks/<name>` inputs (a job.json edit survives turns). With name, only inputs of that file name are
    looked at, so the other jobs of a task scan cost no file system call."""
    tasks_dir, strict, out = LOGS / project / "tasks", job.get("role") in ("orchestrator", "reporter"), []
    for i in job.get("inputs") if isinstance(job.get("inputs"), list) else []:
        if not isinstance(i, str) or name is not None and Path(i).name != name:
            continue
        if not strict and Path(i).parent == tasks_dir:
            out.append(Path(i).name)
        elif (strict or i.startswith("tasks/")) and (f := project_task_file(project, i)):
            out.append(Path(f).name)
    return list(dict.fromkeys(out))


def project_task_file(project, p):
    """str(LOGS/<project>/tasks/<name>) when p names a task file of this project, else None: `tasks/<name>`, or an
    absolute or ~ path without `..` that really is <real tasks folder>/<name>; a regular file, not a symlink. The
    project's folder and its tasks folder must not lead elsewhere (a link below the logs root; a linked hub is fine)."""
    tasks = LOGS / project / "tasks"
    if not isinstance(p, str):
        return None
    try:  # job.json is editable: a NUL byte or an odd path is no task file, never an error
        if p.startswith("tasks/") and p.count("/") == 1:
            name, source, real = p[6:], None, None
        elif p.startswith(("/", "~/")) and ".." not in Path(p).parts:
            source = Path(p).expanduser()
            name, real = source.name, os.path.realpath(source)
        else:
            return None
        base = os.path.realpath(tasks)
        if base != os.path.join(os.path.realpath(LOGS), project, "tasks") or \
                real not in (None, os.path.join(base, name)):
            return None
        if source is not None and source.is_symlink():
            return None
        ok = TASK_NAME.fullmatch(name) and stat.S_ISREG(os.lstat(tasks / name).st_mode)
    except (OSError, ValueError):
        return None
    return str(tasks / name) if ok else None


def project_job_tasks(project, job):
    """Validated task paths in the job's input order."""
    inputs = job.get("inputs")
    return [f for p in inputs if (f := project_task_file(project, p))] if isinstance(inputs, list) else []


def task_refs(text):
    """Whole tokens of a text that may name a task file (tasks/…, /… or ~/… ending in .md), with quotes, backticks,
    brackets and trailing sentence punctuation trimmed."""
    out = []
    for tok in (text or "").split():
        prev = None
        while prev != tok:
            prev, tok = tok, tok.strip("\"'`()[]{}<>").rstrip(".,;:!?")
        if tok.startswith(("tasks/", "/", "~/")) and tok.endswith(".md"):
            out.append(tok)
    return out


def task_branch(project, job):
    """Legacy: the **Branch:** `x` line of the job's own task file (not the brief template's `<branch>`)."""
    f = next(iter(job_task_files(project, job)), None)
    m = f and re.search(r"^[*_\s-]*Branch[*_]*:[*_]*\s*`([^`\n]+)`", read(LOGS / project / "tasks" / f), re.M)
    return m.group(1) if m and m.group(1) != "<branch>" else None


def worktree_branch(project, job):
    """Legacy: the recorded --branch whose worktree folder (workdir_for: slug, or slug-sha1[:8]) is the job's saved
    workdir; None when none or several match."""
    wd = Path(job.get("workdir") or "")
    if not job.get("workdir") or wd.parent != WORKTREES / project:
        return None
    names = {b for f in (JOBS / project).glob("*/job.json") for b in [(load_job(f.parent) or {}).get("branch")]
             if isinstance(b, str) and b}
    hits = [b for b in names if wd.name in (slug(b), f"{slug(b)}-{hashlib.sha1(b.encode()).hexdigest()[:8]}")]
    return hits[0] if len(hits) == 1 else None


def has_started(job):
    """Recognize older jobs that have a turn or checkout record, and requeued jobs with recorded runs."""
    return bool(job.get("started") or job.get("runs") or job.get("turn") or "checkout_branch" in job)


def job_branch(project, job):
    """The one branch a job counts on, all its turns and attempts: --branch, else the checkout recorded at its first
    start (None there: detached HEAD, unknown); older jobs without that record: the worktree, the task file's branch
    line, else NO_BRANCH. None for a job that never started. No git calls: today's checkout says nothing of old jobs."""
    if not has_started(job):
        return None
    if job.get("branch"):
        return job["branch"]
    if "checkout_branch" in job:
        return job["checkout_branch"] or NO_BRANCH
    return worktree_branch(project, job) or task_branch(project, job) or NO_BRANCH


def on_branch(d, job, branch):
    """True if the job counts on `branch` (job_branch), the whole job; branch None: every job."""
    return branch is None or job_branch(d.parent.name, job) == branch


def job_summary(d, job=None):
    if job is None:
        job = json.loads(read(d / "job.json", "{}"))
    status = read(d / "status").strip()
    t0, t1 = job.get("started") or job.get("created"), job.get("finished")
    secs = None
    try:
        if t0:
            if status not in FINAL:
                end = now()
            elif t1:
                end = dt.datetime.fromisoformat(t1)
            else:  # jobs from before timestamps were recorded
                end = dt.datetime.fromtimestamp((d / "status").stat().st_mtime)
            secs = int((end - dt.datetime.fromisoformat(t0)).total_seconds())
    except ValueError:
        pass
    res = read(d / "result.md")
    first = summary_line(res)
    st_line = next((l.strip() for l in reversed(res.splitlines()) if l.strip().upper().startswith("STATUS:")), "")
    task_files = job_task_files(d.parent.name, job)
    return {"output_mode": output_mode(job), "task_file": next(iter(task_files), None),
            "task_files": [t for t in task_files if TASK_NAME.match(t)], "id": d.name, "project": d.parent.name, "role": job.get("role"), "harness": job.get("harness"),
            "model": job.get("model"), "effort": job.get("effort"), "status": status, "turn": job.get("turn", 0),
            "parent": job.get("parent"), "branch": job.get("branch") or job.get("checkout_branch"), "track": job.get("track"), "pipeline": job.get("pipeline"), "slot": (job.get("route") or {}).get("slot"),
            "tokens": sum(sum(r.get(k) or 0 for k in ("input", "cached", "output")) for r in job.get("runs") or []), "task": (job.get("task") or "")[:300],
            "created": job.get("created"), "started": job.get("started"), "seconds": secs,
            "cost": shown_cost(d, job, status), "first": first[:200],
            "status_line": st_line[:300], "not_started": bool(job.get("not_started")),
            "families": families_text(job.get("families")) or None,
            "by_preference": bool((job.get("route") or {}).get("by_preference")),
            "preference_note": (job.get("route") or {}).get("preference_note"),
            "turns": job_turns(d, job, status)}


def shown_cost(d, job, status):
    """The cost the UI and `agent wait` show: the sum of the job's recorded runs, so a result collected twice (a
    restart during a report build) or a continued job cannot count twice; a run counts once reap/finish_build
    records it. Jobs from before runs kept their cost show the `cost` file once final; a first run in progress
    shows nothing rather than a file that may be inflated. Accounting (`agent usage`, stats) is separate."""
    runs = job.get("runs") or []
    if runs and all("cost_usd" in r for r in runs):
        total = sum(r["cost_usd"] or 0 for r in runs)
        return f"{total:.4f}" if total else None
    try:
        return f"{float(read(d / 'cost')):.4f}" if status in FINAL and read(d / "cost").strip() else None
    except ValueError:
        return None


def job_turns(d, job, status):
    """Turns of a job continued with `agent reply` (same agent session): when each ran and how it ended.
    Times come from history/turn-N-request.md (written when turn N starts) and turn-N-result.md (when it ends)."""
    n = job.get("turn") or 0
    if n <= 1:
        return []
    hist, out = d / "history", []
    modern = bool(job.get("runs")) and all("cost_usd" in r for r in job["runs"])
    stamp = lambda f: dt.datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="seconds")
    for k in range(1, n + 1):
        req, res = hist / f"turn-{k}-request.md", hist / f"turn-{k}-result.md"
        start = job.get("created") if k == 1 else (stamp(req) if req.exists() else None)
        last = k == n
        if res.exists():
            end, text = stamp(res), read(res)
        else:
            end, text = (job.get("finished") if last and status in FINAL else None), (read(d / "result.md") if last else "")
        if last:
            st = status
        else:
            line = next((l.strip() for l in reversed(text.splitlines()) if l.strip().upper().startswith("STATUS:")), "")
            st = "blocked" if "blocked" in line.lower() else "done"
        secs = None
        try:
            if start:
                stop = dt.datetime.fromisoformat(end) if end else (now() if last and status not in FINAL else None)
                secs = int((stop - dt.datetime.fromisoformat(start)).total_seconds()) if stop else None
        except ValueError:
            pass
        runs = [r for r in job.get("runs") or [] if r.get("turn") == k]  # none yet while the turn runs
        tokens = sum(sum(r.get(x) or 0 for x in ("input", "cached", "output")) for r in runs) if runs else None
        if modern:
            cost = f"{c:.4f}" if (c := sum(r["cost_usd"] or 0 for r in runs)) else None
        else:  # older jobs: the whole job's cost once, on its last turn
            cost = shown_cost(d, job, status) if last else None
        out.append({"n": k, "start": start, "end": end, "status": st, "seconds": secs, "tokens": tokens,
                    "cost": cost, "first": summary_line(text)[:200]})
    return out


def summary_line(text):
    """`Summary:` line of a result, else its first line that is not a heading or a SERVER note."""
    m = re.search(r"^\**Summary:?\**:?\s*(.+)$", text, re.M | re.I)
    if m:
        return m.group(1).strip()
    for l in text.splitlines():
        l = l.strip()
        if l and not l.startswith("#") and not l.startswith("STATUS:"):
            return l
    return ""


def problem_line(text, status):
    if status in ("done",):
        return ""
    m = re.search(r"^STATUS:\s*blocked\s*[—-]\s*(.+)$", text, re.M | re.I)
    srv = re.search(r"^SERVER:\s*(.+)$", text, re.M)
    return "; ".join(x.group(1).strip() for x in (srv, m) if x)[:400]


def children(d):
    return sorted((c for c in d.parent.iterdir() if c.is_dir() and
                   json.loads(read(c / "job.json", "{}")).get("parent") == d.name), key=lambda c: c.name)


def jobs_table(d):
    """Child jobs of an orchestrator, one line each."""
    rows = [job_summary(c) for c in children(d)]
    if not rows:
        return "  (no child jobs yet)"
    out = []
    for r in rows:
        cost = f" ${r['cost']}" if r["cost"] else ""
        model = f"{r['model']}{'·' + r['effort'] if r['effort'] else ''}"
        pref = " [by preference]" if r["by_preference"] else " [preference not honoured]" if r["preference_note"] else ""
        out.append(f"  {r['status']:<9} {r['role']:<12} {r['harness']}/{model:<28} t{r['turn']} {fmt_secs(r['seconds']):>7}{cost}"
                   f"  {r['id']}{pref}\n      {r['first'][:110] if r['status'] in FINAL else r['task'][:110]}")
    return "\n".join(out)


def output_mode(job):
    """Jobs started before agy used stream-json have no field: agy then printed only at the end of a turn."""
    return job.get("output_mode") or ("end of turn only · agy json" if job.get("harness") == "agy"
                                      else OUTPUT_MODES.get(job.get("harness"), "unknown"))


def server_pid():
    try:
        pid = int(read(PIDFILE).strip())
        os.kill(pid, 0)
        return pid
    except (ValueError, ProcessLookupError, PermissionError):
        return None


def validate(job, d):
    """The job folder is writable by orchestrators, so re-check everything before running it: (cfg, None) to run;
    (None, why) when it is forged or broken (rejected); (cfg, why) when the harness or role rules (tag policies,
    local.json) forbid it now (blocked: `agent reply` starts it once allowed)."""
    if job.get("role") == "reporter":
        from .report import report_job_record
        if not report_job_record(d, job):
            return None, "no provenance record matches this reporter job"
    cfg = load_project(d.parent.name)
    if not cfg:
        return None, "project is not registered"
    if job.get("project") != cfg["name"] or Path(job.get("repo", "")).resolve() != Path(cfg["repo"]).resolve():
        return None, "job repo does not match the registered project"
    if job.get("role") not in ROLES:
        return None, f"unknown role {job.get('role')}"
    why = harness_refusal(job.get("harness"), cfg, job.get("role")) or role_refusal(job.get("role"), cfg, job.get("parent"))
    return cfg, why


def finish(d, job, status):
    if job and (job.get("route") or {}).get("fallbacks") and "SERVER: routed" not in read(d / "result.md"):
        append(d / "result.md", "\n\nSERVER: routed after harness failures: " + "; ".join(job["route"]["fallbacks"])
               + f" — ran on {job.get('harness')}/{job.get('model')}.\n")
    note = (job.get("route") or {}).get("preference_note") if job else None
    if note and "SERVER: family preference" not in read(d / "result.md"):
        append(d / "result.md", f"\n\nSERVER: family preference {note} — routing rules come first; "
                                f"ran on {job.get('harness')}/{job.get('model')}.\n")
    if job:
        job["finished"] = now().isoformat(timespec="seconds")
        save_job(d, job)
    (d / "status").write_text(status)
    project, role = job.get("project", d.parent.name), job.get("role", "unknown")
    stamp = now()
    res = read(d / "result.md")
    summ = summary_line(res)[:300] or "(no result)"
    problem = problem_line(res, status)
    model = slug(job.get("model") or "unknown")
    harness = job.get("harness", "unknown")
    cost = shown_cost(d, job, status)
    secs = None
    try:
        secs = int((stamp - dt.datetime.fromisoformat(job["started"])).total_seconds())
    except (KeyError, TypeError, ValueError):
        pass
    facts = ", ".join(x for x in (status, fmt_secs(secs) if secs is not None else "",
                                   f"${cost}" if cost else "", f"turn {job.get('turn', 1)}") if x)
    effort = f" · {job['effort']}" if job.get("effort") else ""
    append(LOGS / project / f"{stamp:%Y-%m-%d}" / f"{role}-{harness}-{model}.md",
           f"\n## {stamp:%H:%M} — {status}\nTask: {job.get('task', '')[:400]}\nSummary: {summ}\n"
           + (f"Problems: {problem}\n" if problem else "")
           + f"Notes: {harness}/{job.get('model')}{effort}; {facts}; job {d.name}"
           + (f" (branch {job['branch']})" if job.get("branch") else "") + f"; full result {d / 'result.md'}\n")
    append(LOGS / project / "global_log.md",
           f"- {stamp:%Y-%m-%d %H:%M} — {role}: {summ[:200]}{' — PROBLEM: ' + problem[:150] if problem else ''} "
           f"[{facts}] — {role}/{harness}/{model} ({d.name})\n")
    log(f"end {d.name} {status}")


@contextlib.contextmanager
def job_lock(d):
    """Serialises status changes of one job between the server (queued → running) and `agent cancel`."""
    try:
        f = open(d / ".lock", "w")
    except OSError:  # a sandbox that cannot write here: no lock, as before
        yield
        return
    with f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load_job(d):
    """job.json as a dict, or None if it is missing or not a JSON object (job folders are writable by agents)."""
    try:
        job = json.loads(read(d / "job.json", "{}") or "{}")
    except ValueError:
        return None
    return job if isinstance(job, dict) and job else None


def save_job(d, job):
    """Write job.json from `job`, except `inputs`: a list of strings already on disk wins (a hand edit made while a
    turn runs survives it; `agent reply --inputs` stay in that turn's request). Callers cannot change inputs here."""
    disk = (load_job(d) or {}).get("inputs")
    if isinstance(disk, list) and all(isinstance(x, str) for x in disk):
        job["inputs"] = disk
    write_atomic(d / "job.json", json.dumps(job, indent=2))
