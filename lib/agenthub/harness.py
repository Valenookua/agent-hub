"""Command lines per harness, work directories, collecting results."""
import hashlib
import json
from pathlib import Path

from .config import *  # noqa: F401,F403
from .jobs import *  # noqa: F401,F403
from .projects import *  # noqa: F401,F403
from .prompts import *  # noqa: F401,F403
from .routing import *  # noqa: F401,F403
from .util import *  # noqa: F401,F403


def workdir_for(job):
    """Jobs with a branch work in that branch's worktree (shared by implementer and reviewers); others in the repo,
    and so do a reporter and its stages: they read the recorded commits through git and need no checkout."""
    repo = Path(job["repo"])
    if not repo.is_dir():
        raise RuntimeError(f"repository {repo} does not exist")
    if not job.get("branch") or job.get("role") == "reporter" or job.get("report_step"):
        return repo
    branch = job["branch"]
    wt = WORKTREES / job["project"] / slug(branch)
    # A colliding branch can occupy the plain slug. Replies keep the path used before within these two choices.
    alternate = wt.with_name(f"{wt.name}-{hashlib.sha1(branch.encode()).hexdigest()[:8]}")
    previous = Path(job.get("workdir") or "")
    started = has_started(job)
    if started and previous in (wt, alternate):
        wt = previous
    elif wt.is_dir():
        if git(wt, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip() == branch:
            return wt
        wt = alternate
    if wt.is_dir():
        if git(wt, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip() != branch:
            raise RuntimeError(f"worktree {wt} holds another branch, not {branch}")
        return wt
    if started:
        raise RuntimeError(f"its worktree {wt} no longer exists (earlier turns of this job ran there); "
                           f"delegate a new job on {branch}")
    wt.parent.mkdir(parents=True, exist_ok=True)
    exists = git(repo, "rev-parse", "--verify", "--quiet", branch).returncode == 0
    r = git(repo, "worktree", "add", str(wt), *([branch] if exists else ["-b", branch]))
    if r.returncode != 0:
        raise RuntimeError(f"git worktree add failed: {r.stderr.strip()}")
    return wt


def harness_cmd(job, prompt, workdir, d, session=None):
    """argv for a new run, or for one more turn in `session`. Results are parsed per harness in collect_result."""
    h, model, effort = job["harness"], job["model"], job.get("effort")
    writes = ROLES[job["role"]][1]
    orch = job["role"] == "orchestrator"
    gitdirs = git_dirs(workdir) if writes else []  # where a commit writes: the repo's .git and this checkout's own
    if h == "codex":
        roots = ([str(JOBS), str(LOGS)] if orch else []) + gitdirs
        sandbox = "workspace-write" if writes or orch or roots else "read-only"
        tail = (["-c", f"model_reasoning_effort={effort}"] if effort else []) + ["--json", "-o", str(d / "result.md")]
        if sandbox == "workspace-write" and (load_project(job["project"]) or {}).get("local_services"):
            # the user runs this project's services (Docker) on localhost; network access opens loopback in the sandbox
            tail = ["-c", "sandbox_workspace_write.network_access=true"] + tail
        if session:  # `exec resume` has no -s/--add-dir: pass them as config overrides
            cmd = ["codex", "exec", "resume", "--skip-git-repo-check", "-m", model, "-c", f'sandbox_mode="{sandbox}"']
            if roots:
                cmd += ["-c", f"sandbox_workspace_write.writable_roots={json.dumps(roots)}"]
            return cmd + tail + [session, prompt]
        cmd = ["codex", "exec", "-C", str(workdir), "-m", model, "-s", sandbox, "--skip-git-repo-check"]
        for r in roots:
            cmd += ["--add-dir", r]
        return cmd + tail + [prompt]
    if h == "agy":
        # plan mode only writes plans, so every role runs in auto mode inside agy's sandbox (writes limited to
        # the work directory and --add-dir); read-only roles are checked with git_state after the run
        cmd = [AGY, "-p", prompt, "--model", model, "--mode", "auto", "--sandbox", "--output-format", "stream-json"]
        for g in gitdirs:
            cmd += ["--add-dir", g]
        return cmd + (["--conversation", session] if session else [])
    if h == "opencode":
        prov = OPENCODE.get("default_provider")
        m = model if "/" in model or not prov else f"{prov}/{model}"  # provider/model, or a bare id + default provider
        if job.get("provider"):  # the candidate's own provider; its model id as written (OpenRouter's x-ai/grok-4.7)
            m = f"{job['provider']}/{model}"
        if effort and "#" not in m:
            m += f"#{effort}"
        cmd = ["opencode", "run", "-m", m, "--agent", "build" if writes else "plan", "--format", "json"]
        return cmd + (["--session", session] if session else []) + [prompt]
    if h == "claude-code":
        cmd = [CLAUDE, "-p", prompt, "--model", model, "--output-format", "stream-json", "--verbose"]
        if effort:
            cmd += ["--effort", effort]
        if writes:  # edits auto-accepted; Bash runs inside Claude Code's OS sandbox (workdir + git dir)
            cmd += ["--permission-mode", "acceptEdits",
                    "--settings", json.dumps({"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True},
                                              "includeCoAuthoredBy": False,  # no attribution in commits / PRs
                                              "attribution": {"commit": "", "pr": ""}})]
            for g in gitdirs:
                cmd += ["--add-dir", g]
        else:  # read-only: anything not listed is refused without asking
            cmd += ["--permission-mode", "dontAsk", "--allowedTools", *CLAUDE_READ_TOOLS,
                    "--disallowedTools", "Edit", "Write", "NotebookEdit"]
        return cmd + (["--resume", session] if session else [])
    raise RuntimeError(f"unknown harness {h}")


def claude_result_cost(event):
    """The current turn's plan estimate. On resume total_cost_usd can include earlier turns."""
    current = event.get("model_usage_since_last_result")
    if isinstance(current, dict):
        return sum(m.get("costUSD") or 0 for m in current.values() if isinstance(m, dict))
    return event.get("total_cost_usd") or 0


def opencode_message(event, part):
    return event.get("sessionID") or part.get("sessionID"), part.get("messageID") or event.get("messageID")


def opencode_answer(texts, session):
    return next((key for key in reversed(texts) if key[0] in (None, session)), (None, None))


def opencode_own(e, part):
    return part.get("modelID") or e.get("modelID"), part.get("providerID") or e.get("providerID")


def opencode_models(events):
    """Model and provider metadata by OpenCode message, assembled from the events that carry it."""
    named = {}
    for e in events:
        p = e.get("part") or {}
        key, (mid, provider) = opencode_message(e, p), opencode_own(e, p)
        if key[1] and (mid or provider):
            old_model, old_provider = named.get(key, (None, None))
            named[key] = mid or old_model, provider or (old_provider if old_model in (None, mid) else None)
    return named


def opencode_step(e, part, named):
    """(model, provider) one opencode event counts to: its own, else its message's (that provider only for that
    message's model); None for what nothing names (the route's)."""
    mid, provider = opencode_own(e, part)
    message_model, message_provider = named.get(opencode_message(e, part), (None, None))
    mid = mid or message_model
    return mid, provider or (message_provider if message_model in (None, mid) else None)


def collect_result(r):
    """Write result.md, remember the agent session id, add up cost. Returns an error text or None."""
    d, job = r["d"], r["job"]
    raw = read(d / "stdout.log")
    session, error = None, None
    if job["harness"] == "codex":
        texts = []
        for l in raw.splitlines():
            try:
                e = json.loads(l)
            except ValueError:
                continue
            session = session or e.get("thread_id")
            item = e.get("item") or {}
            if item.get("type") == "agent_message":
                texts.append(item.get("text", ""))
        if not read(d / "result.md").strip() and texts:
            (d / "result.md").write_text(texts[-1].strip() + "\n")
    elif job["harness"] == "agy":
        data = {}
        for l in raw.splitlines():  # stream-json: init … step_update … result
            try:
                e = json.JSONDecoder(strict=False).decode(l)
            except ValueError:
                continue
            if isinstance(e, dict) and "event" in e:
                session = session or e.get("conversation_id") or (e.get("result") or {}).get("conversation_id")
                if e.get("event") == "result":
                    data = e.get("result") or {}
        if not data and '"event"' not in raw:  # jobs started with --output-format json (one object at the end)
            i = raw.find("{")
            try:
                data = json.JSONDecoder(strict=False).raw_decode(raw[i:])[0] if i >= 0 else {}
            except ValueError:
                data = {}
        session = session or data.get("conversation_id")
        (d / "result.md").write_text((data.get("response") or "").strip() + "\n")
        if data.get("status") not in (None, "SUCCESS"):
            error = f"agy status {data.get('status')}"
        if not (data.get("response") or "").strip():
            denied = ", ".join(x.get("display_name", "?") for x in data.get("denied_actions") or [])
            error = "agy produced no output" + (
                f" (denied: {denied} — in headless mode agy aborts the whole run when one tool call is refused, "
                "usually a write outside the work directory; edits made before it stay in the work directory)"
                if denied else "")
            (d / "result.md").write_text(f"SERVER: {error}. See {d / 'run.log'}.\n")
    elif job["harness"] == "opencode":
        texts, cost = {}, 0.0
        session = job.get("session")  # a resumed turn runs in the session passed to --session; a new run names it
        events = json_events(raw)
        named, route = opencode_models(events), provider_of(job)
        for e in events:
            part = e.get("part") or {}
            key = opencode_message(e, part)
            session = session or key[0]
            if e.get("type") == "error":
                err = e.get("error") or {}
                error = f"opencode error: {err.get('message') or err.get('type') or 'unknown'}"
            if e.get("type") == "text":
                texts.setdefault(key, []).append(part.get("text", ""))
            if not is_local(opencode_step(e, part, named)[1] or route):  # the local provider costs nothing
                cost += part.get("cost") or 0
        if error and is_local(route) and (why := local_connection_reason(d, events, error)):
            error = f"opencode error: {why}"  # never the raw text: it can carry an endpoint's credentials
        last = texts.get(opencode_answer(texts, session), [])
        (d / "result.md").write_text("\n".join(last).strip() + "\n")
        if error and not "".join(last).strip():
            (d / "result.md").write_text(f"SERVER: {error}. See {d / 'stdout.log'}.\n")
        prev = float(read(d / "cost", "0") or 0)
        (d / "cost").write_text(f"{prev + cost:.4f}")
    elif job["harness"] == "claude-code":
        data = {}
        cost = 0.0
        for l in raw.splitlines():  # stream-json: one event per line, the last `result` event holds the answer
            try:
                e = json.loads(l)
            except ValueError:
                continue
            if isinstance(e, dict):
                session = session or e.get("session_id")
                if e.get("type") == "result":
                    data = e
                    cost += claude_result_cost(e)
        text = (data.get("result") or "").strip()
        (d / "result.md").write_text(text + "\n")
        if data.get("is_error") or not text:
            error = f"claude-code {data.get('subtype') or 'error'}" + ("" if text else ": no output")
            if not text:
                (d / "result.md").write_text(f"SERVER: {error}. See {d / 'run.log'}.\n")
        prev = float(read(d / "cost", "0") or 0)
        (d / "cost").write_text(f"{prev + cost:.4f}")
    if not error and not read(d / "result.md").strip():  # every harness: an empty answer is not a result
        error = f"{job['harness']} produced no output"
        (d / "result.md").write_text(f"SERVER: {error}. See {d / 'run.log'}.\n")
    if session:
        job["session"] = session
        save_job(d, job)
    (d / "history").mkdir(exist_ok=True)
    (d / "history" / f"turn-{job.get('turn', 1)}-result.md").write_text(read(d / "result.md"))
    return error
