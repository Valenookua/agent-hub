"""Small helpers: time, files, git, text."""
import datetime as dt
import hashlib
import os
import re
import subprocess
from pathlib import Path, PurePosixPath

from .config import *  # noqa: F401,F403


def now():
    return dt.datetime.now()


def slug(s):
    return re.sub(r"[^a-z0-9.-]+", "-", s.lower()).strip("-")


def write_atomic(p, text):
    """Readers (the server, `agent wait`, the UI) never see a half-written file."""
    p = Path(p)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, p)


def read(p, default=""):
    try:
        return Path(p).read_text()
    except (FileNotFoundError, NotADirectoryError):
        return default


def append(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(text)


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)


def git_root(path):
    r = git(path, "rev-parse", "--show-toplevel")
    return Path(r.stdout.strip()).resolve() if r.returncode == 0 else None


def line_kind(path):
    """How a changed file counts against a size budget: tests, docs or code."""
    p = PurePosixPath(path.lower())
    dirs = set(p.parts[:-1])
    if dirs & {"test", "tests", "__tests__", "spec", "specs"} or p.name.startswith("test_") \
            or re.search(r"[._](test|spec)\.\w+$", p.name):
        return "tests"
    return "docs" if p.suffix in (".md", ".rst", ".adoc") or dirs & {"doc", "docs"} else "code"


def inside(path, parent):
    try:
        Path(path).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


def fmt_secs(n):
    return "—" if n is None else (f"{n // 60}m{n % 60:02d}s" if n >= 60 else f"{n}s")


def git_state(workdir):
    """HEAD, porcelain status and a digest of the content of every change (tracked diff and untracked files): used
    to catch read-only roles that changed the repo, also inside files that were already modified."""
    r = git(workdir, "status", "--porcelain")
    if r.returncode != 0:
        return None
    h = git(workdir, "rev-parse", "HEAD")
    diff = subprocess.run(["git", "-C", str(workdir), "diff", "--binary", "HEAD"], capture_output=True).stdout  # bytes
    dig = hashlib.sha1(diff)
    untracked = git(workdir, "ls-files", "--others", "--exclude-standard", "-z").stdout.split("\0")
    for name in sorted(x for x in untracked if x):
        dig.update(name.encode())
        try:
            dig.update(hashlib.sha1((Path(workdir) / name).read_bytes()).digest())
        except OSError:
            dig.update(b"?")
    return (h.stdout.strip(), r.stdout, dig.hexdigest())


def state_changed(before, after):
    """Compare git_state results; states saved by an older server have no digest."""
    if before is None or after is None:
        return before != after
    n = min(len(before), len(after))
    return tuple(before)[:n] != tuple(after)[:n]


def git_dirs(workdir):
    """The repo's common .git and the checkout's own git dir (.git/worktrees/<name> for a worktree). Codex keeps the
    checkout's git dir read-only in workspace-write unless it is added explicitly (found in a live test)."""
    out = []
    for args in (("--git-common-dir",), ("--absolute-git-dir",)):
        r = git(workdir, "rev-parse", "--path-format=absolute", *args)
        if r.returncode == 0 and r.stdout.strip() and r.stdout.strip() not in out:
            out.append(r.stdout.strip())
    return out


def git_common_dir(workdir):
    r = git(workdir, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return r.stdout.strip() if r.returncode == 0 else None


def log(msg):
    append(SERVER_LOG, f"{now():%Y-%m-%d %H:%M:%S} {msg}\n")


def tail(path, lines=200, limit=60000):
    text = read(path)[-limit:]
    return "\n".join(text.splitlines()[-lines:])


def clip(text, lines=12, chars=1500):
    """Last lines of a command output, for live views."""
    t = (text or "").rstrip("\n")
    rows = t.splitlines()
    if len(rows) > lines:
        t = f"… {len(rows) - lines} more lines\n" + "\n".join(rows[-lines:])
    return t[-chars:]


def shell(cmd):
    m = re.match(r"^(?:/bin/)?(?:ba|z)?sh -l?c '(.*)'$", cmd or "", re.S)
    return m.group(1) if m else (cmd or "")
