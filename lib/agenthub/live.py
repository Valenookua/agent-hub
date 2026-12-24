"""Readable live view of harness output (agent tail, web UI Live tab)."""
import contextlib
import json
import os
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

# Match assignments from the keyword on. Quoted values scan once to the matching delimiter, across lines (a decoded
# or assembled message can hold a multi-line value), else to the end of the line. Raw log lines are redacted apart.
_KEY = r"(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|authorization)"
SECRET_KEY = re.compile(rf"[\w-]*?{_KEY}", re.I)  # fullmatch on dict keys in scrub()
_QUOTED_BODY = (r"(?:(?:\\[\s\S]|(?!(?P=quote))[^\\])*+(?P<close>(?P=quote))"
                r"|(?:\\[^\r\n]|(?!(?P=quote))[^\\\r\n])*+\\?)")
_QUOTED_VALUE = rf"(?P<quote>[\"']){_QUOTED_BODY}"
_AUTH = r"authorization[\"']?[ \t]*[:=][ \t]*+"
_AUTH_VALUE = r"""(?:\\[^\r\n]|"(?:\\[\s\S]|[^"\\])*+"|'(?:\\[\s\S]|[^'\\])*+'|[^\r\n])++"""
_URL_USER = r"[a-z][a-z0-9+.-]{0,30}://[^\s/@:'\"]++:"  # user and password: to their delimiter, whatever the length
_URL_PASSWORD = r"[^\s/@'\"]++"
_TOKEN_PREFIXES = (("sk-", r"[\w-]", 6), ("gh[pousr]_", "[A-Za-z0-9]", 6), ("github_pat_", r"\w", 20),
                   ("glpat-", r"[\w-]", 20), ("xox[abprs]-", r"[\w-]", 10), ("AKIA", "[0-9A-Z]", 16), ("AIza", r"[\w-]", 30))
_PREFIXED_TOKEN = "|".join(rf"{prefix}{chars}{{{length},}}" for prefix, chars, length in _TOKEN_PREFIXES)
_SHORT_TOKEN = "|".join(rf"{prefix}{chars}{{0,{length - 1}}}" for prefix, chars, length in _TOKEN_PREFIXES)
_PARTIAL_CREDENTIAL = re.compile(rf"\b(?:{_SHORT_TOKEN}|(?P<url>(?i:{_URL_USER})){_URL_PASSWORD})\ufffd?(?=[ \t]*\Z)")
# Keep a completed host and port next to ordinary query, anchor or sentence punctuation.
_HOST_PORT = re.compile(r"[a-z][a-z0-9+.-]*://(?:\[[0-9a-f:.]*\]|[^\s/@:'\"\[\]]+)"
                        r"(?::[0-9]+)?(?:[?#]\S*|[.,;!)\]]*)", re.I)
SECRETS = [
    (re.compile(rf"(?i)\b({_URL_USER}){_URL_PASSWORD}@"), r"\1[redacted]@"),
    # A shell argument quotes the whole header. An unquoted header can contain quoted parameters (e.g. Digest).
    (re.compile(rf"(?i)(?<!\\)(?P<quote>[\"'])(authorization[ \t]*[:=][ \t]*+){_QUOTED_BODY}"),
     r"\g<quote>\2[redacted]\g<close>"),
    (re.compile(rf"(?i)\b({_AUTH})(?!\[redacted\](?:\\?[\"']|\r?$))(?:{_QUOTED_VALUE}|{_AUTH_VALUE})", re.M),
     lambda m: m[1] + (m["quote"] or "") + "[redacted]" + (m["close"] or "")),
    (re.compile(r"(?i)\b(bearer[ \t]+)([\w.~+/=-]+)"),
     lambda m: m[0] if m[2].lower().rstrip(".") in ("authentication", "token", "tokens", "scheme", "credentials")
     else m[1] + "[redacted]"),
    (re.compile(rf"\b(?:{_PREFIXED_TOKEN})"), "[redacted]"),
    (re.compile(rf"(?i)({_KEY}[\"']?[ \t]*[:=][ \t]*+)(?:{_QUOTED_VALUE}|(?!\[redacted\])[^\s\"',;&]+)"),
     lambda m: m[1] + (m["quote"] or "") + "[redacted]" + (m["close"] or "")),
]


def redact(text):
    """Mask credential-like values (tokens, API keys, Authorization/Bearer values, password=… pairs) in text."""
    for rx, rep in SECRETS:
        text = rx.sub(rep, text)
    return text


def held(text, end=None):
    """Text with a trailing fragment that may be the start of a credential held back (a short `sk-…`-style key, or
    what follows `scheme://user:`) wherever the text may have been cut: before each lone carriage return (a progress
    line drawn over) and, with `end`, at its end ("open": output that may still grow, "final": finished output).
    Only finished output keeps a completed host and port; a redraw keeps nothing after `scheme://user:`, digits
    too (no port check). Only the last line before each cut is searched."""
    parts = text.split("\r")
    cuts = [(i, False) for i in range(len(parts) - 1) if not parts[i + 1].startswith("\n")]  # CRLF ends a line
    if end:
        cuts.append((len(parts) - 1, end == "final"))
    for i, finished in cuts:
        head, nl, seg = parts[i].rpartition("\n")
        parts[i] = head + nl + _PARTIAL_CREDENTIAL.sub(
            lambda m, finished=finished: m[0] if finished and m["url"] and _HOST_PORT.fullmatch(m[0]) else m["url"] or "",
            seg)
    return "\r".join(parts)


def scrub(x, key=""):
    """A harness event with every string redacted; a string under a credential-named key is masked whole.
    agy text deltas stay raw: they are redacted once assembled, so a secret split over deltas is masked whole."""
    if isinstance(x, dict):
        return {k: v if k == "text_delta" else scrub(v, str(k)) for k, v in x.items()}
    if isinstance(x, list):
        return [scrub(v, key) for v in x]
    if isinstance(x, str):
        return "[redacted]" if key and x and SECRET_KEY.fullmatch(key) else held(redact(x))
    return x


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
            text = held("".join(state.get("text", {}).pop(idx, []))).strip()
            return [("msg", text)] if text else []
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
    across calls when the output is read in chunks. Credential-like text is masked before anything is cut."""
    state = {} if state is None else state
    out = []
    for l in raw.split("\n"):
        l = l.removesuffix("\r")
        try:
            e = json.JSONDecoder(strict=False).decode(l)
        except ValueError:
            if l.strip():
                out.append(("out", held(redact(l))[:2000]))
            continue
        out.extend(readable(scrub(e), state))
    return [(k, held(redact(t))) for k, t in out]


def _whole(text):
    """Whether text is one complete JSON record."""
    try:
        json.JSONDecoder(strict=False).decode(text)
        return True
    except ValueError:
        return False


def _agy_message(line):
    """The agy agent_response event of a log line, else None."""
    if '"agent_response"' in line:
        with contextlib.suppress(ValueError):
            e = json.JSONDecoder(strict=False).decode(line)
            step = e.get("step_update") if isinstance(e, dict) and e.get("event") == "step_update" else None
            if isinstance(step, dict) and step.get("step_type") == "agent_response":
                return e
    return None


def prime(raw, state):
    """Earlier output before a display boundary, read only for agy message pieces: a message that began before the
    boundary is assembled and masked whole when it ends after it. Nothing of it is shown (no replay)."""
    for l in raw.split("\n"):
        if (e := _agy_message(l)) is not None:
            readable_agy(e, state)
    return state


def edge_lines(line, began, state):
    """The record that holds a display boundary, once its line is whole (`began`: its part before the boundary).
    An agy message piece in it is read once: a message it completes is shown, assembled and masked whole. A record
    already whole before the boundary, and any other record, is earlier output (prime)."""
    if _whole(began) or _agy_message(line) is None:
        prime(line, state)
        return []
    return readable_lines(line, state)


_EVENT_START = re.compile(r'\s*\{\s*"')  # every harness event is a JSON object with string keys


def tail_line(line, final):
    """The last line of output, without its newline: a decodable JSON record, or plain text (bracketed log lines
    too). A harness event still being written or cut (an undecodable `{"…`) is held back, and so is a trailing
    fragment that may be the start of a credential (held): at its end while the output may still grow, and before
    a carriage return (a progress line being redrawn)."""
    if _whole(line):
        return line
    if _EVENT_START.match(line):
        return ""
    return held(redact(line), "final" if final else "open")


def activity(d, job):
    """Readable lines from the harness stdout, for the Activity tab: its last 400 KB, from the first whole line."""
    mark = {"cmd": "", "out": "  ", "msg": "» ", "think": "~ ", "edit": "✎ ", "tool": "· ", "err": "! ", "info": "# "}
    final = read(d / "status").strip() in FINAL  # read first: the final status follows the harness's last output
    try:
        text = (d / "stdout.log").read_bytes().decode("utf-8", "replace")
    except (FileNotFoundError, NotADirectoryError):
        return []
    body = text.rstrip("\r")  # line ends as in text mode, but carriage returns at the end belong to the last line
    raw = held(body).replace("\r\n", "\n").replace("\r", "\n") + text[len(body):]  # held: what a lone CR redraws
    lines = []
    cut = max(0, len(raw) - 400000)
    start = raw.rfind("\n", 0, cut) + 1  # the record that holds the window's first byte
    state, edge = prime(raw[:start], {}), []
    if start < cut:  # the window starts mid-line: that record is earlier output, but for an agy message it ends
        end = raw.find("\n", cut) + 1 or len(raw)
        edge, cut = edge_lines(raw[start:end], raw[start:cut], state), end
    window, nl, last = raw[cut:].rpartition("\n")
    if last:
        window += nl + tail_line(last, final)
    for k, text in edge + readable_lines(window, state):
        lines.extend(mark[k] + l for l in (text.splitlines() or [""])[:40])
    return lines[-500:]


def follow(d, from_start=True, poll=0.5):
    """Yield (kind, text) from a job's stdout as it grows; ends when the job reaches a final status.
    A new turn replaces stdout.log: then it restarts from the top. Not from_start (`agent tail --new`): what is
    already written is earlier output, read only for the message context (prime); a record cut by the start counts
    as earlier output too once its line completes, except for an agy message it ends (hold: its part before the
    start, see edge_lines)."""
    f = d / "stdout.log"
    buf, turn, state, hold, pos, ino = b"", None, {}, None, 0, None
    prime_head = not from_start
    while True:
        job = json.loads(read(d / "job.json", "{}"))
        if job.get("turn") != turn:
            if turn is not None:
                yield ("info", f"── turn {job.get('turn')} ──")
            turn = job.get("turn")
        st = read(d / "status").strip()  # final status is written after the harness's last output
        chunk = b""
        try:
            with open(f, "rb") as fh:
                snap = os.fstat(fh.fileno())  # use the inode and offset of this open file, even during rotation
                if snap.st_ino != ino or snap.st_size < pos:
                    ino, pos, buf, state, hold = snap.st_ino, 0, b"", {}, None
                fh.seek(pos)
                chunk = fh.read(snap.st_size - pos)
        except FileNotFoundError:  # the server unlinks stdout before creating the next turn's log
            ino, pos, buf, state, hold = None, 0, b"", {}, None
        pos += len(chunk)
        if prime_head:
            done, _, buf = chunk.rpartition(b"\n")
            prime(done.decode("utf-8", "replace"), state)
            hold, prime_head = buf.decode("utf-8", "replace") if buf else None, False
        elif chunk:
            buf += chunk
            if hold is not None and b"\n" in buf:
                cut, buf = buf.split(b"\n", 1)
                yield from edge_lines(cut.decode("utf-8", "replace"), hold, state)
                hold = None
            if b"\n" in buf:
                done, buf = buf.rsplit(b"\n", 1)
                yield from readable_lines(done.decode("utf-8", "replace"), state)
            continue
        if st in FINAL:
            if hold is not None:  # the record cut by the start ends the output without a newline
                yield from edge_lines(buf.decode("utf-8", "replace"), hold, state)
            elif buf.strip():
                yield from readable_lines(tail_line(buf.decode("utf-8", "replace"), True), state)
            yield ("end", st)
            return
        yield ("tick", "")
        time.sleep(poll)
