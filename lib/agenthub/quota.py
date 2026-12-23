"""Subscription quota of the main harnesses: used share of the 5-hour and 7-day windows.

Sources, none of which costs a model call:
  agy          `agy usage --json` (live; the Gemini group, which every agy model in routing.json belongs to)
  claude-code  the `rate_limit_event` every stream-json run prints (stored when a claude-code job ends)
  codex        `rate_limits` in the codex session files ($CODEX_HOME/sessions, written on every run)
`agent quota --probe` makes one tiny claude and codex call to get fresh values.
Stored in state/run/quota.json: {harness: {"as_of", "source", "windows": {"5h"|"7d": {"used", "resets", "status"}}}}.
"""
import datetime as dt
import fcntl
import json
import os
import subprocess
from pathlib import Path

from .config import *  # noqa: F401,F403
from .util import *  # noqa: F401,F403

QUOTA_FILE = RUN / "quota.json"
QUOTA_HARNESSES = ("claude-code", "codex", "agy")
CODEX_HOME = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
AGY_REFRESH = 300  # seconds between live agy checks


def _iso(ts):
    if ts in (None, ""):
        return None
    if isinstance(ts, (int, float)):
        return dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
    try:
        return dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone().isoformat(timespec="seconds")
    except ValueError:
        return None


def _window(used, resets, status=None):
    return {"used": round(float(used), 1), "resets": _iso(resets), "status": status}


def load_quota():
    try:
        return json.loads(read(QUOTA_FILE, "{}") or "{}")
    except ValueError:
        return {}


def save_quota(harness, windows, source):
    if not windows:
        return
    RUN.mkdir(parents=True, exist_ok=True)
    with open(RUN / "quota.lock", "w") as lock:  # server thread, reaper and CLI may write at once
        fcntl.flock(lock, fcntl.LOCK_EX)
        q = load_quota()
        # a report may name only one window (claude's rate_limit_event): keep the others until they reset
        t = now().isoformat(timespec="seconds")
        old = {k: w for k, w in ((q.get(harness) or {}).get("windows") or {}).items()
               if k not in windows and isinstance(w, dict) and (w.get("resets") or "") > t}
        q[harness] = {"as_of": t, "source": source, "windows": {**old, **windows}}
        tmp = QUOTA_FILE.with_suffix(f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(q, indent=2))
        tmp.replace(QUOTA_FILE)


def _lines(text):
    for line in text.splitlines():
        if '"rate_limit' in line:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def claude_windows(stdout):
    """From a claude-code stream-json output: its last rate_limit_event."""
    info = None
    for e in _lines(stdout):
        if e.get("type") == "rate_limit_event":
            info = e.get("rate_limit_info") or info
    if not info:
        return {}
    uw = info.get("unifiedWindows") or {}
    out = {k: _window((w.get("utilization") or 0) * 100, w.get("resetsAt"), w.get("status"))
           for k, src in (("5h", "five_hour"), ("7d", "seven_day")) if (w := uw.get(src))}
    if not out and info.get("rateLimitType") in ("five_hour", "seven_day") and info.get("utilization") is not None:
        k = "5h" if info["rateLimitType"] == "five_hour" else "7d"
        out[k] = _window(info["utilization"] * 100, info.get("resetsAt"), info.get("status"))
    return out


def codex_windows(text):
    """From a codex session file: its last rate_limits (primary/secondary, keyed by window length)."""
    rl = None
    for e in _lines(text):
        x = (e.get("payload") or {}).get("rate_limits") or e.get("rate_limits")
        rl = x or rl
    out = {}
    for w in (rl or {}).get("primary"), (rl or {}).get("secondary"):
        if not w:
            continue
        mins = w.get("window_minutes") or 0
        k = "5h" if mins <= 300 else "7d" if mins >= 7 * 1440 else None
        if k:
            out[k] = _window(w.get("used_percent") or 0, w.get("resets_at"),
                             "rejected" if (rl or {}).get("rate_limit_reached_type") else None)
    return out


def codex_session_file(session=None):
    """The session file of one codex thread, or the newest one."""
    root = CODEX_HOME / "sessions"
    if not root.is_dir():
        return None
    if session:
        return next(iter(root.glob(f"*/*/*/*{session}.jsonl")), None)
    days = sorted(root.glob("*/*/*"), reverse=True)[:3]  # YYYY/MM/DD folders, newest first
    files = [f for d in days for f in d.glob("*.jsonl")]
    return max(files, key=lambda f: f.stat().st_mtime, default=None)


def _tail_text(path, limit=2_000_000):
    with open(path, "rb") as f:
        f.seek(max(path.stat().st_size - limit, 0))
        return f.read().decode("utf-8", "replace")


def agy_windows(payload):
    groups = ((payload.get("command") or {}).get("data") or {}).get("groups") or []
    g = next((g for g in groups if "gemini" in (g.get("name") or "").lower()), None)
    out = {}
    for b in (g or {}).get("buckets") or []:
        k = {"5h": "5h", "weekly": "7d"}.get(b.get("window"))
        if k and b.get("remaining_fraction") is not None:
            out[k] = _window((1 - b["remaining_fraction"]) * 100, b.get("reset_time"))
    return out


def refresh_agy():
    try:
        p = subprocess.run([AGY, "usage", "--json"], capture_output=True, text=True, timeout=30)
        save_quota("agy", agy_windows(json.loads(p.stdout or "{}")), "agy usage")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass


def refresh_codex(session=None):
    f = codex_session_file(session)
    if f:
        save_quota("codex", codex_windows(_tail_text(f)), "codex session")


def record_run(job, d):
    """After a claude-code or codex job: keep the quota its run reported."""
    h = job.get("harness")
    try:
        if h == "claude-code":
            save_quota(h, claude_windows(_tail_text(d / "stdout.log", 500_000)), "claude-code job")
        elif h == "codex":
            refresh_codex(job.get("session"))
    except OSError:
        pass


def probe(workdir):
    """One minimal call each to claude (haiku) and codex (luna) for fresh values; spends a little quota."""
    try:
        p = subprocess.run([CLAUDE, "-p", "reply ok", "--model", "haiku", "--output-format", "stream-json",
                            "--verbose", "--max-turns", "1"], capture_output=True, text=True, timeout=120,
                           cwd=workdir, stdin=subprocess.DEVNULL,
                           env=dict(os.environ, **({"CLAUDE_CONFIG_DIR": CLAUDE_CONFIG_DIR} if CLAUDE_CONFIG_DIR else {})))
        save_quota("claude-code", claude_windows(p.stdout), "probe")
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        p = subprocess.run(["codex", "exec", "--json", "--skip-git-repo-check", "-C", str(workdir), "-s", "read-only",
                            "-m", "gpt-6-luna", "-c", "model_reasoning_effort=low", "reply ok"],
                           capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
        sid = next((e.get("thread_id") for e in map(_safe, p.stdout.splitlines()) if e.get("thread_id")), None)
        if sid:
            refresh_codex(sid)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _safe(line):
    try:
        return json.loads(line)
    except ValueError:
        return {}


def quota_view():
    """Stored quota with windows whose reset time has passed shown as reset (used 0). Keys `opencode@<provider>`
    (one provider of a multi-provider harness, see routing.mark_keys) pass through as stored."""
    q, t = load_quota(), dt.datetime.now().astimezone()
    out = {}
    for h in (*QUOTA_HARNESSES, *sorted(k for k in q if "@" in k)):
        e = q.get(h)
        if not e or not isinstance(e, dict):
            continue
        ws = {}
        for k, w in (e.get("windows") or {}).items():
            w = dict(w)
            try:
                if w.get("resets") and dt.datetime.fromisoformat(w["resets"]) <= t:
                    w.update(used=0.0, status=None, reset=True)
            except (ValueError, TypeError):
                pass
            ws[k] = w
        out[h] = {**e, "windows": ws}
    return out


def quota_text(q):
    if not q:
        return "no quota data yet (run `agent quota --probe`, or wait for a claude-code / codex job)"
    rows = ["| Harness | 5 h used | 7 d used | As of | Source |", "|---|---|---|---|---|"]
    cell = lambda w: "—" if not w else (f"{w['used']:.0f}%" + (" (reset)" if w.get("reset") else
                                       f", resets {w['resets'][5:16].replace('T', ' ')}" if w.get("resets") else "")
                                       + (" BLOCKED" if w.get("status") == "rejected" else ""))
    for h, e in q.items():
        rows.append(f"| {h} | {cell(e['windows'].get('5h'))} | {cell(e['windows'].get('7d'))} "
                    f"| {e['as_of'][5:16].replace('T', ' ')} | {e['source']} |")
    return "\n".join(rows)
