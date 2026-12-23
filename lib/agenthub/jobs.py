"""Job files: summaries, logs written when a job finishes, server pid."""
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
from pathlib import Path

from .config import *  # noqa: F401,F403
from .projects import *  # noqa: F401,F403
from .routing import *  # noqa: F401,F403
from .util import *  # noqa: F401,F403


def find_job(job_id):
    for d in JOBS.glob(f"*/{job_id}"):
        return d
    return None


def attempt_key(x):
    """Identity of one attempt, of a run record or of a job's current attempt: a fallback may restart in the same
    second, on another harness and model."""
    return x.get("turn"), x.get("started"), x.get("harness"), x.get("model")


def job_summary(d):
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
    tasks_dir = LOGS / d.parent.name / "tasks"
    task_file = next((Path(i).name for i in job.get("inputs") or [] if Path(i).parent == tasks_dir), None)
    return {"output_mode": output_mode(job), "task_file": task_file, "id": d.name, "project": d.parent.name, "role": job.get("role"), "harness": job.get("harness"),
            "model": job.get("model"), "effort": job.get("effort"), "status": status, "turn": job.get("turn", 0),
            "parent": job.get("parent"), "branch": job.get("branch") or job.get("checkout_branch"), "track": job.get("track"), "pipeline": job.get("pipeline"), "slot": (job.get("route") or {}).get("slot"),
            "tokens": sum(sum(r.get(k) or 0 for k in ("input", "cached", "output")) for r in job.get("runs") or []), "task": (job.get("task") or "")[:300],
            "created": job.get("created"), "started": job.get("started"), "seconds": secs,
            "cost": read(d / "cost").strip() or None, "first": first[:200],
            "status_line": st_line[:300], "not_started": bool(job.get("not_started")),
            "families": families_text(job.get("families")) or None,
            "by_preference": bool((job.get("route") or {}).get("by_preference")),
            "preference_note": (job.get("route") or {}).get("preference_note"),
            "turns": job_turns(d, job, status)}


def job_turns(d, job, status):
    """Turns of a job continued with `agent reply` (same agent session): when each ran and how it ended.
    Times come from history/turn-N-request.md (written when turn N starts) and turn-N-result.md (when it ends)."""
    n = job.get("turn") or 0
    if n <= 1:
        return []
    hist, out = d / "history", []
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
        out.append({"n": k, "start": start, "end": end, "status": st, "seconds": secs, "tokens": tokens,
                    "first": summary_line(text)[:200]})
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
    cost = read(d / "cost").strip()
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
    write_atomic(d / "job.json", json.dumps(job, indent=2))
