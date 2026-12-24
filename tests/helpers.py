"""Test hub: a throw-away AGENT_HUB with its own git repo and a foreground server. Never touches ~/agent-hub state."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TESTS = Path(__file__).resolve().parent
HUB_SRC = TESTS.parent
AGENT = HUB_SRC / "bin" / "agent"
FAKES = TESTS / "fakes"


class Hub:
    def __init__(self, fakes=True, tick=0.2):
        self.tmp = Path(tempfile.mkdtemp(prefix="agent-hub-test-")).resolve()
        self.hub = self.tmp / "hub"
        for sub in ("roles", "skills"):
            shutil.copytree(HUB_SRC / "config" / sub, self.hub / "config" / sub)
        shutil.copy(HUB_SRC / "config" / "models.md", self.hub / "config" / "models.md")
        shutil.copy(HUB_SRC / "config" / "routing.json", self.hub / "config" / "routing.json")
        shutil.copy(HUB_SRC / "config" / "canvas.json", self.hub / "config" / "canvas.json")
        # work organisations live in the machine's local.json; tests use made-up ones
        (self.hub / "local.json").write_text(json.dumps({"work": {"github_orgs": ["example-corp", "example-labs"], "paths": [],
                                                                  "forbidden_harnesses": ["claude-code"]},
                                                         "opencode": {"default_provider": "github-copilot",
                                                                      "label": "GitHub Copilot", "metered": True}}))
        # hermetic git: the user's global ~/.gitconfig changes with GitKraken profiles and can be invalid
        (self.tmp / "gitconfig").write_text("")
        self.git_env = dict(os.environ, GIT_CONFIG_GLOBAL=str(self.tmp / "gitconfig"), GIT_CONFIG_NOSYSTEM="1")
        self.repo = self.make_repo("repo")
        self.fake_state = self.tmp / "fake"
        self.env = dict(self.git_env, AGENT_HUB=str(self.hub), AGENT_TICK=str(tick), AGENT_UI_PORT="0")
        self.env.pop("AGENT_JOB_ID", None)
        self.env.pop("CLAUDE_CONFIG_DIR", None)  # tests set it through local.json when they need it
        if fakes:
            self.env.update(PATH=f"{FAKES}:{os.environ['PATH']}", AGY_BIN=str(FAKES / "agy"),
                            CLAUDE_BIN=str(FAKES / "claude"),  # an inherited CLAUDE_BIN must not reach the real CLI
                            FAKE_STATE=str(self.fake_state))
        self.env["CODEX_HOME"] = str(self.tmp / "codex")  # never the user's codex sessions
        self.server = None

    def make_repo(self, name, remote=None):
        repo = self.tmp / name
        repo.mkdir()
        g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, env=self.git_env)
        g("init", "-q")
        g("config", "user.name", "test"); g("config", "user.email", "test@example.invalid")
        g("config", "commit.gpgsign", "false")
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        g("add", "."); g("commit", "-qm", "init")
        if remote:
            g("remote", "add", "origin", remote)
        return repo

    def agent(self, *args, check=True, env=None, cwd=None):
        r = subprocess.run([sys.executable, str(AGENT), *map(str, args)], capture_output=True, text=True,
                           env={**self.env, **(env or {})}, cwd=cwd)
        if check and r.returncode != 0:
            raise AssertionError(f"agent {' '.join(map(str, args))} failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
        return r

    def start(self, pre=None):
        """Start the server; `pre`: Python run in the server process before it starts (test doubles only)."""
        cmd = [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(HUB_SRC / 'lib')!r}); {pre}; "
               "from agenthub.cli import main; main()"] if pre else [sys.executable, str(AGENT)]
        self.server = subprocess.Popen([*cmd, "server", "run"], env=self.env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            if (self.hub / "state" / "run" / "server.pid").exists():
                return
            time.sleep(0.1)
        raise AssertionError("server did not start")

    def stop(self):
        if self.server:
            self.server.terminate()
            self.server.wait(timeout=30)
            self.server = None

    def close(self):
        self.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- helpers
    def register(self, repo=None, *extra):
        if "--git-email" not in extra:
            extra = (*extra, "--git-email", "agent@project.example", "--git-name", "Project Agent")
        return self.agent("project", "add", repo or self.repo, *extra)

    def delegate(self, role="explorer", harness="codex", model="m", task="do it", *extra):
        return self.agent("delegate", role, "--repo", self.repo, "--harness", harness, "--model", model,
                          "--task", task, *extra).stdout.strip()

    def route(self, role, task="do it", *extra, repo=None, env=None):
        return self.agent("delegate", role, "--repo", repo or self.repo, "--task", task, *extra, env=env).stdout.strip()

    def harness_down(self, harness, down=True):
        f = self.fake_state / f"down-{harness}"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x") if down else f.unlink(missing_ok=True)

    def job_dir(self, job_id):
        return next((self.hub / "state" / "jobs").glob(f"*/{job_id}"))

    def job(self, job_id):
        return json.loads((self.job_dir(job_id) / "job.json").read_text())

    def status(self, job_id):
        return (self.job_dir(job_id) / "status").read_text().strip()

    def result(self, job_id):
        return (self.job_dir(job_id) / "result.md").read_text()

    def wait(self, *ids, timeout=30):
        return self.agent("wait", *ids, "--timeout", timeout, check=False)

    def wait_status(self, job_id, wanted, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            if self.status(job_id) == wanted:
                return True
            time.sleep(0.1)
        return False

    def calls(self, harness=None):
        f = self.fake_state / "calls.jsonl"
        rows = [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []
        return [r for r in rows if harness is None or r["harness"] == harness]


# A long branch for Canvas reports (unit, server and real-renderer tests): an orchestrator's ledger and two started
# reviewer jobs on feat/sum. 100 settled findings — 60 blocker/major, 15 duplicates linked to them, 15 minor/nit (7
# fixed, 8 deferred), 5 duplicates of those, 5 unlinked duplicates — and 3 open ones: 72 cards by canvas_cards.
LONG_ORCH, LONG_RV = "20261224-005900-orchestrator-0a00", ("20261224-010000-reviewer-0a01", "20261224-010100-reviewer-0a02")


def seed_long_branch(jobs, project):
    """Write those jobs under `jobs` (state/jobs/<project>) → {finding id: (severity, outcome, same_as)}."""
    r1, r2 = LONG_RV
    led = {f"{r1}#F{n}": ("major" if n % 2 else "blocker", "fixed" if n % 3 else "accepted", None) for n in range(1, 61)}
    led.update({f"{r2}#F{n}": ("major", "duplicate", f"{r1}#F{n}") for n in range(1, 16)})
    led.update({f"{r2}#F{n}": ("minor" if n % 2 else "nit", "fixed" if n < 23 else "deferred", None) for n in range(16, 31)})
    led.update({f"{r2}#F{n}": ("minor", "duplicate", f"{r2}#F{t}") for n, t in zip(range(31, 36), (16, 17, 18, 23, 24), strict=True)})
    led.update({f"{r2}#F{n}": ("nit", "duplicate", "20261224-000000-reviewer-ffff#F1" if n % 2 else "")
                for n in range(36, 41)})  # unlinked: another branch's finding, or none
    led.update({f"{r2}#F{n}": ("minor", None, None) for n in range(41, 44)})
    common = {"project": project, "harness": "codex", "model": "m", "branch": "feat/sum", "started": "2026-12-24T00:00:00"}
    for i, role in ((LONG_ORCH, "orchestrator"), (r1, "reviewer"), (r2, "reviewer")):
        (jobs / i).mkdir(parents=True)
        (jobs / i / "job.json").write_text(json.dumps({"id": i, "role": role, "parent": None if i == LONG_ORCH
                                                       else LONG_ORCH, **common}))
        (jobs / i / "status").write_text("done")
    for r in (r1, r2):
        (jobs / r / "result.md").write_text("Summary: findings\n" + "".join(
            f"- [{k[len(r) + 1:]}] {sev} `calc.py:2` finding {k[len(r) + 1:]} <b>\n" for k, (sev, _, _) in led.items()
            if k.startswith(r)) + "STATUS: done\n")
    (jobs / LONG_ORCH / "outcomes.jsonl").write_text("".join(json.dumps(
        {"ref": k, "outcome": o, **({"same_as": s} if s is not None else {})}) + "\n" for k, (_, o, s) in led.items() if o))
    return led


def canvas_cards(findings):
    """Cards by the canvas-report rules for facts.json findings ({id, severity, outcome, same_as}) → [[ids]], primary
    first: a card per blocker/major and per open or deferred finding, one per outcome for the other minor/nit ones; a
    duplicate naming a finding of the branch joins that finding's card, other duplicates join the first card."""
    by, cards, home, groups = {f["id"]: f for f in findings}, {}, {}, {}
    linked = lambda f: f.get("outcome") == "duplicate" and f.get("same_as") in by and f["same_as"] != f["id"]
    for f in findings:
        if f.get("outcome") != "duplicate":
            shared = f["severity"] in ("minor", "nit") and f.get("outcome") in ("fixed", "accepted", "rejected")
            key = groups.setdefault(f["outcome"], f["id"]) if shared else f["id"]
            cards.setdefault(key, []).append(f["id"])
            home[f["id"]] = key
    first = next(iter(cards), None)
    for f in findings:
        if f.get("outcome") == "duplicate" and not linked(f):  # a card of its own when there is no other
            cards.setdefault(first or f["id"], []).append(f["id"])
            home[f["id"]] = first or f["id"]
    for f in findings:
        if linked(f):
            r = f["same_as"]
            for _ in by:  # a chain of duplicates ends at the finding it duplicates (a cycle stops anywhere)
                if not linked(by[r]):
                    break
                r = by[r]["same_as"]
            if r not in home:
                cards[r], home[r] = [r], r
            cards[home[r]].append(f["id"])
    return list(cards.values())


# Canvas report doubles, written at test time and patched in by tests only (production has no bypass):
# sandbox-exec records its profile and runs node, optionally with a preload that stands in for the kernel's network
# denial; node records its calls and acts like the renderer (flags in its state folder change what it does).
SBX = """#!{PY} -I
import json, os, sys
with open({CALLS!r}, "a") as f:
    f.write(json.dumps(sys.argv[1:3]) + "\\n")
node, *rest = sys.argv[3:]
pre = {PRE!r}
os.execv(node, [node, *(["--allow-fs-read=" + pre, "--require", pre] if pre else []), *rest])
"""
NET = {"deny": "require('net').Server.prototype.listen=function(){process.nextTick(()=>this.emit('error',"
               "Object.assign(new Error('listen EPERM'),{code:'EPERM'})));return this}",
       "allow": "require('net').Server.prototype.listen=function(...a){const cb=a.find(x=>typeof x==='function');"
                "process.nextTick(()=>cb&&cb());return this}"}
NODE = """#!{PY} -I
import json, os, sys, time
from pathlib import Path
from urllib.parse import quote
state = Path({STATE!r})
with open(state / "calls.jsonl", "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ), "pid": os.getpid()}) + "\\n")
flag = lambda n: (state / n).exists()
if flag("old-node"):  # a node without the stable --permission flag
    print(sys.argv[0] + ": bad option: --permission")
    sys.exit(9)
a = sys.argv[5:]
if a[0] == "-e":
    print("network allowed" if flag("probe-bad") else "probe-ok")
    sys.exit(1 if flag("probe-bad") else 0)
if flag("sleep"):
    time.sleep(float((state / "sleep").read_text() or "30"))
if flag("flood"):
    sys.stdout.write("x" * (10 << 20))
    sys.exit(0)
doc = json.loads(Path("review.json").read_text())
if "--check" in a:
    print(f"review.json: block C1 is broken in {os.getcwd()}" if flag("check-fail") else "ok")
    sys.exit(1 if flag("check-fail") else 0)
out = Path(a[a.index("--out") + 1])
out.mkdir(parents=True)
page = "<title>" + doc["title"].replace("<", "&lt;") + "</title><script>" + json.dumps(doc).replace("<", "\\\\u003c")
enc = quote(os.getcwd(), safe="").replace("%2F", "%2f", 1)  # slashes encoded too, mixed hex case
(out / "index.html").write_text(page + "</script>" + (os.getcwd() if flag("leak") else enc if flag("leak-url") else ""))
(out / "model.json").write_text(json.dumps({"root": os.getcwd()}))
(out / "split.html").write_text("x")
print(out.resolve() / "index.html")
"""


def write_doubles(folder, net=None):
    """The sandbox-exec and node doubles in `folder`, their state in folder/fake: (sandbox-exec, node, state)."""
    st = folder / "fake"
    st.mkdir(parents=True, exist_ok=True)
    pre = None
    if net:
        (folder / "net.js").write_text(NET[net])
        pre = str(folder / "net.js")
    for name, text in (("sandbox-exec", SBX), ("node", NODE)):
        (folder / name).write_text(text.replace("{PY}", sys.executable).replace("{CALLS!r}", repr(str(st / "sbx.jsonl")))
                                   .replace("{PRE!r}", repr(pre)).replace("{STATE!r}", repr(str(st))))
        (folder / name).chmod(0o755)
    return folder / "sandbox-exec", folder / "node", st
