"""The job server: start, reap, fallback, recovery after restarts, scheduling, main loop."""
import datetime as dt
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from .config import *  # noqa: F401,F403
from .harness import *  # noqa: F401,F403
from .jobs import *  # noqa: F401,F403
from .live import *  # noqa: F401,F403
from .projects import *  # noqa: F401,F403
from .prompts import *  # noqa: F401,F403
from .report import *  # noqa: F401,F403
from .routing import *  # noqa: F401,F403
from .stats import *  # noqa: F401,F403
from .usage import *  # noqa: F401,F403
from .util import *  # noqa: F401,F403
from .web import *  # noqa: F401,F403


def refuse_start(d, job, why):
    """Not started, no tokens spent: blocked with the reason; `agent reply` starts it once allowed. Caller holds job_lock."""
    job["not_started"] = True
    (d / "result.md").write_text(f"Summary: not started — {why}\n\nSERVER: {why}\n\nSTATUS: blocked — {why}\n")
    finish(d, job, "blocked")  # saves the job


def start_job(d, job, cfg):
    """Start turn 1 of a job, or the next turn when a reply is pending."""
    pending = d / "pending_reply.json"
    request = None  # (history file, text) of a reply turn: written once the turn really starts
    record_checkout = not job.get("branch") and not has_started(job)
    flags = {}  # a reply turn's scope (reviewers: full or verify) and owner flag; turn 1 is a full review
    try:
        if pending.exists() and job.get("not_started") and not job.get("session"):
            msg = json.loads(read(pending))  # blocked by the server before any harness ran: start it now
            turn = job.get("turn", 0) + 1
            workdir = workdir_for(job)
            prompt = build_prompt(job, d, workdir) + (
                f"\n\n# Message from {msg['from']}\nThis job was held by the server before it started; it is starting "
                f"now. {msg['message']}" + "".join(f"\n- input: {i}" for i in msg["inputs"]))
            (d / "prompt.md").write_text(prompt)
            cmd = harness_cmd(job, prompt, workdir, d)
        elif pending.exists():
            msg = json.loads(read(pending))
            flags = {"scope": msg.get("scope") or "verify", "owner": msg.get("owner") is True}
            turn = job.get("turn", 1) + 1
            workdir = workdir_for(job)  # recomputed from the validated repo and branch: job.json is editable
            prompt = build_reply_prompt(job, msg, turn)
            request = (d / "history" / f"turn-{turn}-request.md", prompt)
            cmd = harness_cmd(job, prompt, workdir, d, session=job["session"])
        else:
            turn = 1
            workdir = workdir_for(job)
            prompt = build_prompt(job, d, workdir)
            (d / "prompt.md").write_text(prompt)
            cmd = harness_cmd(job, prompt, workdir, d)
        before = None if ROLES[job["role"]][1] else git_state(workdir)
        why = identity_problem(workdir, cfg) if ROLES[job["role"]][1] else None
        head = (git(workdir, "rev-parse", "HEAD").stdout.strip() or None) if ROLES[job["role"]][1] else None
        if record_checkout:
            checkout = git(workdir, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip() or None
        why = why or validate(job, d)[1]  # last check, after the git work: settings and local.json as they are now
        if why:  # before any harness runs, so no tokens are spent
            job["workdir"] = str(workdir)
            refuse_start(d, job, why)
            return None  # the pending message stays: the next `agent reply` adds to it
        if request:
            request[0].parent.mkdir(exist_ok=True)
            request[0].write_text(request[1])
        pending.unlink(missing_ok=True)  # delivered with this turn
    except Exception as e:  # noqa: BLE001 — any setup error fails the job, not the server
        (d / "result.md").write_text(f"Server could not start the job: {e}\n\nSTATUS: blocked — setup error")
        finish(d, job, "failed")
        return None
    job.update(output_mode=OUTPUT_MODES.get(job["harness"], "unknown"), not_started=False)
    job.update(turn=turn, workdir=str(workdir), started=now().isoformat(timespec="seconds"), finished=None,
               git_before=list(before) if before else None, head_before=head,
               turn_scope=flags.get("scope", "full"), turn_owner=flags.get("owner", False))
    if job.get("head_before") and not job.get("head_first"):
        job["head_first"] = job["head_before"]  # where this job's commits start, over all its turns
    if record_checkout:  # later starts, including legacy replies, preserve the original branch evidence
        job["checkout_branch"] = checkout
    save_job(d, job)
    (d / "result.md").unlink(missing_ok=True)
    (d / "stdout.log").unlink(missing_ok=True)  # a new file per turn: followers notice it by its inode
    out = open(d / "stdout.log", "w")
    err = open(d / "run.log", "a")
    err.write(f"\n===== turn {turn} {now():%H:%M:%S} =====\n"); err.flush()
    try:
        p = subprocess.Popen(cmd, cwd=workdir, stdout=out, stderr=err, stdin=subprocess.DEVNULL,
                             env=dict(os.environ, AGENT_JOB_ID=job["id"],
                                      **(UNSIGNED_ENV if ROLES[job["role"]][1] and signing_mode(cfg) == "later" else {}),
                                      **(identity_env(cfg) if ROLES[job["role"]][1] else {}),
                                      **({"CLAUDE_CONFIG_DIR": CLAUDE_CONFIG_DIR}
                                         if job["harness"] == "claude-code" and CLAUDE_CONFIG_DIR else {})),
                             start_new_session=True)
    except OSError as e:  # missing or broken harness CLI: fail this job, keep the server
        out.close(); err.close()
        (d / "result.md").write_text(f"Summary: not started — cannot run {cmd[0]}: {e}\n\n"
                                     f"SERVER: cannot run {cmd[0]}: {e}\n\nSTATUS: blocked — harness not runnable\n")
        finish(d, job, "failed")
        return None
    job.update(pid=p.pid, pid_start=proc_start(p.pid))
    save_job(d, job)
    (d / "status").write_text("running")
    log(f"start {job['id']} turn {turn} pid={p.pid} {job['harness']}/{job['model']}")
    return {"p": p, "d": d, "job": job, "t0": time.time(), "limit": job_timeout(cfg, job),
            "files": (out, err), "workdir": workdir, "before": before}


def writer_overlapped(d, job, workdir):
    """True if a writing job ran in the same work directory while this job ran: its changes are not ours."""
    t0 = job.get("started") or job.get("created") or ""
    for c in d.parent.iterdir():
        if c == d or not (c / "job.json").exists():
            continue
        o = load_job(c) or {}
        if not ROLES.get(o.get("role"), ("", False))[1] or not o.get("workdir"):
            continue
        if Path(o["workdir"]).resolve() != Path(workdir).resolve():
            continue
        ended = o.get("finished") if read(c / "status").strip() in FINAL else None
        if (o.get("started") or "") <= now().isoformat(timespec="seconds") and (ended is None or ended >= t0):
            return True
    return False


def commit_message_problems(workdir, head_before):
    """New commits of a writing turn: attribution lines and missing bodies (AGENTS.md: commit messages)."""
    if not head_before:
        return None
    r = git(workdir, "log", "--format=%h%x00%s%x00%b%x1e", f"{head_before}..HEAD")
    if r.returncode != 0:
        return None
    attributed, bare = [], []
    for rec in r.stdout.split("\x1e"):
        parts = rec.strip("\n").split("\x00")
        if len(parts) < 3:
            continue
        h, subject, body = parts[0].strip(), parts[1], parts[2].strip()
        if ATTRIBUTION.search(body) or ATTRIBUTION.search(subject):
            attributed.append(h)
        elif not body:
            bare.append(h)
    out = []
    if attributed:
        out.append(f"commits with attribution lines (Co-Authored-By / Generated with …), not allowed: {' '.join(attributed)}")
    if bare:
        out.append(f"commits without a description body: {' '.join(bare)}")
    return "; ".join(out) + ". Fix the messages before pushing (`git rebase -i` by the user, or reply to this job)." if out else None


def change_size(w):
    """(files, changed lines) of a writer's branch since the job started, or None if unknown."""
    base = w.get("head_first") or w.get("head_before")
    if not base or not w.get("branch"):
        return None
    r = git(w["repo"], "diff", "--shortstat", base, w["branch"])
    if r.returncode != 0:
        return None
    n = [int(x) for x in re.findall(r"(\d+) (?:files? changed|insertions?|deletions?)", r.stdout)]
    return (n[0], sum(n[1:])) if n else (0, 0)


def branch_lines(repo, branch):
    """Added + deleted lines of a whole branch since it left the base branch (local main, else master, else the
    remote's default; diff from their merge-base), per kind (code, tests, docs), or None if unknown."""
    base = branch_base(repo, branch)
    if not base:
        return None
    r = git(repo, "diff", "--numstat", base, branch)
    if r.returncode != 0:
        return None
    out = {"code": 0, "tests": 0, "docs": 0}
    for l in r.stdout.splitlines():
        added, deleted, path = (l.split("\t", 2) + ["", ""])[:3]
        if added.isdigit() and deleted.isdigit():  # binary files show "-"
            path = re.sub(r"\{[^{}]* => ([^{}]*)\}", r"\1", path).split(" => ")[-1].replace("//", "/")  # renames
            out[line_kind(path)] += int(added) + int(deleted)
    return out


def size_budget(text):
    """Upper bound in lines from the task file's first `Size:` line ("about 300–500 lines" → 500); None without
    such a line or without a line count in it."""
    m = re.search(r"^[*_ \t-]*Size[*_]*:(.*)$", text or "", re.M | re.I)
    n = m and re.search(r"(\d[\d,]*)(?:\s*(?:[–—-]|to)\s*(\d[\d,]*))?\s*(?:lines?|loc)\b", m.group(1), re.I)
    return int((n.group(2) or n.group(1)).replace(",", "")) if n else None


def task_size_budget(project, root):
    """The size budget of the task file the root job was given, or None."""
    tf = next(iter(job_task_files(project, load_job(JOBS / project / root) or {})), None)
    return size_budget(read(LOGS / project / "tasks" / tf)) if tf else None


def pipeline_problems(project, root):
    """Rules every pipeline keeps, checked on the jobs that ran: work on a branch that no reviewer from another
    model family checked afterwards, and an implementer branch over the task's size budget."""
    jobs = [j for _, j in task_jobs(project, root=root) if j.get("id") != root]
    out = []
    budget = task_size_budget(project, root)
    if budget:
        # every implementer branch of the task, measured whole (not per writer job): no job order or run times
        branches = {w["branch"]: w["repo"] for w in jobs if w.get("role") == "implementer" and w.get("branch")
                    and w.get("repo")}
        limit = int(budget * SIZE_BUDGET_FACTOR)
        for branch, repo in branches.items():
            n = branch_lines(repo, branch)
            if n and n["code"] > limit:
                out.append(f"branch {branch} is over the size budget: {n['code']} changed lines of code since the base "
                           f"branch (added + deleted; tests {n['tests']} and docs {n['docs']} not counted) > {limit} "
                           f"= {SIZE_BUDGET_FACTOR} × {budget} from the task file's `Size:` line; escalate to the "
                           "project-owner before reporting")
    for w in jobs:
        if w.get("role") not in ("implementer", "researcher") or (w.get("route") or {}).get("slot", "main") != "main":
            continue
        if read(JOBS / project / w["id"] / "status").strip() != "done" or not w.get("branch"):
            continue
        # a review counts only if it succeeded and its last turn started after every writer on the branch (main,
        # helper, fix rounds) had finished: it saw the final revision
        last_write = max((o.get("finished") or "" for o in jobs if o.get("role") in ("implementer", "researcher")
                          and o.get("branch") == w["branch"]), default="")
        later = [r for r in jobs if r.get("role") == "reviewer" and r.get("branch") == w["branch"]
                 and read(JOBS / project / r["id"] / "status").strip() == "done"
                 and (r.get("started") or "") >= last_write and r.get("harness") != "auto"]
        if not later:
            out.append(f"{w['role']} {w['id']} on {w['branch']} has no successful review after its last turn")
            continue
        size = change_size(w)
        # distinct models, not harness runs: Neon through agy and through opencode is one reviewer; each job counts
        # once, as the model it reported (job_model), else as routed
        models = {job_model(r, "done") for r in later}
        if size and (size[0] >= LARGE_CHANGE_FILES or size[1] >= LARGE_CHANGE_LINES) \
                and len(models) < LARGE_CHANGE_REVIEWERS:
            out.append(f"{w['role']} {w['id']} on {w['branch']} is a large change ({size[0]} files, {size[1]} lines) "
                       f"reviewed by {len(models)} model(s); use review:triple (at least {LARGE_CHANGE_REVIEWERS})")
        writer_family = family(job_model(w, "done"))
        foreign = {m for m in models if family(m) != writer_family}
        if len(foreign) < MIN_FOREIGN_REVIEWERS:
            out.append(f"{w['role']} {w['id']} on {w['branch']} was reviewed by {len(foreign)} model(s) of another family "
                       f"than its own ({writer_family}); at least {MIN_FOREIGN_REVIEWERS} are required")
            continue
    return out


def local_startup_failure(r):
    """("model", reason) when a run on the local provider reports, before its model answered anything, that the model
    server cannot be reached: an explicit error event in stdout.log or this turn's run.log, so the server stops it
    at once instead of at its timeout. Off for every other provider and, for good, once the run printed a text,
    tool or step-finish event (slow or busy work is never stopped; the same check as at exit, local_unreachable).
    Nothing is probed: a run that retries without printing an error still ends only at its timeout."""
    if r.get("answered") or not is_local(provider_of(r["job"])):
        return None
    try:
        worked, why = local_unreachable(r["d"])
    except UnicodeDecodeError:  # an in-flight write can end partway through a character
        return None
    r["answered"] = worked
    return ("model", why) if why and not worked else None


def reap(r, forced=None, failure=None):
    for f in r["files"]:
        f.close()
    d, job = r["d"], r["job"]
    gone = bool(r.get("workdir")) and not Path(r["workdir"]).is_dir()  # removed while the job ran: never a success
    if gone and forced != "cancelled":
        forced, failure = "failed", None
    error = collect_result(r)
    record_run(job, d)
    if job.get("head_before") and not gone:
        job["head_after"] = git(r["workdir"], "rev-parse", "HEAD").stdout.strip() or None
    res = read(d / "result.md")
    changed = (not gone and r["before"] is not None and state_changed(r["before"], git_state(r["workdir"]))
               and job.get("role") != "orchestrator"  # its child jobs change the repo, by design
               and not writer_overlapped(d, job, r["workdir"]))
    note = commit_message_problems(r["workdir"], job.get("head_before")) if ROLES[job["role"]][1] and not gone else None
    if note:
        append(d / "result.md", f"\n\nSERVER: {note}\n")
    if changed:
        append(d / "result.md", f"\n\nSERVER: read-only role changed {r['workdir']} (git status/HEAD differ). Check it.\n")
    if gone:
        append(d / "result.md", f"\n\nSERVER: its work directory {r['workdir']} was removed while the job ran.\n")
    rc = r["p"].returncode
    if r.get("adopted"):  # not our child: exit code unknown, judge by the result
        rc = 0 if res.strip() and not error else 1
    if failure or (not forced and (error or rc != 0)):
        if failure and local_unreachable(d)[0]:  # work may arrive between the startup check and the stop
            hf = None
        else:
            hf = failure or harness_failure(d, error, job)
        if hf:
            kind, why = hf
            if failure:  # stopped by the server (local_startup_failure), not by the harness
                append(d / "result.md", f"\n\nSERVER: stopped early: {why}\n")
            pk, mk = mark_keys(job)  # opencode: per provider
            mark_down(mk if kind == "model" else pk, kind, why)
            if job.get("route") and not job["route"].get("forced") and job.get("turn", 1) <= 1 \
                    and fallback(d, job, kind, why):
                return
    if forced:
        status = forced
    elif error or changed:
        status = "failed"
    elif rc != 0 and not res.strip():
        status = "failed"
    elif re.match(r"STATUS:\s*blocked", (re.findall(r"^STATUS:.*$", res, re.M | re.I) or [""])[-1], re.I):
        status = "blocked"
    elif rc != 0:
        status = "failed"
    else:
        status = "done"
    if job.get("role") == "reporter" and status == "done":  # its build runs in a thread; the job stays running
        r["build"] = ReportBuild(d, job)
        r["build"].start()
        return True
    job.setdefault("runs", []).append(run_record(d, job, status))
    # review evidence: a writer's head after its turn, the head a read-only job started on (git_before), the scope
    job["runs"][-1].update(scope=job.get("turn_scope"), owner=job.get("turn_owner"), head=None if gone else (
        job.get("head_after") if job.get("head_before") else (job.get("git_before") or [None])[0]))
    save_job(d, job)
    if job.get("role") == "orchestrator" and status in FINAL:
        s = summarize(task_jobs(job["project"], root=job["id"]))
        for p in pipeline_problems(job["project"], job["id"]):
            append(d / "result.md", f"\n\nSERVER: pipeline rule: {p}\n")
        append(d / "result.md", "\n\nSERVER: usage of this task (orchestrator and all its jobs)\n\n" + usage_text(s) + "\n")
    finish(d, job, status)


def finish_build(r):
    """A reporter's build ended: its outcome goes into the result, then the run record and finish() as in reap()."""
    d, job = r["d"], r["job"]
    status, msg = r["build"].result
    if r["build"].cancelled and status != "done":
        status, msg = "cancelled", "build cancelled"
    append(d / "result.md", f"\n\nSERVER: {msg}\n" + (f"\nSTATUS: blocked — {msg.splitlines()[0]}\n"
                                                      if status == "blocked" else ""))
    job.setdefault("runs", []).append(run_record(d, job, status))
    save_job(d, job)
    finish(d, job, status)


def fallback(d, job, kind, why):
    """Requeue a routed job on its next candidate after a harness failure on its first turn."""
    route = job["route"]
    tried = route.setdefault("tried", [])
    tried.append(route.get("bound") or f"{job['harness']}/{job['model']}")
    route.setdefault("fallbacks", []).append(f"{route.get('bound')} → {kind}: {why[:160]}")
    if len(tried) >= 5:
        return False  # out of candidates: reap() records this run with the final status
    job.setdefault("runs", []).append(run_record(d, job, "failed"))
    hist = d / "history"
    hist.mkdir(exist_ok=True)
    for f in ("result.md", "stdout.log", "run.log"):
        if (d / f).exists():
            (d / f).rename(hist / f"fallback{len(tried)}-{f}")
    job.update(harness="auto", model=f"{job['role']}.{route.get('slot', 'main')}", effort=None, session=None,
               turn=0, started=None, finished=None, pid=None, pid_start=None)
    job.pop("provider", None)
    route.pop("bound", None)
    route.pop("by_preference", None)
    route.pop("preference_note", None)
    save_job(d, job)
    (d / "status").write_text("queued")
    log(f"fallback {d.name}: {tried[-1]} {kind}; requeued for the next candidate")
    return True


KILL_GRACE = 20  # seconds a harness gets to exit after SIGTERM before SIGKILL


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def kill(r):
    """Stop a harness and every process of its group (children may outlive the leader); never waits longer than
    KILL_GRACE per signal, also for adopted processes."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(r["p"].pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        end = time.time() + KILL_GRACE
        while time.time() < end:
            r["p"].poll()  # reaps our own child, so its zombie does not keep the group alive
            if not group_alive(r["p"].pid):
                return
            time.sleep(0.2)
    log(f"kill: pid {r['p'].pid} still alive after SIGKILL")


def proc_start(pid):
    """Start time of a process, to tell it from a later process that reused the pid."""
    # fixed locale: the login service and a terminal format dates differently (found in a live crash test)
    try:
        r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                           env=dict(os.environ, LC_ALL="C", LANG="C"))
    except OSError:  # harness sandboxes may forbid ps (agent reply runs inside an orchestrator's sandbox)
        return None
    return r.stdout.strip() or None


class Adopted:
    """A harness process left running by a previous server (it crashed); polled by pid."""
    def __init__(self, pid):
        self.pid, self.returncode = pid, None

    def poll(self):
        if self.returncode is None:
            try:
                os.kill(self.pid, 0)
            except ProcessLookupError:
                self.returncode = -1
            except PermissionError:
                pass
        return self.returncode

    def wait(self):
        while self.poll() is None:
            time.sleep(0.5)


def peek_session(r):
    """Save the agent session id as soon as the harness prints it, so an interrupted job can be resumed."""
    job = r["job"]
    if job.get("session"):
        return
    head = read(r["d"] / "stdout.log")[:200000]
    for l in head.splitlines()[:50]:
        try:
            e = json.loads(l)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        sid = e.get("thread_id") or e.get("sessionID") or e.get("session_id") or e.get("conversation_id")
        if sid:
            job["session"] = sid
            save_job(r["d"], job)
            return


def interrupt(r, why):
    """Stopped by the server itself: keep the job for recovery instead of failing it."""
    for f in r["files"]:
        f.close()
    peek_session(r)
    job = r["job"]
    if job.get("started") and not any(x.get("turn") == job.get("turn") and x.get("started") == job.get("started")
                                      for x in job.get("runs") or []):
        job.setdefault("runs", []).append(run_record(r["d"], job, "interrupted"))  # ends now, not at recovery
        save_job(r["d"], job)
    append(r["d"] / "run.log", f"\n===== interrupted {now():%H:%M:%S}: {why} =====\n")
    (r["d"] / "status").write_text("interrupted")
    log(f"interrupted {r['d'].name}: {why}")


def child_report(d):
    lines = []
    for c in children(d):
        sm = job_summary(c)
        if sm["status"] in FINAL:
            what = f"finished ({sm['status']}) — result in {c / 'result.md'}"
        else:
            what = f"{sm['status']} — the server resumed it; `agent wait {c.name}`"
        lines.append(f"- {c.name} ({sm['role']}, {sm['harness']}/{sm['model']}): {what}")
    return "\n".join(lines) or "- (none)"


def requeue(d, job, why):
    """Resume an interrupted job in its own session, or rerun it once from the start if it had none."""
    n = job.get("recoveries", 0)
    if n >= MAX_RECOVERIES:
        append(d / "result.md", f"\nThe job was interrupted {n + 1} times ({why}).\nSTATUS: blocked — rerun\n")
        finish(d, job, "failed")
        return
    job["recoveries"] = n + 1
    if not job.get("session") and (d / "stdout.log").exists():  # printed before the crash, not yet saved
        peek_session({"job": job, "d": d})
    if job.get("started") and job.get("harness") not in (None, "auto") and not any(
            x.get("turn") == job.get("turn") and x.get("started") == job.get("started") for x in job.get("runs") or []):
        job.setdefault("runs", []).append(run_record(d, job, "interrupted"))  # before the next turn replaces stdout.log
    if job.get("session"):
        text = (f"The agent server restarted at {now():%H:%M} ({why}) and interrupted your previous turn. "
                "Continue the same job from where you stopped; do not redo work that is already finished. "
                "Check the current state first (git status, git log, files you were writing).")
        if job["role"] == "orchestrator":
            text += (f"\n\nYour child jobs now:\n{child_report(d)}\n\nWait on the unfinished ones, read the results "
                     f"of the finished ones, and check the task file and {d / 'progress.md'} for what you recorded.")
        (d / "pending_reply.json").write_text(json.dumps(  # the resumed turn keeps the interrupted one's flags
            {"message": text, "inputs": [], "from": "agent-server", "at": now().isoformat(timespec="seconds"),
             "scope": job.get("turn_scope"), "owner": job.get("turn_owner")}, indent=2))
    else:
        job["restarted"] = True
    save_job(d, job)
    (d / "status").write_text("queued")
    log(f"recovered {d.name}: {'resume session' if job.get('session') else 'rerun'} ({why})")


def finished_output(d, harness):
    out = read(d / "stdout.log")
    if harness == "codex":
        return bool(read(d / "result.md").strip())  # -o writes it only at the end
    if harness == "agy":  # stream-json result event, or the old single json object
        return bool(re.search(r'"event":\s*"result"', out)) or ('"response"' in out and '"event"' not in out)
    if harness == "opencode":
        return bool(re.search(r'"reason":\s*"stop"', out))
    if harness == "claude-code":
        return bool(re.search(r'"type":\s*"result"', out))
    return False


def recover(running):
    """At start: adopt harness processes that survived a crash; resume or rerun interrupted jobs."""
    orchestrators = []
    for st in sorted(JOBS.glob("*/*/status")):
        status = read(st).strip()
        if status not in ("running", "interrupted"):
            continue
        d = st.parent
        job = load_job(d)
        if job is None:
            (d / "result.md").write_text("SERVER: job.json is unreadable.\n\nSTATUS: blocked — job.json unreadable\n")
            (d / "status").write_text("failed")
            log(f"recover {d.name}: job.json unreadable, failed")
            continue
        cfg = load_project(d.parent.name)
        pid = job.get("pid")
        if status == "running" and cfg and pid and job.get("pid_start") and proc_start(pid) == job["pid_start"]:
            try:
                t0 = dt.datetime.fromisoformat(job["started"]).timestamp()
            except (KeyError, TypeError, ValueError):
                t0 = time.time()
            before = tuple(job["git_before"]) if job.get("git_before") else None
            running.append({"p": Adopted(pid), "d": d, "job": job, "t0": t0, "limit": job_timeout(cfg, job),
                            "files": (), "workdir": Path(job.get("workdir") or cfg["repo"]), "before": before,
                            "adopted": True})
            log(f"adopted {d.name} pid={pid}")
            continue
        if status == "running" and cfg and finished_output(d, job.get("harness")):
            # the harness finished while no server was watching: collect its result normally
            r = {"p": Adopted(pid or 0), "d": d, "job": job, "files": (), "adopted": True,
                 "workdir": Path(job.get("workdir") or cfg["repo"]),
                 "before": tuple(job["git_before"]) if job.get("git_before") else None}
            if reap(r):
                running.append(r)  # a reporter's build starts again
            log(f"collected {d.name} after restart")
            continue
        why = "server stopped" if status == "interrupted" else "server crashed or the Mac restarted"
        if job.get("role") == "orchestrator":
            orchestrators.append((d, job, why))  # last, so they see their children's new state
        else:
            requeue(d, job, why)
    for d, job, why in orchestrators:
        requeue(d, job, why)


def serves_running(d, job, running):
    """True if a job descends from a running job (an orchestrator waiting for its children)."""
    ids, seen = {x["job"].get("id") for x in running}, set()
    p = job.get("parent")
    while p and p not in seen:
        if p in ids:
            return True
        seen.add(p)
        p = (load_job(d.parent / p) or {}).get("parent")
    return False


def schedule(running, rr, drain=False):
    """Start queued jobs: projects take turns (round-robin), within limits per project, harness and orchestrators.
    While draining only jobs that running work waits for start (children of running orchestrators)."""
    queued = {}
    for st in sorted(JOBS.glob("*/*/status")):
        if read(st).strip() == "queued":
            queued.setdefault(st.parent.parent.name, []).append(st.parent)
    if not queued:
        return
    order = sorted(queued)
    if rr[0] in order:  # start after the project served last
        i = order.index(rr[0]) + 1
        order = order[i:] + order[:i]
    progress = True
    while progress:
        progress = False
        for name in order:
            cfg_now = load_project(name)
            if not queued.get(name) or not cfg_now or cfg_now["paused"]:
                if queued.get(name) and not cfg_now:
                    for d in queued.pop(name):
                        (d / "result.md").write_text("Project is not registered.\n\nSTATUS: blocked — register it")
                        finish(d, load_job(d) or {}, "rejected")
                continue
            for d in list(queued[name]):  # oldest first; skip jobs whose slot is full
                job = load_job(d)
                if job is None:  # a broken record fails alone; the rest of the queue goes on
                    queued[name].remove(d)
                    (d / "result.md").write_text("Rejected by the server: job.json is unreadable\n\n"
                                                 "STATUS: blocked — job.json unreadable")
                    finish(d, {}, "rejected")
                    continue
                if drain and not serves_running(d, job, running):
                    continue
                cfg, why = validate(job, d)
                if why:
                    queued[name].remove(d)
                    with job_lock(d):  # `agent cancel` may have run since the queue was read: keep its status
                        still = read(d / "status").strip() == "queued"
                        if still and cfg:  # forbidden now (tag policy, local.json): blocked, `agent reply` restarts it
                            refuse_start(d, job, why)
                        elif still:  # forged or broken
                            (d / "result.md").write_text(f"Rejected by the server: {why}\n\nSTATUS: blocked — {why}")
                            finish(d, job, "rejected")
                    continue
                if ((d / "pending_reply.json").exists() and job.get("pid") and job.get("pid_start")
                        and proc_start(job["pid"]) == job["pid_start"]):
                    continue  # the previous turn's process still holds the agent session (agent reply cannot check it in a sandbox)
                orch = job["role"] == "orchestrator"
                if job.get("harness") == "auto":
                    c, never = pick_route(job, cfg, running)
                    if never:
                        queued[name].remove(d)
                        (d / "result.md").write_text(f"Summary: not started — {never}\n\nSERVER: {never}\n\n"
                                                     f"STATUS: blocked — {never}\n")
                        finish(d, job, "blocked")
                        continue
                    if not c:
                        continue  # its harness is busy: wait for it
                    # in memory only: start_job saves it; a job held by the limits below is routed again next pass
                    job.update(harness=c["harness"], model=c["model"], effort=c.get("effort"))
                    job.pop("provider", None)
                    job.update({"provider": p} if (p := bound_provider(c)) else {})  # replies keep it too
                    job["route"]["bound"] = ckey(c)
                elif job.get("route"):
                    # a routed job queued with its route bound restarts on it (a reply, a recovery in its session or
                    # a rerun without one), a forced one with --slot starts on it: another slot may count as that
                    # model by now
                    clash = route_problems(job, {"harness": job["harness"], "model": job["model"],
                                                 "effort": job.get("effort")})
                    if clash:
                        queued[name].remove(d)
                        with job_lock(d):  # `agent cancel` may have run since the queue was read: keep its status
                            if read(d / "status").strip() == "queued":
                                verb = "restarted" if job.get("turn") else "started"
                                why = (f"not {verb}: its route {job['harness']}/{job['model']} breaks a routing "
                                       f"rule now ({clash}); delegate a new {job['role']} instead")
                                (d / "result.md").write_text(f"Summary: not continued — {why}\n\nSERVER: {why}\n\n"
                                                             f"STATUS: blocked — {why}\n")
                                finish(d, job, "blocked")  # no harness ran; a last turn's result stays in history/
                        continue
                mine = [x for x in running if x["job"]["project"] == name and (x["job"]["role"] == "orchestrator") == orch]
                if len(mine) >= (cfg["orchestrators"] if orch else cfg["parallel"]):
                    continue
                if orch:
                    if sum(x["job"]["role"] == "orchestrator" for x in running) >= MAX_ORCHESTRATORS:
                        continue
                elif sum(x["job"]["harness"] == job["harness"] and x["job"]["role"] != "orchestrator"
                         for x in running) >= harness_limit(job["harness"]):
                    continue
                queued[name].remove(d)
                with job_lock(d):  # `agent cancel` may have run since the queue was read
                    if read(d / "status").strip() != "queued":
                        continue
                    r = start_job(d, job, cfg)
                if r:
                    running.append(r)
                rr[0] = name
                progress = True
                break  # one job per project per turn


def serve():
    RUN.mkdir(parents=True, exist_ok=True)
    import fcntl
    lock = open(RUN / "server.lock", "w")  # held for the life of the process, released by the kernel on exit
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit(f"agent server: another server is running (pid {read(PIDFILE).strip() or '?'})") from None
    PIDFILE.write_text(str(os.getpid()))
    stop, reload = [], []
    signal.signal(signal.SIGHUP, lambda *_: (reload.append(1), stop.append(1)))
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    DRAIN.unlink(missing_ok=True)
    running, rr = [], [None]
    agy_next = [0.0]
    shutil.rmtree(REPORTS / ".staging", ignore_errors=True)  # builds a stopped server left behind
    recover(running)
    log(f"server up pid={os.getpid()}")
    if UI_PORT:
        start_ui(UI_PORT)
    while not stop:
        for r in running[:]:
            if b := r.get("build"):
                if (r["d"] / "cancel").exists():
                    b.cancel()
                if b.is_alive():
                    continue
                finish_build(r)
            elif r["p"].poll() is not None:
                if reap(r):
                    continue
            elif (r["d"] / "cancel").exists():
                kill(r); reap(r, "cancelled")
            elif not Path(r["workdir"]).is_dir():  # its worktree was removed: stop it, it fails (reap says why)
                kill(r); reap(r, "failed")
            elif hf := local_startup_failure(r):
                kill(r); reap(r, failure=hf)
            elif time.time() - r["t0"] > (job_timeout(cfg_r, r["job"]) if (cfg_r := load_project(r["job"]["project"]))
                                          else r["limit"]):
                # the project's current timeout: `agent project set --timeout` applies to running jobs too
                kill(r); reap(r, "timeout")
            else:
                peek_session(r)
                continue
            running.remove(r)
        if time.time() >= agy_next[0] and Path(AGY).exists():  # live quota, off the scheduling thread
            agy_next[0] = time.time() + AGY_REFRESH
            import threading
            threading.Thread(target=refresh_agy, daemon=True).start()
        note_routing_change()  # routing.local.json is read on every routing decision: log when that changes
        if DRAIN.exists():
            if not running:
                log("drained: no running jobs")
                break
            schedule(running, rr, drain=True)  # only jobs that running work waits for
        else:
            schedule(running, rr)
        time.sleep(TICK)
    if reload:  # leave the harnesses running; the next server adopts them
        for r in running:
            for f in r["files"]:
                f.close()
            if r.get("build"):  # status stays running: the next server builds again; join: no node outlives it
                r["build"].cancel(); r["build"].join(5)
        PIDFILE.unlink(missing_ok=True)
        log(f"reload: exiting, {len(running)} running job(s) left for the next server to adopt")
        sys.exit(3)  # non-zero: launchd (KeepAlive SuccessfulExit=false) starts the new code at once
    for r in running:
        if r.get("build"):  # the harness has ended: cancel the build, status stays running for recovery
            r["build"].cancel(); r["build"].join(5)
            continue
        kill(r); interrupt(r, "server stopped")
    PIDFILE.unlink(missing_ok=True)
    log("server down")
