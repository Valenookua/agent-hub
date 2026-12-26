"""agent: a small job server that lets agents in different harnesses delegate to each other.

Layout under ~/agent-hub:
  config/projects/<name>.json      registered projects and their settings (agents never write here)
  state/jobs/<project>/<id>/       job.json, prompt.md, status, result.md, stdout.log, run.log, cost,
                                   history/ (earlier turns)
  state/worktrees/<project>/<branch>/  one git worktree per branch the server was asked to use
  state/run/                       server pid and log
  logs/<project>/                  human-readable logs (the server appends job lines there)

Commands:
  agent project add <repo> [--name N] [--parallel N] [--timeout MIN] [--orchestrators N]
  agent project list [--tag T] | pause <name> | resume <name> | remove <name>
  agent project set <name> [--tags A,B] [--add-tag T] [--remove-tag T] [other settings]
  agent server install | uninstall | start | stop | status | run
  agent status                     server, projects, queues, running jobs
  agent delegate <role> ...        queue a job, print its id
  agent wait <id>... [--timeout S] block until the jobs finish, print their results
  agent reply <id> "message"       continue a finished/blocked job in the same agent session (keeps its context)
  agent jobs [--project P]         list jobs
  agent cancel <id>                cancel a queued or running job
  agent report <orch-id|branch>    Canvas report of an accepted branch (project-owner); prints the job id
  agent check <orchestrator-id>    pipeline rules the server checks on the result (reviews, size budget)
Only the Python standard library is used.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import plistlib
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .config import *  # noqa: F401,F403
from .harness import *  # noqa: F401,F403
from .jobs import *  # noqa: F401,F403
from .live import *  # noqa: F401,F403
from .pair import STEPS, _child
from .projects import *  # noqa: F401,F403
from .prompts import *  # noqa: F401,F403
from .report import _real
from .routing import *  # noqa: F401,F403
from .server import *  # noqa: F401,F403
from .stats import *  # noqa: F401,F403
from .usage import *  # noqa: F401,F403
from .util import *  # noqa: F401,F403
from .web import *  # noqa: F401,F403


def apply_settings(cfg, a):
    """Settings given on the command line, the same for `project add` and `project set`."""
    for k, v in (("parallel", a.parallel), ("orchestrators", a.orchestrators), ("timeout_min", a.timeout),
                 ("orchestrator_timeout_min", a.orchestrator_timeout), ("design_approval", a.design_approval),
                 ("git_email", a.git_email), ("git_name", a.git_name)):
        if v is not None:
            cfg[k] = v
    if a.local_services:
        cfg["local_services"] = a.local_services == "on"
    if "allow_signing" in cfg and not cfg.get("signing"):  # old setting: keep what it meant before dropping it
        cfg["signing"] = signing_mode(cfg)
    if a.allow_signing:
        cfg["signing"] = "agent" if a.allow_signing == "yes" else "block"
    if a.signing:
        cfg["signing"] = a.signing
    cfg.pop("allow_signing", None)


def tag_args(values):
    """Tags given as --tags / --add-tag / --remove-tag / --tag values: comma-separated, lowercased, validated."""
    out = []
    for v in values or []:
        for t in v.split(","):
            t = t.strip().lower()
            if t and not TAG_RE.match(t):
                sys.exit(f"invalid tag {t!r}: lowercase letters, digits, '.', '_' and '-', at most 40, "
                         "starting with a letter or digit")
            if t and t not in out:
                out.append(t)
    return out


def apply_tags(cfg, a, matched, adding=False):
    """--tags (replace; "" clears), --add-tag, --remove-tag. A repository local.json names as work (matched) gets the
    tag work, and `project set` cannot drop it."""
    tags = set(tag_args([a.tags])) if a.tags is not None else stored_tags(cfg)
    tags = (tags | set(tag_args(a.add_tag))) - set(tag_args(a.remove_tag))
    if matched and "work" not in tags:
        if not adding and ("work" in tag_args(a.remove_tag) or a.tags is not None):
            sys.exit(f"refused: {cfg['repo']} is a work repository by local.json (its GitHub organisation or path); "
                     "the tag work cannot be removed")
        tags.add("work")  # also for repositories local.json started to name after they were registered
    cfg.pop("work", None)
    cfg["tags"] = sorted(tags)


def work_match(repo):
    """Whether local.json names repo as work, read now for a registration or a tag change. Refuses when it cannot be
    known (local.json unusable, remotes unreadable), so settings are never saved without the tag work by mistake."""
    pol = work_policy()
    if pol["problem"]:
        sys.exit(f"refused: {pol['problem']}")
    match = is_work_repo(repo, None, pol)
    if match is None:
        sys.exit(f"refused: the remotes of {repo} cannot be read to check the work organisations in local.json")
    return match


def cmd_project(a):
    if a.tag and a.action != "list":
        sys.exit("--tag filters `project list`; to change tags use --tags, --add-tag or --remove-tag")
    if a.action == "add":
        repo = git_root(a.target or ".")
        if not repo:
            sys.exit("not a git repository")
        name = slug(a.name or repo.name)

        def add(old):
            if old:
                return old  # registered already: nothing is written
            cfg = {"name": name, "repo": str(repo), "tags": [], **PROJECT_DEFAULTS}
            apply_settings(cfg, a)
            apply_tags(cfg, a, work_match(repo), adding=True)
            cfg["git_name"] = a.git_name or git(repo, "config", "user.name").stdout.strip() or None
            return cfg
        old, cfg = update_project(name, add)
        if old:
            if Path(old["repo"]).resolve() == repo.resolve():
                print(f"already registered {name} → {repo}")
                return
            sys.exit(f"project name {name} is taken by {old['repo']}; pass --name")
        pol = work_policy()["tags"]
        bans = sorted({h for t in cfg["tags"] for h in pol.get(t, {}).get("forbidden_harnesses", [])})
        notes = ([f"tags {', '.join(cfg['tags'])}"] if cfg["tags"] else []) + ([f"no {', '.join(bans)}"] if bans else [])
        print(f"registered {name} → {repo}" + (
            f"  ({'work repo; ' if 'work' in cfg['tags'] else ''}{'; '.join(notes)})" if notes else ""))
        if not a.git_email:
            cur = git(repo, "config", "user.email").stdout.strip() or "(none)"
            print(f"no --git-email: implementers will be held until it is set. Current identity here: {cur}. "
                  f"Set it with `agent project set {name} --git-email <address> [--git-name <name>]`")
    elif a.action == "list":
        want = set(tag_args(a.tag))  # projects with any of these tags
        for c in all_projects():
            tags = project_tags(c)
            if want and not want & set(tags):
                continue
            flag = (" (paused)" if c["paused"] else "") + f"  tags={','.join(tags) or 'none'}" + \
                   f"  git={c.get('git_email') or 'NOT SET'} signing={signing_mode(c)}"
            print(f"{c['name']}{flag}  {c['repo']}  parallel={c['parallel']} orchestrators={c['orchestrators']} "
                  f"timeout={c['timeout_min']}m orchestrator-timeout={c.get('orchestrator_timeout_min') or 3 * c['timeout_min']}m "
                  f"design-approval={c.get('design_approval') or 'auto'} local-services={'on' if c.get('local_services') else 'off'}")
    else:
        name = a.target or ""
        if not (PROJECTS / f"{name}.json").exists():  # no lock file for a name never registered
            sys.exit(f"no such project: {a.target}")
        tagging = a.tags is not None or a.add_tag or a.remove_tag

        def change(cfg):
            if not cfg:
                sys.exit(f"no such project: {a.target}")  # removed meanwhile
            if a.action == "remove":
                return None
            if a.action == "set":
                apply_settings(cfg, a)
                apply_tags(cfg, a, work_match(cfg["repo"]) if tagging else is_work_repo(cfg["repo"]))
            else:
                cfg["paused"] = a.action == "pause"
            return cfg
        old, cfg = update_project(name, change)
        if a.action == "set":
            print(json.dumps(cfg, indent=2))
        elif a.action == "remove":
            print(f"removed {old['name']} (jobs, logs and worktrees are kept)")
        else:
            print(f"{cfg['name']} {'paused' if cfg['paused'] else 'resumed'}")


def cmd_delegate(a):
    if a.role not in ROLES:
        sys.exit(f"unknown role {a.role}; one of {', '.join(ROLES)}")
    if a.role == "reporter":
        sys.exit("reporters are started with `agent report <orchestrator-id|branch>` (project-owner)")
    cfg = project_for_path(a.repo)
    if not cfg:
        sys.exit(f"{Path(a.repo).resolve()} is not a registered project; the project-owner runs `agent project add`")
    if bool(a.harness) != bool(a.model):
        sys.exit("give both --harness and --model, or neither (then config/routing.json decides)")
    slot = a.slot or "main"
    if (a.slot or not a.harness) and slot not in slots_of(a.role):
        sys.exit(f"no slot {slot} for {a.role} in routing.json; slots: {', '.join(slots_of(a.role)) or 'none'}")
    if not a.harness and not candidates(a.role, slot, cfg["name"]):
        sys.exit(f"routing.json has no candidates for {a.role}.{slot}")
    if (a.track or a.pipeline or a.design_approval) and a.role != "orchestrator":
        sys.exit("--pipeline, --track and --design-approval are for orchestrator jobs")
    pipeline = preset = None
    if a.track and a.pipeline:
        sys.exit("give --pipeline or --track (a preset name), not both")
    if a.track or a.pipeline:
        try:
            pipeline, preset = parse_pipeline(a.pipeline or a.track)
        except ValueError as e:
            sys.exit(f"--pipeline: {e}")
    why = harness_refusal(a.harness, cfg, a.role) or role_refusal(a.role, cfg, os.environ.get("AGENT_JOB_ID"))
    if why:
        sys.exit(f"refused: {why}")
    try:
        families = parse_families(a.prefer, a.avoid)
    except ValueError as e:
        sys.exit(f"--prefer/--avoid: {e}")
    parent = os.environ.get("AGENT_JOB_ID")
    pd = find_job(parent) if parent else None
    inherited = (load_job(pd) or {}).get("families") if pd else None
    if isinstance(inherited, dict):  # the task's setting reaches every child; a kind given here replaces it
        families = {**inherited, **families}
    job_id = f"{now():%Y%m%d-%H%M%S}-{a.role}-{secrets.token_hex(2)}"
    project = cfg["name"]
    paths = [Path(p).expanduser().absolute() for p in a.inputs]
    inputs = [str(p.resolve()) for p in paths]
    note_inputs = [str(p) for p in paths]
    if a.role == "orchestrator":
        # Check explicit paths before resolving symlinks or collapsing parent segments. `tasks/<name>` with no such
        # file here is the project's task shorthand; a file that exists here stays the attachment it names.
        explicit_tasks = [project_task_file(project, raw if raw.startswith("tasks/") and not os.path.lexists(p)
                                            else str(p)) for raw, p in zip(a.inputs, paths, strict=True)]
        for index, task in enumerate(explicit_tasks):
            if task:
                inputs[index] = task
            elif project_task_file(project, inputs[index]):
                # Keep the original attachment if resolving it would turn a rejected path into a task input.
                inputs[index] = str(paths[index])
        if not any(explicit_tasks):
            found = list(dict.fromkeys(f for t in task_refs(a.task) if (f := project_task_file(cfg["name"], t))))
            inputs = found + inputs
            if not found:
                print(f"warning: no task file of {cfg['name']} in --inputs or named in --task (tasks/<name>.md); "
                      "the orchestrator will not show in a task", file=sys.stderr)
        note_inputs = inputs
    # --slot with a forced model: that slot's identity and routing rules, no fallback (route.forced)
    route = {"slot": slot, "forced": True} if a.harness and a.slot else \
        None if a.harness else {"slot": slot, "tried": [], "fallbacks": []}
    job = {
        "id": job_id, "project": cfg["name"], "role": a.role, "harness": a.harness or "auto",
        "model": a.model or f"{a.role}.{slot}", "effort": a.effort, "route": route, "repo": cfg["repo"],
        "track": preset if pipeline else None, "pipeline": pipeline, "design_approval": a.design_approval, "branch": a.branch, "task": a.task,
        "inputs": inputs, "parent": parent, "created": now().isoformat(timespec="seconds"),
        "turn": 0, "session": None, "workdir": None, "families": families or None,
    }
    clash = route and route.get("forced") and route_problems(job, {"harness": a.harness, "model": a.model})
    if clash:
        sys.exit(f"refused: {a.harness}/{a.model} breaks a routing rule of {a.role}.{slot} ({clash}); "
                 "pick another model, or drop --slot")
    d = JOBS / cfg["name"] / job_id
    d.mkdir(parents=True)
    (d / "job.json").write_text(json.dumps(job, indent=2))
    (d / "status").write_text("queued")
    if families and not parent:  # the task file records the task's setting next to its pipeline; checked files only
        for t in map(Path, dict.fromkeys(project_job_tasks(project, {"inputs": note_inputs}))):
            try:
                append(t, f"\n### Family preference\nFamilies: {families_text(families)} — {a.role} {job_id}, "
                          f"{now():%Y-%m-%d %H:%M}\n")
            except OSError as e:
                print(f"warning: could not note the family preference in {t}: {e}", file=sys.stderr)
    if cfg["paused"]:
        print(f"warning: project {cfg['name']} is paused; the job waits until it is resumed", file=sys.stderr)
    if not server_pid():
        print("warning: agent server is not running; the job waits until it starts", file=sys.stderr)
    print(job_id)


def cmd_wait(a):
    deadline = time.time() + a.timeout
    dirs = {}
    for i in a.ids:
        d = find_job(i)
        if not d:
            sys.exit(f"no such job: {i}")
        dirs[i] = d
    while True:
        st = {i: read(d / "status").strip() for i, d in dirs.items()}
        if all(s in FINAL for s in st.values()) or time.time() >= deadline:
            break
        time.sleep(TICK)
    pending = [i for i, s in st.items() if s not in FINAL]
    for i, d in dirs.items():
        sm = job_summary(d)
        print(f"=== {i}: {st[i]} (turn {sm['turn']}, {sm['role']} {sm['harness']}/{sm['model']}, {fmt_secs(sm['seconds'])})")
        if sm["families"]:
            print(f"families: {sm['families']}" + (" — this pick came from it" if sm["by_preference"] else "")
                  + (f"\n  not honoured: {sm['preference_note']}" if sm["preference_note"] else ""))
        if sm["role"] == "orchestrator":
            prog = [l for l in read(d / "progress.md").splitlines() if l.strip()]
            if prog:
                print("progress:\n" + "\n".join("  " + l for l in prog[-8:]))
        if sm["role"] in ("orchestrator", "reporter"):  # a reporter's children: its review and suggestion stages
            print("jobs:\n" + jobs_table(d))
        if st[i] in FINAL:
            res = read(d / "result.md").strip() or f"(no result; see {d / 'run.log'})"
            if len(res) > a.max_chars:
                res = res[: a.max_chars] + f"\n… truncated, full text: {d / 'result.md'}"
            print(f"result file: {d / 'result.md'}\n{res}\n")
    if pending:
        print(f"still running: {' '.join(pending)} — call wait again")
        sys.exit(2)


@contextlib.contextmanager
def request_lock(p):
    """The project's report request lock (`with request_lock(p):`), held from a head check to the job's `queued` by
    every `agent report` and reporter reply; no lock, no request."""
    reqs = REPORTS / p / "requests"
    with contextlib.ExitStack() as cleanup:
        try:
            if not PROJ.fullmatch(p) or not _real(reqs):
                raise OSError("invalid project or requests folder reached through a symlink")
            reqs.mkdir(parents=True, exist_ok=True)
            lock = os.open(reqs / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            cleanup.callback(os.close, lock)
            if not stat.S_ISREG(os.fstat(lock).st_mode):
                raise OSError("the request lock is not a regular file")
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError as e:
            sys.exit(f"refused: the request lock failed ({e})")
        yield


def head_owner(p, branch, head, skip=None, fmt=REPORT_FORMAT):
    """The request of that report format that holds a branch head: published, or its job not failed, cancelled, timed
    out or rejected (only a missing status file means a request that stopped before `queued`); None if none does."""
    for f in sorted((REPORTS / p / "requests").glob("*.json")):
        rec = report_record(p, f.stem)
        if f.stem != skip and rec and (rec["branch"], rec["head"], rec["format"]) == (branch, head, fmt):
            status = read(JOBS / p / f.stem / "status", None)
            if os.path.lexists(REPORTS / p / f.stem) or (
                    status is not None and status.strip() not in ("failed", "cancelled", "timeout", "rejected")):
                return f.stem
    return None


def cmd_reply(a):
    d = find_job(a.id)
    if not d:
        sys.exit(f"no such job: {a.id}")
    with job_lock(d):  # two replies at once: the second sees `queued` and stops
        if (load_job(d) or {}).get("role") == "reporter":
            with request_lock(d.parent.name):  # against `agent report` for the same head
                return reply_locked(a, d)
        reply_locked(a, d)


def reply_locked(a, d):
    job = load_job(d) or {}
    st = read(d / "status").strip()
    if st not in FINAL or st in ("rejected", "cancelled"):
        sys.exit(f"job is {st}; reply works on done, blocked, failed or timeout jobs")
    if not job.get("session") and not job.get("not_started"):
        sys.exit("this job has no saved agent session; delegate a new job instead")
    if job.get("role") == "reporter" and os.environ.get("AGENT_JOB_ID"):
        sys.exit("refused: a reporter is continued by the project-owner only")
    if job.get("role") == "reporter" and os.path.lexists(REPORTS / d.parent.name / d.name):
        sys.exit("refused: already published (versions are immutable); `agent report` makes a new one for a new head")
    if job.get("report_step") or RID.fullmatch(str(job.get("parent"))):
        sys.exit("refused: a report stage runs once per report request; cancel the reporter and run `agent report`")
    why = validate(job, d)[1]  # the server checks again before it starts the turn
    if why:
        sys.exit(f"refused: {why}")
    rec = job.get("role") == "reporter" and report_record(d.parent.name, d.name)
    if rec and rec["format"] != REPORT_FORMAT:
        sys.exit(f"refused: requested for report format {rec['format']}; run `agent report` again")
    if rec and (other := head_owner(d.parent.name, rec["branch"], rec["head"], d.name, rec["format"])):
        sys.exit(f"refused: {other} holds this head now; a reply would build a second version")
    # best effort: inside a harness sandbox ps may be forbidden (proc_start gives None); the server checks again
    if job.get("pid") and job.get("pid_start") and proc_start(job["pid"]) == job["pid_start"]:
        sys.exit(f"the previous turn's process {job['pid']} is still running (it holds the agent session); "
                 "wait for it or cancel it first")
    sender = os.environ.get("AGENT_JOB_ID") or "project-owner"
    # scope: a reviewer's full re-review or a verification turn (the server keeps it full until a full review ended done)
    msg = {"message": a.message, "inputs": [str(Path(p).expanduser().resolve()) for p in a.inputs], "from": sender,
           "at": now().isoformat(timespec="seconds"), "scope": "full" if getattr(a, "full", False) else "verify"}
    try:  # a message the server held back (the job was blocked before its turn started) is delivered too
        old = json.loads(read(d / "pending_reply.json", "") or "null")
    except ValueError:
        old = None
    if isinstance(old, dict) and old.get("message"):
        msg.update(message=f"{old['message']}\n\n(then, from {msg['from']}:)\n{msg['message']}",
                   inputs=list(old.get("inputs") or []) + msg["inputs"],
                   scope="full" if "full" in (msg["scope"], old.get("scope")) else "verify")
    write_atomic(d / "pending_reply.json", json.dumps(msg, indent=2))
    (d / "status").write_text("queued")
    print(f"{a.id} queued for turn {job.get('turn', 1) + 1}; wait on the same id")


def cmd_report(a):
    """Queue a reporter for a branch's head (one version per head and report format) with its provenance record and
    facts.json."""
    if os.environ.get("AGENT_JOB_ID"):
        sys.exit("refused: `agent report` is run by the project-owner, not by a job")
    d = find_job(a.target) if JOB_ID.fullmatch(a.target) else None
    root = load_job(d) if d else None
    if JOB_ID.fullmatch(a.target) and (root or {}).get("role") != "orchestrator":
        sys.exit("give an orchestrator id, or a branch of the project in the current folder")
    if d and not PROJ.fullmatch(d.parent.name):
        sys.exit("reports need a project name of a-z, 0-9, '.' and '-'")
    cfg = load_project(d.parent.name) if d else project_for_path(Path.cwd())
    if not cfg:
        sys.exit("the current folder is not a registered project")
    p, repo = cfg["name"], cfg["repo"]
    branch = a.target if not root else root.get("branch")
    if root and not branch:
        branches = {j["branch"] for _, j in task_jobs(p, root=root["id"])
                    if j.get("role") in ("implementer", "researcher") and j.get("branch")}
        branch = branches.pop() if len(branches) == 1 else None
    head = valid_branch(branch) and git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}").stdout.strip()
    base = head and branch_base(repo, head)
    why = (not PROJ.fullmatch(p) and "reports need a project name of a-z, 0-9, '.' and '-'") or \
        (not base and f"no local branch of {a.target} with a base branch") or \
        verified_renderer()[1] or (not candidates("reporter", "main", p) and "routing has no candidates for reporter.main")
    if why:
        sys.exit(f"cannot report: {why}")
    reqs = REPORTS / p / "requests"
    with request_lock(p):
        if other := head_owner(p, branch, head):
            return print(f"already published for {head[:12]}: {report_url(p, other)}"
                         if os.path.lexists(REPORTS / p / other) else other)
        why = check_revs(repo, base, head)  # the commits are read safely before the diff is listed (fail closed)
        files = None if why else changed_files(repo, base, head)
        if files is None:
            sys.exit(f"cannot report: {why or 'cannot list the changed files of the branch'}")
        rid, created = f"{now():%Y%m%d-%H%M%S}-reporter-{secrets.token_hex(2)}", now().isoformat(timespec="seconds")
        rec = {"branch": branch, "base": base, "head": head, "created": created, "format": REPORT_FORMAT}
        d = JOBS / p / rid
        pairs = branch_jobs(p, rec)
        tasks = report_tasks(p, pairs, a.target if root else None)
        stages = pair_jobs(p, rid, rec, repo, created)  # the review and suggestion pairs, run before the reporter
        rec["pair"] = [i for i, _ in stages]
        notes = report_excerpts(pairs, sorted(set(tasks).union(f for _, j in pairs for f in project_job_tasks(p, j))),
                                path_forms(cfg))  # the reporter gets them in its prompt (prompts.inline_input)
        facts = {**rec, "files": files, "findings": [
            {"id": f"{f['job']}#{f['ref']}", **{k: f[k] for k in ("severity", "text", "outcome", "note", "same_as", "by",
                                                                  "commits", "commits_exact")}} for f in task_findings(p, pairs)],
            "tasks": notes[0], "results": notes[1]}
        if fit(facts, INLINE_MAX // 2)[0] is None:  # the other half: the stage results
            sys.exit(f"cannot report: the changed files and findings do not fit {INLINE_MAX >> 11} KiB of a "
                     "reporter's prompt even with every text cut")
        d.mkdir(parents=True)
        for i, job in stages:  # job.json first, statuses last: a stage without a status counts as failed
            (JOBS / p / i).mkdir(parents=True)
            (JOBS / p / i / "job.json").write_text(json.dumps(job, indent=2))
        (d / "facts.json").write_text(json.dumps(facts, indent=1, ensure_ascii=False), encoding="utf-8",
                                      errors="backslashreplace")  # a ledger's lone \ud800 stays JSON
        (d / "job.json").write_text(json.dumps({
            "id": rid, "project": p, "role": "reporter", "harness": "auto", "model": "reporter.main", "effort": None,
            "route": {"slot": "main", "tried": [], "fallbacks": []}, "repo": repo, "branch": branch,
            "inputs": tasks,  # its task links (job_task_files); their text is in the facts
            "task": f"Canvas report of {branch} at {head[:12]} (base {base[:12]}); your input holds the changed files "
                    "(files), the findings, the PR review (review), the suggestions, and excerpts of the task files "
                    "(tasks) and job results (results).",
            "parent": None, "created": created, "turn": 0, "session": None, "workdir": None}, indent=2))
        write_atomic(reqs / f"{rid}.json", json.dumps(rec))
        for i, _ in stages:  # queued in order; the server starts each once the earlier ones are final
            write_atomic(JOBS / p / i / "status", "queued")
        write_atomic(d / "status", "queued")
        print(rid)


def cmd_jobs(a):
    pattern = f"{a.project}/*" if a.project else "*/*"
    rows = sorted(JOBS.glob(pattern), key=lambda d: d.name)[-a.last:]
    for d in rows:
        j = json.loads(read(d / "job.json", "{}"))
        print(f"{j.get('project', '?'):14} {d.name}  {read(d / 'status').strip():9} "
              f"{j.get('harness')}/{j.get('model')}  {j.get('task', '')[:50]}")


def cancel_job(d):
    """Cancel one job folder → what happened."""
    with job_lock(d):  # the server re-checks the status under the same lock before it starts a job
        st = read(d / "status").strip()
        if st in ("queued", "interrupted", "blocked"):  # blocked: no harness to stop (also held, never started)
            (d / "pending_reply.json").unlink(missing_ok=True)
            (d / "status").write_text("cancelled")
            return "cancelled"
        if st == "running":
            (d / "cancel").write_text(now().isoformat())
            return "cancel requested; the server stops it within a few seconds"
        return f"job already {st}"


def cmd_cancel(a):
    d = find_job(a.id)
    if not d:
        sys.exit(f"no such job: {a.id}")
    print(cancel_job(d))
    job = load_job(d) or {}
    rec = report_job_record(d, job) if job.get("role") == "reporter" else None
    for k, i in enumerate((rec or {}).get("pair") or []):  # a reporter's stages that match its record: queued, held
        _, sj, st = _child(d.parent.name, d.name, rec, k)  # (blocked before it started) or running; finished ones stay
        if st in ("queued", "interrupted", "running") or st == "blocked" and sj.get("not_started"):
            print(f"stage {STEPS[k][0]} {i}: {cancel_job(JOBS / d.parent.name / i)}")


def cmd_resign(a):
    """Re-sign every commit of a branch that is not pushed yet: replay it linearly (merge commits dropped) with
    --gpg-sign onto its base in a detached temporary worktree; the branch moves only when the files are identical."""
    cfg = load_project(a.project)
    if not cfg:
        sys.exit(f"no such project: {a.project}")
    repo = Path(cfg["repo"])

    def checked(*args, path=repo, empty_ok=False, missing_ok=False):
        r = git(path, *args)
        value = r.stdout.strip()
        if missing_ok and r.returncode == 1 and not value:
            return ""
        if r.returncode != 0 or not (empty_ok or value):
            sys.exit(f"refused: git {args[0]} failed ({r.stderr.strip()[:200]}); nothing changed")
        return value

    branch = a.branch or checked("branch", "--show-current", empty_ok=True)
    if not branch:
        sys.exit("no branch: pass --branch")
    old = checked("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}", missing_ok=True)
    if not old:
        sys.exit(f"no local branch {branch}")
    busy = [c.name for c in (JOBS / cfg["name"]).glob("*") if (c / "job.json").exists()
            and read(c / "status").strip() in ("queued", "running", "interrupted")
            and json.loads(read(c / "job.json")).get("branch") == branch]
    if busy:
        sys.exit(f"jobs still work on {branch}: {' '.join(busy)}")
    onto = a.onto
    if not onto:
        head = checked("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", missing_ok=True)
        onto = head or next((b for b in ("origin/main", "origin/master", "main", "master")
                             if checked("rev-parse", "--verify", "--quiet", b, missing_ok=True)), None)
    if not onto:
        sys.exit("cannot find the base branch: pass --onto")

    base = checked("merge-base", onto, old)
    commits = checked("rev-list", "--reverse", f"{base}..{old}", empty_ok=True).split()
    if not commits:
        sys.exit(f"{branch} has no commits on top of {onto}")

    def unpublished():  # checked again right before the branch moves: a push can land while it waits or signs
        r = git(repo, "rev-list", f"{base}..{old}", "--not", "--remotes")
        if r.returncode != 0:
            sys.exit(f"refused: could not check whether commits of {branch} are already on a remote; nothing changed")
        if len(r.stdout.split()) != len(commits):
            sys.exit(f"refused: commits of {branch} are already on a remote; re-signing would need a force-push")

    unpublished()
    merges = checked("rev-list", "--merges", f"{base}..{old}", empty_ok=True).split()
    wt = None
    for block in checked("worktree", "list", "--porcelain").split("\n\n"):
        lines = dict(l.split(" ", 1) for l in block.splitlines() if " " in l)
        if lines.get("branch") == f"refs/heads/{branch}":
            wt = Path(lines["worktree"])
    if wt and checked("status", "--porcelain", path=wt, empty_ok=True):
        sys.exit(f"refused: {wt} has uncommitted changes")
    print(f"{len(commits)} commit(s) of {branch} on top of {onto} ({base[:8]}):")
    print(checked("log", "--format=  %h %G? %an  %s", f"{base}..{old}"))
    print("(%G?: N = unsigned, G = good signature)")
    if merges:
        print(f"{len(merges)} merge commit(s): linearized (no merge commits on feature branches)")
    if not a.yes:
        if input("Re-sign them? [y/N] ").strip().lower() != "y":
            sys.exit("nothing changed")
    renv = dict(os.environ, **identity_env(cfg))
    key_owner = checked("config", "user.email", empty_ok=True, missing_ok=True)
    if cfg.get("git_email") and key_owner.lower() != cfg["git_email"].lower():
        print(f"warning: your active git profile is {key_owner}; its signing key may not match "
              f"{cfg['git_email']} (GitHub then shows the commits as unverified)")
    RUN.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="resign-", dir=RUN))
    work = tmp / "wt"  # the user's checkout is never touched: its HEAD follows the ref, the files stay identical
    try:
        checked("worktree", "add", "--quiet", "--detach", str(work), old, empty_ok=True)
        r = subprocess.run(["git", "-C", str(work), "-c", "rebase.updateRefs=false", "rebase", "--no-rebase-merges",
                            "--force-rebase", "--gpg-sign", base], env=renv)
        if r.returncode != 0:
            git(work, "rebase", "--abort")
            sys.exit(f"refused: re-signing {branch} onto {base[:8]} failed (see git above); nothing changed"
                     + (f"\nrebase it onto {onto} yourself, without merge commits, then run agent resign again"
                        if merges else ""))
        new = checked("rev-parse", "--verify", "HEAD^{commit}", path=work)
        if checked("rev-parse", f"{old}^{{tree}}") != checked("rev-parse", f"{new}^{{tree}}"):
            sys.exit("refused: the linear history would change the branch's files (a merge commit carried its own "
                     "changes); nothing changed")
        if checked("rev-list", "--merges", f"{base}..{new}", empty_ok=True):
            sys.exit("refused: the re-signed history still has merge commits; nothing changed")
        unpublished()
        if git(repo, "update-ref", "-m", "agent resign", f"refs/heads/{branch}", new, old).returncode != 0:
            sys.exit(f"refused: {branch} moved meanwhile; nothing changed")
    finally:
        git(repo, "worktree", "remove", "--force", str(work))
        shutil.rmtree(tmp, ignore_errors=True)
    preview = git(repo, "log", "--format=  %h %G? %s", f"{base}..{new}")
    if preview.returncode == 0:
        print(preview.stdout.rstrip())
    print(f"re-signed {branch}; push when ready")


def cmd_routing(a):
    if a.action == "clear":
        marks = down_marks()
        # by key or as shown (mark_label); `opencode` clears every provider, `opencode@<provider>` one of them
        hit = lambda k: any(x == a.key or x.startswith((a.key + "/", a.key + "@")) for x in (k, mark_label(k)))
        keep = {k: v for k, v in marks.items() if a.key and not hit(k)}
        DOWN_FILE.write_text(json.dumps(keep, indent=2)) if RUN.exists() else None
        print(f"cleared {len(marks) - len(keep)} mark(s)")
        return
    cfg = load_project(a.project) if a.project else None
    if a.project and not cfg:
        sys.exit(f"no such project: {a.project}")
    marks = down_marks()
    default = default_routing()
    local, problem = (None, None) if a.markdown else local_routing()  # models.md always shows the shared file
    r = local or default
    if problem:
        print(f"routing: {problem}; showing {ROUTING_FILE}, which the server uses meanwhile", file=sys.stderr)
    elif local:
        print(f"Routing: {ROUTING_LOCAL_FILE} (machine-local; replaces {ROUTING_FILE})")
        for w in routing_gaps(local, default):
            print(f"  warning: {w}")
    if a.markdown:
        print("| Role | Slot | Priority (first = preferred) |\n|---|---|---|")
    for role, slots in (r.get("roles") or {}).items():
        for slot in slots:
            cs = candidates(role, slot, cfg["name"] if cfg else None, rules=r)
            if a.markdown:
                print(f"| {role} | {slot} | " + " → ".join(
                    f"{c['harness']} `{c['provider'] + '/' if c.get('provider') else ''}{c['model']}`"
                    + (f" {c['effort']}" if c.get("effort") else "") for c in cs) + " |")
                continue
            parts = []
            for c in cs:
                tag = ""
                if cfg and harness_refusal(c["harness"], cfg, role):
                    tag = " [refused here]"
                elif is_down(c, marks):
                    m = is_down(c, marks)
                    tag = f" [down: {m['kind']} until {dt.datetime.fromtimestamp(m['until']):%H:%M}]"
                parts.append(ckey(c) + tag)
            print(f"{role + '.' + slot:<20} " + "  →  ".join(parts))
    if a.markdown:
        rules = r.get("constraints") or {}
        if rules:
            print("\nConstraints: " + "; ".join(f"`{k}` " + ", ".join(f"{x} {y}" for x, y in v.items())
                                               for k, v in rules.items()))
        return
    if marks:
        print("\nDown now:")
        for k, v in marks.items():
            print(f"  {mark_label(k):<28} {v['kind']:<6} until {dt.datetime.fromtimestamp(v['until']):%H:%M}  {v['reason'][:100]}")
        print(f"(clear with `{SELF} routing clear [<harness>]`)")
    if problem:
        sys.exit(1)


def cmd_usage(a):
    if a.target and JOB_ID.match(a.target):
        d = find_job(a.target)
        if not d:
            sys.exit(f"no job {a.target}")
        pairs = task_jobs(d.parent.name, root=a.target)
    elif a.target:
        name = Path(a.target).name
        hits = [p for p in LOGS.glob(f"*/tasks/{name}")] if not a.project else [LOGS / a.project / "tasks" / name]
        hits = [h for h in hits if h.exists()]
        if len(hits) != 1:
            sys.exit(f"task file {name}: {'not found' if not hits else 'in several projects, pass --project'}")
        pairs = task_jobs(hits[0].parent.parent.name, task=name)
    else:
        sys.exit("give an orchestrator job id or a task file name")
    s = summarize(pairs)
    print(json.dumps(s, indent=2) if a.json else usage_text(s))


def cmd_check(a):
    d = find_job(a.id)
    if not d:
        sys.exit(f"no such job: {a.id}")
    problems = pipeline_problems(d.parent.name, a.id)
    print("\n".join(f"pipeline rule: {p}" for p in problems) or "no pipeline-rule problems")
    sys.exit(1 if problems else 0)


def cmd_stats(a):
    projects = [a.project] if a.project else [c["name"] for c in all_projects()]
    if a.project and not load_project(a.project):
        sys.exit(f"no such project: {a.project}")
    rows = collect(projects, a.days)
    if a.json:
        print(json.dumps(rows, indent=2))
    else:
        print(stats_text(rows, (a.project or "all projects") + (f", last {a.days} days" if a.days else "")))


def cmd_quota(a):
    if a.probe:
        w = RUN / "probe"
        w.mkdir(parents=True, exist_ok=True)
        print("probing claude (haiku) and codex (luna) with one tiny call each …", file=sys.stderr, flush=True)
        probe(w)
    if Path(AGY).exists():
        refresh_agy()
    refresh_codex()  # newest codex session on this machine: the quota is per account
    q = quota_view()
    print(json.dumps(q, indent=2) if a.json else quota_text(q))


def cmd_tail(a):
    d = find_job(a.id)
    if not d:
        sys.exit(f"no such job: {a.id}")
    color = sys.stdout.isatty() and not a.no_color
    job = json.loads(read(d / "job.json", "{}"))
    print(f"{job.get('role')} {job.get('harness')}/{job.get('model')} — {a.id}  [output: {output_mode(job)}]", flush=True)
    try:
        for k, text in follow(d, from_start=not a.new):
            if k == "tick":
                continue
            if k == "end":
                print(f"\n── job {text} ──")
                return
            for l in text.splitlines() or [""]:
                prefix = {"msg": "» ", "think": "~ ", "edit": "✎ ", "tool": "· ", "err": "! ", "info": "# "}.get(k, "")
                line = prefix + l
                print(f"\033[{ANSI[k]}m{line}\033[0m" if color else line, flush=True)
    except KeyboardInterrupt:
        pass
    except BrokenPipeError:  # e.g. piped into head
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def cmd_ui(a):
    import urllib.error
    import urllib.parse
    import urllib.request
    base = f"http://127.0.0.1:{a.port}/"
    if a.preview is not None:
        if not valid_branch(a.preview):
            sys.exit(f"invalid branch name: {a.preview}")
        url = base + "preview/" + urllib.parse.quote(a.preview, safe="/") + "/"
        try:
            with urllib.request.urlopen(base + "api/jobs", timeout=2):
                pass
        except OSError as e:
            sys.exit(f"live UI server not reachable at {base} ({e}); start it first")
        try:
            with urllib.request.urlopen(url, timeout=10):
                pass
        except urllib.error.HTTPError as e:
            e.close()
            sys.exit(f"preview unavailable for branch {a.preview} (HTTP {e.code})")
        except OSError as e:
            sys.exit(f"preview check failed for branch {a.preview}: {e}")
        print(url)
        if not a.no_open:
            subprocess.run(["open", url])
        return
    url = base
    try:
        with urllib.request.urlopen(url + "api/jobs", timeout=2):
            pass
        print(url)
        if not a.no_open:
            subprocess.run(["open", url])
        return
    except OSError:
        pass
    print(f"{url}  (server UI not reachable; serving from this process, Ctrl-C to stop)")
    srv = start_ui(a.port)
    if not srv:
        sys.exit(f"port {a.port} is busy")
    if not a.no_open:
        subprocess.run(["open", url])
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


def is_managed():
    """The login service exists and runs this hub (a test hub must never stop or start the real service)."""
    try:
        return plistlib.loads(PLIST.read_bytes()).get("WorkingDirectory") == str(HOME)
    except (OSError, ValueError):
        return False


def launchctl(*args):
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def cmd_server(a):
    pid = server_pid()
    domain = f"gui/{os.getuid()}"
    if a.action == "install":
        RUN.mkdir(parents=True, exist_ok=True)
        PLIST.parent.mkdir(parents=True, exist_ok=True)
        plist = {
            "Label": LABEL,
            "ProgramArguments": [sys.executable, str(SELF), "server", "run"],
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},  # restart after a crash, not after a clean stop
            "WorkingDirectory": str(HOME),
            "EnvironmentVariables": {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(Path.home()),
                                     "AGENT_HUB": str(HOME)},  # the hub this service runs, also a non-default one
            "StandardOutPath": str(SERVER_LOG), "StandardErrorPath": str(SERVER_LOG),
        }
        if pid and not launchctl("print", f"{domain}/{LABEL}").returncode == 0:
            os.kill(pid, signal.SIGTERM); time.sleep(3)  # replace a manually started server
        PLIST.write_bytes(plistlib.dumps(plist))
        launchctl("bootout", f"{domain}/{LABEL}")
        r = launchctl("bootstrap", domain, str(PLIST))
        print(f"installed {PLIST}" if r.returncode == 0 else f"bootstrap failed: {r.stderr.strip()}")
    elif a.action == "uninstall":
        launchctl("bootout", f"{domain}/{LABEL}")
        PLIST.unlink(missing_ok=True)
        print("uninstalled")
    elif a.action == "status":
        managed = is_managed()
        print(f"server: {'running, pid ' + str(pid) if pid else 'stopped'}"
              f"{' (login service)' if managed else ''}; log {SERVER_LOG}")
    elif a.action == "reload":
        if not pid:
            sys.exit("server is not running")
        if not is_managed():
            sys.exit("reload needs the login service (it restarts the server); use restart")
        os.kill(pid, signal.SIGHUP)
        for _ in range(30):
            time.sleep(1)
            new = server_pid()
            if new and new != pid:
                print(f"reloaded: pid {pid} → {new}; running jobs were adopted")
                return
        print(f"sent reload to {pid}; check `agent server status`")
    elif a.action == "restart":
        a.action = "stop"; cmd_server(a)
        for _ in range(120):  # the old process may still be stopping its jobs (up to KILL_GRACE per signal each)
            if not server_pid():
                break
            time.sleep(1)
        if server_pid():
            sys.exit(f"the old server (pid {server_pid()}) is still shutting down; run `agent server start` once "
                     "`agent server status` shows it stopped")
        a.action = "start"; cmd_server(a)
    elif a.action == "stop" and a.drain and pid:
        DRAIN.write_text(now().isoformat())
        print(f"draining: no new jobs start; waiting up to {a.timeout} s for running jobs to finish …", flush=True)
        end = time.time() + a.timeout
        while server_pid() and time.time() < end:
            time.sleep(2)
        if server_pid():
            DRAIN.unlink(missing_ok=True)
            sys.exit("jobs still running; drain cancelled, server keeps running")
        if is_managed():
            launchctl("bootout", f"{domain}/{LABEL}")
        print("drained and stopped")
    elif a.action == "stop":
        if is_managed():
            launchctl("bootout", f"{domain}/{LABEL}")
            print("stopped the login service (it starts again at next login, or with `agent server start`)")
        elif pid:
            os.kill(pid, signal.SIGTERM)
            print(f"stopped {pid}")
        else:
            print("not running")
    elif a.action == "start":
        if pid:
            print(f"already running, pid {pid}")
        elif is_managed():
            r = launchctl("bootstrap", domain, str(PLIST))
            print("started the login service" if r.returncode == 0 else f"failed: {r.stderr.strip()}")
        else:
            RUN.mkdir(parents=True, exist_ok=True)
            p = subprocess.Popen([sys.executable, str(SELF), "server", "run"], start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=open(SERVER_LOG, "a"), stderr=subprocess.STDOUT)
            time.sleep(1)
            print(f"started, pid {p.pid}" if p.poll() is None else f"failed to start, see {SERVER_LOG}")
    elif a.action == "run":
        serve()


def cmd_status(a):
    cmd_server(argparse.Namespace(action="status"))
    for cfg in all_projects():
        sts = [read(s).strip() for s in JOBS.glob(f"{cfg['name']}/*/status")]
        print(f"\n{cfg['name']}{' (paused)' if cfg['paused'] else ''}: "
              f"{sts.count('queued')} queued, {sts.count('running')} running, limit {cfg['parallel']}")
        for st in sorted(JOBS.glob(f"{cfg['name']}/*/status")):
            if read(st).strip() == "running":
                j = json.loads(read(st.parent / "job.json", "{}"))
                print(f"  ▶ {st.parent.name} turn {j.get('turn', 1)}  {j.get('harness')}/{j.get('model')}  "
                      f"{j.get('task', '')[:50]}")


def main():
    ap = argparse.ArgumentParser(prog="agent", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("project")
    s.add_argument("action", choices=["add", "list", "set", "pause", "resume", "remove"])
    s.add_argument("target", nargs="?", help="repo path for add, project name otherwise")
    s.add_argument("--name"); s.add_argument("--parallel", type=int); s.add_argument("--orchestrators", type=int)
    s.add_argument("--timeout", type=int, help="minutes per job turn")
    s.add_argument("--orchestrator-timeout", type=int, help="minutes per orchestrator turn (default 3 × --timeout)")
    s.add_argument("--design-approval", choices=["auto", "owner", "user"],
                   help="default for this project: who picks the design option (auto = orchestrator)")
    s.add_argument("--git-email", help="author/committer address for agent commits in this repo (required for implementers)")
    s.add_argument("--git-name", help="author/committer name for agent commits (default: user.name at registration)")
    s.add_argument("--local-services", choices=["on", "off"],
                   help="the user runs the project's services (Docker) on localhost: codex jobs get loopback network "
                        "access in their sandbox, and every agent is told to use them and never to run docker")
    s.add_argument("--allow-signing", choices=["yes", "no"], help="same as --signing agent / block")
    s.add_argument("--signing", choices=["block", "agent", "later"],
                   help="commits when commit.gpgSign=true: block the job (default), let agents sign (cached passphrase), "
                        "or later: agents commit unsigned and the user runs `agent resign` before pushing")
    s.add_argument("--tags", metavar="A,B", help="add/set: the project's tags, replacing the old ones ('' clears); "
                   "local.json tag_policies attach harness bans to tags; work repositories always keep the tag work")
    s.add_argument("--add-tag", action="append", metavar="TAG", help="add/set: add tags (repeat or comma-separate)")
    s.add_argument("--remove-tag", action="append", metavar="TAG", help="set: remove tags (repeat or comma-separate)")
    s.add_argument("--tag", action="append", metavar="TAG", help="list: only projects with any of these tags")
    s.set_defaults(fn=cmd_project)
    s = sub.add_parser("server")
    s.add_argument("action", choices=["install", "uninstall", "start", "stop", "restart", "reload", "status", "run"])
    s.add_argument("--drain", action="store_true", help="stop/restart: start nothing new, wait for running jobs to finish")
    s.add_argument("--timeout", type=int, default=7200, help="--drain: seconds to wait (default 7200)")
    s.set_defaults(fn=cmd_server)
    s = sub.add_parser("status"); s.set_defaults(fn=cmd_status)
    s = sub.add_parser("delegate")
    s.add_argument("role"); s.add_argument("--repo", default=".")
    s.add_argument("--branch")
    s.add_argument("--harness", choices=["codex", "agy", "opencode", "claude-code"],
                   help="omit with --model: config/routing.json picks (see `agent routing`)")
    s.add_argument("--model"); s.add_argument("--effort")
    s.add_argument("--slot", help="routing slot, default main (architect, implementer, researcher: helper; reviewer: "
                   "second, third); with --harness/--model the forced model fills that slot and its rules apply")
    s.add_argument("--pipeline", help="orchestrator only: blocks joined by '>' or a preset, e.g. "
                   "'explore:2 > design:pair > implement:pair > review:pair > fix:2' (feature-dev, Pipelines); forced")
    s.add_argument("--track", choices=list(PRESETS), help="orchestrator only: a preset pipeline (same as --pipeline <preset>)")
    s.add_argument("--design-approval", choices=["auto", "owner", "user"],
                   help="orchestrator only: who picks the design option — auto (orchestrator), owner (project-owner), user")
    s.add_argument("--prefer", action="append", metavar="FAMILIES",
                   help="routed jobs try candidates of these model families first (routing.json order inside), e.g. "
                        "'claude' or 'implementer=claude,architect=gemini'; child jobs inherit it; rules still hold")
    s.add_argument("--avoid", action="append", metavar="FAMILIES",
                   help="routed jobs try candidates of these families last (fallback only, not forbidden); same form")
    s.add_argument("--task", required=True); s.add_argument("--inputs", nargs="*", default=[])
    s.set_defaults(fn=cmd_delegate)
    s = sub.add_parser("reply"); s.add_argument("id"); s.add_argument("message")
    s.add_argument("--inputs", nargs="*", default=[])
    s.add_argument("--full", action="store_true", help="a reviewer re-reviews the whole branch (default: verifies fixes)")
    s.set_defaults(fn=cmd_reply)
    s = sub.add_parser("wait"); s.add_argument("ids", nargs="+")
    s.add_argument("--timeout", type=int, default=540); s.add_argument("--max-chars", type=int, default=8000)
    s.set_defaults(fn=cmd_wait)
    s = sub.add_parser("jobs"); s.add_argument("--project"); s.add_argument("--last", type=int, default=20)
    s.set_defaults(fn=cmd_jobs)
    s = sub.add_parser("cancel"); s.add_argument("id"); s.set_defaults(fn=cmd_cancel)
    s = sub.add_parser("report", help="Canvas report of an accepted branch (project-owner): orchestrator id or branch")
    s.add_argument("target"); s.set_defaults(fn=cmd_report)
    s = sub.add_parser("resign", help="re-sign the unpushed commits of a branch (signing: later projects); run by the user")
    s.add_argument("project"); s.add_argument("--branch"); s.add_argument("--onto", help="base, default origin/HEAD")
    s.add_argument("--yes", action="store_true"); s.set_defaults(fn=cmd_resign)
    s = sub.add_parser("routing", help="show the routing table (config/routing.json) and harnesses marked down")
    s.add_argument("action", nargs="?", choices=["show", "clear"], default="show"); s.add_argument("key", nargs="?")
    s.add_argument("--project"); s.add_argument("--markdown", action="store_true"); s.set_defaults(fn=cmd_routing)
    s = sub.add_parser("usage", help="resources a task used: tokens and cost per provider, time per role and model")
    s.add_argument("target", nargs="?", help="orchestrator (or any root) job id, or a task file name")
    s.add_argument("--project"); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_usage)
    s = sub.add_parser("check", help="pipeline rules the server checks when an orchestrator finishes (reviews and fix "
                       "confirmations, pipeline hint, size budget); exit 1 if one is broken")
    s.add_argument("id", help="orchestrator job id"); s.set_defaults(fn=cmd_check)
    s = sub.add_parser("stats", help="role statistics: findings that held up, success rates, rework, cost")
    s.add_argument("--project"); s.add_argument("--days", type=int); s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_stats)
    s = sub.add_parser("quota", help="used share of the 5-hour and 7-day windows: claude-code, codex, agy")
    s.add_argument("--probe", action="store_true", help="one tiny claude and codex call for fresh values")
    s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_quota)
    s = sub.add_parser("tail", help="follow a job's harness output live, readable")
    s.add_argument("id"); s.add_argument("--new", action="store_true", help="only output from now on")
    s.add_argument("--no-color", action="store_true"); s.set_defaults(fn=cmd_tail)
    s = sub.add_parser("ui", help="open the read-only web UI (served by the login service on 127.0.0.1)")
    s.add_argument("--port", type=int, default=UI_PORT or 8765); s.add_argument("--no-open", action="store_true")
    s.add_argument("--preview", metavar="BRANCH", help="preview bin/ui.html from a local agent-hub branch")
    s.set_defaults(fn=cmd_ui)
    a = ap.parse_args()
    problem = work_policy()["problem"]
    if problem:  # nothing that starts work or classifies a project; reading, stopping and cancelling still work
        if a.fn in (cmd_delegate, cmd_reply, cmd_report) or (a.fn is cmd_project and (
                a.action == "add" or (a.action == "set" and (a.tags is not None or a.add_tag or a.remove_tag)))):
            sys.exit(f"refused: {problem}")
        print(f"warning: {problem}; jobs are blocked until it is fixed", file=sys.stderr)
    a.fn(a)
