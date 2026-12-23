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

    def agent(self, *args, check=True, env=None):
        r = subprocess.run([sys.executable, str(AGENT), *map(str, args)], capture_output=True, text=True,
                           env={**self.env, **(env or {})})
        if check and r.returncode != 0:
            raise AssertionError(f"agent {' '.join(map(str, args))} failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
        return r

    def start(self):
        self.server = subprocess.Popen([sys.executable, str(AGENT), "server", "run"], env=self.env,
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
