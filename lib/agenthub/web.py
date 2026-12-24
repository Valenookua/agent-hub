"""Read-only local web UI."""
import contextlib
import html
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from .config import *  # noqa: F401,F403
from .harness import *  # noqa: F401,F403
from .jobs import *  # noqa: F401,F403
from .live import *  # noqa: F401,F403
from .projects import *  # noqa: F401,F403
from .prompts import *  # noqa: F401,F403
from .routing import *  # noqa: F401,F403
from .stats import *  # noqa: F401,F403
from .usage import *  # noqa: F401,F403
from .usage import _load
from .util import *  # noqa: F401,F403


def job_view(d, job):
    return {**job_summary(d, job), "ran_on": job_branch(d.parent.name, job)}


def job_detail(project, job_id):
    if not JOB_ID.match(job_id or "") or "/" in project or project.startswith("."):
        return None
    d = JOBS / project / job_id
    job = load_job(d)
    if job is None:
        return None
    hist = sorted((d / "history").glob("turn-*.md"), key=lambda f: (int(f.name.split("-")[1]), f.name))
    return {**job_view(d, job), "job": job, "prompt": read(d / "prompt.md")[:200000],
            "result": read(d / "result.md")[:200000], "progress": read(d / "progress.md")[-20000:],
            "history": [{"name": f.name, "text": read(f)[:100000]} for f in hist],
            "run_log": tail(d / "run.log"), "activity": activity(d, job),
            "children": sorted(c.name for c in d.parent.iterdir()
                               if c.is_dir() and (load_job(c) or {}).get("parent") == job_id),
            "commits": job_commits(job)}


def job_commits(job):
    """`git log --stat` of the commits a writing job made (first turn's HEAD .. HEAD after its last turn)."""
    start = job.get("head_first") or job.get("head_before")
    if not start or not job.get("repo"):
        return None
    end, note = job.get("head_after"), ""
    if not end:  # running, or finished before head_after was recorded: up to the branch tip
        end, note = job.get("branch") or "HEAD", "(up to the current branch tip: may include later jobs' commits)\n\n"
    r = git(job.get("workdir") or job["repo"], "log", "--stat", "--date=format:%Y-%m-%d %H:%M",
            "--format=commit %h  %ad  %an%n    %s%n%n%w(0,4,4)%b", f"{start}..{end}", "-n", "50")
    if r.returncode:
        r = git(job["repo"], "log", "--stat", "--date=format:%Y-%m-%d %H:%M",
                "--format=commit %h  %ad  %an%n    %s%n%n%w(0,4,4)%b", f"{start}..{end}", "-n", "50")
    return (note + (r.stdout.strip() or "(no commits)"))[:40000] if not r.returncode else None


def task_pipeline(project, name, text, root=None):
    """The task's pipeline: forced by the orchestrator job (--pipeline/--track) or by a `Pipeline:`/`Track:` line in
    the brief, else the orchestrator's choice (`Pipeline:` lines in `### Pipeline`; the last one wins). With root,
    only that orchestrator can force it (not an earlier one of the task), with or without a task file."""
    first = how = None
    for f in [JOBS / project / root / "job.json"] if root else sorted((JOBS / project).glob("*-orchestrator-*/job.json")):
        if (j := load_job(f.parent)) is None:
            continue
        if root or job_task_files(project, j, name):
            p = j.get("pipeline") or PRESETS.get(j.get("track") or "")
            if p:
                first, how = p, "forced by project-owner"
    lines, bad = [], None
    for m in re.finditer(r"^[*_\s-]*(Pipeline|Track)[*_]*:[*_]*\s*`?([^`\n]+?)`?\s*(?:[—-]\s.*)?$", text, re.M | re.I):
        try:
            lines.append(parse_pipeline(m.group(2).strip().strip("*_").split()[0] if m.group(1).lower() == "track"
                                        else m.group(2).strip().strip("*_"), legacy=True)[0])
        except ValueError as e:  # shown as written when no valid line exists; the last one wins
            bad = (m.group(2).strip(), str(e).split(";")[0])
    if not first and lines:
        first = lines[0]
        how = "forced in the brief" if re.search(r"^[*_\s-]*(Pipeline|Track)[*_]*:", text.split("### Pipeline")[0], re.M | re.I) \
            else "chosen by the orchestrator"
    if not first and bad:
        return {"pipeline": None, "preset": None, "how": bad[1], "raw": bad[0], "changed": False, "started_as": None}
    if not first:  # tasks from before pipelines: the report's `### Track` section names the track
        m = re.search(r"^###\s*Track\b(.*?)(?=^#{1,3}\s|\Z)", text, re.M | re.S | re.I)
        named = (re.findall(r"\b(light|standard|heavy)\b", m.group(1), re.I) if m else []) \
            or re.findall(r"\b(light|standard|heavy) track\b", text, re.I)
        if named:
            p = PRESETS[named[-1].lower()]
            return {"pipeline": p, "preset": named[-1].lower(), "how": "track (before pipelines)", "changed": False,
                    "started_as": p}
    if not first:
        return {"pipeline": None, "preset": None, "how": "not chosen yet", "changed": False, "started_as": None}
    final = lines[-1] if lines else first
    preset = next((k for k, v in PRESETS.items() if v == final), None)
    return {"pipeline": final, "preset": preset, "how": how, "changed": final != first, "started_as": first}


DECISION = re.compile(r"^#{2,3}[ \t][^\n]*?(?<!not )\b(accepted|rejected)\b[^\n]*\(project-owner"
                      r"|^## Acceptance \(project-owner[^)\n]*\)[ \t]*\n(?:[ \t]*\n)*[ \t]*(?:[-*][ \t]*)?\**(accepted|rejected)\b",
                      re.M | re.I)


def task_status(text):
    """The Status: line under the title is the task's status. Older orchestrators appended new
    Status: lines instead of editing it, so the last one counts unless the header already says
    done or rejected (the project-owner's acceptance is final). A task reopened by an owner reply keeps
    `Status: in-progress`: an owner decision (an accepted/rejected heading, or an Acceptance section that starts
    with one) after the last Status: line wins."""
    found = list(re.finditer(r"^Status:\s*([\w-]+)", text, re.M))
    if not found:
        return None
    if found[0][1] in ("done", "rejected"):
        return found[0][1]
    decision = next(reversed(list(DECISION.finditer(text))), None)
    if decision and decision.start() > found[-1].start():
        return "done" if (decision[1] or decision[2]).lower() == "accepted" else "rejected"
    return found[-1][1]


def all_tasks():
    out = []
    for f in sorted(LOGS.glob("*/tasks/*.md")):
        text = read(f)
        title = next((l[2:].strip() for l in text.splitlines() if l.startswith("# ")), f.stem)
        out.append({"project": f.parent.parent.name, "file": f.name, "title": title,
                    **task_pipeline(f.parent.parent.name, f.name, text),
                    "status": task_status(text), "mtime": int(f.stat().st_mtime)})
    return out


def project_overview(project, days=None, branch=None):
    """A project's totals: the sum over its task files of agent usage <task file> (task_groups; a job in two tasks
    counts in both, untasked jobs not at all), each task scoped to the period and branch before adding up; findings
    as agent stats --project counts them."""
    scoped = {t: [p for p in ps if since_ok(p[1], days) and on_branch(*p, branch)]
              for t, ps in task_groups(project).items()}
    use, tasks = overview_totals(project, scoped, keep_empty=not days and branch is None)
    return {"project": project, "days": days, "branch": branch, "usage": use, "tasks": tasks,
            "findings_md": "\n".join(findings_table(collect([project], days, branch)))}


def overview_totals(project, scoped, keep_empty=False):
    """Usage and task counts over {task: [(dir, job)]} as the overview adds them up (wall time summed per task);
    a task without jobs counts only with keep_empty."""
    use = summarize([p for ps in scoped.values() for p in ps])
    use["wall_seconds"] = sum(summarize(ps)["wall_seconds"] for ps in scoped.values() if ps)
    states = [task_status(read(LOGS / project / "tasks" / t)) for t, ps in scoped.items() if ps or keep_empty]
    return use, {"total": len(states), "done": states.count("done"), "rejected": states.count("rejected"),
                 "open": sum(s not in ("done", "rejected") for s in states)}


def all_jobs():
    return sorted((job_view(d, job) for d in JOBS.glob("*/*") if (job := load_job(d)) is not None),
                  key=lambda r: r["id"], reverse=True)


_BAD_BRANCH_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")
_HEX_RE = re.compile(rb"^[0-9a-f]{40,64}$")
_BODY_RE = re.compile(r"<body\b[^>]*>", re.I)
_DEFAULT_CSP = "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'"
_PREVIEW_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"
)
# Published Canvas reports: scripts and styles inline only, nothing loaded or sent anywhere, a sandboxed opaque origin
_CANVAS_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; "
               "font-src data:; media-src data: blob:; connect-src 'none'; frame-src 'none'; worker-src 'none'; "
               "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'; sandbox allow-scripts")
_GIT_RO_ENV = {"GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0",
               "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
_GIT_RO_FLAGS = ("--no-optional-locks", "--no-replace-objects", "-c", "protocol.allow=never",
                 "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "core.fsmonitor=false")


def valid_branch(name, refs_ok=False):
    """True only for local branch names — never options, traversals, or refs outside refs/heads. refs_ok: a name
    like `refs/feature` is allowed (the branch refs/heads/refs/feature), for lookups that never pass it to git."""
    if not isinstance(name, str) or not (1 <= len(name.encode("utf-8")) <= 255):
        return False
    if name in ("HEAD", "@") or name.startswith("-") or (name.startswith("refs/") and not refs_ok) \
            or name.endswith(".") or ".." in name or "@{" in name:
        return False
    if _BAD_BRANCH_RE.search(name) or any(c.isspace() or not c.isprintable() for c in name):
        return False
    return all(part and not part.startswith(".") and not part.endswith(".lock") for part in name.split("/"))


_GIT_STRIP_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                  "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")


def _git_ro(repo, *args, timeout=5):
    """Bounded read-only git plumbing call returning bytes: no network, lazy fetch, replace refs, or locks."""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_STRIP_ENV}
    env.update(_GIT_RO_ENV)
    try:
        return subprocess.run(
            ["git", *_GIT_RO_FLAGS, "-C", str(repo), *args],
            capture_output=True, stdin=subprocess.DEVNULL, env=env, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _is_partial_clone(repo, git=_git_ro):
    """True (fail closed) if repo uses a promisor remote / partial clone or config cannot be read."""
    packs = repo / ".git" / "objects" / "pack"
    if (repo / ".git").is_dir() and packs.is_dir() and any(packs.glob("*.promisor")):
        return True
    r = git(repo, "config", "--get-regexp", r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter))$")
    if r is None or r.returncode not in (0, 1):
        return True
    if r.returncode == 0:
        for line in r.stdout.splitlines():
            k, _, v = line.partition(b" ")
            if not k.endswith(b".promisor") or v.strip().lower() not in (b"false", b"no", b"0", b"off"):
                return True
    return False


# Branches view: hardened git (nothing inherited from the server's environment, no global/system config, inert
# signature programs, no usable temp dir so git cannot even start one), every output capped, one deadline per request
_INERT = "/usr/bin/false"
_GIT_SAFE_FLAGS = ("--no-pager", *_GIT_RO_FLAGS, "-c", "log.showSignature=false",
                   *(x for k in ("gpg.program", "gpg.openpgp.program", "gpg.ssh.program", "gpg.x509.program")
                     for x in ("-c", f"{k}={_INERT}")))
_GIT_SAFE_ENV = {**_GIT_RO_ENV, "PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ALLOW_PROTOCOL": "", "TMPDIR": "/dev/null"}
_REF_CAP, _HDR_CAP, _AHEAD_MAX = 4 << 20, 4 << 20, 1000
_BASE_REFS = (b"refs/heads/main", b"refs/heads/master", b"refs/remotes/origin/HEAD")  # server.branch_lines' order
_OID_RE = re.compile(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?")  # sha1 or sha256, nothing in between
_LOG_REC = re.compile(rb"(" + _OID_RE.pattern + rb") ([GBUXYREN])")


def _feed(pipe, data):
    with contextlib.suppress(OSError):
        pipe.write(data)
    with contextlib.suppress(OSError):
        pipe.close()


def _git_capped(repo, args, cap, deadline, data=None, *, read_config=False):
    """Hardened, bounded git: minimal environment, inert signature programs, no transport, stdout capped at `cap`
    bytes, at most min(5 s, deadline); killed and reaped on overflow or timeout. `read_config` lets a read-only query
    inspect the effective Git configuration. CompletedProcess or None."""
    start = time.monotonic()
    end = min(start + 5.0, deadline)
    if end <= start:
        return None
    env = {**_GIT_SAFE_ENV, "GIT_CEILING_DIRECTORIES": str(repo.parent)}
    if read_config:
        del env["GIT_CONFIG_GLOBAL"], env["GIT_CONFIG_NOSYSTEM"]
        keys = ("HOME", "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM",
                "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")
        env.update({k: v for k, v in os.environ.items()
                    if k in keys or k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))})
    try:
        p = subprocess.Popen([shutil.which("git") or "git", *_GIT_SAFE_FLAGS, "-C", str(repo), *args],
                             stdin=subprocess.PIPE if data else subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, start_new_session=True, env=env)
    except OSError:
        return None
    out = bytearray()
    try:  # read with a deadline: a child that keeps stdout open (a wrapper's background process) cannot block it
        if data:
            threading.Thread(target=_feed, args=(p.stdin, data), daemon=True).start()
        with selectors.DefaultSelector() as sel:
            sel.register(p.stdout, selectors.EVENT_READ)
            while len(out) <= cap and (left := end - time.monotonic()) > 0 and sel.select(left):
                chunk = os.read(p.stdout.fileno(), min(65536, cap + 1 - len(out)))
                if not chunk:
                    p.wait(max(0.0, end - time.monotonic()))
                    return subprocess.CompletedProcess(p.args, p.returncode, bytes(out), b"") if p.returncode >= 0 else None
                out.extend(chunk)
    except subprocess.TimeoutExpired:
        pass
    finally:
        if p.returncode is None:  # timeout, overflow or error: kill the whole group before the leader is reaped
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(p.pid, signal.SIGKILL)
        p.wait(); p.stdout.close()
    return None


def _signed_headers(run, oids):
    """{oid: has a gpgsig/gpgsig-sha256 header} from one cat-file --batch, framed by git's sizes; None unless the
    output is exactly the requested commits, in order."""
    r = run(["cat-file", "--batch"], _HDR_CAP, b"".join(o + b"\n" for o in oids))
    if not r or r.returncode:
        return None
    buf, pos, out = r.stdout, 0, {}
    for oid in oids:
        nl = buf.find(b"\n", pos)
        head = buf[pos:nl].split(b" ") if nl >= 0 else []
        if len(head) != 3 or head[0] != oid or head[1] != b"commit" or not head[2].isdigit():
            return None
        start, size = nl + 1, int(head[2])
        if buf[start + size:start + size + 1] != b"\n":
            return None
        hdr = buf[start:start + size].split(b"\n\n", 1)[0]
        out[oid] = any(l.startswith((b"gpgsig ", b"gpgsig-sha256 ")) for l in hdr.split(b"\n"))
        pos = start + size + 1
    return out if pos == len(buf) else None


def _ahead_signing(run, base, tip):
    """{ahead, signing} of base..tip: {} when unknown (failed, malformed or more than _AHEAD_MAX commits), no signing
    when the header fallback fails or nothing is ahead."""
    r = run(["log", "--no-show-signature", "--no-patch", "--no-decorate", "--no-notes", "--no-color", "--no-ext-diff",
             "--no-textconv", f"--max-count={_AHEAD_MAX + 1}", "--format=%H %G?", "--end-of-options",
             f"{base}..{tip}", "--"], (_AHEAD_MAX + 1) * 68)
    lines = r.stdout.split(b"\n") if r and not r.returncode else None
    if lines is None or lines.pop() != b"":
        return {}
    recs = [_LOG_REC.fullmatch(l) for l in lines]
    if len(recs) > _AHEAD_MAX or not all(recs):
        return {}
    check = [m[1] for m in recs if m[2] in b"NE"]
    heads = _signed_headers(run, check) if check else {}
    if heads is None:
        return {"ahead": len(recs)}
    sig = [m[2] not in b"NE" or heads[m[1]] for m in recs]
    return {"ahead": len(recs),
            "signing": None if not sig else "signed" if all(sig) else "mixed" if any(sig) else "unsigned"}


def branch_git(repo, names, budget=10.0):
    """{name: state/ahead/signing} from local, read-only, bounded git; names in priority order (newest first).
    state: open (a local branch), gone (none), unknown (no readable repository, partial clone, failed or truncated
    ref listing, a name git cannot have). Branch names never reach git, only fixed arguments and validated oids.
    Signing = signature presence (%G? with inert verifiers, N/E settled by the commit header), not validity."""
    out = {n: {"state": "unknown", "ahead": None, "signing": None} for n in names}
    deadline = time.monotonic() + budget
    run = lambda args, cap, data=None: _git_capped(repo, args, cap, deadline, data)
    if not names or not repo:
        return out
    repo = Path(os.path.realpath(repo))
    # An invalid .git directory can make Git fall back to the parent repository. Its ceiling is a path list.
    if os.pathsep in str(repo.parent) or not (repo / ".git").exists() \
            or _is_partial_clone(repo, git=lambda _r, *a: run(list(a), 1 << 16)):
        return out
    r = run(["for-each-ref", "--format=%(objectname) %(refname)", "--end-of-options", "refs/heads",
             "refs/remotes/origin/HEAD"], _REF_CAP)
    if not r or r.returncode:
        return out
    refs = {ref: oid.decode() for oid, sep, ref in (l.partition(b" ") for l in r.stdout.split(b"\n"))
            if sep and _OID_RE.fullmatch(oid)}
    base = next((refs[b] for b in _BASE_REFS if b in refs), None)
    for n in names:
        if valid_branch(n, refs_ok=True):  # the name is only looked up in the listing, never passed to git
            tip = refs.get(b"refs/heads/" + n.encode())
            out[n]["state"] = "open" if tip else "gone"
            if tip and base:
                out[n].update(_ahead_signing(run, base, tip))
    return out


def _activity(j):
    """A job's latest timestamp: created, started, finished or any run's (requeued jobs keep theirs in runs)."""
    return max((x for x in (j.get("created"), j.get("started"), j.get("finished"),
                            *(r.get(k) for r in j.get("runs") or [] if isinstance(r, dict)
                              for k in ("started", "finished")))
                if isinstance(x, str)), default=None)


def project_branches(project):
    """Every branch the project's jobs ran on (job_branch, all time), newest activity first: per branch the
    overview's task counts, wall/agent time and costs (= project_overview(project, branch=b)), and its state:
    rejected (every task on it rejected), else branch_git's open (+ ahead, signing) / gone / unknown."""
    jobs = _load(project)
    ran = {i: b for i, j in jobs.items() if (b := job_branch(project, j)) is not None}
    buckets, last = {b: {} for b in ran.values()}, {}
    for t, ps in task_groups(project, jobs).items():  # one pass in task_groups' order: summarize rounds as it adds
        for p in ps:
            if (b := ran.get(p[0].name)) is not None:
                buckets[b].setdefault(t, []).append(p)
    for i, b in ran.items():
        last[b] = max(filter(None, (last.get(b), _activity(jobs[i]))), default=None)
    rows = []
    for b, scoped in buckets.items():
        use, tasks = overview_totals(project, scoped)
        rows.append({"branch": b, "last": last[b], "tasks": tasks, "wall_seconds": use["wall_seconds"],
                     **{k: use["totals"][k] for k in ("agent_seconds", "billed_usd", "plan_usd")},
                     "state": "rejected" if tasks["total"] and tasks["rejected"] == tasks["total"] else None,
                     "ahead": None, "signing": None})
    rows.sort(key=lambda r: (r["last"] or "", r["branch"]), reverse=True)  # before the git budget is spent
    git = branch_git((load_project(project) or {}).get("repo"), [r["branch"] for r in rows if not r["state"]])
    for r in rows:
        r.update(git.get(r["branch"], {}))
    return rows


def inject_preview_banner(page, branch, short_sha):
    label = f"preview {html.escape(branch, quote=True)}@{html.escape(short_sha, quote=True)}"
    banner = (
        '<div id="preview-banner" style="position:fixed;bottom:8px;right:8px;z-index:9999;'
        'background:#b7791f;color:#fff;padding:4px 10px;border-radius:6px;'
        'box-shadow:0 2px 8px rgba(0,0,0,.25);'
        'font:600 12px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace;'
        'display:flex;align-items:center;gap:10px">'
        f'<span>{label}</span><a href="/" style="color:#fff;text-decoration:underline">live UI</a></div>'
    )
    out, n = _BODY_RE.subn(lambda m: m.group(0) + banner, page, count=1)
    return out if n else banner + page


def preview_ui(branch, repo=None):
    """Read bin/ui.html straight from an exact local branch in git, with the preview banner, or None."""
    if not valid_branch(branch):
        return None
    repo = Path(repo) if repo is not None else UI_REPO
    if not (repo / ".git").exists() or _is_partial_clone(repo):
        return None
    ref = f"refs/heads/{branch}".encode("utf-8")
    r = _git_ro(repo, "for-each-ref", "--format=%(objectname) %(refname)", "--end-of-options", "refs/heads")
    if not r or r.returncode != 0:
        return None
    commit = None
    for line in r.stdout.splitlines():
        oid, sep, name = line.partition(b" ")
        if sep and name == ref and _HEX_RE.fullmatch(oid):
            commit = oid.decode("ascii")
            break
    if not commit:
        return None
    ls = _git_ro(repo, "ls-tree", "--end-of-options", commit, "--", "bin/ui.html")
    if not ls or ls.returncode != 0:
        return None
    entries = ls.stdout.strip().splitlines()
    if len(entries) != 1 or b"\t" not in entries[0]:
        return None
    meta, path = entries[0].split(b"\t", 1)
    mp = meta.split(b" ")
    if len(mp) != 3 or mp[0] not in (b"100644", b"100755") or mp[1] != b"blob" \
            or path != b"bin/ui.html" or not _HEX_RE.fullmatch(mp[2]):
        return None
    blob = _git_ro(repo, "cat-file", "blob", "--end-of-options", mp[2].decode("ascii"))
    if not blob or blob.returncode != 0:
        return None
    try:
        page = blob.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return inject_preview_banner(page, branch, commit[:7])


def make_ui_handler(port, repo=None):
    import http.server
    import urllib.parse
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _is_preview(self):
            raw = getattr(self, "path", "") or ""
            if not raw:
                parts = getattr(self, "raw_requestline", b"").split(None, 2)
                raw = parts[1].decode("latin-1", "ignore") if len(parts) >= 2 else ""
            p = raw.split("?", 1)[0]
            return p == "/preview" or p.startswith("/preview/")

        def end_headers(self):
            if self._is_preview():
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", _PREVIEW_CSP)
            super().end_headers()

        def send(self, code, body, ctype):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if not self._is_preview():
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", _DEFAULT_CSP)
            self.end_headers()
            self.wfile.write(data)

        def send_report(self, body):
            """A published Canvas page with its own headers, each once (not send()'s CSP)."""
            self.send_response(200)
            for k, v in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body))),
                         ("Content-Security-Policy", _CANVAS_CSP), ("X-Content-Type-Options", "nosniff"),
                         ("Referrer-Policy", "no-referrer"), ("Cache-Control", "no-store")):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def stream(self, project, job_id):
            if not JOB_ID.match(job_id or "") or "/" in project or project.startswith("."):
                return self.send(404, "{}", "application/json")
            d = JOBS / project / job_id
            if not (d / "job.json").exists():
                return self.send(404, "{}", "application/json")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            last, t_end = time.time(), time.time() + 3600
            try:
                for k, text in follow(d):
                    if k == "tick":
                        if time.time() - last > 15:
                            self.wfile.write(b": ping\n\n"); self.wfile.flush(); last = time.time()
                        if time.time() > t_end:
                            return
                        continue
                    ev = "end" if k == "end" else "message"
                    self.wfile.write(f"event: {ev}\ndata: {json.dumps({'k': k, 't': text})}\n\n".encode())
                    self.wfile.flush(); last = time.time()
                    if k == "end":
                        return
            except (BrokenPipeError, ConnectionResetError):
                return

        def do_GET(self):
            if self.headers.get("Host") not in hosts:  # blocks DNS rebinding from web pages
                return self.send(403, "forbidden", "text/plain")
            raw_path = self.path.split("?", 1)[0]
            u = urllib.parse.urlsplit(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            origin, site = self.headers.get("Origin"), self.headers.get("Sec-Fetch-Site")
            if u.path.startswith("/api/") and (origin not in (None, *(f"http://{h}" for h in hosts))
                                               or site not in (None, "same-origin", "none")):
                return self.send(403, "forbidden", "text/plain")  # another site's page (or a sandboxed one: null)
            try:
                if raw_path.startswith("/canvas/"):
                    from .report import report_page
                    parts = raw_path.split("/")  # "", "canvas", project, reporter id, lang, "index.html"
                    page = len(parts) == 6 and parts[5] == "index.html" and report_page(*parts[2:5])
                    return self.send_report(page) if page else self.send(404, "not found", "text/plain")
                if u.path == "/api/reports":
                    from .report import report_versions
                    return self.send(200, json.dumps(report_versions(q.get("project", ""), q.get("branch", ""))),
                                     "application/json")
                if u.path == "/":
                    return self.send(200, read(UI_FILE) or "ui.html missing", "text/html; charset=utf-8")
                if raw_path.startswith("/preview/"):
                    raw = raw_path[len("/preview/"):]
                    if raw.endswith("/"):
                        raw = raw[:-1]
                    try:
                        branch = urllib.parse.unquote(raw, errors="strict")
                    except UnicodeDecodeError:
                        return self.send(404, "not found", "text/plain")
                    page = preview_ui(branch, repo=repo)
                    if page is None:
                        return self.send(404, "not found", "text/plain")
                    return self.send(200, page, "text/html; charset=utf-8")
                if u.path in ("/favicon.svg", "/favicon.ico"):  # Chrome also asks for /favicon.ico on its own
                    return self.send(200, read(FAVICON_FILE), "image/svg+xml")
                if u.path == "/api/jobs":
                    projects = [{"name": c["name"], "paused": c["paused"], "tags": t, "work": "work" in t,
                                 "parallel": c["parallel"]} for c in all_projects() for t in [project_tags(c)]]
                    return self.send(200, json.dumps({"projects": projects, "jobs": all_jobs(), "tasks": all_tasks(),
                                                      "server": server_pid(), "quota": quota_view()}), "application/json")
                if u.path == "/api/stream":
                    return self.stream(q.get("project", ""), q.get("id", ""))
                branch = q.get("branch") or None
                if u.path in ("/api/task", "/api/overview") and branch is not None and len(branch) > 255:
                    return self.send(400, "{}", "application/json")
                if u.path == "/api/task":
                    proj, name = q.get("project", ""), q.get("name", "")
                    f = LOGS / proj / "tasks" / name
                    if "/" in proj or proj.startswith(".") or not TASK_NAME.match(name) or not f.exists():
                        return self.send(404, "{}", "application/json")
                    pairs = [p for p in task_jobs(proj, task=name) if on_branch(*p, branch)]
                    use = summarize(pairs)
                    return self.send(200, json.dumps({"project": proj, "file": name, "path": str(f), "text": read(f),
                                                      "branch": branch, "usage": use, "usage_md": usage_text(use),
                                                      "findings": task_findings(proj, pairs)}),
                                     "application/json")
                if u.path in ("/api/overview", "/api/branches"):
                    proj = q.get("project", "")
                    if not proj or "/" in proj or proj.startswith(".") or not (load_project(proj) or (JOBS / proj).is_dir()):
                        why = {"error": "unknown project" if proj else "project required"}
                        return self.send(404, json.dumps(why) if u.path == "/api/overview" else "{}", "application/json")
                    if u.path == "/api/branches":
                        return self.send(200, json.dumps({"project": proj, "branches": project_branches(proj)}),
                                         "application/json")
                    days = int(q["days"]) if q.get("days", "").isdigit() else None
                    return self.send(200, json.dumps(project_overview(proj, days, branch)), "application/json")
                if u.path == "/api/stats":
                    proj = q.get("project", "")
                    names = [proj] if proj and load_project(proj) else [c["name"] for c in all_projects()]
                    days = int(q["days"]) if q.get("days", "").isdigit() else None
                    rows = collect(names, days)
                    return self.send(200, json.dumps({"md": stats_text(rows, ", ".join(names), models=False),
                                                      "models": per_model(rows)}), "application/json")
                if u.path == "/api/job":
                    det = job_detail(q.get("project", ""), q.get("id", ""))
                    if det is None:
                        return self.send(404, "{}", "application/json")
                    return self.send(200, json.dumps(det), "application/json")
            except Exception as e:  # noqa: BLE001
                return self.send(500, str(e), "text/plain")
            self.send(404, "not found", "text/plain")
    return H


def start_ui(port, repo=None):
    import http.server
    import threading
    try:
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), make_ui_handler(port, repo=repo))
    except OSError as e:
        log(f"ui not started on port {port}: {e}")
        return None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"ui http://127.0.0.1:{port}/")
    return srv
