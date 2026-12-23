"""Registered projects, work-repo and Claude rules, git identity and signing."""
import copy
import fcntl
import json
from pathlib import Path

from .config import *  # noqa: F401,F403
from .util import *  # noqa: F401,F403


def job_timeout(cfg, job):
    """Seconds a job may run: orchestrators get `orchestrator_timeout_min` (default 3 × timeout_min), others timeout_min."""
    base = cfg.get("timeout_min") or 60
    if job.get("role") == "orchestrator":
        return (cfg.get("orchestrator_timeout_min") or base * 3) * 60
    return base * 60


def is_work_repo(repo, unknown=False, pol=None):
    """True for work repositories (by path or remote, local.json); they always carry the tag work. `unknown` is the
    answer when it cannot be known (local.json unusable, remotes that cannot be read): a policy check passes None
    and refuses. `pol`: the work_policy() snapshot the caller already read."""
    pol = pol or work_policy()
    if pol["problem"]:
        return unknown
    if any(inside(repo, p) for p in pol["paths"]):
        return True
    if not pol["orgs"]:
        return False
    r = git(repo, "remote", "-v")
    if r.returncode != 0:
        return unknown
    return bool(pol["remote"].search(r.stdout))


def stored_tags(cfg):
    """Tags in a project's settings file, lowercased. The old `"work": true` reads as the tag work (no migration
    step). Hand edits are read leniently: a string is comma-separated tags, any other non-list is no tags."""
    raw = cfg.get("tags") or []
    raw = raw.split(",") if isinstance(raw, str) else raw if isinstance(raw, list) else []
    tags = {t.strip().lower() for t in raw if isinstance(t, str) and t.strip()}
    return tags | {"work"} if cfg.get("work") else tags


def project_tags(cfg, pol=None):
    """A project's tags as they apply: the stored ones, plus work for a repository local.json names as work."""
    tags = stored_tags(cfg)
    if "work" not in tags and is_work_repo(cfg["repo"], pol=pol):
        tags.add("work")
    return sorted(tags)


def tag_refusal(harness, cfg):
    """Why a tag policy (local.json) forbids this harness in this project, or None; one read of the policy per check.
    Fails closed: without a usable local.json every harness is refused everywhere, and so is a harness the tag work
    bans when the repository's remotes cannot be read."""
    pol = work_policy()
    if pol["problem"]:
        return pol["problem"]
    banning = sorted(t for t, p in pol["tags"].items() if harness in p["forbidden_harnesses"])
    if not banning:
        return None
    tags = stored_tags(cfg)
    hit = next((t for t in banning if t in tags), None)
    if hit is None and "work" in banning:
        match = is_work_repo(cfg["repo"], None, pol)
        if match is None:
            return (f"{harness} is refused: the remotes of {cfg['repo']} cannot be read to check the work "
                    "organisations in local.json")
        hit = "work" if match else None
    if hit == "work":
        return f"{harness} may not work in work repositories (tag work: forbidden_harnesses in local.json)"
    return f"{harness} may not work in projects tagged {hit} (tag_policies in local.json)" if hit else None


def role_refusal(role, cfg, parent):
    if role == "tracker":
        if "work" not in project_tags(cfg):
            return "the tracker role (Jira) is for work projects only"
        if parent:
            return "the tracker role is started by the project-owner only, not by another job"
    if role == "reporter" and parent:
        return "the reporter is started by the project-owner only (`agent report`), not by another job"
    return None


def harness_refusal(harness, cfg, role):
    """Why the server will not run this harness here: forbidden by one of the project's tags (local.json
    tag_policies; work repositories always carry the tag work), or claude-code in a role it cannot play
    (CLAUDE_ROLES; an orchestrator needs a job-file sandbox it lacks)."""
    why = tag_refusal(harness, cfg)
    if why:
        return why
    if role == "orchestrator" and harness in ("agy", "opencode"):
        return (f"{harness} cannot run an orchestrator: it must write job files and logs outside the repository, "
                "which only the codex sandbox allows")
    if harness == "claude-code" and role not in CLAUDE_ROLES:
        return f"claude-code is approved only for {', '.join(sorted(CLAUDE_ROLES))}"
    return None


def harness_limit(h):
    """Read on every scheduling pass, so edits to config/limits.json apply without a restart."""
    try:
        limits = json.loads((CONFIG / "limits.json").read_text()).get("harness", {})
    except (OSError, ValueError):
        limits = {}
    return int(limits.get(h, HARNESS_LIMITS.get(h, 1)))


def load_project(name):
    p = PROJECTS / f"{name}.json"
    if not p.exists():
        return None
    return {**PROJECT_DEFAULTS, **json.loads(p.read_text())}


def save_project(cfg):
    """Settings are written with tags: an old `work` flag becomes the tag work."""
    if "work" in cfg:
        cfg = {**{k: v for k, v in cfg.items() if k != "work"}, "tags": sorted(stored_tags(cfg))}
    PROJECTS.mkdir(parents=True, exist_ok=True)
    write_atomic(PROJECTS / f"{cfg['name']}.json", json.dumps(cfg, indent=2) + "\n")


def update_project(name, change):
    """The one way commands change a project's settings (add, set, tags, pause, resume, remove): read, change and
    atomic write all run under an exclusive lock on <name>.lock next to the settings, so a command never saves a
    stale copy over another one's change (that would drop a tag and the ban it carries). change(copy of the settings,
    None if not registered) returns the settings to save, or None to remove them; unchanged ones are not written.
    → (settings before, settings after)."""
    PROJECTS.mkdir(parents=True, exist_ok=True)
    with open(PROJECTS / f"{name}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # released when the file is closed, also on an error or exit
        old = load_project(name)
        new = change(copy.deepcopy(old))
        if new is None:
            (PROJECTS / f"{name}.json").unlink(missing_ok=True)
        elif new != old:
            save_project(new)
        return old, new


def all_projects():
    return [load_project(p.stem) for p in sorted(PROJECTS.glob("*.json"))]


def project_for_path(path):
    """The registered project a path belongs to: its repo, or one of its server worktrees."""
    path = Path(path).expanduser().resolve()
    for cfg in all_projects():
        if inside(path, cfg["repo"]) or inside(path, WORKTREES / cfg["name"]):
            return cfg
    return None


def signing_mode(cfg):
    return cfg.get("signing") or ("agent" if cfg.get("allow_signing") else "block")


# git reads these instead of config files: agents commit unsigned without touching any git config
def identity_env(cfg):
    """Author and committer for agent commits come from the project, whatever global git profile is active."""
    name, email = cfg.get("git_name") or "", cfg.get("git_email") or ""
    env = {"GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_EMAIL": email} if email else {}
    if name:
        env.update(GIT_AUTHOR_NAME=name, GIT_COMMITTER_NAME=name)
    return env


def identity_problem(workdir, cfg):
    """Why the repo's git identity does not fit the project, or None. Only for jobs that commit."""
    dry = git(workdir, "commit", "--dry-run", "--allow-empty", "-q", "-m", "identity check")
    if dry.returncode == 128:  # git refuses to commit at all, e.g. an invalid gpg.format left by a profile switch
        err = " ".join(dry.stderr.split())[:240]
        return f"git config: every commit would fail here ({err}). Fix the git config (often ~/.gitconfig after a profile switch), then reply."
    if not cfg.get("git_email"):
        return (f"git identity: project {cfg['name']} has no git_email; the user sets it with "
                f"`agent project set {cfg['name']} --git-email <address> [--git-name <name>]`, then reply.")
    sign = git(workdir, "config", "--bool", "commit.gpgSign").stdout.strip()
    if sign == "true" and signing_mode(cfg) == "block":
        return ("git identity: commit.gpgSign is true, and a headless agent cannot enter a signing passphrase. "
                "Turn signing off for this repo (git config commit.gpgSign false) or allow it with "
                f"`agent project set {cfg['name']} --signing later` (agents commit unsigned, you run `agent resign` "
                "before pushing) or `--signing agent` if signing works without a prompt, then reply.")
    return None
