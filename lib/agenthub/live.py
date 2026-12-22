"""Readable live view of harness output (agent tail, web UI Live tab)."""
import json
import re
import time

from .config import *  # noqa: F401,F403
from .harness import *  # noqa: F401,F403
from .jobs import *  # noqa: F401,F403
from .projects import *  # noqa: F401,F403
from .prompts import *  # noqa: F401,F403
from .routing import *  # noqa: F401,F403
from .stats import *  # noqa: F401,F403
from .usage import *  # noqa: F401,F403
from .util import *  # noqa: F401,F403


def readable_agy(e, state):
    ev = e.get("event")
    if ev == "init":
        return [("info", f"session {e.get('conversation_id')} · {(e.get('init') or {}).get('model', '')}")]
    if ev == "result":
        r = e.get("result") or {}
        out = [("info", f"result: {r.get('status')}" + (f", {r['duration_seconds']:.0f}s" if r.get("duration_seconds") else ""))]
        out += [("err", f"denied: {x.get('display_name')}") for x in r.get("denied_actions") or []]
        return out
    if ev != "step_update":
        return []
    u = e.get("step_update") or {}
    kind, st, idx = u.get("step_type"), u.get("state"), u.get("step_index")
    if kind == "agent_response":
        if u.get("text_delta"):
            state.setdefault("text", {}).setdefault(idx, []).append(u["text_delta"])
        if st == "DONE":
            text = "".join(state.get("text", {}).pop(idx, []))
            return [("msg", text.strip())] if text.strip() else []
        return []
    if kind != "tool":
        return []
    info = u.get("tool_info") or {}
    name, par = u.get("tool_name") or info.get("name", ""), info.get("parameters") or {}
    if st == "ACTIVE":
        if name == "run_command":
            return [("cmd", "$ " + str(par.get("CommandLine", "")))]
        if name in AGY_EDIT_TOOLS:
            return [("edit", f"{name} {par.get('Path') or par.get('TargetFile') or ''}")]
        brief = par.get("Path") or par.get("AbsolutePath") or par.get("Query") or par.get("SearchPath") or json.dumps(par)[:200]
        return [("tool", f"{name} {brief}")]
    if st == "DONE" and name == "run_command":
        o = str(info.get("output") or "")
        m = re.match(r"Command exited with code (-?\d+)\.\s*(?:Command output:\s*)?", o)
        body = o[m.end():] if m else o
        out = [("out", clip(body.replace("\r", "")))] if body.strip() else []
        if m and m.group(1) != "0":
            out.append(("err", f"exit {m.group(1)}"))
        return out
    if st in ("ERROR", "FAILED", "CANCELED", "CANCELLED"):
        return [("err", f"{name} {st.lower()}")]
    return []


def readable(e, state=None):
    """One harness event (codex, opencode, claude stream-json, agy json) → [(kind, text)].
    Kinds: cmd, out, msg, think, edit, tool, err, info."""
    if not isinstance(e, dict):
        return []
    if "event" in e:  # agy stream-json
        return readable_agy(e, state if state is not None else {})
    out, t = [], e.get("type")
    item = e.get("item") if isinstance(e.get("item"), dict) else None
    if item is not None:  # codex
        it, done = item.get("type"), t == "item.completed"
        if it == "command_execution":
            if t == "item.started":
                out.append(("cmd", "$ " + shell(item.get("command"))))
            elif done:
                o = clip(item.get("aggregated_output"))
                if o:
                    out.append(("out", o))
                if item.get("exit_code") not in (None, 0):
                    out.append(("err", f"exit {item['exit_code']}"))
        elif done and it == "agent_message":
            out.append(("msg", item.get("text") or ""))
        elif done and it == "reasoning":
            out.append(("think", item.get("text") or ""))
        elif done and it == "file_change":
            out.append(("edit", "edited " + ", ".join(f"{c.get('path', '?')} ({c.get('kind', '')})" for c in item.get("changes", []))))
        elif done and it in ("mcp_tool_call", "web_search"):
            out.append(("tool", f"{it} {item.get('tool') or item.get('query') or ''}"))
        elif done and it == "error":
            out.append(("err", item.get("message") or "error"))
        return out
    if t == "thread.started":
        return [("info", f"session {e.get('thread_id')}")]
    if t == "turn.completed":
        u = e.get("usage") or {}
        return [("info", f"turn completed: {u.get('input_tokens', '?')} in / {u.get('output_tokens', '?')} out tokens")]
    if t in ("turn.failed", "error") and not e.get("part"):
        err = e.get("error") if isinstance(e.get("error"), dict) else {}
        return [("err", err.get("message") or e.get("message") or json.dumps(e)[:300])]
    part = e.get("part") if isinstance(e.get("part"), dict) else None
    if part is not None:  # opencode
        pt = part.get("type")
        if pt == "text" and t == "text":
            out.append(("msg", part.get("text") or ""))
        elif pt == "reasoning":
            out.append(("think", part.get("text") or ""))
        elif pt == "tool":
            st = part.get("state") or {}
            inp = st.get("input") or {}
            name = part.get("tool", "")
            if name == "bash":
                out.append(("cmd", "$ " + str(inp.get("command", ""))))
            elif name in ("edit", "write", "patch"):
                out.append(("edit", f"{name} {inp.get('filePath') or inp.get('path') or ''}"))
            else:
                out.append(("tool", f"{name} {json.dumps(inp)[:200]}"))
            if st.get("status") == "completed" and st.get("output") and name == "bash":
                out.append(("out", clip(str(st.get("output")))))
            if st.get("status") == "error":
                out.append(("err", str(st.get("error"))[:400]))
        elif pt == "step-finish" and part.get("cost"):
            out.append(("info", f"step cost ${part.get('cost')}"))
        return out
    msg = e.get("message") if isinstance(e.get("message"), dict) else None
    if msg is not None and isinstance(msg.get("content"), list):  # claude stream-json
        for c in msg["content"]:
            ct = c.get("type")
            if ct == "text":
                out.append(("msg", c.get("text") or ""))
            elif ct == "thinking":
                out.append(("think", c.get("thinking") or ""))
            elif ct == "tool_use":
                inp = c.get("input") or {}
                if c.get("name") == "Bash":
                    out.append(("cmd", "$ " + str(inp.get("command", ""))))
                elif c.get("name") in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                    out.append(("edit", f"{c.get('name')} {inp.get('file_path') or ''}"))
                else:
                    out.append(("tool", f"{c.get('name')} {inp.get('file_path') or inp.get('pattern') or json.dumps(inp)[:200]}"))
            elif ct == "tool_result":
                body = c.get("content")
                if isinstance(body, list):
                    body = "\n".join(x.get("text", "") for x in body if isinstance(x, dict))
                if body:
                    out.append(("err" if c.get("is_error") else "out", clip(str(body))))
        return out
    if t == "system" and e.get("subtype") == "init":
        return [("info", f"session {e.get('session_id')} · {e.get('model', '')}")]
    if t == "result":
        cost = claude_result_cost(e)
        return [("info", f"result: {e.get('subtype')}" + (f", ${cost:.4f}" if cost else ""))]
    if "conversation_id" in e and "response" in e:  # agy (json, printed once at the end)
        out.append(("msg", e.get("response") or ""))
        for x in e.get("denied_actions") or []:
            out.append(("err", f"denied: {x.get('display_name')}"))
        return out
    return []


def readable_lines(raw, state=None):
    """Parse complete lines of a harness stdout; plain-text lines pass through. `state` carries text deltas
    across calls when the output is read in chunks."""
    state = {} if state is None else state
    out = []
    for l in raw.splitlines():
        try:
            e = json.JSONDecoder(strict=False).decode(l)
        except ValueError:
            if l.strip():
                out.append(("out", l[:2000]))
            continue
        out.extend(readable(e, state))
    return out


def activity(d, job):
    """Readable lines from the harness stdout, for the Activity tab."""
    mark = {"cmd": "", "out": "  ", "msg": "» ", "think": "~ ", "edit": "✎ ", "tool": "· ", "err": "! ", "info": "# "}
    lines = []
    for k, text in readable_lines(read(d / "stdout.log")[-400000:]):
        lines.extend(mark[k] + l for l in (text.splitlines() or [""])[:40])
    return lines[-500:]


def follow(d, from_start=True, poll=0.5):
    """Yield (kind, text) from a job's stdout as it grows; ends when the job reaches a final status.
    A new turn truncates stdout.log: then it restarts from the top."""
    f = d / "stdout.log"
    pos = 0 if from_start else f.stat().st_size if f.exists() else 0
    ino = f.stat().st_ino if f.exists() else None
    buf, turn, state = b"", None, {}
    while True:
        job = json.loads(read(d / "job.json", "{}"))
        if job.get("turn") != turn:
            if turn is not None:
                yield ("info", f"── turn {job.get('turn')} ──")
            turn = job.get("turn")
        st_f = f.stat() if f.exists() else None
        size = st_f.st_size if st_f else 0
        if st_f and st_f.st_ino != ino:  # each turn writes a new stdout.log: read it from the top
            ino, pos, buf, state = st_f.st_ino, 0, b"", {}
        elif size < pos:
            pos, buf, state = 0, b"", {}
        if size > pos:
            with open(f, "rb") as fh:
                fh.seek(pos)
                chunk = fh.read(size - pos)
            pos = size
            buf += chunk
            if b"\n" in buf:
                done, buf = buf.rsplit(b"\n", 1)
                yield from readable_lines(done.decode("utf-8", "replace"), state)
            continue
        st = read(d / "status").strip()
        if st in FINAL and not buf.strip():
            yield ("end", st)
            return
        if st in FINAL and buf.strip():
            yield from readable_lines(buf.decode("utf-8", "replace"), state); buf = b""
            continue
        yield ("tick", "")
        time.sleep(poll)
