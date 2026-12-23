"""Canvas reports (context-canvas): the pinned renderer, the reporter's checked input, restricted builds and
immutable versions under state/reports. Builds run in a server thread; the web UI serves published pages only."""
import hashlib
import io
import json
import os
import re
import shutil
import stat
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from .config import *  # noqa: F401,F403
from .jobs import *  # noqa: F401,F403
from .projects import *  # noqa: F401,F403
from .stats import *  # noqa: F401,F403
from .usage import *  # noqa: F401,F403
from .util import *  # noqa: F401,F403
from .web import *  # noqa: F401,F403

RENDERER = "canvas-build.mjs"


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
