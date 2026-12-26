"""The review pair and the suggestion pair of a Canvas report request: five read-only jobs that the server runs before
the reporter, in STEPS order, gated on the request record. Their results are checked strictly (one canvas-pair block,
every id answered once, the routing rules re-checked on the models that ran, no hidden or private text) and become
the problems and suggestions of facts.json and of the page. Names come from the jobs' records, never from model text."""
import fcntl
import json
import os
import re
import secrets

from .config import *  # noqa: F401,F403
from .jobs import *  # noqa: F401,F403
from .report import *  # noqa: F401,F403
from .report import _keys, _need, _read_regular, _real
from .routing import family, job_model, run_model
from .usage import model_key, model_label
from .util import *  # noqa: F401,F403

STEPS = (("review", "reviewer", "main"), ("recheck", "reviewer", "second"), ("suggest", "architect", "main"),
         ("correct", "architect", "helper"), ("verdicts", "reviewer", "third"))
TASKS = {"review": "review the whole change and list its potential problems and description notes",
         "recheck": "answer every problem of the first review (agree or dispute, with a reason); add problems and notes",
         "suggest": "propose improvements that do not repeat the listed problems",
         "correct": "correct the architect's suggestions and add your own",
         "verdicts": "answer every suggestion and every problem the second reviewer added (agree or dispute)"}
FIELDS = {"review": ("problems", "notes"), "recheck": ("verdicts", "problems", "notes"), "suggest": ("suggestions",),
          "correct": ("corrections", "suggestions"), "verdicts": ("verdicts",)}
MAX = {"problems": 15, "suggestions": 10, "notes": 8}  # per job: the item cards fit the reporter's 120 blocks
SEVERITIES, EFFORTS, VERDICTS = ("blocker", "major", "minor", "nit"), ("small", "medium", "large"), ("agree", "dispute")


def pair_jobs(p, rid, rec, repo, created):
    """The five stage jobs of request rid in STEPS order, [(id, job)], new distinct ids; they run in the repository
    checkout and read the recorded commits (harness.workdir_for). No inputs: the gate's input.json reaches them in
    the prompt (prompts.build_prompt), as no file outside the checkout may be read (agy's sandbox aborts the run)."""
    ids = []
    while len(ids) < len(STEPS):
        i = f"{rid[:15]}-{STEPS[len(ids)][1]}-{secrets.token_hex(2)}"
        if i not in ids and not (JOBS / p / i).exists():
            ids.append(i)
    return [(i, {"id": i, "project": p, "role": role, "harness": "auto", "model": f"{role}.{slot}", "effort": None,
                 "route": {"slot": slot, "tried": [], "fallbacks": []}, "repo": repo, "branch": rec["branch"],
                 "report_step": step, "inputs": [], "parent": rid,
                 "task": f"Report stage {step} of {rec['branch']} at {rec['head'][:12]} (base {rec['base'][:12]}): "
                         f"{TASKS[step]}. Your input is in this prompt.",
                 "created": created, "turn": 0, "session": None, "workdir": None})
            for i, (step, role, slot) in zip(ids, STEPS, strict=True)]


def _child(p, rid, rec, k):
    """(dir, job, status) of stage k; a child that is missing, unreadable or does not match the record and STEPS[k]
    (id, project, parent, branch, role, slot, report_step) counts as failed, a final status."""
    i, (step, role, slot) = rec["pair"][k], STEPS[k]
    d = JOBS / p / i
    job = load_job(d) or {}
    ok = d.is_dir() and _real(d) and job.get("id") == i and job.get("project") == p and job.get("parent") == rid \
        and job.get("branch") == rec["branch"] and job.get("role") == role \
        and (job.get("route") or {}).get("slot") == slot and job.get("report_step") == step
    status = read(d / "status", None) if ok else None
    return d, job, status.strip() if status is not None else "failed"


def _parse(k, text, st, forms, private):
    """Stage k's one canvas-pair block → its checked data with server-numbered ids, or Refused(field)."""
    found = fenced("canvas-pair", text)  # read as bytes: CRLF line ends stay
    _need(len(found) == 1 and len(found[0]) <= 256 << 10, "result", "needs exactly one ```json canvas-pair block "
          "of at most 256 KiB")
    try:
        data = json.loads(found[0])
    except (ValueError, RecursionError):  # RecursionError: nested deeper than the decoder allows
        raise Refused("result: the canvas-pair block is not JSON") from None
    step = STEPS[k][0]
    _keys(data, FIELDS[step], step)

    def t(v, at, n=1000):  # model text: scrubbed of local paths; hidden characters and private names invalidate it
        _need(isinstance(v, str) and v.strip() and len(v) <= n, at, f"a text of 1 to {n} characters")
        _need(not SURROGATE.search(v) and not HIDDEN.search(re.sub(r"[\n\t]", " ", v)), at, "no hidden characters")
        v = scrub(v, forms)
        _need(private is not None and not any(x.search(v) for x in private), at, "names another project, a work "
              "organisation or a work folder (or local.json is unreadable)")
        return v

    def many(key, one):
        v = data.get(key, [])
        _need(isinstance(v, list) and len(v) <= MAX.get(key, 60), f"{step}.{key}", f"at most {MAX.get(key, 60)} entries")
        return [one(x, f"{step}.{key}[{i}]") for i, x in enumerate(v)]

    def problem(x, at):
        _keys(x, ("path", "lines", "severity", "what", "why"), at)
        ln = x.get("lines")
        _need(ln is None or isinstance(ln, list) and len(ln) == 2 and all(type(n) is int for n in ln)
              and 1 <= ln[0] <= ln[1], f"{at}.lines", "[from, to] at head")
        _need(x.get("severity") in SEVERITIES, f"{at}.severity", ", ".join(SEVERITIES))
        return {"path": t(x.get("path"), f"{at}.path", 300), "lines": ln, "severity": x["severity"],
                "what": t(x.get("what"), f"{at}.what"), "why": t(x.get("why"), f"{at}.why")}

    def suggestion(x, at, fix=False):  # fix: a correction {id, note, and the fields it replaces}
        _keys(x, ("id", "area", "what", "why", "effort", "note") if fix else ("area", "what", "why", "effort"), at)
        _need(not fix or isinstance(x.get("id"), str), f"{at}.id", "a suggestion id")
        _need(fix and "effort" not in x or x.get("effort") in EFFORTS, f"{at}.effort", ", ".join(EFFORTS))
        keys = [k for k in ("area", "what", "why") if k in x] + ["note"] if fix else ["area", "what", "why"]
        return {**{k: t(x.get(k), f"{at}.{k}", 300 if k == "area" else 1000) for k in keys},
                **({"effort": x["effort"]} if "effort" in x else {}), **({"id": x.get("id")} if fix else {})}

    def verdict(x, at):
        _keys(x, ("id", "verdict", "reason"), at)
        _need(isinstance(x.get("id"), str), f"{at}.id", "an id of the list it answers")
        _need(x.get("verdict") in VERDICTS, f"{at}.verdict", "agree or dispute")
        return x.get("id"), (x["verdict"], t(x.get("reason"), f"{at}.reason"))

    def answers(want):
        rows = many("verdicts", verdict)
        ids = [i for i, _ in rows]
        _need(len(set(ids)) == len(ids) and set(ids) == set(want), f"{step}.verdicts",
              "answers every listed id exactly once: " + (", ".join(want[:30]) or "none"))
        return dict(rows)

    note = lambda x, at: t(x, at, 600)
    number = lambda prefix, start, xs: [{"id": f"{prefix}{start + n}", **x} for n, x in enumerate(xs, 1)]
    me, r1, a = st[k], st[0]["data"], st[2]["data"] if k > 2 else None
    if step == "review":
        return {"problems": number("P", 0, many("problems", problem)), "notes": many("notes", note)}
    if step == "suggest":
        return {"suggestions": number("S", 0, many("suggestions", suggestion))}
    if step == "recheck":
        _need(r1 is not None, step, "answers a review that is not available")
        _need(me["model"] != st[0]["model"], step, "ran on the model of reviewer.main")
        return {"verdicts": answers([x["id"] for x in r1["problems"]]),
                "problems": number("P", len(r1["problems"]), many("problems", problem)), "notes": many("notes", note)}
    if step == "correct":
        _need(a is not None, step, "corrects suggestions that are not available")
        _need(family(me["model"]) != family(st[2]["model"]), step, "ran in the model family of architect.main")
        cs = many("corrections", lambda x, at: suggestion(x, at, True))
        ids = [c["id"] for c in cs]
        _need(len(set(ids)) == len(ids) and set(ids) <= {x["id"] for x in a["suggestions"]}, f"{step}.corrections",
              "each names one suggestion of the architect, once")
        return {"corrections": {c.pop("id"): c for c in cs},
                "suggestions": number("S", len(a["suggestions"]), many("suggestions", suggestion))}
    _need(st[2]["status"] != "done" or family(me["model"]) != family(st[2]["model"]), step,
          "ran in the model family of architect.main")
    _need(all(st[j]["status"] != "done" or me["model"] != st[j]["model"] for j in (1, 3)), step,
          "ran on the model of reviewer.second or architect.helper")
    return {"verdicts": answers(answer_ids(st))}


def stages(p, rid, rec, cfg):
    """The five stages of request rid, in order: {step, status, data, why, label, model}. data is the checked result
    of a done stage (else None, and why says what is missing); label and model come from the finished run."""
    try:
        private = private_names(cfg)
    except Refused:
        private = None  # local.json unreadable: every text is invalid, the build itself refuses with the reason
    forms, st = path_forms(cfg), []
    for k, (step, role, slot) in enumerate(STEPS):
        d, job, status = _child(p, rid, rec, k)
        s = {"step": step, "status": status, "data": None, "why": f"{role}.{slot} {status}", "label": None, "model": None}
        st.append(s)
        if status != "done":
            continue
        run = next((r for r in reversed(job.get("runs") or []) if isinstance(r, dict) and r.get("status") == "done"), {})
        s.update(model=job_model(job, "done"), label=f"{role}.{slot} · " + model_label(model_key(
            run.get("harness"), run_model(run, job.get("model")), run.get("provider"))))
        try:  # an unreadable or invalid result invalidates this stage only
            s["data"], s["why"] = _parse(k, _read_regular(d / "result.md", 4 << 20, HOME).decode("utf-8"), st, forms,
                                         private), None  # never through a link: its texts reach the reporter's prompt
        except (OSError, UnicodeDecodeError):
            s["why"] = f"{role}.{slot}: result.md cannot be read as UTF-8 text"
        except Refused as e:
            s["why"] = f"{role}.{slot}: {e}"
    return st


def merged(st):
    """(problems, review state, suggestions) of the checked stages. Problems: the review's with the recheck's verdicts
    and the recheck's own with the verdicts job's ("checked"), else the first review's alone ("unverified"), else none.
    Suggestions (both architects valid): the architect's, corrected by the helper (proposer kept, corrected_by added),
    then the helper's own, each with the verdicts job's answer; a missing answer is null (not reviewed)."""
    r1, r2, a, h = (s["data"] for s in st[:4])

    def answer(s, i):
        v = (s["data"] or {}).get("verdicts", {}).get(i)
        return {"verdict": v and v[0], "reason": v and v[1], "verdict_by": v and s["label"]}
    if r1 and r2:
        probs = [{**x, "proposed_by": st[0]["label"], **answer(st[1], x["id"])} for x in r1["problems"]] + \
            [{**x, "proposed_by": st[1]["label"], **answer(st[4], x["id"])} for x in r2["problems"]]
    else:
        probs = [{**x, "proposed_by": st[0]["label"]} for x in r1["problems"]] if r1 else []
    sugg = []
    if a and h:
        for x in a["suggestions"]:
            c = h["corrections"].get(x["id"])
            fix = {**{k: c[k] for k in ("area", "what", "why", "effort") if k in c}, "corrected_by": st[3]["label"],
                   "correction": c["note"]} if c else {}
            sugg.append({**x, **fix, "proposed_by": st[2]["label"], **answer(st[4], x["id"])})
        sugg += [{**x, "proposed_by": st[3]["label"], **answer(st[4], x["id"])} for x in h["suggestions"]]
    return probs, "checked" if r1 and r2 else "unverified" if r1 else "not available", sugg


def answer_ids(st):
    """What the verdicts job answers: every final suggestion and every problem the recheck added."""
    probs, state, sugg = merged(st)
    return [x["id"] for x in sugg] + ([x["id"] for x in st[1]["data"]["problems"]] if state == "checked" else [])


def pair_facts(p, rid, rec, cfg):
    """facts.json's review and suggestions, recomputed from the stage results (never read back from facts.json)."""
    st = stages(p, rid, rec, cfg)
    probs, state, sugg = merged(st)
    why = lambda *ks: next((st[k]["why"] for k in ks if st[k]["why"]), None)
    review = {"available": True, "problems": probs, "notes": [{"text": x, "by": s["label"]} for s in st[:2]
                                                               for x in s["data"]["notes"]]} \
        if state == "checked" else {"available": False, "why": why(0, 1)}
    ok = st[2]["data"] and st[3]["data"] and (st[4]["data"] or not sugg)  # no suggestion: none to answer
    return {"review": review, "suggestions": {"available": True, "items": sugg} if ok else {
        "available": False, "why": why(2, 3, 4)}}


def stage_input(k, st, rec):
    """input.json of stage k: the recorded commits and what the earlier stages settled (without model names)."""
    probs, state, sugg = merged(st)
    plain = lambda xs: [{f: v for f, v in x.items() if not f.endswith("_by")} for x in xs]
    data = {"stage": STEPS[k][0], "branch": rec["branch"], "base": rec["base"], "head": rec["head"]}
    if k == 1:
        data.update(problems=st[0]["data"]["problems"], notes=st[0]["data"]["notes"],
                    answer=[x["id"] for x in st[0]["data"]["problems"]])
    elif k > 1:
        data.update(review=state, problems=plain(probs))
    if k == 3:
        data["suggestions"] = st[2]["data"]["suggestions"]
    if k == 4:
        data.update(suggestions=plain(sugg), answer=answer_ids(st))
    return data


TEXTS = {"text", "what", "why", "reason", "note", "correction"}  # what fit() may cut; never ids, paths or counts


def _texts(v, top=None, key=None):
    """[(container, key, top-level field)] of the texts in v that fit() may cut (also the strings of a notes list)."""
    if isinstance(v, dict):
        return [s for k, x in v.items() for s in ([(v, k, top or k)] if isinstance(x, str) and k in TEXTS
                                                  else _texts(x, top or k, k))]
    if isinstance(v, list):
        return [s for i, x in enumerate(v) for s in ([(v, i, top)] if isinstance(x, str) and key == "notes"
                                                     else _texts(x, top, key))]
    return []


def fit(data, budget=None):
    """(JSON text, cut) of data in at most budget UTF-8 bytes (INLINE_MAX), or (None, True): the history excerpts
    (tasks, results) are cut first, then the other texts, in each group the longest to a fair share, head and tail
    kept; ids, paths, counts and every other field stay whole, the JSON stays valid and a lone surrogate stays an
    escape. cut: some text says `[… N bytes cut …]`. data is not changed."""
    budget, data = budget or INLINE_MAX, json.loads(json.dumps(data))  # a copy, surrogates included
    dump = lambda: json.dumps(data, indent=1, ensure_ascii=False).encode("utf-8", "backslashreplace")
    slots = _texts(data)
    for group in ([s for s in slots if s[2] in ("tasks", "results")], [s for s in slots if s[2] not in ("tasks", "results")]):
        while (over := len(dump()) - budget) > 0 and group:
            sizes = [len(c[k].encode("utf-8", "surrogatepass")) for c, k, _ in group]
            caps = fair_caps(sizes, max(sum(sizes) - over - 48 * len(group), 0))
            for (c, k, _), cap in zip(group, caps, strict=True):
                c[k] = clip_bytes(c[k], cap)
            group = [s for s, cap in zip(group, caps, strict=True) if cap > 64]  # the rest can shrink no more
    text = dump()
    cut = any(re.search(r"\[… \d+ bytes cut …\]", c[k]) for c, k, _ in slots)
    return (text.decode(), cut) if len(text) <= budget else (None, True)


def report_gate(d, job, out=None):
    """schedule()'s rule for queued jobs of report requests: None (not one), "wait", "go" or ("skip", why). A stage
    waits until every earlier stage is final, then runs or is skipped when not needed or when its request was
    cancelled or rejected; the reporter waits for all five, then gets review and suggestions in its facts. On "go"
    out["inline"] is fit()'s (JSON, cut) for the prompt, the server's own data, and the same JSON replaces the
    job's input.json or facts.json (write_new; facts.json is read as a regular file of its own, never through a
    link). A job claiming a stage that its request does not list is skipped. No state of its own: a final stage
    never runs again, a fallback or recovery of an earlier one makes the later ones wait again."""
    p, rid = d.parent.name, job.get("parent")
    if job.get("role") == "reporter":
        rec = report_record(p, d.name)
        if not rec or rec["format"] != REPORT_FORMAT:
            return ("skip", f"requested for report format {rec['format']}; run `agent report` again") if rec else None
        if any(_child(p, d.name, rec, k)[2] not in FINAL for k in range(len(STEPS))):
            return "wait"
        try:  # as cmd_report wrote it: a ledger's lone surrogate is a JSON escape
            facts = json.loads(_read_regular(d / "facts.json", 4 << 20, HOME, single=True).decode("utf-8"))
        except (OSError, ValueError, RecursionError):  # a link, a hard link, not a file, too large, not JSON
            facts = None
        if not isinstance(facts, dict):
            return "skip", "its facts.json is not the regular file `agent report` wrote; run `agent report` again"
        return _go(d / "facts.json", {**facts, **pair_facts(p, d.name, rec, load_project(p))}, out)
    if "report_step" not in job and not (isinstance(rid, str) and RID.fullmatch(rid)):
        return None
    rec = report_record(p, rid) if isinstance(rid, str) else None
    k = rec["pair"].index(d.name) if rec and d.name in rec.get("pair", []) else None
    if k is None or _child(p, rid, rec, k)[2] != "queued":
        return "skip", "it is not a stage of a report request"
    parent = _reporter_status(p, rid)  # stages run only while their reporter is queued
    if parent in ("cancelled", "rejected"):
        return "skip", "its report request was cancelled"
    if parent is None:  # `agent report` is still queueing it
        return "wait"
    if parent != "queued":
        return "skip", ("its report request stopped before it was queued; run `agent report` again"
                        if parent == "stopped" else f"its reporter is {parent or 'without a status'}, not queued")
    if any(_child(p, rid, rec, j)[2] not in FINAL for j in range(k)):
        return "wait"
    st = stages(p, rid, rec, load_project(p))
    why = (k == 1 and not st[0]["data"] and f"the review is not available ({st[0]['why']})") or \
        (k == 3 and not st[2]["data"] and f"the suggestions are not available ({st[2]['why']})") or \
        (k == 4 and not answer_ids(st) and "nothing to answer: no suggestion and no problem added by the recheck")
    if why:
        return "skip", why
    return _go(d / "input.json", stage_input(k, st, rec), out)


def _reporter_status(p, rid):
    """The reporter's status. `agent report` queues it after its stages, holding the project's request lock: without
    a status, None (wait) while someone holds that lock, else "stopped" (read again under it: an interrupted request)."""
    f = JOBS / p / rid / "status"
    if (s := read(f, None)) is not None:
        return s.strip()
    try:
        fd = os.open(REPORTS / p / "requests" / ".lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return "stopped"
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:  # held: `agent report` (or a reporter reply) is between its stages and its reporter
        return None
    else:
        s = read(f, None)
        return s.strip() if s is not None else "stopped"
    finally:
        os.close(fd)  # releases the lock


def _go(f, data, out):
    """report_gate's "go": data fitted, written to f and handed to the prompt; else ("skip", why), never an error. A
    link or anything but a regular file at f is refused, not replaced."""
    if f.is_symlink() or f.exists() and not f.is_file():
        return "skip", f"its {f.name} is a link or not a regular file; the server never writes through one"
    try:
        text, cut = fit(data)
    except RecursionError:  # an edited facts.json nested too deep to write again
        text = None
    if text is None:
        return "skip", f"its input does not fit the {INLINE_MAX >> 10} KiB of a prompt even with every text cut"
    try:
        write_new(f, text)
    except OSError as e:
        return "skip", f"cannot write its {f.name} ({e.strerror or e})"
    if out is not None:
        out["inline"] = text, cut
    return "go"
