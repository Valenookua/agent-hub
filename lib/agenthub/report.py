"""Canvas reports (context-canvas): the pinned renderer, the reporter's checked input, restricted builds and
immutable versions under state/reports. Builds run in a server thread; the web UI serves published pages only."""
import hashlib
import html
import io
import json
import os
import re
import shutil
import stat
import tempfile
import time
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
OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
ID = re.compile(r"[A-OQ-Z]\d{1,4}")  # renderer block ids; P is the reader's pins
TARGET = re.compile(r"([A-OQ-Z]\d{1,4})(?::[1-9]\d{0,6}(?:-[1-9]\d{0,6})?)?")
LOC = re.compile(r"`([A-Za-z0-9_.+@/-]+):\d+")  # a finding's `path:line`
OUTCOMES = ("fixed", "accepted", "rejected", "deferred", "duplicate")
# The reporter's fields per block kind, from the renderer audit (step 0): file-backed fields (file, sources, string
# layout, images), raw html, ref labels, author colours and segment labels never reach the renderer.
FIELDS = {"explain": {"id", "kind", "title", "meta", "text", "refs", "width"},
          "comment": {"id", "kind", "finding", "label", "text", "refs", "width"},
          "code": {"id", "kind", "path", "lines", "title", "note", "width"},
          "text": {"id", "kind", "content", "title", "note", "width"}}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _read_regular(f, limit, base):
    """Bytes of a regular file below `base`, reached without any symlink under it, at most `limit`; else OSError."""
    if Path(os.path.realpath(f)) != base.resolve() / f.relative_to(base):
        raise OSError(f"{f.name}: reached through a symlink")
    with os.fdopen(os.open(f, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as h:
        if not stat.S_ISREG(os.fstat(h.fileno()).st_mode):
            raise OSError(f"{f.name} is not a regular file")
        data = h.read(limit + 1)
    if len(data) > limit:
        raise OSError(f"{f.name} is too large")
    return data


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


def added_lines(repo, base, head, path):
    """Line numbers at head that base..head added or changed in path."""
    out = _git(repo, ["diff", "--no-ext-diff", "--no-textconv", "--no-color", "-U0", base, head, "--", path], 4 << 20)
    return {int(a) + i for a, n in re.findall(rb"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", out or b"", re.M)
            for i in range(int(n or 1))}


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


def private_names(cfg):
    """Whole-token patterns no report may contain: the other registered projects, local.json's work organisations and
    work folders (also their names)."""
    pol = work_policy()
    names = [c["name"] for c in all_projects() if c and c.get("name") != cfg["name"]] + pol["orgs"] + \
        [x for p in pol["paths"] for x in (str(p), p.name)]
    return [re.compile(r"(?<![\w-])" + re.escape(n) + r"(?![\w-])", re.I) for n in dict.fromkeys(names) if n]


class Refused(ValueError):
    """Reporter input that is not allowed; the message names the field, never a private value."""


def _need(ok, at, what):
    if not ok:
        raise Refused(f"{at}: {what}")


def _keys(v, allowed, at):
    _need(isinstance(v, dict), at, "must be an object")
    extra = sorted(set(v) - set(allowed))
    _need(not extra, at, f"field {extra[0][:40]!r} is not allowed (allowed: {', '.join(sorted(allowed))})" if extra else "")


def _text(v, at, lang, both=False, limit=2000):
    """One language's text of {"en", "uk"} (required when `both`), or one string for both languages."""
    if isinstance(v, dict) and set(v) == set(LANGS):
        v, at = v[lang], f"{at}.{lang}"
    else:
        _need(not both, at, 'must be {"en": …, "uk": …}')
    _need(isinstance(v, str) and v.strip() and len(v) <= limit, at, f"must be a text of 1 to {limit} characters")
    return v


def _html(s):
    """Plain text → the renderer's html: everything escaped, blank lines → paragraphs, `x` → <code>; the renderer's
    [[C1:2|label]] links survive (escaping keeps [ ] | :)."""
    return "".join("<p>" + re.sub(r"`([^`\n]+)`", r"<code>\1</code>", p) + "</p>"
                   for p in re.split(r"\n\s*\n", html.escape(s.strip())))


def _clean(v, at, forms, private, is_html=False):
    """Every string scrubbed of local paths (escaped placeholders inside html); refused when it names a private
    project, organisation or folder — the message names the field only."""
    if isinstance(v, str):
        v = scrub(v, [(html.escape(p), html.escape(r)) for p, r in forms] if is_html else forms)
        _need(not any(p.search(v) for p in private), at, "names another project, a work organisation or a work folder")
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
    """The jobs a report presents: every job that ran on the branch, plus the orchestrator's task when one is named."""
    jobs = _load(project)
    pairs = {d.name: (d, j) for d, j in task_jobs(project, root=rec["root"])} if rec.get("root") else {}
    pairs.update((i, (JOBS / project / i, j)) for i, j in jobs.items() if job_branch(project, j) == rec["branch"])
    return [pairs[i] for i in sorted(pairs)]


def branch_findings(project, rec):
    """Numbered findings of those jobs with their ledger outcomes (stats.task_findings)."""
    return task_findings(project, branch_jobs(project, rec))


def _check_blocks(blocks, known):
    _need(isinstance(blocks, list) and 0 < len(blocks) <= 60, "blocks", "1 to 60 blocks")
    for i, b in enumerate(blocks):
        at, refs = f"blocks[{i}]", b.get("refs", []) if isinstance(b, dict) else []
        _need(isinstance(b, dict) and b.get("kind") in FIELDS, f"{at}.kind", "explain, comment, code or text")
        _keys(b, FIELDS[b["kind"]], at)
        _need(isinstance(b.get("id"), str) and ID.fullmatch(b["id"]), f"{at}.id", "a capital letter (not P) and a number")
        _need(b.get("width", "wide") == "wide" or type(b["width"]) is int and 200 <= b["width"] <= 2400, f"{at}.width",
              '"wide" or 200 to 2400')
        _need(isinstance(refs, list) and len(refs) <= 20 and all(isinstance(r, str) and TARGET.fullmatch(r) for r in refs),
              f"{at}.refs", 'targets only: "C1", "C1:9" or "C1:9-12"')
        _need(isinstance(b.get("finding", ""), str) and b.get("finding") in (None, *known), f"{at}.finding",
              "is not a finding of this branch")
    _need(len({b["id"] for b in blocks}) == len(blocks), "blocks", "a block id is used twice")
    cards = [b["finding"] for b in blocks if "finding" in b]
    _need(len(set(cards)) == len(cards), "blocks", "a finding has more than one card")
    missing = [k for k, f in known.items() if f.get("outcome") in OUTCOMES and k not in cards]
    _need(not missing, "blocks", f"every settled finding needs exactly one card; missing: {', '.join(missing[:5])}")


def _code(blocks, repo, base, head):
    """{block id: path and segments} frozen from git at head, with the lines base..head added marked."""
    code, total = {}, 0
    for i, b in enumerate(blocks):
        if b["kind"] != "code":
            continue
        at, p, rs = f"blocks[{i}]", b.get("path"), b.get("lines")
        _need(isinstance(p, str) and len(p) <= 300 and re.fullmatch(r"[A-Za-z0-9_.+@-]+(/[A-Za-z0-9_.+@-]+)*", p)
              and not {".", ".."} & set(p.split("/")), f"{at}.path", "a relative path inside the repository")
        lines = blob_lines(repo, head, p)
        _need(lines is not None, f"{at}.path", f"is not a regular UTF-8 file of at most 1 MiB at {head[:12]}")
        _need(isinstance(rs, list) and 0 < len(rs) <= 8 and all(
            isinstance(r, list) and len(r) == 2 and all(type(n) is int for n in r) and 1 <= r[0] <= r[1] < r[0] + 200
            for r in rs) and all(x[1] < y[0] for x, y in zip(rs, rs[1:], strict=False)), f"{at}.lines",
            "1 to 8 ranges [from, to], top to bottom, at most 200 lines each")
        _need(rs[-1][1] <= len(lines), f"{at}.lines", f"past the end of the file ({len(lines)} lines at {head[:12]})")
        total += sum(z - a + 1 for a, z in rs)
        added = added_lines(repo, base, head, p)
        code[b["id"]] = {"path": p, "segments": [{"start": a, "lines": [
            {"n": n, "text": lines[n - 1], "added": n in added} for n in range(a, z + 1)]} for a, z in rs]}
    _need(len(code) <= 30 and total <= 2000, "blocks", "at most 30 code blocks and 2000 code lines")
    return code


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
    _need(isinstance(lay, dict) and len(lay) <= 60 and all(
        ID.fullmatch(k) and isinstance(v, dict) and set(v) == {"x", "y"} and all(
            type(c) in (int, float) and abs(c) <= 100000 for c in v.values()) for k, v in lay.items()), "layout",
        'only positions such as {"C1": {"x": 0, "y": 0}}')
    _keys(arr, ("rows", "columns", "near"), "arrange")
    _need(all(isinstance(arr.get(k, []), list) and len(arr.get(k, [])) <= 60 and all(
        isinstance(r, list) and len(r) <= 60 and all(isinstance(x, str) and ID.fullmatch(x) for x in r)
        for r in arr.get(k, [])) for k in ("rows", "columns")), "arrange", "rows and columns are lists of block ids")
    near = arr.get("near", {})
    _need(isinstance(near, dict) and all(ID.fullmatch(k) and isinstance(v, str) and TARGET.fullmatch(v)
                                         for k, v in near.items()), "arrange.near", "block id → target")


def _block(b, i, lang, code, f, akeys, project, head):
    at, o = f"blocks[{i}]", {k: b[k] for k in ("id", "kind", "width", "refs") if k in b}
    o.update({k: _text(b[k], f"{at}.{k}", lang) for k in ("title", "meta", "label", "note") if k in b})
    if b["kind"] == "code":
        o.update(code[b["id"]], stamp=head[:12], lang={".py": "py", ".md": "md"}.get(Path(b["path"]).suffix, "text"))
    elif b["kind"] == "text":
        o["content"] = _text(b.get("content"), f"{at}.content", lang, limit=4000)
    else:
        o["html"] = _html(_text(b.get("text"), f"{at}.text", lang, both=True, limit=8000))
    if b["kind"] == "comment":  # author and badge come from the server; names sanitised, no colours
        name = re.sub(r"[^A-Za-z0-9._/ ·-]", "", f"{f['role']} · {f['model']}")[:80] if f else None
        o["author"] = akeys.setdefault(name, f"a{len(akeys) + 1}") if f else "reporter"
    if f:
        o.update(badge=f"{f['severity']} · {f.get('outcome') if f.get('outcome') in OUTCOMES else 'open'}",
                 label=o.get("label") or f"{f['ref']} · {f['severity']}",
                 html=f"<p><b>{html.escape(f['ref'])}</b> {html.escape(f.get('text') or '')}</p>{o['html']}"
                      f"<p><i>{html.escape(_ledger(f, lang, project))}</i></p>")
    return o


def _tour(t, i, lang):
    steps = [{"caption": _text(s.get("caption"), f"tours[{i}].steps[{k}].caption", lang, both=True),
              "focus": s["focus"], **{x: _text(s[x], f"tours[{i}].steps[{k}].{x}", lang) for x in ("title", "note")
                                      if x in s}} for k, s in enumerate(t["steps"])]
    return {"id": t["id"], **({"title": _text(t["title"], f"tours[{i}].title", lang)} if "title" in t else {}),
            "steps": steps}


def build_docs(src, findings, cfg, rec, forms, private):
    """{lang: the renderer's input}, rebuilt from the reporter's block through the allowlist (nothing is copied
    through): code frozen from git at the recorded head, finding cards filled from the ledger, every string scrubbed
    and checked for private names. Raises Refused(field) before any renderer process starts."""
    _keys(src, ("title", "blocks", "tours", "layout", "arrange"), "top level")
    blocks, known = src.get("blocks"), {f"{f['job']}#{f['ref']}": f for f in findings}
    _check_blocks(blocks, known)
    code = _code(blocks, cfg["repo"], rec["base"], rec["head"])
    for i, b in enumerate(blocks):  # a finding naming `path:line` is shown next to that code
        m = "finding" in b and LOC.search(known[b["finding"]].get("text") or "")
        if m:
            want = {k for k, c in code.items() if c["path"] == m[1]} if blob_lines(cfg["repo"], rec["head"], m[1]) \
                is not None else {x["id"] for x in blocks if x["kind"] in ("code", "text")}
            _need(any(TARGET.fullmatch(r)[1] in want for r in b.get("refs", [])), f"blocks[{i}].refs",
                  f"finding {b['finding']} names a location: refer to a code block that shows it")
    _check_places(src)
    akeys, docs = {}, {}
    for lang in LANGS:
        out = [_block(b, i, lang, code, known.get(b.get("finding")), akeys, cfg["name"], rec["head"])
               for i, b in enumerate(blocks)]
        doc = {"format": "canvas-review/1", "id": f"report-{rec['head'][:12]}",
               "title": _text(src.get("title", rec["branch"]), "title", lang),
               "authors": {"reporter": {"name": "reporter"}, **{k: {"name": n} for n, k in akeys.items()}},
               "blocks": out, **({"tours": [_tour(t, i, lang) for i, t in enumerate(src["tours"])]}
                                 if src.get("tours") else {}),
               **{k: src[k] for k in ("layout", "arrange") if k in src}}
        docs[lang] = _clean(doc, lang, forms, private)
    return docs
