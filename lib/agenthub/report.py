"""Canvas reports (context-canvas): the pinned renderer, the reporter's checked input, restricted builds and
immutable versions under state/reports. Builds run in a server thread; the web UI serves published pages only."""
import bisect
import contextlib
import hashlib
import html
import io
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from .config import *  # noqa: F401,F403
from .jobs import *  # noqa: F401,F403
from .projects import *  # noqa: F401,F403
from .stats import *  # noqa: F401,F403
from .usage import *  # noqa: F401,F403
from .usage import _load
from .util import *  # noqa: F401,F403
from .web import *  # noqa: F401,F403
from .web import _git_capped, _is_partial_clone

RENDERER, LANGS = "canvas-build.mjs", ("en", "uk")
REPORT_FORMAT = 3  # 3: sections, removed lines, review and suggestion pairs; a head is reported once more per new format
OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
ID = re.compile(r"[A-OQ-Z]\d{1,4}", re.ASCII)  # renderer block ids; P is the reader's pins
TARGET = re.compile(r"([A-OQ-Z]\d{1,4})(?::[1-9]\d{0,6}(?:-[1-9]\d{0,6})?)?", re.ASCII)
SURROGATE = re.compile(r"[\ud800-\udfff]")
LOC = re.compile(r"`([A-Za-z0-9_.+@/-]+):\d+")  # a finding's `path:line`
OUTCOMES = ("fixed", "accepted", "rejected", "deferred", "duplicate")
# The reporter's fields per block kind, from the renderer audit (step 0): file-backed fields (file, sources, string
# layout, images), raw html, ref labels, author colours and segment labels never reach the renderer. An explain block
# may list the changed files it does not show (not_shown), as literal text, and carry a diagram spec the server draws.
FIELDS = {"explain": {"id", "kind", "section", "title", "meta", "text", "refs", "width", "not_shown", "diagram"},
          "comment": {"id", "kind", "section", "finding", "item", "label", "text", "refs", "width"},
          "code": {"id", "kind", "section", "path", "lines", "title", "note", "width"},
          "text": {"id", "kind", "section", "content", "title", "note", "width"}}
# Format 3: every reporter block belongs to one section, in this order; the server puts a heading (Z1–Z5) at each start.
SECTIONS = ("description", "problems", "suggestions", "tests", "appendix")
HEADINGS = {"description": ("PR description", "Опис PR"), "problems": ("Potential problems", "Можливі проблеми"),
            "suggestions": ("Suggestions", "Пропозиції"), "tests": ("Tests", "Тести"), "appendix": ("Appendix", "Додаток")}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def locations(text):
    """The files a finding's text names as `path:line` (LOC), each once in order: build_docs needs a ref for each."""
    return list(dict.fromkeys(LOC.findall(text or "")))


def finding_fact(f):
    """A ledger finding in the reporter's facts; locations come from its whole text and stay whole when fit() cuts it."""
    return {"id": f"{f['job']}#{f['ref']}", **{k: f[k] for k in ("severity", "text", "outcome", "note", "same_as", "by",
                                                                 "commits", "commits_exact")}, "locations": locations(f["text"])}


def _read_regular(f, limit, base, single=False):
    """Bytes of a regular file below `base`, reached without any symlink under it, at most `limit` (single: and no
    other hard link to it); else OSError."""
    if Path(os.path.realpath(f)) != base.resolve() / f.relative_to(base):
        raise OSError(f"{f.name}: reached through a symlink")
    with os.fdopen(os.open(f, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as h:
        st = os.fstat(h.fileno())
        if not stat.S_ISREG(st.st_mode) or single and st.st_nlink != 1:
            raise OSError(f"{f.name} is not a regular file" + " of its own" * single)
        data = h.read(limit + 1)
    if len(data) > limit:
        raise OSError(f"{f.name} is too large")
    return data


def write_new(p, text):
    """Replace p by a new file in one rename: written to a fresh temporary file of the same folder (O_EXCL: never a
    file or link someone left there), so a link at p is replaced, never written through."""
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def canvas_pin():
    """config/canvas.json → (pin, None), or (None, why): a tag, an https url, the ZIP's and the renderer's sha256."""
    try:
        p = json.loads(CANVAS_FILE.read_text())
        ok = (re.fullmatch(r"v\d+\.\d+\.\d+(-[0-9A-Za-z]+(\.[0-9A-Za-z]+)*)?", p["tag"]) and p["url"].startswith("https://")
              and all(re.fullmatch(r"[0-9a-f]{64}", p[k]) for k in ("sha256", "renderer_sha256")))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        return None, f"{CANVAS_FILE}: {e}"
    return (p, None) if ok else (None, f"{CANVAS_FILE}: needs a tag, an https url, sha256 and renderer_sha256")


def verified_renderer():
    """(renderer file, None) when the pinned renderer is installed — a regular file with the pinned digest, no symlink
    below the hub — checked before every build; else (None, why)."""
    pin, why = canvas_pin()
    if why:
        return None, why
    try:
        ok = _sha(_read_regular(VENDOR / pin["tag"] / RENDERER, 8 << 20, HOME)) == pin["renderer_sha256"]
    except OSError as e:
        return None, f"renderer not installed ({e}); run bin/install.sh"
    return (VENDOR / pin["tag"] / RENDERER, None) if ok else (None, "the installed renderer does not match its pinned "
                                                                     "digest; run bin/install.sh")


def _download(url):
    with urllib.request.urlopen(url, timeout=60) as r:
        data = r.read((16 << 20) + 1)
    if len(data) > 16 << 20:
        raise ValueError("the download is larger than 16 MiB")
    return data


def install_renderer(fetch=None):
    """bin/install.sh: download the pinned ZIP, check both digests, unpack it into vendor/context-canvas/<tag>/ →
    (ok, message). A good install is kept; a bad one is replaced only by a verified download; offline or a refused
    ZIP leaves everything as it was (install.sh only warns)."""
    pin, why = canvas_pin()
    if why:
        return False, why
    if verified_renderer()[0]:
        return True, f"ok      renderer {pin['tag']}"
    try:
        VENDOR.mkdir(parents=True, exist_ok=True)
        if Path(os.path.realpath(VENDOR)) != HOME.resolve() / VENDOR.relative_to(HOME):
            return False, f"{VENDOR} is reached through a symlink; nothing installed"
        data = (fetch or _download)(pin["url"])
        if _sha(data) != pin["sha256"]:
            return False, "the downloaded ZIP does not match the pinned sha256; nothing unpacked"
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = z.infolist()
            names = [i.filename for i in infos]
            if len(infos) > 10 or len(set(names)) != len(names) or RENDERER not in names or any(
                    not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", i.filename) or i.is_dir() or i.file_size > 4 << 20
                    or (i.external_attr >> 16) & 0o170000 not in (0, 0o100000) for i in infos):
                return False, "the ZIP holds unexpected members (folders, links, paths, too many); nothing unpacked"
            files = {i.filename: z.read(i) for i in infos}
        if _sha(files[RENDERER]) != pin["renderer_sha256"]:
            return False, f"{RENDERER} in the ZIP does not match renderer_sha256; nothing unpacked"
        tmp, dst = Path(tempfile.mkdtemp(dir=VENDOR, prefix=".new-")), VENDOR / pin["tag"]
        for name, b in files.items():
            (tmp / name).write_bytes(b)
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.exists():
            shutil.rmtree(dst)  # a bad install, replaced only now that a verified one is ready
        tmp.rename(dst)
    except Exception as e:  # noqa: BLE001 — offline, refused or broken download: install.sh goes on with a warning
        return False, f"renderer not installed: {e}"
    return True, f"installed renderer {pin['tag']} into {dst}"


# ---------------------------------------------- the renderer's input: git excerpts, privacy, the reporter's allowlist

def branch_base(repo, branch):
    """Where a branch left the base branch: its merge-base with local main, else master, else the remote's default."""
    ref = next((b for b in ("refs/heads/main", "refs/heads/master", "refs/remotes/origin/HEAD")
                if git(repo, "rev-parse", "--verify", "--quiet", b).returncode == 0), None)
    return (ref and git(repo, "merge-base", ref, branch).stdout.strip()) or None


def _git(repo, args, cap=1 << 20):
    """stdout (bytes) of hardened, bounded git (web._git_capped: no parent repository, no config), or None."""
    r = _git_capped(Path(repo), args, cap, time.monotonic() + 10)
    return r.stdout if r and r.returncode == 0 else None


def check_revs(repo, base, head):
    """Why the recorded commits cannot be read safely, or None: the repository has a .git of its own and is no partial
    clone, base and head are commits, base is an ancestor of head."""
    repo = Path(repo)

    def probe(_r, *a):
        return _git_capped(repo, list(a), 1 << 16, time.monotonic() + 5)
    if os.pathsep in str(repo.parent) or not (repo / ".git").exists() or _is_partial_clone(repo, git=probe):
        return "the repository cannot be read safely (no .git of its own, or a partial clone)"
    if not all(isinstance(c, str) and OID.fullmatch(c) and _git(repo, ["cat-file", "-t", c], 64) == b"commit\n"
               for c in (base, head)):
        return "base or head is not a commit of the repository"
    if _git(repo, ["merge-base", "--is-ancestor", base, head], 64) is None:
        return "base is not an ancestor of head"
    return None


def blob_lines(repo, head, path):
    """Lines of a regular file at head (UTF-8 text, at most 1 MiB; no symlink, submodule or folder), or None."""
    ls = _git(repo, ["ls-tree", "--end-of-options", head, "--", path], 4096)
    m = ls and re.fullmatch(rb"100(?:644|755) blob (" + OID.pattern.encode() + rb")\t" + re.escape(path.encode()) + rb"\n",
                            ls)
    data = _git(repo, ["cat-file", "blob", m[1].decode()], 1 << 20) if m else None
    if data is None or b"\0" in data:
        return None
    try:
        lines = data.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        return None
    return lines[:-1] if lines[-1] == "" else lines


def diff_hunks(repo, base, head, path):
    """[(a, b, c, d)] of base..head in path, top to bottom: each hunk @@ -a,b +c,d @@ replaces base lines a…a+b-1
    by head lines c…c+d-1 (no context, no renames); None when git fails, its output is capped or the diff is binary
    (the changes are unknown: never shown as none)."""
    out = _git(repo, ["diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "-U0", base, head, "--",
                      path], 4 << 20)
    if out is None or re.search(rb"^Binary files ", out, re.M):
        return None
    return [tuple(int(x or 1) for x in h)
            for h in re.findall(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", out, re.M)]


def changed_files(repo, base, head):
    """[{path, added, removed, test}] of base..head, paths exact (no renames: a rename is a deletion and an addition;
    binary files have null counts); None when git fails, its output exceeds 8 MiB or a record is malformed or not
    UTF-8 — the caller refuses the report (fail closed)."""
    out = _git(repo, ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=none", "--numstat",
                      "-z", base, head, "--"], 8 << 20)
    if out is None or out and not out.endswith(b"\0"):
        return None
    files = []
    for r in out.split(b"\0")[:-1]:  # added, removed, path: split on the first two tabs only
        m = re.fullmatch(rb"(\d+|-)\t(\d+|-)\t(.+)", r, re.S)
        try:
            path = m[3].decode("utf-8") if m else None
        except UnicodeDecodeError:
            path = None
        if path is None:
            return None
        files.append({"path": path, **{k: None if v == b"-" else int(v) for k, v in (("added", m[1]), ("removed", m[2]))},
                      "test": line_kind(path) == "tests"})
    return files


def path_forms(cfg, *extra):
    """[(local path, placeholder)], longest first: the repository, the hub, the home folder (also as real paths) and
    extra pairs such as the staging folder."""
    pairs = {}
    for p, rep in ((cfg["repo"], "<repo>"), (HOME, "<hub>"), (Path.home(), "~"), *extra):
        for q in (str(p), os.path.realpath(p)):
            pairs.setdefault(q, rep)
    return sorted(pairs.items(), key=lambda x: -len(x[0]))


def scrub(s, forms):
    for p, rep in forms:
        s = s.replace(p, rep)
    return s


# a raw GitHub fetch URL, exact host: git@github.com:ORG/REPO, ssh://git@github.com[:port]/ORG/REPO, https://[user@]…
# (userinfo without the delimiters / ? # \ : with them the real host comes before the @)
GH_ORIGIN = re.compile(r"(?:git@github\.com:|ssh://git@github\.com(?::\d+)?/|https://(?:[^@/?#\\\s]+@)?github\.com/)"
                       r"([A-Za-z0-9-]+)/[\w.-]+/?", re.ASCII)


def _report_work(cfg, pol):
    """True if cfg's report may name the work names: a work project (project_tags, same policy read; never more) with
    the stored tag work or inside a work folder, or else whose one raw `origin` URL is a GitHub URL (exact host) of a
    work organisation and also Git's effective fetch URL (no rewrite to another host). Anything else: no (fail
    closed)."""
    if "work" not in project_tags(cfg, pol):
        return False
    if "work" in stored_tags(cfg) or any(inside(cfg["repo"], p) for p in pol["paths"]):
        return True
    if not pol["orgs"]:
        return False
    repo = Path(cfg["repo"])
    out = _git(repo, ["config", "--local", "--get-all", "remote.origin.url"], 4096)
    # Remove only Git's terminator. Multiple values leave a newline and cannot match a URL.
    m = GH_ORIGIN.fullmatch(out.decode("utf-8", "replace").removesuffix("\n") if out is not None else "")
    if not m or m[1].lower() not in {o.lower() for o in pol["orgs"]}:
        return False
    effective = _git_capped(repo, ["remote", "get-url", "--all", "origin"], 4096, time.monotonic() + 5,
                            read_config=True)
    return bool(effective and effective.returncode == 0 and effective.stdout == out)


def private_names(cfg):
    """Whole-token patterns no report may contain: the other registered projects (always, also when a name overlaps a
    work name), and local.json's work organisations and work folders (also their names) unless the project is work
    by _report_work: a work report stays local and may name them all. An unreadable local.json refuses: the policy is
    unknown (fail closed)."""
    pol = work_policy()
    _need(not pol["problem"], "local.json", "cannot be read, so private names are unknown; fix it, then `agent reply`")
    work = [] if _report_work(cfg, pol) else pol["orgs"] + [x for p in pol["paths"] for x in (str(p), p.name)]
    names = [c["name"] for c in all_projects() if c and c.get("name") != cfg["name"]] + work
    return [re.compile(r"(?<![\w-])" + re.escape(n) + r"(?![\w-])", re.I) for n in dict.fromkeys(names) if n]


class Refused(ValueError):
    """Reporter input that is not allowed; the message names the field, never a private value."""


def _need(ok, at, what):
    if not ok:
        raise Refused(f"{at}: {what}")


def _keys(v, allowed, at):
    _need(isinstance(v, dict), at, "must be an object")
    _need(not set(v).difference(allowed), at, f"unexpected field (allowed: {', '.join(sorted(allowed))})")


def _text(v, at, lang, both=False, limit=2000):
    """One language's text of {"en", "uk"} (required when `both`), or one string for both languages."""
    if isinstance(v, dict) and set(v) == set(LANGS):
        v, at = v[lang], f"{at}.{lang}"
    else:
        _need(not both, at, 'must be {"en": …, "uk": …}')
    _need(isinstance(v, str) and v.strip() and len(v) <= limit, at, f"must be a text of 1 to {limit} characters")
    _need(not SURROGATE.search(v), at, "must be valid Unicode text")
    return v


def _html(s):
    """Plain text → the renderer's html: everything escaped, blank lines → paragraphs, `x` → <code>; the renderer's
    [[C1:2|label]] links survive (escaping keeps [ ] | :)."""
    return "".join("<p>" + re.sub(r"`([^`\n]+)`", r"<code>\1</code>", p) + "</p>"
                   for p in re.split(r"\n\s*\n", html.escape(s.strip())))


def _lit(s):
    """Text shown literally inside html: escaped (quotes too), [ ] as entities so no renderer link [[…]] can form."""
    return html.escape(s).replace("[", "&#91;").replace("]", "&#93;")


SVG_TAG = re.compile(r"</?(?:svg|rect|text|tspan|path|polygon)\b[^>]*>")  # _diagram's fixed markup; text is escaped


def _clean(v, at, forms, private, is_html=False):
    """Every string scrubbed of local paths (escaped placeholders inside html); refused when it names a private
    project, organisation or folder — the message names the field only. In html the diagrams' fixed SVG tags are not
    scanned (their labels were checked whole before layout); every text between them is."""
    if isinstance(v, str):
        _need(not SURROGATE.search(v), at, "must be valid Unicode text")
        if is_html:
            forms = [(encode(p), encode(r)) for p, r in forms for encode in (_lit, html.escape)]
        v = scrub(v, forms)
        plain = html.unescape(SVG_TAG.sub(" ", v)) if is_html else v
        _need(not any(p.search(plain) for p in private), at, "names another project, a work organisation or a work folder")
        return v
    if isinstance(v, list):
        return [_clean(x, f"{at}[{i}]", forms, private) for i, x in enumerate(v)]
    if isinstance(v, dict):
        return {k: _clean(x, f"{at}.{k}", forms, private, k == "html") for k, x in v.items()}
    return v


def _ledger(f, lang, project):
    """A card's ledger line from ledger fields only: outcome, duplicate / also raised as, the fixing job, commits."""
    en, out = lang == "en", f.get("outcome") if f.get("outcome") in OUTCOMES else "open"
    parts = [("ledger: " if en else "реєстр: ") + out]
    if f.get("same_as"):
        parts.append((("duplicate of ", "дублікат ") if out == "duplicate" else ("also raised as ", "також як "))[not en]
                     + str(f["same_as"]))
    fixer = load_job(JOBS / project / f["by"]) if isinstance(f.get("by"), str) and JOB_ID.fullmatch(f["by"]) else None
    if fixer:
        parts.append(("fixed by " if en else "виправив ") + f"{fixer.get('role')} {fixer.get('harness')}/{fixer.get('model')}")
    cs = f.get("commits") or []
    if cs and f.get("commits_exact"):
        parts.append(("fixed in " if en else "виправлено в ") + ", ".join(f"{c['sha']} {c['subject']}" for c in cs))
    elif cs:
        parts.append(("commits of the fixing job: " if en else "коміти виправлення: ") + " ".join(c["sha"] for c in cs))
    return " · ".join(parts)


def branch_jobs(project, rec):
    """The jobs a report presents: every job that ran on the branch, except the stages of report requests (their
    results are problems and suggestions, never findings or task results)."""
    jobs = _load(project)
    return [(JOBS / project / i, jobs[i]) for i in sorted(jobs) if job_branch(project, jobs[i]) == rec["branch"]
            and not (isinstance(jobs[i].get("parent"), str) and RID.fullmatch(jobs[i]["parent"]))]


def report_tasks(project, pairs, root=None):
    """A reporter's task inputs: the task files of orchestrator `root`, or of the orchestrators among the branch jobs
    (pairs) and their parents; jobs of this project only, each file in input order and checked (project_task_file)."""
    jobs = _load(project)
    ids = [root] if root else sorted({i for x, j in pairs if j.get("role") != "reporter"
                                      for i in (x.name, j.get("parent")) if isinstance(i, str)})
    orchs = [jobs[i] for i in ids if (jobs.get(i) or {}).get("role") == "orchestrator"]
    return list(dict.fromkeys(f for j in orchs for f in project_job_tasks(project, j)))


INLINE_MAX = 256 << 10  # UTF-8 bytes of the JSON one prompt carries (pair.fit): every harness gets its prompt through
#                         the command line, which with the environment must stay under ARG_MAX (macOS: 1 MiB)
EXCERPTS_MAX = 96 << 10  # UTF-8 bytes of task files and job results that `agent report` keeps, all of them together
CUT = "[… {} bytes cut …]"


def fair_caps(sizes, total):
    """Fair caps for sizes that add up to at most total: the smallest stay whole, the largest get equal shares."""
    caps, left = [0] * len(sizes), total
    for n, i in enumerate(sorted(range(len(sizes)), key=lambda i: sizes[i])):
        caps[i] = min(sizes[i], left // (len(sizes) - n))
        left -= caps[i]
    return caps


def clip_bytes(s, cap):
    """s cut to at most cap UTF-8 bytes (or to the marker alone), head and tail kept, the marker saying how much."""
    b = s.encode("utf-8", "surrogatepass")
    if len(b) <= cap:
        return s
    half = max(cap - len(CUT.format(len(b)).encode()) - 2, 0) // 2
    head, tail = b[:half].decode("utf-8", "ignore"), b[len(b) - half:].decode("utf-8", "ignore")
    return f"{head}\n{CUT.format(len(b) - len(head.encode()) - len(tail.encode()))}\n{tail}"


def report_excerpts(pairs, tasks, forms):
    """facts.json's tasks [{name, text}] and results [{job, role, text}]: the checked task files and the results of the
    branch jobs (pairs), read here as regular files below the hub (never through a link), local paths scrubbed; beyond
    EXCERPTS_MAX bytes in all, the longest are cut to a fair share, head and tail kept. The reporter gets them in its
    prompt and reads no file outside its checkout."""
    items = [({"name": Path(f).name}, Path(f)) for f in tasks] + \
        [({"job": d.name, "role": j.get("role")}, d / "result.md") for d, j in pairs if j.get("role") != "reporter"]
    texts = {}
    for n, (_, f) in enumerate(items):
        try:
            texts[n] = scrub(_read_regular(f, 4 << 20, HOME).decode("utf-8", "replace"), forms)
        except (OSError, ValueError):  # missing, a link, too large, or outside the hub: left out
            pass
    caps = fair_caps([len(t.encode()) for t in texts.values()], EXCERPTS_MAX)
    texts = {n: clip_bytes(t, cap) for (n, t), cap in zip(texts.items(), caps, strict=True)}
    out = [{**m, "text": texts[n]} for n, (m, _) in enumerate(items) if n in texts]
    return [x for x in out if "name" in x], [x for x in out if "job" in x]


def branch_findings(project, rec):
    """Numbered findings of those jobs with their ledger outcomes (stats.task_findings)."""
    return task_findings(project, branch_jobs(project, rec))


def _ids(b):
    """The findings a card lists: one id, or a list whose first id is the card's primary."""
    v = b.get("finding")
    return [] if v is None else [v] if isinstance(v, str) else v


def _out(f):
    return f.get("outcome") if f.get("outcome") in OUTCOMES else "open"


def _linked(k, known):
    """The finding of this branch that duplicate k names (same_as), or None: an unlinked duplicate, or no duplicate."""
    s = known[k].get("same_as")
    return s if _out(known[k]) == "duplicate" and isinstance(s, str) and s in known and s != k else None


def _check_blocks(blocks, known, items):
    _need(isinstance(blocks, list) and 0 < len(blocks) <= 120, "blocks", "1 to 120 blocks")
    for i, b in enumerate(blocks):
        at, refs = f"blocks[{i}]", b.get("refs", []) if isinstance(b, dict) else []
        kind = b.get("kind") if isinstance(b, dict) else None
        _need(isinstance(kind, str) and kind in FIELDS, f"{at}.kind", "explain, comment, code or text")
        _keys(b, FIELDS[kind], at)
        _need(isinstance(b.get("id"), str) and ID.fullmatch(b["id"]) and b["id"][0] != "Z", f"{at}.id",
              "a capital letter (not P or Z: the reader's pins, the server's blocks) and a number")
        _need(b.get("width", "wide") == "wide" or type(b["width"]) is int and 200 <= b["width"] <= 2400, f"{at}.width",
              '"wide" or 200 to 2400')
        _need(isinstance(refs, list) and all(isinstance(r, str) and TARGET.fullmatch(r) for r in refs),
              f"{at}.refs", 'targets only: "C1", "C1:9" or "C1:9-12"')
        v = b.get("finding", "")
        # a card listing several findings may not split (a primary and its linked duplicates): refs for 60 code blocks
        cap = 60 if kind == "comment" and isinstance(v, list) and len(v) > 1 else 20
        _need(len(refs) <= cap, f"{at}.refs", f"at most {cap} refs" + (" (60 on a card listing several findings)"
                                                                      if cap == 20 else ""))
        _need(isinstance(v, str) or isinstance(v, list) and v and all(isinstance(k, str) for k in v)
              and len(set(v)) == len(v), f"{at}.finding", "one finding id, or a list of different ids")
        _need(all(k in known for k in _ids(b)), f"{at}.finding", "is not a finding of this branch")
        ns = b.get("not_shown", [{}])
        _need(isinstance(ns, list) and 0 < len(ns) <= 300, f"{at}.not_shown", "1 to 300 entries {path, why}")
        for j, e in enumerate(ns if "not_shown" in b else []):
            _keys(e, ("path", "why"), f"{at}.not_shown[{j}]")
            _need(isinstance(e.get("path"), str) and 0 < len(e["path"]) <= 300, f"{at}.not_shown[{j}].path",
                  "a changed file's path, or a folder ending in /, of 1 to 300 characters")
        _need(b.get("section") in SECTIONS, f"{at}.section", ", ".join(SECTIONS))
        _need("item" not in b or isinstance(b["item"], str) and b["item"] in items and "finding" not in b,
              f"{at}.item", "a problem or suggestion of this report (P1, S1, as in facts.json), without finding")
    _need(len({b["id"] for b in blocks}) == len(blocks), "blocks", "a block id is used twice")
    _need(sum("not_shown" in b for b in blocks) <= 1, "blocks", "one block at most lists not_shown")
    card = {}
    for i, b in enumerate(blocks):
        for k in _ids(b) + ([b["item"]] if "item" in b else []):
            _need(k not in card, "blocks", "a finding, problem or suggestion has more than one card")
            card[k] = i
    missing = [k for k in [*known, *items] if k not in card]
    _need(not missing, "blocks", f"every finding, problem and suggestion needs exactly one card; missing: "
          f"{', '.join(missing[:5])}")
    for i, b in enumerate(blocks):  # a primary first; duplicates join it, settled findings may share a card
        ids, at = _ids(b), f"blocks[{i}].finding"
        heads = [known[k] for k in ids if _out(known[k]) != "duplicate"]
        _need(len(ids) < 2 or _out(known[ids[0]]) != "duplicate", at,
              "a card with several findings starts with one that is not a duplicate")
        _need(len(heads) < 2 or not {_out(f) for f in heads} & {"open", "deferred"}, at, "open and deferred findings "
              "keep a card of their own (with their duplicates); fixed, accepted and rejected findings may share one")
        for k in ids:
            s = _linked(k, known)
            _need(s is None or card.get(s) == i, at, f"{k} is a duplicate of {s}: list it on that finding's card")


def _check_sections(blocks, arr, known, implicit=False):
    """Sections: the columns, read left to right, follow SECTIONS (implicit: the server's one column in the blocks'
    order, refused at blocks[i].section); an open or deferred finding and a problem go to problems, other findings to
    the appendix, a suggestion to suggestions, and every card there carries one of them (the reporter adds no problem
    of its own); description, tests and appendix are never empty. Every block is in one column or beside a block of
    its own section (near). Refs may cross sections."""
    sec = {b["id"]: SECTIONS.index(b["section"]) for b in blocks}
    for i, b in enumerate(blocks):
        at, ids = f"blocks[{i}]", _ids(b)
        want = ids and ("problems" if _out(known[ids[0]]) in ("open", "deferred") else "appendix") or \
            "item" in b and ("problems" if b["item"][0] == "P" else "suggestions")
        _need(not want or b["section"] == want, f"{at}.section", f"{want} for this card (open and deferred findings and "
              "problems: problems; other findings: appendix; suggestions: suggestions)")
        _need(want or b["kind"] != "comment" or b["section"] not in ("problems", "suggestions"), f"{at}.item",
              "a card in problems or suggestions carries a finding or an item")
    for s in ("description", "tests", "appendix"):
        _need(any(b["section"] == s for b in blocks), "blocks", f"section {s} needs at least one block")
    near, seen, last, idx = arr.get("near", {}), set(), 0, {b["id"]: i for i, b in enumerate(blocks)}
    for c, col in enumerate(arr["columns"]):
        for k, x in enumerate(col):
            at = f"arrange.columns[{c}][{k}]"
            _need(x in sec and x not in seen and x not in near, at, "a block of the report, listed once, not a near key")
            _need(sec[x] >= last, f"blocks[{idx[x]}].section" if implicit else at, (
                "without arrange.columns the blocks, in their order," if implicit else "the columns, read left to right,")
                + " follow the section order: " + ", ".join(SECTIONS))
            seen.add(x)
            last = sec[x]
    for k, t in near.items():
        _need(sec.get(k, -1) == sec.get(TARGET.fullmatch(t)[1]), f"arrange.near.{k}", "a block beside a block of its "
              "own section")
    missing = [x for x in sec if x not in seen and x not in near]
    _need(not missing, "arrange.columns", f"every block is in a column or near one; missing: {', '.join(missing[:5])}")


def _place(cols, sec, after):
    """Columns of block ids with the server's blocks added: each section's heading (Z1–Z5) before its first block (a
    section without blocks: before the next one's first, or at the end) and companions after their code block."""
    cur, out = -1, []
    for col in cols:
        out.append([])
        for x in col:
            while cur < sec[x]:
                cur += 1
                out[-1].append(f"Z{cur + 1}")
            out[-1] += [x, *after.get(x, [])]
    if out:
        out[-1] += [f"Z{k + 1}" for k in range(cur + 1, len(SECTIONS))]
    return out


def _headings(blocks, pair, lang):
    """The section headings Z1–Z5, server text only: what each section holds, whether the review and suggestion
    stages are available (with the reason), and what an empty problems section means."""
    uk, rv, sg = lang == "uk", pair["review"], pair["suggestions"]
    say = lambda en, ua: ua if uk else en
    n, m = len(rv.get("problems", [])), len(sg.get("items", []))
    text = {"description": say("What the PR changes and why, how it works, and the review tour.",
                               "Що змінює PR і чому, як це працює, і тур рецензування."),
            "problems": (say(f"The PR review is not available ({rv.get('why')}).", f"Рецензія PR недоступна "
                             f"({rv.get('why')}).") if not rv["available"] else say(
                f"The PR review pair found {n} potential problem(s); each card names who proposed and who answered it.",
                f"Пара рецензентів знайшла можливих проблем: {n}; на кожній картці — хто запропонував і хто відповів."))
            + ("" if any(b["section"] == "problems" and b["kind"] == "comment" for b in blocks)
               else say(" No open problems.", " Відкритих проблем немає.")),
            "suggestions": say(f"Suggestions are not available ({sg.get('why')}).", f"Пропозиції недоступні "
                               f"({sg.get('why')}).") if not sg["available"] else say(
                f"{m} suggestion(s) of the architect pair, each answered by a reviewer.",
                f"Пропозицій пари архітекторів: {m}; на кожну відповів рецензент.") if m else say(
                "No suggestions.", "Пропозицій немає."),
            "tests": say("What covers which part, and what was run.", "Що покриває яку частину і що запускали."),
            "appendix": say("Settled findings and the process.", "Закриті зауваження і процес.")}
    return {f"Z{k + 1}": {"id": f"Z{k + 1}", "kind": "explain", "title": HEADINGS[s][uk], "width": "wide",
                          "html": f"<p>{_lit(text[s])}</p>"} for k, s in enumerate(SECTIONS)}


def _code(blocks, repo, base, head):
    """({block id: path, stamp and segments}, {block id: its inline diff rows}) frozen from git. A file at head has the
    lines base..head added marked; removed lines inside or at the edge of its ranges (a hunk's removals sit before
    the head line after them; a point two ranges share goes to the one starting there) make the rows of its diff:
    base number, head number, -/+/space, text. A file the branch deleted (none at head, a changed file, text at base)
    is numbered at base, every line prefixed "- ". Removed lines count toward the budgets, head lines once."""
    code, diffs, total, files = {}, {}, 0, None
    for i, b in enumerate(blocks):
        if b["kind"] != "code":
            continue
        at, p, rs = f"blocks[{i}]", b.get("path"), b.get("lines")
        _need(isinstance(p, str) and len(p) <= 300 and re.fullmatch(r"[A-Za-z0-9_.+@-]+(/[A-Za-z0-9_.+@-]+)*", p)
              and not {".", ".."} & set(p.split("/")), f"{at}.path", "a relative path inside the repository")
        lines, deleted = blob_lines(repo, head, p), False
        if lines is None and _git(repo, ["ls-tree", "--end-of-options", head, "--", p], 4096) == b"":
            files = changed_files(repo, base, head) if files is None else files
            if p in {f["path"] for f in files or []}:
                lines, deleted = blob_lines(repo, base, p), True
        _need(lines is not None, f"{at}.path", f"is not a regular UTF-8 file of at most 1 MiB at {head[:12]}, nor such "
              f"a file at {base[:12]} that the branch deleted")
        _need(isinstance(rs, list) and 0 < len(rs) <= 8 and all(
            isinstance(r, list) and len(r) == 2 and all(type(n) is int for n in r) and 1 <= r[0] <= r[1] < r[0] + 200
            for r in rs) and all(x[1] < y[0] for x, y in zip(rs, rs[1:], strict=False)), f"{at}.lines",
            "1 to 8 ranges [from, to], top to bottom, at most 200 lines each")
        stamp = base if deleted else head
        _need(rs[-1][1] <= len(lines), f"{at}.lines", f"past the end of the file ({len(lines)} lines at {stamp[:12]})")
        hunks = [] if deleted else diff_hunks(repo, base, head, p)
        _need(hunks is not None, f"{at}.path", f"its changes since {base[:12]} cannot be read (git failed, or the diff "
              "is too large or binary): list it in not_shown")
        added = {c + j for _, _, c, d in hunks for j in range(d)}
        gone = {c if d else c + 1: range(a, a + n) for a, n, c, d in hunks if n}
        pts = [[q for q in gone if a <= q <= z + 1 and q != nxt]
               for (a, z), nxt in zip(rs, [r[0] for r in rs[1:]] + [0], strict=True)]
        length = sum(z - a + 1 for a, z in rs) + sum(len(gone[q]) for ps in pts for q in ps)
        _need(length <= 200, f"{at}.lines", "at most 200 lines across the block's ranges, removed lines included")
        total += length
        _need(len(code) < 60 and total <= 4000, at, "past the budget of 60 code blocks and 4000 code lines (removed "
              "lines included)")
        code[b["id"]] = {"path": p, "stamp": stamp[:12], "segments": [{"start": a, "lines": [
            {"n": n, "text": "- " * deleted + lines[n - 1], "added": n in added} for n in range(a, z + 1)]}
            for a, z in rs]}
        if any(pts):
            old = blob_lines(repo, base, p)
            _need(old is not None, f"{at}.path", f"removes lines, but is not a regular UTF-8 file of at most 1 MiB at "
                  f"{base[:12]}: list it in not_shown")
            ends = [c + d if d else c + 1 for _, _, c, d in hunks]  # the first head line after each hunk
            shift = [0] + [(a + n if n else a + 1) - e for (a, n, _, _), e in zip(hunks, ends, strict=True)]
            w = len(str(max(len(lines), len(old))))
            row = lambda bn, hn, m, t, w=w: f"{bn:>{w}} {hn:>{w}} {m} {t}"
            rows = []
            for (a, z), ps in zip(rs, pts, strict=True):
                rows += ["⋯"] if rows else []
                for n in range(a, z + 2):
                    rows += [row(o, "", "-", old[o - 1]) for o in (gone[n] if n in ps else ())]
                    if n <= z:  # an unchanged line n is base line n + the shift of the last hunk before it
                        rows.append(row("", n, "+", lines[n - 1]) if n in added else row(
                            n + shift[bisect.bisect_right(ends, n)], n, " ", lines[n - 1]))
            diffs[b["id"]] = rows
    return code, diffs


def _coverage(blocks, repo, base, head):
    """Every changed non-test file of base..head (recomputed, never read from facts.json) is the path of a code block
    or a not_shown entry: the same path, or a folder ending in / that contains it; every entry names a changed file.
    Refusals name entries and facts.json files[i] positions, never a path."""
    files = changed_files(repo, base, head)
    _need(files is not None, "blocks", "cannot list the branch's changed files; run `agent report` again")
    covers = lambda e, p: p == e or e.endswith("/") and p.startswith(e)
    shown = {b["path"] for b in blocks if b["kind"] == "code"}
    for i, b in enumerate(blocks):
        for j, e in enumerate(b.get("not_shown", [])):
            _need(any(covers(e["path"], f["path"]) for f in files), f"blocks[{i}].not_shown[{j}].path",
                  "matches no changed file of the branch")
    entries = [e["path"] for b in blocks for e in b.get("not_shown", [])]
    missing = [f"files[{i}]" for i, f in enumerate(files) if not f["test"] and f["path"] not in shown
               and not any(covers(e, f["path"]) for e in entries)]
    _need(not missing, "blocks", f"changed files neither shown in a code block nor listed in not_shown: {len(missing)} "
          f"(facts.json {', '.join(missing[:5])})")


def _check_places(src):
    tours, lay, arr = src.get("tours", []), src.get("layout", {}), src.get("arrange", {})
    _need(isinstance(tours, list) and len(tours) <= 3, "tours", "at most 3 tours")
    for i, t in enumerate(tours):
        _keys(t, ("id", "title", "steps"), f"tours[{i}]")
        _need(isinstance(t.get("id"), str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", t["id"]), f"tours[{i}].id",
              "a lowercase key")
        _need(isinstance(t.get("steps"), list) and 0 < len(t["steps"]) <= 40, f"tours[{i}].steps", "1 to 40 steps")
        for k, s in enumerate(t["steps"]):
            _keys(s, ("title", "note", "caption", "focus"), f"tours[{i}].steps[{k}]")
            fo = s.get("focus")
            _need(isinstance(fo, list) and 0 < len(fo) <= 20 and all(
                isinstance(x, str) and TARGET.fullmatch(x) or isinstance(x, list) and len(x) == 3 and isinstance(x[0], str)
                and ID.fullmatch(x[0]) and all(type(n) is int for n in x[1:]) and 0 < x[1] <= x[2] for x in fo),
                f"tours[{i}].steps[{k}].focus", 'blocks or ranges: "E1", "C1:9-12"')
    _need(isinstance(lay, dict) and len(lay) <= 120 and all(
        ID.fullmatch(k) and isinstance(v, dict) and set(v) == {"x", "y"} and all(
            type(c) in (int, float) and abs(c) <= 100000 for c in v.values()) for k, v in lay.items()), "layout",
        'only positions such as {"C1": {"x": 0, "y": 0}}')
    _keys(arr, ("rows", "columns", "near"), "arrange")
    _need(all(isinstance(arr.get(k, []), list) and len(arr.get(k, [])) <= 120 and all(
        isinstance(r, list) and len(r) <= 120 and all(isinstance(x, str) and ID.fullmatch(x) for x in r)
        for r in arr.get(k, [])) for k in ("rows", "columns")), "arrange", "rows and columns are lists of block ids")
    near = arr.get("near", {})
    _need(isinstance(near, dict) and all(ID.fullmatch(k) and isinstance(v, str) and TARGET.fullmatch(v)
                                         for k, v in near.items()), "arrange.near", "block id → target")
    columns = {x for c in arr.get("columns", []) for x in c}  # the renderer refuses any other target, after a run
    for k, v in near.items():
        t = TARGET.fullmatch(v)[1]
        _need(t in columns, f"arrange.near.{k}", f"{t} is not in arrange.columns; near puts a block beside a column")


def _who(f):
    return re.sub(r"[^A-Za-z0-9._/ ·-]", "", f"{f['role']} · {f['model']}")[:80]


def _rows(ids, known, lang, project):
    """One paragraph per finding of a card with several: full id, severity, author, its text and ledger line."""
    en, out = lang == "en", ""
    for k in ids:
        f, dup = known[k], _out(known[k]) == "duplicate"
        tail = (" · attached to " if en else " · приєднано до ") + ids[0] if dup and not _linked(k, known) else ""
        out += (f"<p>{('also raised: ' if en else 'також: ') if dup else ''}<b>{html.escape(k)}</b> {f['severity']} · "
                f"{html.escape(_who(f))}: {html.escape(f.get('text') or '')} "
                f"<i>{html.escape(_ledger(f, lang, project) + tail)}</i></p>")
    return out


NODE = re.compile(r"[a-z][a-z0-9_]{0,23}", re.ASCII)
HIDDEN = re.compile(r"[\x00-\x1f\x7f-\x9f\u00ad\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]")
CW, EW = 13, 11  # reserve one em per character for wide glyphs without scaling the text


def _label(v, at, lang, limit):
    s = _text(v, at, lang, limit=limit)
    _need(not HIDDEN.search(s), at, "no control, bidi or zero-width characters")
    return " ".join(s.split())


def _wrap(s, n=20):
    """Lines of at most n characters, broken at spaces; a longer word is split (labels are cleaned before this)."""
    lines = []
    for w in s.split():
        for j in range(0, len(w), n):
            if j == 0 and lines and len(lines[-1]) + len(w[:n]) < n:
                lines[-1] += " " + w[:n]
            else:
                lines.append(w[j:j + n])
    return lines


def _diagram(d, at, lang):
    """A diagram spec → (inline SVG, block width it needs). Only label text comes from the spec, escaped as the text of
    fixed elements; every number is computed here. Laid out in (rank, cross) coordinates, swapped for TB: ranks by the
    longest path over forward edges, groups as lanes; an edge to the next rank runs straight through its gap (widened
    for its label), longer and back edges through channels outside the lanes, so no edge or label crosses a node."""
    _keys(d, ("direction", "nodes", "edges"), at)
    tb, ns, es = d.get("direction", "LR"), d.get("nodes"), d.get("edges")
    _need(tb in ("LR", "TB"), f"{at}.direction", '"LR" or "TB"')
    _need(isinstance(ns, list) and 2 <= len(ns) <= 12, f"{at}.nodes", "2 to 12 nodes")
    _need(isinstance(es, list) and 1 <= len(es) <= 16, f"{at}.edges", "1 to 16 edges")
    tb, idx, groups, nodes, edges = tb == "TB", {}, {}, [], []
    for i, x in enumerate(ns):
        a = f"{at}.nodes[{i}]"
        _keys(x, ("id", "label", "group"), a)
        _need(isinstance(x.get("id"), str) and NODE.fullmatch(x["id"]) and x["id"] not in idx, f"{a}.id",
              "a lowercase key of at most 24 characters, used once")
        idx[x["id"]] = i
        g = json.dumps(x["group"], sort_keys=True) if "group" in x else None  # equal values share a group
        if g is not None and g not in groups:
            groups[g] = _label(x["group"], f"{a}.group", lang, 32)
        nodes.append((_wrap(_label(x.get("label"), f"{a}.label", lang, 40)), g))
    _need(len(groups) <= 4, f"{at}.nodes", "at most 4 groups")
    for i, e in enumerate(es):
        a = f"{at}.edges[{i}]"
        _keys(e, ("from", "to", "label"), a)
        s, t = (idx.get(e.get(k)) if isinstance(e.get(k), str) else None for k in ("from", "to"))
        _need(s is not None and t is not None, a, "from and to name nodes of this diagram")
        _need(s != t and (s, t) not in [x[:2] for x in edges], a, "no edge from a node to itself, none twice")
        edges.append((s, t, _label(e["label"], f"{a}.label", lang, 24) if "label" in e else None))
    n, back, state = len(nodes), set(), [0] * len(nodes)

    def visit(u):  # depth first in node order: an edge to a node still open closes a cycle
        state[u] = 1
        for k, (s, t, _) in enumerate(edges):
            if s == u and state[t] == 1:
                back.add(k)
            elif s == u and not state[t]:
                visit(t)
        state[u] = 2
    for u in range(n):
        if not state[u]:
            visit(u)
    rank = [0] * n
    for _ in range(n):
        for k, (s, t, _) in enumerate(edges):
            rank[t] = rank[t] if k in back else max(rank[t], rank[s] + 1)
    lw = lambda s: len(s) * EW + 8  # a label's width; its height is 14
    size = [(max(72, max(len(x) for x in ls) * CW + 24), len(ls) * 17 + 14) for ls, _ in nodes]
    er, ec = [z[tb] for z in size], [z[not tb] for z in size]  # extent along the rank and the cross axis
    R = max(rank) + 1
    band = [max(er[u] for u in range(n) if rank[u] == r) for r in range(R)]
    kind = ["back" if k in back else "next" if rank[t] == rank[s] + 1 else "skip" for k, (s, t, _) in enumerate(edges)]
    cext = [0 if x is None else lw(x) if tb else 14 for _, _, x in edges]  # a channel's label, beside its line
    chan, c = {}, 12 + sum(cext[k] + 12 for k in range(len(edges)) if kind[k] == "skip")
    inner = c
    for k in (k for k in range(len(edges)) if kind[k] == "skip"):  # cross-start side, the first nearest the lanes
        chan[k], inner = (inner - 6, -1), inner - cext[k] - 12
    pos, lanes = {}, {}
    for L in dict.fromkeys(g for _, g in nodes):  # one lane per group (and one for the ungrouped), in order
        pad, stacks = 12 if L else 0, [[u for u in range(n) if nodes[u][1] == L and rank[u] == r] for r in range(R)]
        tall = lambda s: sum(ec[u] for u in s) + 16 * (len(s) - 1)
        inside = max(max(tall(s) for s in stacks if s), lw(groups[L]) + 12 - 2 * pad if L and tb else 0)
        for s in stacks:
            y = c + pad + (inside - tall(s)) / 2
            for u in s:
                pos[u], y = y, y + ec[u] + 16
        lanes[L], c = (c, c + inside + 2 * pad), c + inside + 2 * pad + 24
    inner = c - 24
    returns = [k for k, route in enumerate(kind) if route == "back"]
    center = [pos[u] + ec[u] / 2 for u in range(n)]
    legs = {g: [] for g in range(-1, R)}  # gap g follows rank g; a channel leaves and enters through gaps
    for k in (*chan, *returns):
        legs[rank[edges[k][0]]].append(("out", k))
        legs[rank[edges[k][1]] - 1].append(("in", k))
    gap = {g: max(40 if 0 <= g < R - 1 else 12, 12 + 8 * len(ls)) for g, ls in legs.items()}
    mid = {}  # a labelled edge to the next rank → its label's place along the gap (unset: the gap's middle)
    for g in range(R - 1):
        ks = [k for k, (s, _, x) in enumerate(edges) if x and kind[k] == "next" and rank[s] == g]
        m = [((center[edges[k][0]] + center[edges[k][1]]) / 2, lw(edges[k][2])) for k in ks]  # line at the middle
        iv = [(c + 6, c + 6 + w) if tb else (c - 17, c) for c, w in m]  # each label's cross extent there
        if any(a < d and c < b for i, (a, b) in enumerate(iv) for c, d in iv[i + 1:]):  # would overlap: one slot each
            off = 12 + 8 * len(legs[g])  # past the channels' legs
            for k, (_, w) in zip(ks, m, strict=True):
                mid[k], off = off + (16 if tb else w + 12) / 2, off + (16 if tb else w + 12)
            gap[g] = max(gap[g], off + 12)
        elif ks:
            gap[g] = max(gap[g], max(14 if tb else w for _, w in m) + 24)
    for k, (s, t, x) in enumerate(edges):
        if tb and x and kind[k] == "next":  # a label beside its line, at its place along the gap
            fr = mid.get(k, gap[rank[s]] / 2) / gap[rank[s]]
            inner = max(inner, center[s] + (center[t] - center[s]) * fr + 6 + lw(x))
    for k in returns:  # keep return channels beyond the labels in the rank gaps
        chan[k], inner = (inner + 6, 1), inner + cext[k] + 12
    cross = inner + 12
    at_r, gap_at = [], {-1: (24 if tb else max(lw(v) for v in groups.values()) + 12) if groups else 0}  # group names
    r0 = gap_at[-1] + gap[-1]
    for r in range(R):
        at_r.append(r0)
        gap_at[r] = r0 + band[r]
        r0 += band[r] + gap[r]
    if not tb:  # a channel's label runs along the drawing, centred over its channel and kept inside
        r0 = max([r0] + [lw(x) + 12 for k, (_, _, x) in enumerate(edges) if x and kind[k] != "next"])
    W, H = math.ceil(cross if tb else r0), math.ceil(r0 if tb else cross)
    P = lambda r, c: (c, r) if tb else (r, c)  # (rank, cross) → (x, y)
    f = lambda *v: " ".join(f"{z:.1f}" for z in v)
    legx = {(side, k): gap_at[g] + 10 + 8 * j for g, ls in legs.items() for j, (side, k) in enumerate(ls)}
    o, texts = [f'<svg width="{W}" height="{H}" viewBox="0 0 {W} {H}" font-family="system-ui, sans-serif" '
                'font-size="13" fill="currentColor">'], []
    for L, (c0, c1) in lanes.items():  # a group's frame runs from the header strip to its last rank
        if L:
            end = max(at_r[rank[u]] + band[rank[u]] for u in range(n) if nodes[u][1] == L) + 10
            (x, y), (w, h), (gx, gy) = P(4, c0), P(end - 4, c1 - c0), (c0 + 10, 16) if tb else (10, c0 + 18)
            o.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="8" fill="none" '
                     f'stroke="currentColor" stroke-opacity="0.35" stroke-dasharray="4 3"/><text x="{gx:.1f}" '
                     f'y="{gy:.1f}" font-size="11" fill-opacity="0.7">{_lit(groups[L])}</text>')
    for k, (s, t, x) in enumerate(edges):
        a, b = (at_r[rank[s]] + band[rank[s]], center[s]), (at_r[rank[t]], center[t])
        if kind[k] == "next":
            r = a[0] + mid.get(k, (b[0] - a[0]) / 2)
            pts, lp = [a, b], (r, a[1] + (b[1] - a[1]) * (r - a[0]) / (b[0] - a[0]))
        else:
            (line, side), x1, x2 = chan[k], legx["out", k], legx["in", k]
            pts = [a, (x1, a[1]), (x1, line), (x2, line), (x2, b[1]), b]
            lp = ((x1 + x2) / 2, line + side * (3 + cext[k] / 2))
        q = [P(*p) for p in pts]
        (px, py), (qx, qy) = q[-2], q[-1]
        ux, uy = (qx - px) / math.hypot(qx - px, qy - py), (qy - py) / math.hypot(qx - px, qy - py)
        o.append(f'<path d="M {" L ".join(f(*p) for p in q)}" fill="none" stroke="currentColor" stroke-opacity="0.7"/>'
                 f'<polygon points="{f(qx, qy, qx - 8 * ux + 4 * uy, qy - 8 * uy - 4 * ux)} '
                 f'{f(qx - 8 * ux - 4 * uy, qy - 8 * uy + 4 * ux)}"/>')
        if x:
            lx, ly = P(*lp)
            if kind[k] == "next" and tb:  # beside the line
                lx, ly, anchor = lx + 6, ly + 4, "start"
            else:  # above the line, or beside its channel
                lx, ly, anchor = min(max(lx, lw(x) / 2), W - lw(x) / 2), ly + (-5 if kind[k] == "next" else 4), "middle"
            texts.append(f'<text x="{lx:.1f}" y="{ly:.1f}" font-size="11" text-anchor="{anchor}">{_lit(x)}</text>')
    for u, (ls, _) in enumerate(nodes):
        (x, y), (w, h) = P(at_r[rank[u]], pos[u]), P(band[rank[u]], ec[u])
        top = y + h / 2 - 8.5 * (len(ls) - 1) + 4.5  # the first line's baseline
        o.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="6" fill="currentColor" '
                 'fill-opacity="0.06" stroke="currentColor" stroke-opacity="0.6"/><text text-anchor="middle">' + "".join(
                     f'<tspan x="{x + w / 2:.1f}" y="{top + 17 * j:.1f}">{_lit(z)}</tspan>' for j, z in enumerate(ls))
                 + "</text>")
    return "".join(o + texts) + "</svg>", W + 40


def _item(it, lang):
    """An item card's server lines: the problem or suggestion as the stage proposed it, then who proposed, corrected
    and answered it (names from the jobs' records). Model text is literal: escaped, no renderer link can form."""
    en, v = lang == "en", {"agree": ("agreed by", "погодився"), "dispute": ("disputed by", "заперечив")}
    where = (it.get("path") or it.get("area")) + (":{}-{}".format(*it["lines"]) if it.get("lines") else "")
    by = [("proposed by " if en else "запропонував ") + it["proposed_by"]]
    if it.get("corrected_by"):
        by.append(("corrected by " if en else "виправив ") + f"{it['corrected_by']}: {it['correction']}")
    by.append(f"{v[it['verdict']][not en]} {it['verdict_by']}: {it['reason']}" if it.get("verdict") in v
              else "not reviewed" if en else "не перевірено")
    return (f"<p><b>{_lit(it['id'])}</b> <code>{_lit(where)}</code> {_lit(it['what'])}</p><p>{_lit(it['why'])}</p>",
            f"<p><i>{_lit(' · '.join(by))}</i></p>")


def _block(b, i, lang, code, known, items, akeys, project):
    ids, it = _ids(b), items.get(b.get("item"))
    fs = [known[k] for k in ids]
    f, group = fs[0] if fs else None, sum(_out(x) != "duplicate" for x in fs) > 1
    at, o = f"blocks[{i}]", {k: b[k] for k in ("id", "kind", "width", "refs") if k in b}
    o.update({k: _text(b[k], f"{at}.{k}", lang) for k in ("title", "meta", "label", "note") if k in b})
    if b["kind"] == "code":
        o.update(code[b["id"]], lang={".py": "py", ".md": "md"}.get(Path(b["path"]).suffix, "text"))
    elif b["kind"] == "text":
        o["content"] = _text(b.get("content"), f"{at}.content", lang, limit=4000)
    else:
        o["html"] = _html(_text(b.get("text"), f"{at}.text", lang, both=True, limit=8000))
    if "diagram" in b:  # never shrunk: the block is as wide as the diagram needs (the renderer's default is 560)
        svg, need = _diagram(b["diagram"], f"{at}.diagram", lang)
        _need(need <= 2400, f"{at}.diagram", f"needs a block {need} px wide, more than 2400: use TB, fewer nodes or "
              "shorter labels")
        _need({"wide": 900}.get(b.get("width"), b.get("width", need)) >= need, f"{at}.width",
              f"the diagram needs at least {need} ({lang}); leave width out to fit it")
        o["html"] += svg
        o.setdefault("width", max(560, need))
    if "not_shown" in b:  # literal path and reason: no `code` markup, no renderer links
        o["html"] += "<ul>" + "".join(f"<li><code>{_lit(e['path'])}</code> " + _lit(_text(
            e.get("why"), f"{at}.not_shown[{j}].why", lang, limit=300)) + "</li>" for j, e in enumerate(b["not_shown"])) \
            + "</ul>"
    if b["kind"] == "comment":  # author and badge come from the server; names sanitised, no colours
        who = it["proposed_by"] if it else _who(f) if f and not group else None  # a stage's label is kept whole
        o["author"] = akeys.setdefault(who, f"a{len(akeys) + 1}") if who else "reporter"
    if it:
        kind, verdict = it.get("severity") or it.get("effort"), {"agree": "agreed", "dispute": "disputed"}
        head_html, tail = _item(it, lang)
        o.update(badge=f"{kind} · {verdict.get(it.get('verdict'), 'not reviewed')}",
                 label=o.get("label") or f"{it['id']} · {kind}", html=head_html + o["html"] + tail)
    elif len(fs) > 1:  # a group of settled findings (badge: their one outcome, if shared) or a primary and duplicates
        n, outs = len(fs), {_out(x) for x in fs} - {"duplicate"}
        o.update(badge=(f"{min(outs)} · " if len(outs) == 1 else "") + f"{n} findings" if group
                 else f"{f['severity']} · {_out(f)}",
                 label=o.get("label") or (f"{n} findings" if group else f"{f['ref']} · {f['severity']} +{n - 1}"),
                 html=_rows(ids, known, lang, project) + o["html"])
    elif f:
        o.update(badge=f"{f['severity']} · {_out(f)}", label=o.get("label") or f"{f['ref']} · {f['severity']}",
                 html=f"<p><b>{html.escape(f['ref'])}</b> {html.escape(f.get('text') or '')}</p>{o['html']}"
                      f"<p><i>{html.escape(_ledger(f, lang, project))}</i></p>")
    return o


def _tour(t, i, lang, comp):
    """A tour; a step that focuses a code block also focuses that block's diff companion (comp) as a whole block."""
    ids = lambda s: dict.fromkeys(x[0] if isinstance(x, list) else TARGET.fullmatch(x)[1] for x in s["focus"])
    steps = [{"caption": _text(s.get("caption"), f"tours[{i}].steps[{k}].caption", lang, both=True),
              "focus": s["focus"] + [comp[x] for x in ids(s) if x in comp and comp[x] not in s["focus"]],
              **{x: _text(s[x], f"tours[{i}].steps[{k}].{x}", lang) for x in ("title", "note") if x in s}}
             for k, s in enumerate(t["steps"])]
    return {"id": t["id"], **({"title": _text(t["title"], f"tours[{i}].title", lang)} if "title" in t else {}),
            "steps": steps}


def build_docs(src, findings, cfg, rec, forms, private, pair=None):
    """{lang: the renderer's input}, rebuilt from the reporter's block through the allowlist (nothing is copied
    through): code frozen from git at the recorded head, finding cards filled from the ledger, problem and suggestion
    cards from the stage jobs (pair: pair_facts), sections with the server's headings in one reading order, every
    string scrubbed and checked for private names, every changed non-test file shown or listed. Raises
    Refused(field) before any renderer process starts."""
    _keys(src, ("title", "blocks", "tours", "layout", "arrange"), "top level")
    _need("layout" not in src, "layout", "not in report format 3: arrange.columns sets the reading order")
    pair = pair or {k: {"available": False, "why": "not run"} for k in ("review", "suggestions")}
    items = {x["id"]: x for x in pair["review"].get("problems", []) + pair["suggestions"].get("items", [])}
    blocks, known = src.get("blocks"), {f"{f['job']}#{f['ref']}": f for f in findings}
    _check_blocks(blocks, known, items)
    arr = src.get("arrange", {})
    implicit = isinstance(arr, dict) and "columns" not in arr
    if implicit:  # one column in the blocks' own order (checked against the sections); near keys stay beside it
        near = arr.get("near") if isinstance(arr.get("near"), dict) else {}
        src = {**src, "arrange": {**arr, "columns": [[b["id"] for b in blocks if b["id"] not in near]]}}
    code, diffs = _code(blocks, cfg["repo"], rec["base"], rec["head"])
    comp = {c: f"Z{101 + k}" for k, c in enumerate(diffs)}  # a code block's inline diff companion, a server block
    for i, b in enumerate(blocks):  # a problem in a file a code block shows refers to that block
        want = {c_id for c_id, c in code.items() if c["path"] == (items.get(b.get("item")) or {}).get("path")}
        _need(not want or any(TARGET.fullmatch(r)[1] in want for r in b.get("refs", [])), f"blocks[{i}].refs",
              f"problem {b.get('item')} is in a file a code block shows: refer to that block")
    cards = [(i, b, k) for i, b in enumerate(blocks) for k in _ids(b)]
    for i, b, k in cards:  # every `path:line` a listed finding names is shown next to that file's code
        for n, path in enumerate(locations(known[k].get("text")), 1):  # by path: a line from before the fix may be gone
            want = {c_id for c_id, c in code.items() if c["path"] == path}
            if not want:
                entry = _git(cfg["repo"], ["ls-tree", "--end-of-options", rec["head"], "--", path], 4096)
                _need(entry is not None, f"blocks[{i}].refs", f"cannot check file {n} of the finding at head")
                listed = any(path == e or e.endswith("/") and path.startswith(e)
                             for x in blocks for e in (y["path"] for y in x.get("not_shown", [])))
                if entry == b"" or not blob_lines(cfg["repo"], rec["head"], path) or listed and diff_hunks(
                        cfg["repo"], rec["base"], rec["head"], path) is None:  # absent, no line, or changes unreadable
                    want = {x["id"] for x in blocks if x["kind"] in ("code", "text")}
            _need(any(TARGET.fullmatch(r)[1] in want for r in b.get("refs", [])), f"blocks[{i}].refs",
                  f"finding {k} names a location (file {n} of its locations): refer to a code block that shows it")
    _check_places(src)
    arr = src["arrange"]
    _need("rows" not in arr, "arrange.rows", "not in report format 3: list the reading order in arrange.columns")
    _check_sections(blocks, arr, known, implicit)
    blocks = [{**b, "diagram": _clean(b["diagram"], f"blocks[{i}].diagram", forms, private)} if "diagram" in b else b
              for i, b in enumerate(blocks)]  # whole labels scrubbed and checked before wrapping splits them
    sec, beside, near = {b["id"]: SECTIONS.index(b["section"]) for b in blocks}, {}, {}
    for k, t in arr.get("near", {}).items():  # a companion follows its code block: in its column, or beside its target
        near.update({k: t, **({comp[k]: t} if k in comp else {})})
    for k, t in near.items():
        beside.setdefault(TARGET.fullmatch(t)[1], []).append(k)
    cols = _place(arr["columns"], sec, {c: [z] for c, z in comp.items()})
    order = [y for col in cols for x in col for y in (x, *beside.get(x, []))]  # the reading order; near keys follow
    akeys, docs, idx = {}, {}, {b["id"]: i for i, b in enumerate(blocks)}
    idx.update({z: idx[c] for c, z in comp.items()})  # a companion's refusal names its code block
    for lang in LANGS:
        out = {b["id"]: _block(b, i, lang, code, known, items, akeys, cfg["name"])
               for i, b in enumerate(blocks)} | _headings(blocks, pair, lang) | {z: {
                   "id": z, "kind": "explain", "width": "wide", "title": ("Зміни в " if lang == "uk" else "Diff of ")
                   + code[c]["path"], "meta": f"{rec['base'][:12]}..{rec['head'][:12]}",
                   "html": "<pre>" + "\n".join(map(_lit, diffs[c])) + "</pre>"} for c, z in comp.items()}
        doc = {"format": "canvas-review/1", "id": f"report-{rec['head'][:12]}",
               "title": _text(src.get("title", rec["branch"]), "title", lang),
               "authors": {"reporter": {"name": "reporter"}, **{k: {"name": n} for n, k in akeys.items()}},
               "blocks": None, **({"tours": [_tour(t, i, lang, comp) for i, t in enumerate(src["tours"])]}
                                  if src.get("tours") else {}),
               "arrange": {"columns": cols, **({"near": near} if near else {})}}
        docs[lang] = _clean(doc, lang, forms, private)
        # refusals name the reporter's blocks[i] (the reading order differs from the block list) or a server block
        docs[lang]["blocks"] = [_clean(out[x], f"{lang}.blocks[{idx[x]}]" if x in idx else f"{lang}.{x}", forms,
                                       private) for x in order]
    _coverage(blocks, cfg["repo"], rec["base"], rec["head"])  # last: every other refusal names its own field first
    return docs


# ------------------------------------------------------------ restricted builds and immutable publication

SANDBOX_EXEC, NET_DENY = "/usr/bin/sandbox-exec", "(version 1)(allow default)(deny network*)"  # verified by the owner
RUN_SECS, BUILD_SECS, OUT_CAP = 60, 150, 64 << 10
PROJ, RID = re.compile(r"[a-z0-9][a-z0-9.-]*"), re.compile(r"\d{8}-\d{6}-reporter-[0-9a-f]{4}", re.ASCII)
# Run before every build under the same sandbox and grants: Node's permission model is on with exactly these grants,
# and the network is denied (a loopback listen fails with EPERM). Anything else refuses the build.
PROBE = ("const p=process.permission,[r,d]=process.argv.slice(1);if(!(p&&p.has('fs.read',r)&&p.has('fs.read',d)&&"
         "p.has('fs.write',d)&&!p.has('fs.read','/')&&!p.has('fs.write','/')&&!p.has('child')&&!p.has('worker'))){"
         "console.log('permissions not enforced');process.exit(1)}require('net').createServer().on('error',e=>{"
         "console.log(e.code==='EPERM'?'probe-ok':'network: '+e.code);process.exit(e.code==='EPERM'?0:1)})"
         ".listen(0,'127.0.0.1',()=>{console.log('network allowed');process.exit(1)})")


def node_path():
    return shutil.which("node")


def _real(p):
    """True if no symlink leads from the hub to p."""
    return Path(os.path.realpath(p)) == HOME.resolve() / p.relative_to(HOME)


def _killpg(p):
    if p.returncode is None:  # an unreaped child keeps its pid: never signals a stranger
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)


def run_node(args, cwd, build):
    """(exit code, output) of node under sandbox-exec's network denial (no unsandboxed fallback) in its own session,
    minimal environment, stdin closed; output capped while read; the group is killed on timeout, overflow or cancel."""
    left = min(RUN_SECS, build.deadline - time.monotonic())
    if left <= 0 or build.cancelled:
        return -9, "not started: build deadline or cancel"
    try:
        p = subprocess.Popen([SANDBOX_EXEC, "-p", NET_DENY, *args], cwd=cwd, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                             env={"PATH": "/usr/bin:/bin", "HOME": str(cwd), "TMPDIR": str(cwd), "LANG": "C"})
    except OSError as e:
        return 127, f"cannot run {SANDBOX_EXEC}: {e.strerror}"
    build.proc, timer = p, threading.Timer(left, _killpg, [p])
    timer.start()
    try:
        if build.cancelled:
            _killpg(p)
        out = p.stdout.read(OUT_CAP + 1)
        if len(out) > OUT_CAP:
            _killpg(p)
        p.wait()
    finally:
        timer.cancel(); _killpg(p); p.wait(); p.stdout.close()
    note = "\n[killed: timeout, output over 64 KiB or cancel]" if p.returncode < 0 or len(out) > OUT_CAP else ""
    return -9 if note else p.returncode, out[:OUT_CAP].decode("utf-8", "replace") + note


def page_leaks(text, forms):
    """True if a built page holds a local path: plain, JSON-escaped or URL-encoded (any part, slashes too, any hex
    case: the page is also checked percent-decoded)."""
    pages = (text, urllib.parse.unquote(text))
    return any(f in t for t in pages for p, _ in forms for f in (p, p.replace("/", "\\/")))


def fenced(kind, text):
    """The bodies of a result's ```json <kind> blocks (canvas-report, canvas-pair), with LF or CRLF line ends."""
    return re.findall(rf"^```json {kind}[ \t]*\r?\n(.*?)^```[ \t]*\r?$", text, re.M | re.S)


def report_url(project, rid, lang="en"):
    return f"http://127.0.0.1:{UI_PORT}/canvas/{project}/{rid}/{lang}/index.html"


def report_record(project, rid):
    """The provenance record `agent report` wrote ({branch, base, head, created, format}, from format 3 also pair: the
    five stage job ids), or None: the names are checked before any path is built; a regular file reached without
    symlinks. A record without format is format 1 (written before formats); one head has one version per format."""
    if not (isinstance(project, str) and PROJ.fullmatch(project) and isinstance(rid, str) and RID.fullmatch(rid)):
        return None
    try:
        rec = json.loads(_read_regular(REPORTS / project / "requests" / f"{rid}.json", 1 << 16, HOME))
    except (OSError, ValueError):
        return None
    ok = isinstance(rec, dict) and valid_branch(rec.get("branch")) and all(
        isinstance(rec.get(k), str) and OID.fullmatch(rec[k]) for k in ("base", "head"))
    fmt, pair = rec.get("format", 1) if ok else None, rec.get("pair") if ok else None
    ok = type(fmt) is int and 1 <= fmt <= REPORT_FORMAT and (fmt < 3 or isinstance(pair, list) and len(pair) == 5 and all(
        isinstance(i, str) and JOB_ID.fullmatch(i) for i in pair) and len(set(pair)) == 5)
    return {**rec, "format": fmt} if ok else None


def report_job_record(d, job):
    """Match a real reporter job folder to the owner request before starting or building it."""
    rec = report_record(d.parent.name, d.name)
    if (rec and d.is_dir() and _real(d) and job.get("project") == d.parent.name and job.get("id") == d.name
            and job.get("role") == "reporter" and job.get("branch") == rec["branch"]):
        return rec
    return None


def _diagnose(project, rid, log):
    """The capped, scrubbed renderer output of a failed build, private: reports/<project>/diagnostics/<id>.log."""
    p = REPORTS / project / "diagnostics"
    p.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(p / f"{rid}.log", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w") as f:
        f.write("\n\n".join(log))


def publish_report(d, job, build):
    """Check, build and publish a finished reporter job → (status, message). The provenance record decides, not
    job.json; every check runs before the first node process; one rename publishes and nothing is ever replaced."""
    project, rid = d.parent.name, d.name
    rec = report_job_record(d, job)
    cfg = load_project(project) if rec else None
    if not cfg:
        return "blocked", "no provenance record matches this reporter job; run `agent report` again"
    if os.path.lexists(REPORTS / project / rid):
        return ("done", f"already published: {report_url(project, rid)}") if _version(project, rid) else (
            "blocked", "the existing version does not match its provenance record")
    if rec["format"] != REPORT_FORMAT:
        return "blocked", f"requested for report format {rec['format']}; run `agent report` again"
    renderer, why = verified_renderer()
    why = why or ("" if node_path() else "node is not on the server's PATH") or \
        check_revs(cfg["repo"], rec["base"], rec["head"])
    if why:
        return "blocked", why
    found = fenced("canvas-report", read(d / "result.md"))
    if len(found) != 1 or len(found[0]) > 1 << 20:
        return "blocked", "the result needs exactly one ```json canvas-report block of at most 1 MiB"
    try:
        from .pair import pair_facts  # imported here: pair builds on this module
        docs = build_docs(json.loads(found[0]), branch_findings(project, rec), cfg, rec, path_forms(cfg),
                          private_names(cfg), pair_facts(project, rid, rec, cfg))
    except ValueError as e:  # Refused names the field only, a JSON error only a position
        return "blocked", f"canvas-report refused: {e}"
    for p in (REPORTS / ".staging", REPORTS / project):
        p.mkdir(parents=True, exist_ok=True)
        if not _real(p):
            return "blocked", f"{p.name} is reached through a symlink"
    st = Path(os.path.realpath(tempfile.mkdtemp(dir=REPORTS / ".staging")))
    try:
        return _build(st, docs, Path(os.path.realpath(renderer)), project, rid, rec, cfg, build)
    finally:
        shutil.rmtree(st, ignore_errors=True)


def _build(st, docs, renderer, project, rid, rec, cfg, build):
    forms, log, sd, files = path_forms(cfg, (st, "<stage>")), [], {lang: st / lang for lang in LANGS}, {}
    for lang in LANGS:
        sd[lang].mkdir()
        files[f"{lang}/review.json"] = json.dumps(docs[lang], ensure_ascii=False, indent=1).encode()
        (sd[lang] / "review.json").write_bytes(files[f"{lang}/review.json"])
    steps = [("en", "-e", PROBE, str(renderer), str(sd["en"]))] + \
        [(lang, str(renderer), ".", "--check", "--lang", lang) for lang in LANGS] + \
        [(lang, str(renderer), ".", "--lang", lang, "--out", f"out/{lang}") for lang in LANGS]
    for lang, *args in steps:
        code, out = run_node([node_path(), "--permission", f"--allow-fs-read={renderer}", f"--allow-fs-read={sd[lang]}",
                              f"--allow-fs-write={sd[lang]}", *args], sd[lang], build)
        what = "sandbox probe" if args[0] == "-e" else f"renderer {'check' if '--check' in args else 'build'} ({lang})"
        log.append(f"== {what} (exit {code})\n{scrub(out, forms)}")
        if build.cancelled:
            return "cancelled", "build cancelled"
        if code or args[0] == "-e" and out.strip() != "probe-ok":
            _diagnose(project, rid, log)
            if args[0] == "-e":  # no older-Node fallback (--experimental-permission): refused
                what = "node lacks the stable --permission flag (Node ≥ 22.13 or ≥ 23.5); the sandbox probe" \
                    if "bad option: --permission" in out else \
                    "sandbox probe (no build without sandbox-exec's network denial and Node's --permission)"
            return "blocked", f"{what} failed; nothing published:\n{log[-1][-1500:]}"
    try:
        files.update({f"{lang}/index.html": _read_regular(sd[lang] / "out" / lang / "index.html", 20 << 20, st)
                      for lang in LANGS})
    except OSError as e:
        return "blocked", f"the renderer wrote no readable page ({e.strerror or e}); nothing published"
    if any(page_leaks(files[f"{lang}/index.html"].decode("utf-8", "replace"), forms) for lang in LANGS):
        return "blocked", "a built page contains a local path; nothing published"
    pub, pin = st / "pub", canvas_pin()[0]
    for name, data in files.items():
        (pub / name).parent.mkdir(parents=True, exist_ok=True)
        (pub / name).write_bytes(data)
    (pub / "meta.json").write_text(json.dumps({
        "branch": rec["branch"], "base": rec["base"], "head": rec["head"], "built": now().isoformat(timespec="seconds"),
        "renderer": {"tag": pin["tag"], "sha256": pin["renderer_sha256"]}, "net": f"{SANDBOX_EXEC} -p '{NET_DENY}'",
        "sha256": {name: _sha(data) for name, data in files.items()}}, indent=1))
    dst = REPORTS / project / rid
    with job_lock(build.d):  # order publication against the cancel request written by the CLI
        if build.cancelled or (build.d / "cancel").exists():
            return "cancelled", "build cancelled"
        if _version(project, rid):
            return "done", f"already published: {report_url(project, rid)}"
        if os.path.lexists(dst):
            return "blocked", "the existing version does not match its provenance record"
        pub.rename(dst)
    return "done", f"published the Canvas report of {rec['branch']}: {report_url(project, rid)} (also in its Canvas tab)"


def _version(project, rid):
    """A published version {id, branch, head, built}, or None: a matching record, real folders, a regular meta.json."""
    rec = report_record(project, rid)
    if not rec or not (REPORTS / project / rid).is_dir() or not _real(REPORTS / project / rid):
        return None
    try:
        meta = json.loads(_read_regular(REPORTS / project / rid / "meta.json", 1 << 16, HOME))
    except (OSError, ValueError):
        return None
    ok = isinstance(meta, dict) and all(meta.get(k) == rec[k] for k in ("branch", "base", "head"))
    return {"id": rid, "branch": rec["branch"], "head": rec["head"], "built": meta.get("built")} if ok else None


def report_versions(project, branch):
    """/api/reports: whether the renderer is installed, and the branch's published versions, newest first."""
    d = REPORTS / project if isinstance(project, str) and PROJ.fullmatch(project) and valid_branch(branch) else None
    vs = [v for x in sorted(d.iterdir(), reverse=True) if RID.fullmatch(x.name) and (v := _version(project, x.name))
          and v["branch"] == branch] if d and d.is_dir() and _real(d) else []
    return {"renderer": verified_renderer()[1] is None, "versions": vs}


def report_page(project, rid, lang):
    """A published page's bytes for /canvas/<project>/<id>/<lang>/index.html, or None."""
    if lang not in LANGS or not _version(project, rid):
        return None
    try:
        return _read_regular(REPORTS / project / rid / lang / "index.html", 20 << 20, HOME)
    except OSError:
        return None


class ReportBuild(threading.Thread):
    """A finished reporter job's build, off the server's main loop; result = (status, message) once it ends."""

    def __init__(self, d, job):
        super().__init__(daemon=True)
        self.d, self.job, self.proc, self.cancelled, self.result = d, job, None, False, None
        self.deadline = time.monotonic() + BUILD_SECS

    def run(self):
        try:
            self.result = publish_report(self.d, self.job, self)
        except Exception as e:  # noqa: BLE001 — the job is blocked, never left running
            traceback.print_exc()
            self.result = "blocked", f"report build failed ({type(e).__name__}); see the server log"

    def cancel(self):
        self.cancelled = True
        if self.proc:
            _killpg(self.proc)
