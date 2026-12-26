#!/usr/bin/env python3
"""Fake codex / agy / opencode / claude for offline server tests.

Invoked through symlinks named after the harness. Prints output in the same format as the real CLI
(recorded 2026-12-18). Behaviour is chosen by keywords in the prompt:
  BLOCKME  result ends with STATUS: blocked      FAILME   exit 1, no output
  EMPTYME  empty response                         SLOWME   sleep $FAKE_SLOW (30) s first
  WRITEME  create touched.txt in the work dir     (default) a short result with STATUS: done
  NOSESSION  exit 1 before printing a session id  LATESESSION  sleep $FAKE_SLOW before printing it
  "Canvas report of" (an `agent report` task) or REPORTAGAIN  a reporter's canvas-report block from its facts
  "Report stage <step> of"  a report stage's canvas-pair block from its input ($FAKE_STATE/stage-<step>)
  (both read the prompt's ```json input block, as a real agent must: never a file outside the work directory)
$FAKE_STATE/down-<harness> fails every run of a harness, down-provider-<p> the opencode runs on provider p.
Memory: the first prompt of every session is stored, and a CIPHERTEXT message in a resumed session is decoded
from it (see tests/memory_challenge.py), the way a real agent would answer from its context.
Every call is appended to $FAKE_STATE/calls.jsonl.
"""
import json
import os
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from helpers import canvas_cards  # noqa: E402
from memory_challenge import solve_from_history  # noqa: E402

STATE = Path(os.environ["FAKE_STATE"])
STATE.mkdir(parents=True, exist_ok=True)
(STATE / "sessions").mkdir(exist_ok=True)


def after(argv, flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


def inline_input(prompt):
    """The JSON of the prompt's `# Input` section (prompts.inline_input)."""
    import re
    return json.loads(re.search(r"^```json input\n(.*?)^```$", prompt, re.M | re.S).group(1))


def reporter(prompt):
    """A reporter's result from its facts: one canvas-report block in the five sections, with the findings on
    cards by the skill's rules (helpers.canvas_cards: duplicates folded, settled minor/nit grouped; open and deferred
    ones in problems, the others in the appendix), a card per problem and suggestion of the stage jobs, calc.py shown
    and the other changed non-test files listed as not shown, a diagram, and hostile text in its strings and labels;
    $FAKE_STATE/report-bad names a file that is not in the repository."""
    facts = inline_input(prompt)
    x = "<script>alert(1)</script>"
    out = {f["id"]: f.get("outcome") for f in facts["findings"]}
    cards = [{"id": f"K{i}", "kind": "comment", "finding": ids if len(ids) > 1 else ids[0], "refs": ["C1"], "label": x,
              "section": "problems" if out[ids[0]] in (None, "deferred") else "appendix",
              "text": {"en": f"card {x}", "uk": "картка"}} for i, ids in enumerate(canvas_cards(facts["findings"]))]
    items = [it for k in (("review", "problems"), ("suggestions", "items")) for it in facts.get(k[0], {}).get(k[1], [])]
    cards += [{"id": f"I{i}", "kind": "comment", "item": it["id"], "refs": ["C1"], "text": {"en": f"item {x}", "uk": "пункт"},
               "section": "problems" if it["id"][0] == "P" else "suggestions"} for i, it in enumerate(items, 1)]
    rest = [{"path": f["path"], "why": x} for f in facts["files"] if not f["test"] and f["path"] != "calc.py"]
    flow = {"nodes": [{"id": "add", "label": {"en": x, "uk": "додавання"}, "group": x}, {"id": "out", "label": "[[C1|x]]"}],
            "edges": [{"from": "add", "to": "out", "label": "<b>sum</b>"}, {"from": "out", "to": "add"}]}
    block = {"title": {"en": f"Report of {facts['branch']} {x}", "uk": "Звіт"}, "blocks": [
        {"id": "E1", "kind": "explain", "section": "description", "title": x,
         "text": {"en": f"`add` {x}", "uk": "`add` виправлено"}, "refs": ["C1"], **({"not_shown": rest} if rest else {})},
        {"id": "C1", "kind": "code", "section": "description", "lines": [[1, 2]], "note": x,
         "path": "missing.py" if (STATE / "report-bad").exists() else "calc.py"},
        {"id": "E2", "kind": "explain", "section": "description", "text": {"en": f"flow {x}", "uk": "потік"},
         "diagram": flow}, *cards,
        {"id": "T1", "kind": "text", "section": "tests", "content": f"2 passed {x}"},
        {"id": "A1", "kind": "explain", "section": "appendix", "text": {"en": f"process {x}", "uk": "процес"}}],
        "tours": [{"id": "walk", "steps": [{"caption": {"en": "The fix.", "uk": "Виправлення."}, "focus": ["C1"]}]}]}
    order = ("description", "problems", "suggestions", "tests", "appendix")  # no columns: the list is the reading order
    block["blocks"].sort(key=lambda b: order.index(b["section"]))
    return f"Summary: report of {facts['branch']}\n```json canvas-report\n{json.dumps(block, ensure_ascii=False)}\n```\nSTATUS: done"


def stage(prompt):
    """A report stage's canvas-pair block from its input, answering every listed id (hostile text in it);
    $FAKE_STATE/stage-<step> holds "block" (STATUS: blocked), "bad" (no block) or "slow" (sleep $FAKE_SLOW first)."""
    import re
    step = re.search(r"Report stage (\w+) of", prompt).group(1)
    data = inline_input(prompt)
    mode = (STATE / f"stage-{step}").read_text().strip() if (STATE / f"stage-{step}").exists() else ""
    if mode == "slow":
        time.sleep(float(os.environ.get("FAKE_SLOW", "30")))
    x = "<script>alert(1)</script> [[C1|x]]"
    problem = {"path": "calc.py", "lines": [2, 2], "severity": "major", "what": f"sign {x}", "why": "sums differ"}
    idea = {"area": "calc", "what": f"type hints {x}", "why": "clarity", "effort": "small"}
    answers = [{"id": i, "verdict": "dispute" if n == 0 else "agree", "reason": f"reason {x}"}
               for n, i in enumerate(data.get("answer", []))]
    block = {"review": {"problems": [problem], "notes": [f"look at add {x}"]},
             "recheck": {"verdicts": answers, "problems": [{**problem, "severity": "nit", "lines": None}],
                         "notes": ["also the docs"]},
             "suggest": {"suggestions": [idea]},
             "correct": {"corrections": [{"id": "S1", "effort": "medium", "note": "bigger than it looks"}],
                         "suggestions": [{**idea, "area": "tests"}]},
             "verdicts": {"verdicts": answers}}[step]
    if mode == "block":
        return f"Summary: stage {step} blocked\nSTATUS: blocked — fake"
    text = "no block" if mode == "bad" else f"```json canvas-pair\n{json.dumps(block)}\n```"
    return f"Summary: stage {step}\n{text}\nSTATUS: done"


def answer(harness, prompt, session, resumed):
    store = STATE / "sessions" / session
    if not resumed:
        store.write_text(prompt)
    if "FAILME" in prompt:
        return None
    if "EMPTYME" in prompt:
        return ""
    if "SLOWME" in prompt:
        time.sleep(float(os.environ.get("FAKE_SLOW", "30")))
    if "QUOTEBLOCK" in prompt:  # quotes an earlier blocked status, ends done
        return "Summary: unblocked\nThe last turn said:\nSTATUS: blocked — old question\nNow it is answered.\nSTATUS: done"
    if "EDITCALC" in prompt:  # change a tracked file that may already be modified
        with open("calc.py", "a") as f:
            f.write("# edited by a read-only role\n")
    if "WRITEME" in prompt:
        Path("touched.txt").write_text("x")
    if "BIGCOMMIT" in prompt:  # a large change: 16 new files in one commit
        import subprocess
        for i in range(16):
            Path(f"big{i}.txt").write_text("x\n")
        subprocess.run(["git", "add", "."], capture_output=True)
        c = subprocess.run(["git", "commit", "-q", "-m", "feat: big", "-m", "Sixteen files.\n\nVerified: none."],
                           capture_output=True, text=True)
        return f"Summary: big commit exit {c.returncode}\nSTATUS: done"
    if "COMMITME" in prompt:  # a real commit in the work dir, with whatever git config the server gave us
        import subprocess
        Path("committed.txt").write_text("x")
        subprocess.run(["git", "add", "committed.txt"], capture_output=True)
        msg = ["-m", "feat: fake commit"]
        if "COMMITME-BODY" in prompt:
            msg += ["-m", "Adds committed.txt so the test sees a commit.\n\nVerified: none needed."]
        if "COMMITME-ATTR" in prompt:
            msg += ["-m", "Body.\n\nCo-Authored-By: Some Model <noreply@anthropic.com>"]
        c = subprocess.run(["git", "commit", "-q", *msg], capture_output=True, text=True)
        return f"Summary: commit exit {c.returncode} {c.stderr.strip()[:200]}\nSTATUS: {'done' if c.returncode == 0 else 'blocked — commit failed'}"
    if "Report stage " in prompt and not resumed:
        return stage(prompt)
    if "Canvas report of" in prompt or "REPORTAGAIN" in prompt:
        return reporter(prompt if "```json input\n" in prompt else store.read_text())
    if "FINDINGS" in prompt:  # a reviewer / helper result with numbered items
        return ("Summary: 3 findings\n### Findings\n- [F1] major `calc.py:2` — wrong sum\n- [F2] minor `calc.py:1` — name\n"
                "- **[F3]** nit — spacing\n- [C1] major — plan misses a test\nSTATUS: done")
    if resumed:
        solved = solve_from_history(store.read_text() if store.exists() else "", prompt)
        body = solved or f"fake {harness} resumed {session}"
    else:
        body = f"Summary: fake {harness} mapped 3 files\nfake {harness} result"
    status = "STATUS: blocked — fake question" if "BLOCKME" in prompt else "STATUS: done"
    return f"{body}\n{status}"


def main():
    harness = Path(sys.argv[0]).name
    argv = sys.argv[1:]
    if harness == "agy" and argv[:1] == ["usage"]:  # quota, not a job run (real format, recorded 2026-12-19)
        left = float(os.environ.get("FAKE_AGY_LEFT", "0.92"))
        print(json.dumps({"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": left, "reset_time": "2099-01-01T00:00:00Z"},
                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 1, "reset_time": "2099-01-01T00:00:00Z"}]},
            {"name": "Claude and GPT models", "buckets": []}]}}}))
        return
    with open(STATE / "calls.jsonl", "a") as f:
        f.write(json.dumps({"harness": harness, "argv": argv, "cwd": os.getcwd(),
                            "claude_config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
                            "git_config_count": os.environ.get("GIT_CONFIG_COUNT")}) + "\n")
    joined = " ".join(argv)
    if (STATE / f"down-{harness}").exists():  # this harness is out of quota / not licensed (real error texts)
        if harness == "codex":
            print(json.dumps({"type": "thread.started", "thread_id": str(uuid.uuid4())}))
            print(json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again later."}}))
            sys.exit(1)
        if harness == "agy":
            print("Error: RESOURCE_EXHAUSTED: quota exceeded for this plan", file=sys.stderr)
            sys.exit(1)
        if harness == "opencode":
            print(json.dumps({"type": "error", "sessionID": "ses_x", "error": {"type": "provider.auth",
                  "message": "Provider request failed with HTTP 403: unauthorized: not licensed to use Copilot"}}))
            return
        print(json.dumps({"type": "result", "subtype": "error", "is_error": True, "session_id": str(uuid.uuid4()),
                          "result": "Claude AI usage limit reached"}))
        sys.exit(1)
    if "NOSESSION" in joined:  # dies before printing any session id
        sys.exit(1)
    if "LATESESSION" in joined:  # busy before printing its session id (resume is impossible if interrupted now)
        time.sleep(float(os.environ.get("FAKE_SLOW", "30")))

    if harness == "codex":
        resumed = argv[:2] == ["exec", "resume"]
        prompt = argv[-1]
        session = argv[-2] if resumed else str(uuid.uuid4())
        print(json.dumps({"type": "thread.started", "thread_id": session}), flush=True)  # real codex: first line
        text = answer(harness, prompt, session, resumed)
        if text is None:
            sys.exit(1)
        print(json.dumps({"type": "turn.started"}))
        print(json.dumps({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": text}}))
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1100, "cached_input_tokens": 1000,
                                                              "output_tokens": 5}}))
        out = after(argv, "-o")
        if out:
            Path(out).write_text(text)
        if os.environ.get("CODEX_HOME"):  # the session file real codex writes, with its rate limits
            day = Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "12" / "19"
            day.mkdir(parents=True, exist_ok=True)
            with open(day / f"rollout-2026-12-19T00-00-00-{session}.jsonl", "a") as f:
                f.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
                    "primary": {"used_percent": 3.0, "window_minutes": 10080, "resets_at": 4070908800},
                    "secondary": None, "rate_limit_reached_type": None}}}) + "\n")

    elif harness == "agy" and after(argv, "--output-format") == "stream-json":
        prompt = after(argv, "-p")
        session = after(argv, "--conversation") or str(uuid.uuid4())
        emit = lambda e: print(json.dumps(e), flush=True)
        emit({"event": "init", "conversation_id": session, "init": {"model": after(argv, "--model")}})
        emit({"event": "step_update", "step_update": {"conversation_id": session, "step_index": 1, "state": "ACTIVE",
              "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "ls"}}}})
        text = answer(harness, prompt, session, "--conversation" in argv)
        if text is None:
            sys.exit(1)
        emit({"event": "step_update", "step_update": {"conversation_id": session, "step_index": 1, "state": "DONE",
              "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "ls"},
              "output": "Command exited with code 0.\n\nCommand output:\ncalc.py\r\n"}}})
        for i in range(0, len(text), 7):  # real agy streams the answer in small deltas
            emit({"event": "step_update", "step_update": {"conversation_id": session, "step_index": 2, "step_type": "agent_response",
                  "state": "ACTIVE", "text_delta": text[i:i + 7]}})
        emit({"event": "step_update", "step_update": {"conversation_id": session, "step_index": 2, "step_type": "agent_response",
              "state": "DONE", "text_delta": ""}})
        res = {"conversation_id": session, "status": "SUCCESS", "response": text, "num_turns": 1,
               "usage": {"input_tokens": 2000, "output_tokens": 300, "thinking_tokens": 100, "cache_read_tokens": 50000,
                         "total_tokens": 2300}}
        if text == "":
            res["denied_actions"] = [{"action": "command", "display_name": "Bash"}]
        emit({"event": "result", "result": res})

    elif harness == "agy":  # --output-format json, as used before 2026-12-19
        prompt = after(argv, "-p")
        session = after(argv, "--conversation") or str(uuid.uuid4())
        text = answer(harness, prompt, session, "--conversation" in argv)
        if text is None:
            sys.exit(1)
        print("I1218 12:00:00.000000       1 server.go:1] fake log noise", file=sys.stderr)
        data = {"conversation_id": session, "status": "SUCCESS", "response": text, "num_turns": 1}
        if text == "":
            data["denied_actions"] = [{"action": "command", "display_name": "Bash"}]
        # real agy prints raw newlines inside the JSON string: reproduce that
        print(json.dumps(data).replace("\\n", "\n"))

    elif harness == "opencode":
        prompt = argv[-1]
        session = after(argv, "--session") or f"ses_{uuid.uuid4().hex[:20]}"
        msg = f"msg_{uuid.uuid4().hex[:12]}"
        ev = lambda t, part: print(json.dumps({"type": t, "sessionID": session, "part": {"sessionID": session, "messageID": msg, **part}}), flush=True)
        provider = (after(argv, "-m") or "").split("/", 1)[0]
        if (STATE / f"down-provider-{provider}").exists() and provider == "local":  # its model server is not running
            ev("step_start", {"type": "step-start"})
            # the endpoint in the message carries a made-up credential, which must never leave stdout.log
            print(json.dumps({"type": "error", "sessionID": session, "error": {"name": "APIError", "data": {
                "message": "Cannot connect to API http://u:SENTINEL-SECRET@127.0.0.1:11434/v1: connect ECONNREFUSED",
                "isRetryable": True}}}), flush=True)
            time.sleep(float(os.environ.get("FAKE_SLOW", "30")))  # retrying, as opencode may do
            sys.exit(1)
        if (STATE / f"down-provider-{provider}").exists():  # one provider of opencode out of quota
            print(json.dumps({"type": "error", "sessionID": session, "error": {
                "type": "provider.rate_limit", "message": "Provider request failed with HTTP 429: rate limit exceeded"}}))
            return
        ev("step_start", {"type": "step-start"})
        if "LOSTCONN" in prompt:  # the model server goes away after a tool call
            ev("tool_use", {"type": "tool", "tool": "edit", "state": {"status": "completed"}})
            print(json.dumps({"type": "error", "sessionID": session, "error": {"name": "APIError", "data": {
                "message": "Cannot connect to API: connect ECONNREFUSED 127.0.0.1:11434"}}}), flush=True)
            sys.exit(1)
        if "AUTHERR" in prompt:  # real Copilot answer for an account without a licence
            print(json.dumps({"type": "error", "sessionID": session, "error": {"type": "provider.auth",
                  "message": "Provider request failed with HTTP 403: unauthorized: not licensed to use Copilot"}}))
            return
        text = answer(harness, prompt, session, "--session" in argv)
        if text is None:
            sys.exit(1)
        ev("text", {"type": "text", "text": text})
        ev("step_finish", {"type": "step-finish", "reason": "stop", "cost": 0.0012,
                           "tokens": {"input": 700, "output": 40, "reasoning": 10, "cache": {"read": 3000, "write": 0}}})
    elif harness == "claude":
        prompt = after(argv, "-p")
        session = after(argv, "--resume") or str(uuid.uuid4())
        # stream-json (--verbose): init first, the answer last
        print(json.dumps({"type": "system", "subtype": "init", "session_id": session}), flush=True)
        text = answer(harness, prompt, session, "--resume" in argv)
        if text is None:
            sys.exit(1)
        print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
            "five_hour": {"utilization": 0.05, "resetsAt": 4070908800, "status": "allowed"},
            "seven_day": {"utilization": 0.11, "resetsAt": 4070908800, "status": "allowed"}}}}))
        print(json.dumps({"type": "assistant", "session_id": session,
                          "message": {"content": [{"type": "text", "text": text}]}}))
        print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text,
                          "session_id": session, "total_cost_usd": 0.0032, "num_turns": 1, "permission_denials": [],
                          "usage": {"input_tokens": 5, "cache_creation_input_tokens": 995, "cache_read_input_tokens": 9000,
                                    "output_tokens": 80}}))
    else:
        sys.exit(f"unknown fake harness {harness}")


if __name__ == "__main__":
    main()
