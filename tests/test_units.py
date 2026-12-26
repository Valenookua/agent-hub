"""In-process tests of single functions, against a throw-away AGENT_HUB (set before agenthub is imported)."""
import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest.mock import patch

TMP = Path(tempfile.mkdtemp(prefix="agent-hub-units-")).resolve()
os.environ["AGENT_HUB"] = str(TMP / "hub")
(TMP / "hub").mkdir()
(TMP / "hub" / "local.json").write_text("{}")  # no work repositories (without the file nothing may start)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import agenthub.pair as pair  # noqa: E402
import helpers  # noqa: E402
from agenthub import cli, config, jobs, live, pipeline, projects, quota, report, routing, server, stats, usage, web  # noqa: E402


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class Units(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(dir=TMP))

    def test_fix_and_explore_limits_hold_over_the_whole_pipeline(self):
        with self.assertRaisesRegex(ValueError, "fix rounds in the whole pipeline"):
            pipeline.parse_pipeline("implement > review > fix:3 > review > fix:1")
        with self.assertRaisesRegex(ValueError, "explorers in the whole pipeline"):
            pipeline.parse_pipeline("explore:3 > explore:2 > implement > review")
        self.assertEqual(pipeline.parse_pipeline("implement > review > fix:2 > review > fix:1")[0],
                         "implement:pair > review:pair > fix:2 > review:pair > fix:1")

    def test_conform_runs_after_implement_in_presets_and_forced_pipelines(self):
        norm = pipeline.parse_pipeline("heavy")[0]
        self.assertLess(norm.index("implement"), norm.index("conform"))
        self.assertLess(norm.index("conform"), norm.index("review"))
        # the lighter presets run one implementer and no conform (process diet)
        self.assertEqual(pipeline.PRESETS["light"], "implement:single > review:pair > fix:1")
        self.assertEqual(pipeline.PRESETS["standard"],
                         "explore:1 > design:single > implement:single > review:pair > fix:2")
        for name in pipeline.PRESETS:
            norm = pipeline.parse_pipeline(name)[0]
            self.assertEqual(pipeline.parse_pipeline(norm), (norm, name))  # its normalized form is the same preset
        self.assertNotIn("conform", pipeline.parse_pipeline("research")[0])
        self.assertEqual(pipeline.parse_pipeline("implement:single > conform > review:pair > fix:1 > verify"),
                         ("implement:single > conform > review:pair > fix:1 > verify", None))
        for bad in ("conform > implement > review", "research > conform > review",
                    "implement > review > conform", "implement > review > fix:1 > conform",
                    "implement > review > implement > review > conform"):
            with self.assertRaisesRegex(ValueError, "conform goes after an implement block and before its "
                                                    "review"):
                pipeline.parse_pipeline(bad)
        self.assertEqual(pipeline.parse_pipeline("implement > review > implement > conform > review")[0],
                         "implement:pair > review:pair > implement:pair > conform > review:pair")
        with self.assertRaisesRegex(ValueError, "takes no argument"):
            pipeline.parse_pipeline("implement > conform:pair > review")
        self.assertIn("- `conform` — architect compares the diff", pipeline.pipeline_help())

    def test_pipeline_hint_and_heavier(self):
        hint, std = pipeline.pipeline_hint, pipeline.PRESETS["standard"]
        self.assertEqual(hint("Goal: x\nPipeline hint: standard (it changes a server rule, so two reviewers)\n"), std)
        self.assertEqual(hint("- **Pipeline hint:** `light`"), pipeline.PRESETS["light"])
        self.assertEqual(hint("Pipeline hint: implement:single > review:pair — one file"),
                         "implement:single > review:pair")
        for text, want in (("Pipeline hint: standard, small fix", std), ("Pipeline hint: standard because it is small", std),
                           ("Pipeline hint: explore:1 > implement:single > review:pair > fix:1, small change",
                            "explore:1 > implement:single > review:pair > fix:1")):  # 3394 F1: comma reasons
            self.assertEqual(hint(text), want, text)
        for text in ("Pipeline hint: nonsense", "Pipeline: standard", "", None,
                     "Pipeline hint: explore:1 > foo:2", "Pipeline hint: spec out the API"):  # never cut to one block
            self.assertIsNone(hint(text), text)
        this = "explore:1 > design:pair > implement:single > review:triple > fix:2 > verify"
        self.assertEqual(pipeline.heavier(this, std), ["design:pair", "review:triple", "verify"])
        self.assertEqual(pipeline.heavier(pipeline.PRESETS["light"], std), [])
        self.assertEqual(pipeline.heavier("implement:single > review:pair > fix:1 > review:pair > fix:2", std),
                         ["review:pair", "fix:1", "fix:2"])  # repeated blocks add up: 2 reviews, 3 fix rounds
        self.assertEqual(pipeline.strength(this)["fix"], 2)

    def test_a_single_reviewer_is_not_enough(self):
        with self.assertRaisesRegex(ValueError, "review:single"):
            pipeline.parse_pipeline("implement > review:single")
        self.assertEqual(pipeline.parse_pipeline("implement > review:single", legacy=True)[0],
                         "implement:pair > review:single")  # old task files still show

    def test_turns_are_read_in_numeric_order(self):
        h = self.d / "history"
        h.mkdir()
        (h / "turn-10-result.md").write_text("- [F1] minor: newer\n")
        (h / "turn-2-result.md").write_text("- [F1] blocker: older\n")
        self.assertEqual([f.name for f in stats.turn_results(self.d)], ["turn-2-result.md", "turn-10-result.md"])
        self.assertEqual(stats.job_items(self.d), {"F1": "minor"})
        self.assertEqual(stats.items_with_text(self.d)["F1"], ("minor", "newer"))

    def test_a_run_saved_before_the_status_changes_is_counted_once(self):
        job = {"turn": 1, "started": "2026-12-22T10:00:00", "harness": "codex", "model": "m"}
        job["runs"] = [usage.run_record(self.d, job, "done")]
        self.assertEqual(len(usage.job_runs(self.d, job, "running")), 1)
        self.assertEqual(len(usage.job_runs(self.d, {**job, "runs": []}, "running")), 1)

    def test_a_job_has_one_branch_from_its_first_start_or_older_records(self):
        P = "lb"
        tasks = config.LOGS / P / "tasks"
        tasks.mkdir(parents=True)
        (tasks / "t.md").write_text("# t\n- **Branch:** `feat/from-task`\n")
        (tasks / "tpl.md").write_text("# t\n- **Branch:** `<branch>`\n")
        sha = lambda b: hashlib.sha1(b.encode()).hexdigest()[:8]
        for i, b in (("j1", "feat/a-b"), ("j2", "feat/a/b"), ("j3", "feat/solo")):  # recorded --branch names
            self._job_dir(P, i, {"id": i, "project": P, "branch": b}, "done")
        wt = config.WORKTREES / P
        jb = lambda **job: jobs.job_branch(P, {"started": "2026-12-22T10:00:00", **job})
        # recorded at the first start: --branch, else the checkout; None there is a detached HEAD: unknown, no guess
        self.assertEqual(jb(branch="feat/x", checkout_branch="main", inputs=[str(tasks / "t.md")]), "feat/x")
        self.assertEqual(jb(checkout_branch="main", workdir=str(wt / "feat-solo")), "main")
        self.assertEqual(jb(checkout_branch=None, inputs=[str(tasks / "t.md")]), jobs.NO_BRANCH)
        # older jobs without that record: the worktree, the task file's branch line, else unknown
        self.assertEqual(jb(workdir=str(wt / "feat-solo")), "feat/solo")  # plain folder
        self.assertEqual(jb(workdir=str(wt / "feat-a-b")), jobs.NO_BRANCH)  # two branches share that slug
        self.assertEqual(jb(workdir=str(wt / f"feat-a-b-{sha('feat/a/b')}")), "feat/a/b")  # the hashed folder
        self.assertEqual(jb(workdir="/elsewhere/feat-solo"), jobs.NO_BRANCH)
        self.assertEqual(jb(inputs=[str(tasks / "t.md")]), "feat/from-task")
        self.assertEqual(jobs.job_branch(P, {"turn": 1, "inputs": [str(tasks / "t.md")]}), "feat/from-task")
        self.assertEqual(jobs.job_branch(P, {"checkout_branch": "main"}), "main")
        self.assertEqual(jb(inputs=[str(tasks / "tpl.md")]), jobs.NO_BRANCH)  # the brief template's placeholder
        self.assertEqual(jb(), jobs.NO_BRANCH)  # no evidence
        # never started, with or without --branch: on no branch; a requeued fallback (started cleared) keeps its own
        for never in ({"branch": "feat/x"}, {}):
            self.assertIsNone(jobs.job_branch(P, never))
        self.assertEqual(jobs.job_branch(P, {"started": None, "runs": [{"turn": 1}], "checkout_branch": "main"}), "main")

    def test_last_fallback_leaves_the_run_to_reap(self):
        job = {"id": "x", "role": "explorer", "turn": 1, "harness": "codex", "model": "m", "started": None,
               "route": {"bound": "codex/m", "tried": ["a", "b", "c", "d"]}}
        self.assertFalse(server.fallback(self.d, job, "quota", "out of quota"))
        self.assertNotIn("runs", job)

    def test_third_reviewer_avoids_the_models_of_both_others(self):
        rules = {"constraints": {"reviewer.third": {"not_same_model_as": ["reviewer.main", "reviewer.second"]}}}
        bound = {"main": {"gemini-x"}, "second": {"gpt-y"}}
        old = routing.routing, routing.sibling_models
        routing.routing, routing.sibling_models = (lambda: rules), (lambda job, role, slot: bound.get(slot, set()))
        try:
            job = {"role": "reviewer", "route": {"slot": "third"}}
            self.assertEqual(routing.route_problems(job, {"model": "gpt-y"}), "same model as reviewer.second")
            self.assertEqual(routing.route_problems(job, {"model": "gemini-x"}), "same model as reviewer.main")
            self.assertIsNone(routing.route_problems(job, {"model": "grok-z"}))
        finally:
            routing.routing, routing.sibling_models = old

    def test_report_stages_keep_their_rules_with_a_routing_file_that_lacks_them(self):
        """STAGE_RULES live in code: a local routing file without constraints still keeps each stage apart."""
        bound = {("architect", "main"): {"claude-opus-5-5"}, ("reviewer", "main"): {"gpt-6.2-sol"},
                 ("reviewer", "second"): {"gemini-4-neon"}, ("architect", "helper"): {"gpt-6.3-astra"}}
        old = routing.routing, routing.sibling_models
        routing.routing, routing.sibling_models = (lambda: {"constraints": {}}), (lambda job, r, s: bound.get((r, s), set()))
        try:
            v = {"role": "reviewer", "route": {"slot": "third"}, "report_step": "verdicts"}
            self.assertEqual(routing.route_problems(v, {"model": "claude-sonnet-5-5"}), "same model family as architect.main")
            self.assertEqual(routing.route_problems(v, {"model": "gemini-4-neon"}), "same model as reviewer.second")
            self.assertEqual(routing.route_problems(v, {"model": "gpt-6.3-astra"}), "same model as architect.helper")
            self.assertIsNone(routing.route_problems(v, {"model": "mai-code-2"}))
            h = {"role": "architect", "route": {"slot": "helper"}, "report_step": "correct"}
            self.assertEqual(routing.route_problems(h, {"model": "claude-opus-5-5"}), "same model family as architect.main")
            r2 = {"role": "reviewer", "route": {"slot": "second"}, "report_step": "recheck"}
            self.assertEqual(routing.route_problems(r2, {"model": "gpt-6.2-sol"}), "same model as reviewer.main")
            self.assertIsNone(routing.route_problems({**v, "report_step": None}, {"model": "claude-sonnet-5-5"}))
            routing.routing = lambda: {"constraints": {"reviewer.third": {
                "not_same_model_as": ["reviewer.main", "reviewer.second"], "other_family_than": "implementer.main"}}}
            bound[("implementer", "main")] = {"grok-4"}
            self.assertIsNone(routing.route_problems(v, {"model": "gpt-6.2-sol"}))  # verdicts answers no reviewer.main item
            self.assertEqual(routing.route_problems(v, {"model": "gemini-4-neon"}), "same model as reviewer.second")
            self.assertEqual(routing.route_problems(v, {"model": "gpt-6.3-astra"}), "same model as architect.helper")
            self.assertEqual(routing.route_problems(v, {"model": "claude-sonnet-5-5"}), "same model family as architect.main")
            self.assertEqual(routing.route_problems(v, {"model": "grok-4"}), "same model family as implementer.main")
            third = {"role": "reviewer", "route": {"slot": "third"}}  # an ordinary third reviewer keeps the file's rule
            self.assertEqual(routing.route_problems(third, {"model": "gpt-6.2-sol"}), "same model as reviewer.main")
        finally:
            routing.routing, routing.sibling_models = old

    def test_kill_stops_children_that_outlive_the_leader(self):
        import signal
        import subprocess
        import time
        # the leader exits on SIGTERM; its child ignores SIGTERM and would keep running
        child = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
        leader = (f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(60)")
        p = subprocess.Popen([sys.executable, "-c", leader], start_new_session=True)
        time.sleep(0.8)
        old = server.KILL_GRACE
        server.KILL_GRACE = 1
        try:
            server.kill({"p": p})
        finally:
            server.KILL_GRACE = old
        self.assertFalse(server.group_alive(p.pid))
        self.assertEqual(p.poll(), -signal.SIGTERM)

    def test_quota_keeps_a_window_the_new_report_does_not_name(self):
        week = {"used": 95.0, "resets": "2099-01-01T00:00:00", "status": None}
        quota.save_quota("claude-code", {"5h": {"used": 10.0, "resets": "2099-01-01T00:00:00", "status": None},
                                         "7d": week}, "t")
        quota.save_quota("claude-code", {"5h": {"used": 20.0, "resets": "2099-01-01T00:00:00", "status": None}}, "t")
        w = quota.load_quota()["claude-code"]["windows"]
        self.assertEqual((w["5h"]["used"], w["7d"]), (20.0, week))

    def _job_dir(self, project, job_id, job, status="queued"):
        d = config.JOBS / project / job_id
        d.mkdir(parents=True)
        jobs.save_job(d, job)
        (d / "status").write_text(status)
        return d

    def test_the_policy_is_read_live_and_fails_closed_without_local_json(self):
        """The long-running server sees local.json as it is now: gone or broken refuses everything, and a file
        written back (with other policies) applies at the next check, not at the next restart."""
        local, cfg = config.LOCAL_FILE, {"name": "u", "repo": str(TMP), "tags": ["work"]}
        try:
            self.assertIsNone(projects.harness_refusal("claude-code", cfg, "explorer"))  # "{}": no policy
            local.write_text(json.dumps({"tag_policies": {"work": {"forbidden_harnesses": ["claude-code"]}}}))
            self.assertIn("may not work in work repositories", projects.harness_refusal("claude-code", cfg, "explorer"))
            self.assertIsNone(projects.harness_refusal("codex", cfg, "explorer"))
            for broken in (None, "{not json", json.dumps({"tag_policies": {"work": {"forbidden": []}}})):
                local.unlink() if broken is None else local.write_text(broken)
                for h in ("codex", "claude-code"):
                    for c in (cfg, {**cfg, "tags": []}):  # work or not, nothing may start
                        self.assertIn(config.LOCAL_UNUSABLE, projects.harness_refusal(h, c, "explorer"))
                self.assertIsNone(projects.is_work_repo(TMP, unknown=None))  # cannot be recognised
                self.assertFalse(projects.is_work_repo(TMP))
            local.write_text(json.dumps({"work": {"paths": [str(TMP)], "forbidden_harnesses": ["agy"]}}))
            self.assertIn("may not work in work repositories",  # a work path from the new file, no tag needed
                          projects.harness_refusal("agy", {**cfg, "tags": []}, "explorer"))
            self.assertIsNone(projects.harness_refusal("claude-code", cfg, "explorer"))
            self.assertEqual(projects.stored_tags({"tags": "work, B"}), {"work", "b"})  # hand edits, read leniently
            self.assertEqual(projects.stored_tags({"tags": {"work": 1}, "work": True}), {"work"})
        finally:
            local.unlink(missing_ok=True)
            local.write_text("{}")
        self.assertIsNone(projects.harness_refusal("agy", cfg, "explorer"))

    def test_project_changes_never_save_over_each_other(self):
        """The reproduced race: `project resume` read the settings, `project set --add-tag client` saved, and resume
        saved its stale copy over it, dropping the tag and its ban. Every change holds the project's lock for its whole
        read, change and write: the second writer waits, then reads the first one's tag."""
        repo = TMP / "racerepo"
        repo.mkdir()
        projects.save_project({**projects.PROJECT_DEFAULTS, "name": "race", "repo": str(repo), "paused": True,
                               "tags": []})
        agent = Path(__file__).resolve().parents[1] / "bin" / "agent"
        resume = None
        probe = """\
import fcntl
import runpy
import sys

flock = fcntl.flock

def check_contention(fd, operation):
    try:
        flock(fd, operation | fcntl.LOCK_NB)
    except BlockingIOError:
        print("resume lock is held", flush=True)
        flock(fd, operation)
    else:
        raise AssertionError("resume acquired the lock before the tag writer released it")

fcntl.flock = check_contention
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""

        def add_client(cfg):
            nonlocal resume
            resume = subprocess.Popen([sys.executable, "-c", probe, str(agent), "project", "resume", "race"],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertTrue(select.select([resume.stdout], [], [], 10)[0], "resume did not reach the project lock")
            self.assertEqual(resume.stdout.readline().strip(), "resume lock is held")
            return {**cfg, "tags": ["client"]}

        try:
            projects.update_project("race", add_client)
            out, err = resume.communicate(timeout=10)
            self.assertEqual((resume.returncode, out.strip()), (0, "race resumed"), err)
        finally:
            if resume is not None:
                if resume.poll() is None:
                    resume.kill()
                resume.communicate()
        cfg = projects.load_project("race")
        self.assertEqual((cfg["tags"], cfg["paused"]), (["client"], False))

    def test_a_registration_or_tag_change_refuses_an_unknown_work_match(self):
        """local.json breaks after main() checked it, or a repository's remotes cannot be read: `project add` and tag
        changes refuse instead of saving a work repository without the tag work; other settings still change."""
        local, keys = config.LOCAL_FILE, ("name", "parallel", "orchestrators", "timeout", "orchestrator_timeout",
                                          "design_approval", "git_email", "git_name", "local_services",
                                          "allow_signing", "signing", "tags", "add_tag", "remove_tag", "tag")

        def project(action, target, **kw):
            with contextlib.redirect_stdout(io.StringIO()):
                cli.cmd_project(argparse.Namespace(**{**dict.fromkeys(keys), "action": action, "target": target,
                                                      **kw}))

        def refused(action, target, **kw):
            with self.assertRaises(SystemExit) as e:
                project(action, target, **kw)
            return str(e.exception.code)
        gone = TMP / "gone-repo"  # moved or unmounted: its remotes cannot be read
        projects.save_project({**projects.PROJECT_DEFAULTS, "name": "gone", "repo": str(gone), "tags": ["work"]})
        new = TMP / "newrepo"
        subprocess.run(["git", "init", "-q", str(new)], check=True, capture_output=True,
                       env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"))
        try:
            local.write_text(json.dumps({"work": {"github_orgs": ["example-corp"]}}))
            for kw in ({"remove_tag": ["work"]}, {"tags": ""}, {"add_tag": ["x"]}):
                self.assertIn(f"refused: the remotes of {gone} cannot be read", refused("set", "gone", **kw))
            local.write_text("{not json")
            self.assertIn(f"refused: {config.LOCAL_UNUSABLE}", refused("add", str(new)))
            self.assertIn(f"refused: {config.LOCAL_UNUSABLE}", refused("set", "gone", tags=""))
            project("set", "gone", parallel=3)  # not a tag change: admin goes on
        finally:
            local.write_text("{}")
        cfg = projects.load_project("gone")
        self.assertEqual((cfg["tags"], cfg["parallel"], projects.load_project("newrepo")), (["work"], 3, None))

    def test_recovery_keeps_usage_and_finds_the_session(self):
        d = self._job_dir("rec", "j1", {"id": "j1", "role": "explorer", "harness": "codex", "model": "m", "turn": 1,
                                        "started": "2026-12-22T10:00:00", "project": "rec"}, "running")
        (d / "stdout.log").write_text(json.dumps({"type": "thread.started", "thread_id": "sess-1"}) + "\n" +
                                      json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50}}) + "\n")
        server.requeue(d, jobs.load_job(d), "test")
        job = jobs.load_job(d)
        self.assertEqual(job["session"], "sess-1")
        self.assertEqual([(r["turn"], r["status"]) for r in job["runs"]], [(1, "interrupted")])
        self.assertTrue((d / "pending_reply.json").exists())  # resumed in its session, not rerun
        # 3394 F5: a turn 1 from before turn scopes resumes as the full review it was
        self.assertEqual(json.loads((d / "pending_reply.json").read_text())["scope"], "full")

    def test_a_job_cancelled_while_the_queue_is_read_does_not_start(self):
        repo = TMP / "cancelrepo"
        repo.mkdir()
        projects.save_project({**projects.PROJECT_DEFAULTS, "name": "cx", "repo": str(repo)})
        d = self._job_dir("cx", "j1", {"id": "j1", "project": "cx", "repo": str(repo), "role": "explorer",
                                       "harness": "codex", "model": "m"})
        started, old = [], (server.validate, server.start_job)

        def validate(job, dd):  # `agent cancel` runs between reading the queue and starting the job
            (dd / "status").write_text("cancelled")
            return projects.load_project("cx"), None
        server.validate, server.start_job = validate, (lambda *a: started.append(a))
        try:
            server.schedule([], [None])
        finally:
            server.validate, server.start_job = old
        self.assertEqual(started, [])
        self.assertEqual((d / "status").read_text(), "cancelled")
        # the same while a policy refuses it: the cancel wins, nothing is blocked or written
        (d / "status").write_text("queued")

        def forbidden(job, dd):
            (dd / "status").write_text("cancelled")
            return projects.load_project("cx"), "forbidden"
        server.validate = forbidden
        try:
            server.schedule([], [None])
        finally:
            server.validate = old[0]
        self.assertEqual(((d / "status").read_text(), (d / "result.md").exists(), jobs.load_job(d).get("not_started")),
                         ("cancelled", False, None))

    def _start(self, P, setup=None, pending=None, **job):
        """start_job on a queued job in a fresh repo, with a harness that cannot be found: a launch reaches Popen and
        fails ("cannot run"). setup runs while the worktree is set up, after schedule() validated the job; bound: the
        route schedule() picked, in memory only. A reply turn's request file names the scope its prompt was built for."""
        bound = job.pop("bound", {})
        repo = TMP / f"{P}-repo"
        repo.mkdir()
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        for a in (["init", "-q", "-b", "main"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                                 "commit", "-q", "--allow-empty", "-m", "init"]):
            subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, env=env)
        projects.save_project({**projects.PROJECT_DEFAULTS, "name": P, "repo": str(repo), "tags": ["work"]})
        j = {"id": f"{P}-1", "project": P, "role": "explorer", "harness": "codex", "model": "m", "repo": str(repo),
             "created": jobs.now().isoformat(timespec="seconds"), **job}
        d = self._job_dir(P, j["id"], j, "queued")
        if job.get("session") or pending:
            (d / "pending_reply.json").write_text(json.dumps(pending or {"message": "more", "inputs": [], "from": "po",
                                                                         "at": "x"}))

        def workdir_for(_):
            if setup:
                setup()
            return repo
        with patch.object(server, "workdir_for", workdir_for), patch.object(server, "build_prompt", lambda *a: "p"), \
                patch.object(server, "build_reply_prompt", lambda job, msg, turn: f"reply ({msg.get('scope')})"), \
                patch.object(server, "harness_cmd", lambda *a, **k: [str(TMP / "no-such-harness")]):
            self.assertIsNone(server.start_job(d, {**jobs.load_job(d), **bound}, projects.load_project(P)))
        return d, jobs.load_job(d)

    def test_a_start_is_checked_again_after_the_worktree_setup(self):
        """A tag policy or local.json can change while the worktree is set up: start_job blocks the job right before
        the launch, no harness runs, the pick and a pending reply stay for `agent reply`."""
        local = config.LOCAL_FILE
        ban = lambda h: lambda: local.write_text(json.dumps({"tag_policies": {"work": {"forbidden_harnesses": [h]}}}))
        reply = {"session": "s1", "turn": 1, "started": "2026-12-23T10:00:00"}
        bound = {"harness": "agy", "model": "g", "route": {"slot": "main", "tried": [], "bound": "agy/g"}}
        cases = (("forced", ban("codex"), {}, "codex may not work in work repositories"),
                 ("picked", ban("agy"), {"harness": "auto", "bound": bound}, "agy may not work in work repositories"),
                 ("reply", local.unlink, reply, config.LOCAL_UNUSABLE))
        for name, change, job, msg in cases:
            with self.subTest(name):
                try:
                    d, j = self._start(f"late-{name}", change, **job)
                finally:
                    local.unlink(missing_ok=True)
                    local.write_text("{}")
                res = server.read(d / "result.md")
                self.assertEqual(server.read(d / "status").strip(), "blocked", res)
                self.assertIn(f"STATUS: blocked — {msg}", res)
                self.assertNotIn("cannot run", res)  # never reached the launch
                self.assertTrue(j["not_started"])
                self.assertEqual((j.get("turn"), j.get("started")), (job.get("turn"), job.get("started")))
                self.assertEqual((d / "pending_reply.json").exists(), name == "reply")
                self.assertFalse((d / "history" / "turn-2-request.md").exists())
                if name == "picked":  # the pick is kept: a reply runs on it once allowed
                    self.assertEqual((j["harness"], j["route"]["bound"]), ("agy", "agy/g"))
        d, j = self._start("late-none")  # nothing changed: it reaches the launch
        self.assertIn("cannot run", server.read(d / "result.md"))

    def test_a_held_first_start_keeps_a_full_scope(self):
        """a2af F1: a reply that starts a job the server held before its first turn is still a full review. 3394 F7: a
        new turn never keeps the previous turn's head_after."""
        held = {"message": "go", "inputs": [], "from": "project-owner", "at": "x", "scope": "verify"}
        d, j = self._start("held-owner", pending=held, not_started=True, head_after="0" * 40)
        self.assertEqual((j["turn"], j["turn_scope"], j["head_after"]), (1, "full", None))
        self.assertNotIn("turn_owner", j)

    def test_a_reviewer_reply_stays_full_until_a_full_review_ended_done(self):
        """M1 (external review): start_job keeps a reviewer's reply turn a full review, in the prompt it builds and the
        scope it saves, until a full-scope turn ended done; then the reply's own scope holds (verify, or --full).
        Runs from before scopes were recorded count as turn 1 full, later verify."""
        run = lambda turn, status, **k: {"turn": turn, "harness": "codex", "model": "m", "status": status,
                                         "started": f"2026-12-23T10:0{turn}:00", **k}
        cases = (("blocked", [run(1, "blocked", scope="full")], "verify", "full"),
                 ("failed", [run(1, "failed", scope="full")], "verify", "full"),
                 ("verified-only", [run(1, "failed", scope="full"), run(2, "done", scope="verify")], "verify", "full"),
                 ("done", [run(1, "blocked", scope="full"), run(2, "done", scope="full")], "verify", "verify"),
                 ("explicit-full", [run(1, "done", scope="full")], "full", "full"),
                 ("legacy", [run(1, "done")], "verify", "verify"),
                 ("architect", [run(1, "failed", scope="full")], "verify", "verify"))  # reviewers only
        for name, runs, asked, want in cases:
            with self.subTest(name):
                pending = {"message": "go on", "inputs": [], "from": "o", "at": "x", "scope": asked}
                d, j = self._start(f"m1-{name}", pending=pending, session="s1", runs=runs, turn=len(runs),
                                   started=runs[-1]["started"], role="architect" if name == "architect" else "reviewer")
                self.assertEqual((j["turn"], j["turn_scope"]), (len(runs) + 1, want))
                self.assertEqual(server.read(d / "history" / f"turn-{len(runs) + 1}-request.md"), f"reply ({want})")

    def test_main_reviewer_avoids_a_second_reviewer_bound_first(self):
        rules = {"constraints": {"reviewer.second": {"not_same_model_as": "reviewer.main"}}}
        bound = {"second": {"gpt-y"}}
        old = routing.routing, routing.sibling_models
        routing.routing, routing.sibling_models = (lambda: rules), (lambda job, role, slot: bound.get(slot, set()))
        try:
            job = {"role": "reviewer", "route": {"slot": "main"}}
            self.assertEqual(routing.route_problems(job, {"model": "gpt-y"}), "same model as reviewer.second")
            self.assertIsNone(routing.route_problems(job, {"model": "grok-z"}))
        finally:
            routing.routing, routing.sibling_models = old

    def test_usage_goes_to_the_model_each_run_used(self):
        run = lambda h, m, n: {"turn": 1, "harness": h, "model": m, "seconds": 10, "status": "failed",
                               "input": n, "cached": 0, "output": 0}
        self._job_dir("st", "j1", {"id": "j1", "role": "explorer", "harness": "agy", "model": "g", "project": "st",
                                   "created": "2026-12-22T10:00:00", "turn": 1,
                                   "runs": [run("claude-code", "c", 100), dict(run("agy", "g", 7), status="done")]},
                      "done")
        rows = {r["model"]: r for r in stats.collect(["st"])}
        self.assertEqual((rows["claude-code/c"]["tokens"], rows["claude-code/c"]["jobs"]), (100, 0))
        self.assertEqual((rows["agy/g"]["tokens"], rows["agy/g"]["jobs"]), (7, 1))

    def test_runs_record_the_models_the_harness_reported(self):
        ev = lambda *es: "\n".join(json.dumps(e) for e in es)
        agy = usage.run_usage("agy", ev({"event": "init", "init": {"model": "gemini-4-neon-high"}},
                                        {"event": "result", "result": {"usage": {"input_tokens": 20, "output_tokens": 3,
                                                                                 "cache_read_tokens": 500}}}))
        self.assertEqual(agy["models"], [{"model": "gemini-4-neon-high", "input": 20, "cached": 500, "output": 3,
                                          "cost_usd": 0.0}])
        step = lambda cost, **k: {"type": "step_finish", "part": {"type": "step-finish", "cost": cost, **k, "tokens": {
            "input": 10, "output": 2, "reasoning": 1, "cache": {"read": 100}}}}
        oc = usage.run_usage("opencode", ev(step(0.1, modelID="grok-4.7", providerID="github-copilot"),
                                            step(0.2, modelID="x-ai/grok-4.7", providerID="openrouter"), step(0.3)))
        self.assertEqual(((oc["input"], oc["cost_usd"]),
                          [(m["model"], m.get("provider"), m["output"], m["cost_usd"]) for m in oc["models"]]),
                         ((30, 0.6), [("grok-4.7", "github-copilot", 3, 0.1), ("x-ai/grok-4.7", "openrouter", 3, 0.2),
                                      (None, None, 3, 0.3)]))
        cc = usage.run_usage("claude-code", ev({"type": "result", "total_cost_usd": 1.02, "usage": {
            "input_tokens": 10, "cache_creation_input_tokens": 990, "cache_read_input_tokens": 9000, "output_tokens": 400},
            "modelUsage": {"claude-opus-5-5": {"inputTokens": 9, "cacheCreationInputTokens": 891, "cacheReadInputTokens": 9000,
                                               "outputTokens": 300, "costUSD": 1.0},
                           "claude-haiku-4-5-20251001": {"inputTokens": 1, "cacheCreationInputTokens": 99,
                                                         "outputTokens": 100, "costUSD": 0.02}}}))
        self.assertEqual([(m["model"], m["input"], m["output"]) for m in cc["models"]],
                         [("claude-opus-5-5", 900, 300), ("claude-haiku-4-5-20251001", 100, 100)])
        self.assertNotIn("models", usage.run_usage("codex", ev({"type": "turn.completed", "usage": {"input_tokens": 5}})))
        self.assertNotIn("models", usage.run_usage("opencode", ev(step(0.1))))  # no step named a model

    def test_a_run_split_over_models_keeps_its_totals(self):
        r = {"harness": "claude-code", "model": "claude-opus-5-5", "seconds": 101, "input": 1000, "cached": 9000,
             "output": 400, "cost_usd": 1.0201, "models": [
                 {"model": "claude-opus-5-5", "input": 900, "cached": 9000, "output": 300, "cost_usd": 1.0},
                 {"model": "claude-haiku-4-5-20251001", "input": 100, "cached": 0, "output": 100, "cost_usd": 0.02},
                 {"model": "claude-opus-5-5#high", "input": 0, "cached": 0, "output": 0, "cost_usd": 0.0}]}
        parts = dict(usage.run_parts(r))
        opus, haiku = parts[("claude-code", "anthropic", "claude-opus-5.5")], parts[("claude-code", "anthropic", "claude-haiku-4.5")]
        self.assertEqual(len(parts), 2)  # effort variants of one model are one part
        self.assertEqual((opus["seconds"], haiku["seconds"]), (76, 25))  # by output tokens, adding up to 101
        self.assertEqual((opus["input"], opus["output"], haiku["cached"]), (900, 300, 0))
        self.assertEqual(round(opus["cost_usd"] + haiku["cost_usd"], 4), 1.0201)
        self.assertEqual(opus["ids"], ["claude-opus-5-5", "claude-opus-5-5#high"])
        # older records: no models, or not even a model — the run's, else the job's routed model
        self.assertEqual([k for k, _ in usage.run_parts({"harness": "codex", "seconds": 3}, {"model": "gpt-6-luna"})],
                         [("codex", "openai", "gpt-6-luna")])

    def test_resumed_claude_run_counts_current_usage_and_cost(self):
        current = {"claude-sonnet-5-5": {"inputTokens": 2, "outputTokens": 10, "costUSD": 0.03}}
        event = {"type": "result", "subtype": "success", "result": "done", "total_cost_usd": 0.23,
                 "usage": {"input_tokens": 2, "output_tokens": 10},
                 "modelUsage": {**current, "claude-opus-5-5": {"inputTokens": 3, "outputTokens": 100, "costUSD": 0.2}},
                 "model_usage_since_last_result": current}
        raw = json.dumps(event)
        measured = usage.run_usage("claude-code", raw)
        self.assertEqual((measured["input"], measured["output"], measured["cost_usd"]), (2, 10, 0.03))
        self.assertEqual([(m["model"], m["cost_usd"]) for m in measured["models"]], [("claude-sonnet-5-5", 0.03)])
        self.assertEqual(live.readable(event), [("info", "result: success, $0.0300")])
        (self.d / "stdout.log").write_text(raw)
        (self.d / "cost").write_text("0.2000")
        self.assertIsNone(server.collect_result({"d": self.d, "job": {"harness": "claude-code"}}))
        self.assertEqual((self.d / "cost").read_text(), "0.2300")
        self.assertEqual(usage.run_usage("claude-code", json.dumps({**event, "model_usage_since_last_result": {}}))["cost_usd"], 0)

    def test_subcent_model_costs_preserve_the_total_without_negative_rows(self):
        raw = "\n".join(json.dumps({"type": "step_finish",
                                   "part": {"type": "step-finish", "modelID": f"m-{i}", "cost": 0.000052}})
                        for i in range(4))
        r = usage.run_usage("opencode", raw)
        parts = [p["cost_usd"] for _, p in usage.run_parts({**r, "harness": "opencode"})]
        self.assertEqual(r["cost_usd"], 0.0002)
        self.assertEqual(sorted(parts), [0, 0, 0.0001, 0.0001])

    def test_opencode_fallback_keeps_the_run_provider_and_preserves_each_step_cost(self):
        from unittest import mock

        def event(i, cost, **model):
            return json.dumps({"type": "step_finish", "timestamp": 1766435400000 + i, "sessionID": "ses_test",
                               "part": {"id": f"prt_{i}", "messageID": f"msg_{i}", "sessionID": "ses_test",
                                        "type": "step-finish", "reason": "stop", "cost": cost,
                                        "tokens": {"input": 100, "output": 8, "reasoning": 2,
                                                   "cache": {"read": 500, "write": 0}}, **model}})

        job = {"harness": "opencode", "model": "grok-4.7"}
        (self.d / "stdout.log").write_text(event(1, 0.12))
        with mock.patch.dict(usage.OPENCODE, {"default_provider": "github-copilot"}):
            recorded = usage.run_record(self.d, job, "done")
        with mock.patch.dict(usage.OPENCODE, {"default_provider": "openrouter"}):
            [(key, part)] = usage.run_parts(recorded)
            self.assertEqual((key, part["cost_usd"], part["output"]), (("opencode", "github-copilot", "grok-4.7"), 0.12, 10))

            (self.d / "stdout.log").write_text("\n".join([event(1, 0.12), event(2, 0.18, modelID="mai-code-2"),
                                                          event(3, 0.24, modelID="grok-4.7", providerID="openrouter")]))
            recorded = usage.run_record(self.d, {**job, "model": "github-copilot/grok-4.7"}, "done")
            parts = {key[1:]: p["cost_usd"] for key, p in usage.run_parts(recorded)}
            self.assertEqual(parts, {("github-copilot", "grok-4.7"): 0.12, ("github-copilot", "mai-code-2"): 0.18,
                                     ("openrouter", "grok-4.7"): 0.24})
            self.assertEqual(round(sum(parts.values()), 4), recorded["cost_usd"])

    def test_an_opencode_model_id_is_never_read_as_its_provider(self):
        from unittest import mock

        step = lambda cost, **k: json.dumps({"type": "step_finish", "part": {
            "type": "step-finish", "cost": cost, **k, "tokens": {"input": 10, "output": 4}}})
        (self.d / "stdout.log").write_text("\n".join([step(0.1, modelID="x-ai/grok-4.7"),
                                                      step(0.2, modelID="x-ai/grok-4.7", providerID="openrouter"),
                                                      step(0.3, modelID="grok-4.7", providerID="OpenRouter")]))
        with mock.patch.dict(usage.OPENCODE, {"default_provider": "github-copilot"}):
            recorded = usage.run_record(self.d, {"harness": "opencode", "model": "openrouter/x-ai/grok-4.7"}, "done")
            parts = usage.run_parts(recorded)
            # one model on one provider: OpenRouter's x-ai/grok-4.7, with or without providerID — never provider x-ai
            self.assertEqual([(k, p["cost_usd"], p["output"], p["ids"]) for k, p in parts],
                             [(("opencode", "openrouter", "grok-4.7"), 0.6, 12, ["x-ai/grok-4.7", "grok-4.7"])])
            other = usage.run_parts({**recorded, "models": [{"model": "x-ai/grok-4.7", "provider": "github-copilot",
                                                             "output": 1}]})
            self.assertEqual([k for k, _ in other], [("opencode", "github-copilot", "grok-4.7")])
            unnamed = usage.run_parts({**recorded, "models": [{"model": "x-ai/grok-4.7", "output": 1}]})
            self.assertEqual([k for k, _ in unnamed], [("opencode", "openrouter", "grok-4.7")])  # no provider field
            self.assertIsNone(recorded["models"][0]["provider"])

    def _per_model_task(self, P):
        """One task: two models through opencode, Neon through agy and through opencode, a claude-code run that used
        two models, a run record without its model and a job from before accounting."""
        tasks = config.LOGS / P / "tasks"
        tasks.mkdir(parents=True)
        (tasks / "t.md").write_text("# t\n")
        run = lambda h, m, s, i, c, o, cost=0.0, **k: {
            "turn": 1, "harness": h, "model": m, "started": "2026-12-22T10:00:00", "finished": "2026-12-22T10:10:00",
            "seconds": s, "status": "done", "input": i, "cached": c, "output": o, "cost_usd": cost, **k}
        job = lambda i, role, h, m, runs, **k: self._job_dir(P, i, {
            "id": i, "project": P, "role": role, "harness": h, "model": m, "created": "2026-12-22T10:00:00",
            "started": "2026-12-22T10:00:00", "turn": len(runs) or 1, "runs": runs, **k}, "done")
        job("o", "orchestrator", "codex", "gpt-6.3-astra", [run("codex", "gpt-6.3-astra", 30, 100, 1000, 5)],
            inputs=[str(tasks / "t.md")])
        job("r1", "reviewer", "opencode", "grok-4.7", [run("opencode", "grok-4.7", 100, 1000, 5000, 200, 0.5)],
            parent="o")
        mai2 = run("opencode", None, 40, 200, 0, 20, 0.1, turn=2)
        del mai2["model"]  # a record without its model
        job("r2", "reviewer", "opencode", "mai-code-2", [run("opencode", "mai-code-2", 60, 500, 1000, 100, 0.25), mai2],
            parent="o", route={"slot": "second"})
        job("e1", "explorer", "agy", "gemini-4-neon-high", [run("agy", "gemini-4-neon-high", 50, 2000, 50000, 300, models=[
            {"model": "gemini-4-neon-high", "input": 2000, "cached": 50000, "output": 300, "cost_usd": 0.0}])], parent="o")
        job("e2", "explorer", "opencode", "gemini-4-neon", [run("opencode", "gemini-4-neon", 20, 300, 3000, 30, 0.05)],
            parent="o")
        job("i1", "implementer", "claude-code", "claude-opus-5-5", [run("claude-code", "claude-opus-5-5", 101, 1000, 9000,
            400, 1.02, models=[{"model": "claude-opus-5-5", "input": 900, "cached": 9000, "output": 300, "cost_usd": 1.0},
                               {"model": "claude-haiku-4-5-20251001", "input": 100, "cached": 0, "output": 100,
                                "cost_usd": 0.02}])], parent="o", branch="feat/x")
        job("old", "explorer", "codex", "gpt-6-luna", [], parent="o", finished="2026-12-22T10:01:40")
        return tasks / "t.md"

    def test_a_job_counts_whole_on_its_branch(self):
        """No per-attempt split: a reviewer that first started on a keeps every turn and fallback there (also one
        run while b was checked out); its findings go to the model agent stats counts for the job."""
        P, T = "fo", "2026-12-22T10:00:00"
        run = lambda n, h, m: {"turn": n, "harness": h, "model": m, "started": T, "finished": T, "seconds": 10 * n,
                               "status": "done", "input": 100 * n, "cost_usd": 0.1 * n}
        for jid, b, result in (("r1", "a", "- [F1] major: x\n"), ("r2", "b", "- [F1] minor: y\n- [F2] nit: z\n")):
            d = self._job_dir(P, jid, {"id": jid, "project": P, "role": "reviewer", "harness": "agy", "model": "m2",
                                       "created": T, "started": T, "turn": 2, "checkout_branch": b,
                                       "runs": [run(1, "codex", "m1"), run(2, "agy", "m2")]}, "done")
            (d / "result.md").write_text(result)
        raised = lambda rows: {(r["model"], s): n for r in rows for s, n in r["raised"].items() if n}
        on_a = stats.collect([P], branch="a")
        self.assertEqual(raised(on_a), {("agy/m2", "major"): 1})
        self.assertEqual(sorted((r["model"], r["runs"]) for r in on_a if r["runs"]), [("agy/m2", 1), ("codex/m1", 1)])
        self.assertEqual(raised(stats.collect([P], branch="b")), {("agy/m2", "minor"): 1, ("agy/m2", "nit"): 1})
        self.assertEqual(stats.collect([P], branch="(unknown)"), [])
        self.assertEqual([f["model"] for f in stats.task_findings(P, usage.task_jobs(P, root="r2"))], ["agy/m2"] * 2)
        # the findings section of the overview is the one agent stats prints
        rows = stats.collect([P])
        self.assertIn("\n".join(stats.findings_table(rows)), stats.stats_text(rows, P))

    def test_usage_per_model_adds_up_to_each_provider(self):
        from unittest import mock
        with mock.patch.object(usage, "METERED", {"opencode"}), \
                mock.patch.object(usage, "OPENCODE", {"default_provider": "github-copilot"}):
            self._per_model_task("pm")
            s = usage.summarize(usage.task_jobs("pm", root="o"))
            text = usage.usage_text(s)
        rows = {m["label"]: m for m in s["by_model"]}
        prov = {p["harness"]: p for p in s["by_provider"]}
        # two models through opencode: two rows with their own time and cost, adding up to the provider
        grok, mai = rows["opencode/grok-4.7"], rows["opencode/mai-code-2"]
        self.assertEqual((grok["seconds"], grok["billed_usd"], mai["seconds"], mai["billed_usd"], mai["runs"]),
                         (100, 0.5, 100, 0.35, 2))
        for h, p in prov.items():
            mine = [m for m in s["by_model"] if m["harness"] == h]
            self.assertEqual((sum(m["seconds"] for m in mine), round(sum(m["cost_usd"] for m in mine), 4),
                              sum(m["tokens"] for m in mine)),
                             (p["seconds"], p["cost_usd"], p["input"] + p["cached"] + p["output"]), h)
        # the same model through two harnesses: two rows
        self.assertEqual((rows["agy/gemini-4-neon"]["seconds"], rows["agy/gemini-4-neon"]["ids"],
                          rows["opencode/gemini-4-neon"]["seconds"]), (50, ["gemini-4-neon-high"], 20))
        self.assertEqual((rows["agy/gemini-4-neon"]["provider"], rows["opencode/gemini-4-neon"]["provider"]),
                         ("google", "github-copilot"))
        # a claude-code run that used two models; an old job counts to its routed model
        self.assertEqual((rows["claude-code/claude-opus-5.5"]["seconds"], rows["claude-code/claude-haiku-4.5"]["plan_usd"]),
                         (76, 0.02))
        self.assertEqual(rows["codex/gpt-6-luna"]["seconds"], 100)
        t = s["totals"]
        self.assertEqual((sum(m["seconds"] for m in s["by_model"]), sum(m["tokens"] for m in s["by_model"]),
                          round(sum(m["billed_usd"] for m in s["by_model"]), 4),
                          round(sum(m["plan_usd"] for m in s["by_model"]), 4)),
                         (t["agent_seconds"], t["tokens"], t["billed_usd"], t["plan_usd"]))
        self.assertEqual((t["billed_usd"], t["plan_usd"]), (0.9, 1.02))
        self.assertIn("| opencode | github-copilot | grok-4.7 | 1 | 1m40s | 6K | $0.5000 | — |", text)
        self.assertIn("billed $0.9000, plan-covered ≈$1.0200", text)
        self.assertIn("| $0.9000 (billed) |", text)
        self.assertIn("| agy | google | gemini-4-neon (gemini-4-neon-high) | 1 |", text)
        self.assertIn("| claude-code | anthropic | claude-haiku-4.5 (claude-haiku-4-5-20251001) | 1 | 25s |", text)
        self.assertIn(usage.TIME_SPLIT_NOTE, text)
        self.assertIn("| reviewer.second | opencode/mai-code-2 | 2 | 1m40s |", text)  # its slot, as in agent stats

    def test_costs_show_the_four_decimals_they_add_up_in(self):
        from unittest import mock
        P = "cents"
        tasks = config.LOGS / P / "tasks"
        tasks.mkdir(parents=True)
        run = lambda m, cost: {"turn": 1, "harness": "opencode", "model": m, "started": "2026-12-22T10:00:00",
                               "finished": "2026-12-22T10:00:10", "seconds": 10, "status": "done", "input": 1,
                               "cached": 0, "output": 1, "cost_usd": cost}
        for i, m, cost, k in (("o", "grok-4.7", 0.006, {"inputs": [str(tasks / "t.md")]}),
                              ("a", "mai-code-2", 0.006, {"parent": "o"}), ("b", "kimi-k3.1-pro", 0.125, {"parent": "o"})):
            self._job_dir(P, i, {"id": i, "project": P, "role": "explorer", "harness": "opencode", "model": m,
                                 "started": "2026-12-22T10:00:00", "turn": 1, "runs": [run(m, cost)], **k}, "done")
        with mock.patch.object(usage, "METERED", {"opencode"}), \
                mock.patch.object(usage, "OPENCODE", {"default_provider": "github-copilot"}):
            text = usage.usage_text(usage.summarize(usage.task_jobs(P, root="o")))
            stats_md = stats.stats_text(stats.collect([P]), P)
        # rows of $0.0060 and $0.0060 add up to $0.0120 as printed (at 2 decimals: $0.01 + $0.01 = $0.01), and the
        # half cent of $0.1250 is not rounded differently by Python and JS (toFixed)
        for cost in ("| $0.0060 | — |", "| $0.1250 | — |"):
            self.assertIn(cost, text)
        self.assertIn("billed $0.1370", text)
        self.assertIn("| $0.1370 (billed) |", text)
        self.assertIn("| 10s | 2 | $0.0060 |", stats_md)
        ui = (Path(__file__).resolve().parents[1] / "bin" / "ui.html").read_text()
        self.assertNotRegex(ui, r"_usd\b[^;,]{0,8}\.toFixed\([0-35-9]\)")  # every cost goes through usd()
        self.assertIn("function usd(x){return '$'+x.toFixed(4)}", ui)

    def test_stats_account_per_model_as_usage_does(self):
        from unittest import mock
        with mock.patch.object(usage, "METERED", {"opencode"}), \
                mock.patch.object(usage, "OPENCODE", {"default_provider": "github-copilot"}):
            self._per_model_task("ps")
            s = usage.summarize(usage.task_jobs("ps", root="o"))
            rows = stats.collect(["ps"])
            text, per = stats.stats_text(rows, "ps"), stats.per_model(rows)
        pick = lambda ms: {m["label"]: (m["runs"], m["seconds"], m["tokens"], m["cost_usd"], m["billed_usd"],
                                        m["plan_usd"], sorted(m["ids"])) for m in ms}
        self.assertEqual(pick(per), pick(s["by_model"]))
        self.assertIn("\n".join(usage.model_table(s["by_model"])), text)
        by = {(r["role"], r["model"]): r for r in rows}
        self.assertEqual((by[("reviewer", "opencode/grok-4.7")]["cost_usd"],
                          by[("reviewer.second", "opencode/mai-code-2")]["seconds"]), (0.5, 100))
        haiku = by[("implementer", "claude-code/claude-haiku-4.5")]  # ran inside the Opus job: time, no job
        self.assertEqual((haiku["jobs"], haiku["seconds"], by[("implementer", "claude-code/claude-opus-5.5")]["jobs"]),
                         (0, 25, 1))
        self.assertNotIn("## Per model", stats.stats_text(rows, "ps", models=False))

    def test_the_overview_adds_up_agent_usage_over_the_project_tasks(self):
        import datetime as dt
        P, repo = "ov", TMP / "ov-repo"
        repo.mkdir()
        projects.save_project({**projects.PROJECT_DEFAULTS, "name": P, "repo": str(repo)})
        tasks = config.LOGS / P / "tasks"
        tasks.mkdir(parents=True)
        for t, st in (("t1", "done"), ("t2", "rejected"), ("t3", "in-progress")):
            (tasks / f"{t}.md").write_text(f"# {t}\nStatus: {st}\n")
        recent, old = (dt.datetime.now() - dt.timedelta(days=1)).isoformat(timespec="seconds"), "2026-01-01T10:00:00"
        run = lambda h, m, s, cost, t0: {"turn": 1, "harness": h, "model": m, "started": t0, "finished": t0,
                                        "seconds": s, "status": "done", "input": s * 10, "cost_usd": cost}
        job = lambda i, role, created, b, runs, **k: self._job_dir(P, i, {
            "id": i, "project": P, "role": role, "harness": runs[-1]["harness"], "model": runs[-1]["model"],
            "created": created, "started": runs[-1]["started"], "turn": 1, "runs": runs, "checkout_branch": b, **k}, "done")
        job("o1", "orchestrator", old, "a", [run("codex", "astra", 30, 0.0, old)], inputs=[str(tasks / "t1.md")])
        job("i1", "implementer", recent, "b", [run("opencode", "grok", 50, 0.5, recent)], parent="o1")
        job("j2", "explorer", recent, "a", [run("agy", "neon", 20, 0.0, recent)],
            inputs=[str(tasks / "t1.md"), str(tasks / "t2.md")])  # in two tasks: counted in both, as agent usage does
        job("u1", "explorer", recent, "a", [run("codex", "luna", 99, 0.0, recent)])  # no task: not counted
        rv = job("r1", "reviewer", recent, "a", [run("codex", "sol", 5, 0.0, recent)], parent="o1")
        (rv / "result.md").write_text("- [F1] major: x\n")

        def printed(fn, **a):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                fn(argparse.Namespace(**a))
            return out.getvalue()

        def add(uses):
            tot = {k: round(sum(u["totals"][k] for u in uses), 4) for k in ("agent_seconds", "tokens", "billed_usd", "plan_usd")}
            models, roles = {}, {}
            for u in uses:
                for m in u["by_model"]:
                    models[m["label"]] = [a + b for a, b in zip(models.get(m["label"], [0, 0, 0]), (m["runs"], m["seconds"], m["tokens"]), strict=True)]
                for r in u["by_role"]:
                    k = (r["role"], r["model"])
                    roles[k] = [round(a + b, 4) for a, b in zip(roles.get(k, [0] * 5), (r["runs"], r["seconds"], r["tokens"],
                                                                                     r["billed_usd"], r["plan_usd"]), strict=True)]
            return tot, models, roles

        with patch.object(usage, "METERED", {"opencode"}):
            per_task = [json.loads(printed(cli.cmd_usage, target=t, project=P, json=True)) for t in ("t1.md", "t2.md")]
            ov = web.project_overview(P)
            self.assertEqual(add([ov["usage"]]), add(per_task))
            self.assertEqual(ov["usage"]["totals"]["agent_seconds"], 30 + 50 + 20 + 20 + 5)  # not u1's 99
            self.assertEqual(ov["usage"]["wall_seconds"], sum(u["wall_seconds"] for u in per_task))
            self.assertEqual(ov["tasks"], {"total": 3, "done": 1, "rejected": 1, "open": 1})
            week = web.project_overview(P, days=7)  # the old orchestrator drops out, its in-period children stay
            self.assertEqual((week["usage"]["totals"]["agent_seconds"], week["tasks"]["total"]), (50 + 20 + 20 + 5, 2))
            on_b = web.project_overview(P, branch="b")
            self.assertEqual((on_b["usage"]["totals"]["billed_usd"], on_b["tasks"]["total"], on_b["findings_md"]),
                             (0.5, 1, ""))
            self.assertIn(ov["findings_md"], printed(cli.cmd_stats, project=P, days=None, json=False))
            self.assertIn("| reviewer | codex/sol | 0/1/0/0 |", ov["findings_md"])
            H = web.make_ui_handler(8765)
            codes = [self._http_get(H, u)[0] for u in (f"/api/overview?project={P}&days=7&branch=a", "/api/overview?project=nope",
                                                      "/api/overview?project=../x", f"/api/overview?project={P}&branch=" + "x" * 256,
                                                      f"/api/task?project={P}&name=t1.md&branch=b")]
            self.assertEqual(codes, [200, 404, 404, 400, 200])
            bodies = [json.loads(self._http_get(H, u)[2]) for u in ("/api/overview", "/api/overview?project=",
                                                                    "/api/overview?project=nope", "/api/overview?project=../x")]
            self.assertEqual(bodies, [{"error": "project required"}] * 2 + [{"error": "unknown project"}] * 2)
            self.assertEqual(self._http_get(H, "/api/branches?project=nope")[:3:2], (404, "{}"))
            task_b = json.loads(self._http_get(H, f"/api/task?project={P}&name=t1.md&branch=b")[2])
            self.assertEqual((task_b["usage"]["runs"], task_b["findings"]), (1, []))
        self.assertEqual({t: [d.name for d, _ in ps] for t, ps in usage.task_groups(P).items()},
                         {t: [d.name for d, _ in usage.task_jobs(P, task=t)] for t in ("t1.md", "t2.md", "t3.md")})
        listed = [j for j in web.all_jobs() if j["project"] == P]
        self.assertEqual(next(j for j in listed if j["id"] == "j2")["task_files"], ["t1.md", "t2.md"])
        if shutil.which("node"):  # the branch picker's task counts and rows use the overview's membership
            ui = self._ui_render("const mem=tasksOf(d.jobs);out={list:Object.fromEntries(branchList(d.jobs).map(b=>[b.branch,b.tasks])),"
                                 "a:[...bTasks(d.jobs,'a')].sort(),tops:topsOf(d.jobs,'t2.md',mem).map(j=>j.id),"
                                 "t1:topsOf(d.jobs,'t1.md',mem).map(j=>j.id).sort()}", jobs=listed)
            self.assertEqual(ui["list"], {b: web.project_overview(P, branch=b)["tasks"]["total"] for b in ("a", "b")})
            self.assertEqual((ui["list"], ui["a"], ui["tops"], ui["t1"]),
                             ({"a": 2, "b": 1}, ["t1.md", "t2.md"], ["j2"], ["j2", "o1"]))
        # Branches view: one row per branch a started job ran on, with the overview's numbers for that branch
        later = (dt.datetime.now() + dt.timedelta(hours=1)).isoformat(timespec="seconds")
        self._job_dir(P, "rq", {"id": "rq", "project": P, "role": "implementer", "created": old, "checkout_branch": "c",
                                "inputs": [str(tasks / "t3.md")],  # requeued: its times are only in runs
                                "runs": [run("opencode", "grok", 40, 0.25, recent), run("codex", "sol", 7, 0.0, later)]},
                      "done")
        job("dt", "explorer", old, None, [run("agy", "neon", 3, 0.0, old)], inputs=[str(tasks / "t3.md")])  # detached
        self._job_dir(P, "nv", {"id": "nv", "project": P, "role": "explorer", "created": later,
                                "inputs": [str(tasks / "t2.md")]}, "queued")  # never started: on no branch
        job("so", "explorer", old, "solo", [run("opencode", "grok", 11, 0.125, old)])  # untasked
        job("rj", "reviewer", old, "r", [run("codex", "sol", 4, 0.0, old)], inputs=[str(tasks / "t2.md")])
        with patch.object(usage, "METERED", {"opencode"}):
            rows = web.project_branches(P)
            self.assertEqual({r["branch"] for r in rows}, {"a", "b", "c", "r", "solo", jobs.NO_BRANCH})
            for r in rows:
                ov = web.project_overview(P, branch=r["branch"])
                self.assertEqual([r["tasks"], r["wall_seconds"], r["agent_seconds"], r["billed_usd"], r["plan_usd"]],
                                 [ov["tasks"], ov["usage"]["wall_seconds"],
                                  *(ov["usage"]["totals"][k] for k in ("agent_seconds", "billed_usd", "plan_usd"))],
                                 r["branch"])
            H = web.make_ui_handler(8765)
            code, _, body = self._http_get(H, f"/api/branches?project={P}")
            self.assertEqual((code, json.loads(body)), (200, {"project": P, "branches": rows}))
            self.assertEqual([self._http_get(H, f"/api/branches?project={p}")[0] for p in ("nope", "../x", "")],
                             [404, 404, 404])
        by = {r["branch"]: r for r in rows}
        self.assertEqual(rows, sorted(rows, key=lambda r: (r["last"] or "", r["branch"]), reverse=True))
        self.assertEqual((rows[0]["branch"], by["c"]["last"]), ("c", later))  # from its runs
        self.assertEqual((by["c"]["tasks"]["total"], by["c"]["billed_usd"], by["solo"]["tasks"]["total"],
                          by["solo"]["billed_usd"]), (1, 0.25, 0, 0))  # untasked jobs count nowhere, as in the overview
        self.assertEqual({b: (r["state"], r["ahead"], r["signing"]) for b, r in by.items()},
                         {"a": ("unknown", None, None), "b": ("unknown", None, None), "c": ("unknown", None, None),
                          "solo": ("unknown", None, None), jobs.NO_BRANCH: ("unknown", None, None),
                          "r": ("rejected", None, None)})  # the repository has no .git: unknown, rejected without git

    def test_usage_stats_orchestrator_block_and_ui_agree_on_one_task(self):
        from unittest import mock
        P, repo = "pu", TMP / "pu-repo"
        repo.mkdir()
        projects.save_project({**projects.PROJECT_DEFAULTS, "name": P, "repo": str(repo), "tags": ["client"]})

        def printed(fn, **a):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                fn(argparse.Namespace(**a))
            return out.getvalue()
        with mock.patch.object(usage, "METERED", {"opencode"}), \
                mock.patch.object(usage, "OPENCODE", {"default_provider": "github-copilot"}):
            tf = self._per_model_task(P)
            cli_usage = json.loads(printed(cli.cmd_usage, target=tf.name, project=P, json=True))
            cli_stats = printed(cli.cmd_stats, project=P, days=None, json=False)
            block = usage.usage_text(usage.summarize(usage.task_jobs(P, root="o")))  # what reap() appends
            H = web.make_ui_handler(8765)
            got = {u: self._http_get(H, u) for u in (f"/api/task?project={P}&name={tf.name}", f"/api/stats?project={P}",
                                                     "/api/jobs")}
        self.assertEqual([c for c, _, _ in got.values()], [200, 200, 200])  # old records render too
        self.assertIn(("pu", ["client"], False),  # the tags the UI filters on
                      [(p["name"], p["tags"], p["work"]) for p in json.loads(got["/api/jobs"][2])["projects"]])
        ui_task, ui_stats = (json.loads(got[u][2]) for u in list(got)[:2])
        pick = lambda ms: [(m["label"], m["runs"], m["seconds"], m["tokens"], m["cost_usd"], m["billed_usd"],
                            m["plan_usd"], sorted(m["ids"])) for m in ms]
        self.assertEqual(len(cli_usage["by_model"]), 8)
        self.assertEqual(pick(ui_task["usage"]["by_model"]), pick(cli_usage["by_model"]))
        self.assertEqual(pick(ui_stats["models"]), pick(cli_usage["by_model"]))
        self.assertEqual(ui_task["usage"]["totals"], cli_usage["totals"])
        table = "\n".join(usage.model_table(cli_usage["by_model"]))
        for name, text in (("orchestrator block", block), ("ui resources", ui_task["usage_md"]), ("agent stats", cli_stats)):
            self.assertIn(table, text, name)
        self.assertNotIn("## Per model", ui_stats["md"])  # the UI draws it as its own collapsible table
        # the browser renders those rows with the digits of the CLI table: time, tokens and costs
        cells = lambda m: [fmt(m[k]) if m[k] else "—" for k, fmt in (("billed_usd", usage.fmt_usd),
                                                                    ("plan_usd", lambda x: usage.fmt_usd(x, True)))]
        rows = [[usage.fmt_secs(m["seconds"]), usage.fmt_tokens(m["tokens"]), *cells(m)] for m in cli_usage["by_model"]]
        self.assertEqual([r.split(" | ")[4:8] for r in table.split("\n")[2:]], [[*r[:3], r[3] + " |"] for r in rows])
        self.assertEqual(self._ui_render(
            "out=d.rows.map(m=>[cliSecs(m.seconds),cliTok(m.tokens),m.billed_usd?usd(m.billed_usd):'—',"
            "m.plan_usd?'≈'+usd(m.plan_usd):'—'])", rows=ui_task["usage"]["by_model"]), rows)

    def test_b2_read_paths_skip_unusable_job_records(self):
        project = "malformed"
        tasks = config.LOGS / project / "tasks"
        tasks.mkdir(parents=True)
        (tasks / "t.md").write_text("# Task\n")
        valid = "20261222-100000-reviewer-0000"
        self._job_dir(project, valid, {"id": valid, "project": project, "role": "reviewer", "harness": "codex",
                                        "model": "m", "started": "2026-12-22T10:00:00", "finished": "2026-12-22T10:01:00",
                                        "inputs": [str(tasks / "t.md")], "checkout_branch": "main"}, "done")
        handler = web.make_ui_handler(8765)
        for i, body in enumerate(("", "{}", "null", "[]"), start=1):
            jid = f"20261222-100000-orchestrator-{i:04}"  # task_pipeline reads orchestrator records too
            d = self._job_dir(project, jid, {}, "done")
            (d / "job.json").write_text(body)
            self.assertEqual(self._http_get(handler, f"/api/job?project={project}&id={jid}")[0], 404)
        code, _, body = self._http_get(handler, "/api/jobs")
        self.assertEqual((code, [t["file"] for t in json.loads(body)["tasks"] if t["project"] == project]), (200, ["t.md"]))
        self.assertEqual([j["id"] for j in web.all_jobs() if j["project"] == project], [valid])
        self.assertEqual(web.job_detail(project, valid)["ran_on"], "main")
        for url in (f"/api/overview?project={project}&branch=main", f"/api/task?project={project}&name=t.md&branch=main"):
            code, _, body = self._http_get(handler, url)
            self.assertEqual((code, json.loads(body)["usage"]["runs"]), (200, 1))
        child = "20261222-100001-implementer-0000"  # job detail lists children past the broken siblings
        self._job_dir(project, child, {"id": child, "project": project, "role": "implementer", "parent": valid})
        self.assertEqual(web.job_detail(project, valid)["children"], [child])

    def _ui_render(self, expr, prelude="", **data):
        """Evaluate expr (setting `out`) with the UI's number formatters and branch projection under node, on data
        `d`; skips without node."""
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        ui = (Path(__file__).resolve().parents[1] / "bin" / "ui.html").read_text()
        names = ("dur|usd|cliSecs|cliTok|tagMatch|turnViews|stepsOf|bLabel|onB|neutral|branchView|tasksOf|topsOf|bTasks|"
                 "branchList|bState|bMeta")
        js = "\n".join([*re.findall(rf"^function (?:{names})\([^\n]*(?:\n [^\n]*)*", ui, re.M),
                        *re.findall(r"^const NOB=.*$", ui, re.M)])
        p = subprocess.run(["node", "-e", "const d=JSON.parse(require('fs').readFileSync(0,'utf8'));" + prelude + js + "\nlet out;"
                            + expr + ";process.stdout.write(JSON.stringify(out))"],
                           input=json.dumps(data), capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_the_ui_shows_a_branch_only_the_jobs_on_it(self):
        """Branch A selected: whole jobs on A, each with all its turns as without a filter (its fallback or reply
        may have run while another branch was checked out); an orchestrator on another branch is a neutral node."""
        T = "2026-12-22T10:00:00"
        job = lambda i, role, parent, on, **k: {"id": i, "project": "p", "role": role, "parent": parent, "created": T,
                                               "ran_on": on, "turns": [], "status": "done", "harness": "agy", "model": "m2",
                                               "first": "its summary", "status_line": "STATUS: done", "cost": "9.0000",
                                               "seconds": 99, **k}
        turns = [{"n": 1, "status": "failed", "first": "turn 1", "start": T}, {"n": 2, "status": "done", "first": "turn 2", "start": T}]
        jobs = [job("o", "orchestrator", None, "A", task_file="t.md", task_files=["t.md"]),
                job("i", "implementer", "o", "A", turn=2, turns=turns),
                job("x", "reviewer", "o", "B"),
                job("o2", "orchestrator", None, "B", task_file="u.md", task_files=["u.md"]),
                job("r2", "reviewer", "o2", "A", status="running"),
                job("q", "explorer", None, "(unknown)"),
                job("n", "explorer", None, "(no branch)"),
                job("never", "explorer", None, None, status="queued"),
                job("queued", "reviewer", None, "Q", status="queued", harness="auto", model="reviewer.main")]
        got = self._ui_render(
            "const A=branchView(d.jobs,'A'),pick=j=>[j.id,j.model,j.status,j.cost,j.first,j.status_line];"
            "out={ids:A.map(j=>j.id),i:pick(A.find(j=>j.id==='i')),"
            "steps:stepsOf(A,'o').map(s=>s.jobs.map(j=>[j.id,j.model,j.status,j._t,j.first])),"
            "neutral:pick(A.find(j=>j.id==='o2')),r2:stepsOf(A,'o2').map(s=>s.jobs.map(j=>j.id)),"
            "unk:[branchView(d.jobs,'(unknown)').map(j=>j.id),branchView(d.jobs,NOB).map(j=>j.id)],"
            "never:['A','B','(unknown)',NOB].map(b=>branchView(d.jobs,b).some(j=>j.id==='never')),"
            "list:branchList(d.jobs).map(b=>[bLabel(b.branch),b.tasks]),tasks:[...bTasks(d.jobs,'A')]}",
            jobs=jobs)
        self.assertEqual(got["ids"], ["o", "i", "o2", "r2"])  # x ran on B
        self.assertEqual(got["i"], ["i", "m2", "done", "9.0000", "its summary", "STATUS: done"])  # the whole job
        self.assertEqual(got["steps"], [[["i", "m2", "failed", 1, "turn 1"], ["i", "m2", "done", 2, "turn 2"]]])
        self.assertEqual(got["neutral"], ["o2", "", "other branch", None, "", ""])
        self.assertEqual(got["r2"], [["r2"]])
        self.assertEqual(got["unk"], [["q"], ["n"]])  # a branch named "(unknown)" and no record: two buckets
        self.assertEqual(got["never"], [False] * 4)  # never started: under no branch
        self.assertEqual(got["list"], [["(unknown)", 0], ["A", 2], ["B", 2], ["Q", 0], ["unknown", 0]])
        self.assertEqual(got["tasks"], ["t.md", "u.md"])

    def test_shown_cost_counts_each_recorded_run_once(self):
        def shown(status, cost_file, runs=None, turn=1):
            (self.d / "status").write_text(status); (self.d / "cost").write_text(cost_file)
            job = {"id": "j", "role": "reporter", "turn": turn, **({"runs": runs} if runs is not None else {})}
            s = jobs.job_summary(self.d, job)
            return s["cost"], [t["cost"] for t in s["turns"]], s["turns"]
        run = lambda turn, usd: {"turn": turn, "harness": "claude-code", "cost_usd": usd}
        self.assertEqual(shown("running", "0.4600")[0], None)  # a report build: the file was collected twice
        self.assertEqual(shown("done", "0.4600", [run(1, 0.23)])[0], "0.2300")
        self.assertEqual(shown("running", "0.9000", [run(1, 0.1)], turn=2)[:2], ("0.1000", ["0.1000", None]))
        cost, per_turn, modern = shown("done", "0.6000", [run(1, 0.1), run(2, 0.2)], turn=2)
        self.assertEqual((cost, per_turn), ("0.3000", ["0.1000", "0.2000"]))
        cost, per_turn, legacy = shown("done", "0.5", [], turn=2)  # before runs kept their cost: the file, once
        self.assertEqual((cost, per_turn), ("0.5000", [None, "0.5000"]))
        for turns, want in ((modern, 0.3), (legacy, 0.5)):  # a step's sum in the UI (groupRow) over the turn rows
            got = self._ui_render("out=turnViews({id:'j',cost:'9.0000',turns:d.turns}).reduce((a,x)=>a+(+x.cost||0),0)",
                                  turns=turns)
            self.assertAlmostEqual(got, want)

    def test_the_ui_branch_and_period_survive_a_reload(self):
        ui = (Path(__file__).resolve().parents[1] / "bin" / "ui.html").read_text()
        restore = "\n".join(re.findall(r"^(?:const F=Object\.assign\(.*|if\(!(?:Array\.isArray\(F\.tags\)|F\.branch).*"
                                        r"|const OVF=Object\.assign\(.*?;)$", ui, re.M))
        self.assertEqual(restore.count("\n"), 3, restore)
        stub = "const localStorage={getItem:k=>d[k]||null};"
        got = self._ui_render("out=[F.branch,OVF.days]", prelude=stub + restore + "\n",
                              **{"agenthub.filters": json.dumps({"branch": {"p": "(unknown)", "q": "(no branch)"}}),
                                 "agenthub.overviewf": json.dumps({"days": "7"})})
        self.assertEqual(got, [{"p": "(unknown)", "q": "(no branch)"}, "7"])
        bad = self._ui_render("out=F.branch", prelude=stub + restore + "\n",
                              **{"agenthub.filters": json.dumps({"branch": ["x"]})})
        self.assertEqual(bad, {})

    def test_the_ui_branch_row_shows_state_and_overview_numbers(self):
        rows = [{"state": "open", "ahead": 2, "signing": "mixed"}, {"state": "open", "ahead": 0, "signing": None},
                {"state": "open", "ahead": None, "signing": None}, {"state": "gone"}, {"state": "rejected"},
                {"state": "unknown"}]
        full = {"tasks": {"total": 3, "done": 1, "rejected": 1, "open": 1}, "last": "2026-12-22T10:05:09",
                "wall_seconds": 3661, "agent_seconds": 90, "billed_usd": 0.5, "plan_usd": 1.25}
        empty = {"tasks": {"total": 0, "done": 0, "rejected": 0, "open": 0}, "last": None, "wall_seconds": 0,
                 "agent_seconds": 0, "billed_usd": 0, "plan_usd": 0}
        got = self._ui_render("out=[d.rows.map(bState),bMeta(d.full),bMeta(d.empty)]", rows=rows, full=full, empty=empty)
        self.assertEqual(got, [["open · ahead 2 · mixed", "open · ahead 0", "open · ahead ?", "gone", "rejected", "unknown"],
                               "3 tasks (1 done, 1 rejected, 1 open) · 2026-12-22 10:05 · wall 61m01s · agent 1m30s · "
                               "$0.5000 billed · ≈$1.2500 plan-covered",
                               "0 tasks · — · wall 0s · agent 0s · $0.0000 billed"])

    # the whole UI script under node: a stub DOM, fetch answered by hand (pending: url -> answer(body, ok=true)) and a
    # localStorage that records writes in `store`, seeded from `SEED` when the test defines it
    _UI_STUB = """
const assert=require('node:assert/strict');
class Element {
 constructor(){this.children=[];this.dataset={};this.classList={toggle(){}};this.options=[{outerHTML:''}]}
 append(...nodes){this.children.push(...nodes)}
 querySelectorAll(){return []}
 setAttribute(k,v){(this.attrs??={})[k]=String(v)}
 get lastChild(){return this.children.at(-1)}
 set textContent(t){this.text=t;this.children=[]}
 get textContent(){return [this.text,...this.children].map(x=>x?.textContent??x??'').join(' ')}
}
const elements={};
const document={querySelector:s=>elements[s]??=new Element(),createElement:()=>new Element(),
 createElementNS:()=>new Element(),createTextNode:s=>s,addEventListener(){}};
const getComputedStyle=()=>({getPropertyValue(){return ''}});
const store=typeof SEED==='object'&&SEED?{...SEED}:{};
const localStorage={getItem:k=>Object.hasOwn(store,k)?store[k]:null,setItem(k,v){store[k]=String(v)}};
const window={scrollTo(){}};
class Option extends Element {constructor(label,value){super();this.textContent=label;this.value=value}}
const setInterval=()=>{};
const pending=new Map();
const fetch=url=>new Promise(resolve=>pending.set(url,(body,ok=true)=>resolve({ok,json:async()=>body})));
const sources=[];
class EventSource {constructor(url){this.url=url;sources.push(this)} addEventListener(){} close(){this.closed=true}}
"""

    def test_rendered_branch_counts_and_detail_responses_follow_the_selection(self):
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        ui = (Path(__file__).resolve().parents[1] / "bin" / "ui.html").read_text()
        script = ui.split("<script>", 1)[1].split("</script>", 1)[0]
        stub = self._UI_STUB
        assertions = r"""
(async()=>{
 const job=(id,parent,branch)=>({id,parent,project:'p',role:'reviewer',harness:'codex',model:'m',ran_on:branch,
  task_file:parent?null:'t.md',task_files:parent?[]:['t.md'],status:'done',first:'',task:'',job:{}});
 const a=job('a',null,'A'),b=job('b','a','B');
 data={projects:[{name:'p'}],jobs:[a,b],tasks:[{file:'t.md',title:'task',project:'p',status:'done'}]};
 F.branch.p='A';F.q='task';render();assert.match($('#list').textContent,/1 jobs/);
 F.q='reviewer';COLL.add('j:a');render();assert.doesNotMatch($('#list').textContent,/\+1 jobs/);
 F.q='';
 const task=branch=>({branch,file:'t.md',path:'t.md',project:'p',text:branch,findings:[]});
 const answer=(url,body)=>{assert(pending.has(url),url);pending.get(url)(body);pending.delete(url)};
 taskView='brief';sel={project:'p',task:'t.md'};
 const oldTask=loadDetail();F.branch.p='B';const newTask=loadDetail(true);
 answer('/api/task?project=p&name=t.md&branch=B',task('B'));await newTask;
 answer('/api/task?project=p&name=t.md&branch=A',task('A'));await oldTask;
 assert.match($('#detail').textContent,/only branch B/);
 sel={project:'p',overview:true};const oldPeriod=loadDetail(true);
 OVF.days='7';const week=loadDetail(true);
 const overview=total=>({tasks:{total,done:0,rejected:0,open:0},usage:{}});
 answer('/api/overview?project=p&days=7&branch=B',overview(7));await week;
 answer('/api/overview?project=p&days=&branch=B',overview(30));await oldPeriod;
 assert.match($('#detail').textContent,/7 tasks/);
 sel={project:'p',id:'a'};const shown=loadDetail();answer('/api/job?project=p&id=a',a);await shown;
 openOverview('p');const tick=loadDetail();  // reopened within 30 s: the tick supersedes the forced request, so it fetches
 answer('/api/overview?project=p&days=7&branch=B',overview(8));await tick;
 assert.match($('#detail').textContent,/8 tasks/);
 sel=null;const stats=loadStats();openOverview('p');const reopened=loadDetail();
 answer('/api/overview?project=p&days=7&branch=B',overview(9));await reopened;
 answer('/api/stats?project=&days=',{md:'stale stats'});await stats;
 assert.match($('#detail').textContent,/9 tasks/);assert.doesNotMatch($('#detail').textContent,/Stats/);
 sel={project:'p',id:'a'};const oldJob=loadDetail();
 sel={project:'p',id:'b'};const newJob=loadDetail();
 answer('/api/job?project=p&id=b',b);await newJob;
 answer('/api/job?project=p&id=a',a);await oldJob;
 assert.match($('#detail').textContent,/reviewer · b/);
 // a job on the branch shows whole, as without a filter: every turn, every tab, its live stream
 const two={...a,turn:2,result:'its result',prompt:'its prompt',
  history:[{name:'turn-1-result.md',text:'first turn'},{name:'turn-2-request.md',text:'the reply'}]};
 F.branch.p='A';$('#raw').checked=true;tab='history';sel={project:'p',id:'a'};const det=loadDetail(true);
 answer('/api/job?project=p&id=a',two);await det;
 const text=$('#detail').textContent;assert.match(text,/first turn/);assert.match(text,/the reply/);
 for(const t of ['Live','Result','Turns','Prompt','Run log'])assert(text.includes(t),t);
 tab='live';const live=loadDetail(true);answer('/api/job?project=p&id=a',two);await live;
 await loadDetail();assert.equal(sources.length,1);assert(!sources[0].closed);
 const picker=branchSel('p',data.jobs).lastChild;picker.value='B';picker.onchange();
 assert(sources[0].closed);const hidden=loadDetail();answer('/api/job?project=p&id=a',two);await hidden;
 assert.match($('#detail').textContent,/did not run on B/);
 assert.doesNotMatch($('#detail').textContent,/first turn|its result|Run log/);assert.equal(sources.length,1);
 F.branch.p='A';tab='result';sel={project:'p',id:'never'};
 const never=loadDetail(true);answer('/api/job?project=p&id=never',{...job('never',null,null),result:'held before start'});await never;
 assert.match($('#detail').textContent,/did not run on A/);assert.doesNotMatch($('#detail').textContent,/held before start/);
 const root={...job('root',null,'B'),role:'orchestrator'},middle={...job('middle','root','B'),model:'other-model'};
 const child={...job('child','middle','A'),model:'nested'};
 data.jobs=[root,middle,child,job('direct','root','A')];
 taskView='graph';sel={project:'p',task:'t.md'};const graph=loadDetail(true);
 answer('/api/task?project=p&name=t.md&branch=A',task('A'));await graph;
 assert.match($('#detail').textContent,/other branch/);
 assert.match($('#detail').textContent,/codex\/m/);
 assert.match($('#detail').textContent,/codex\/nested/);
 assert.doesNotMatch($('#detail').textContent,/other-model|×2/);
 const solo={...job('solo','outside','A'),created:new Date().toISOString(),task_file:'t.md',task_files:['t.md','shared.md','missing.md'],
  model:'sole-member'};
 data.jobs=[{...job('outside',null,'A'),task_file:null,task_files:[]},solo];
 data.tasks.push({file:'shared.md',title:'shared',project:'p',status:'done',mtime:0});
 render();assert.match($('#list').textContent,/A · 2 tasks/);
 const other=$('#list').children.find(x=>x.textContent.includes('Other jobs'));
 assert(other);assert.doesNotMatch(other.textContent,/sole-member/);
 $('#hideold').checked=true;render();assert.match($('#list').textContent,/shared/);
 sel={project:'p',task:'shared.md'};const shared=loadDetail(true);
 answer('/api/task?project=p&name=shared.md&branch=A',{...task('A'),file:'shared.md'});await shared;
 assert.match($('#detail').textContent,/codex\/sole-member/);
})().catch(e=>{process.stderr.write(String(e.stack));process.exitCode=1});
"""
        result = subprocess.run(["node", "-e", stub + script + assertions], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_ui_shows_a_pipeline_line_with_an_unknown_block(self):
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        ui = (Path(__file__).resolve().parents[1] / "bin" / "ui.html").read_text()
        script = ui.split("<script>", 1)[1].split("</script>", 1)[0]
        assertions = r"""
(async()=>{
 const raw='explore:1 > foo:2',how="unknown block 'foo'";
 const o={id:'o',parent:null,project:'p',role:'orchestrator',harness:'codex',model:'m',ran_on:'A',task_file:'t.md',
  task_files:['t.md'],status:'running',first:'',task:'',job:{}};
 data={projects:[{name:'p'}],jobs:[o],tasks:[{file:'t.md',title:'task',project:'p',status:'in-progress',pipeline:null,
  preset:null,how,raw,changed:false}]};
 render();
 const find=(n,f)=>f(n)?n:(n.children||[]).filter(c=>c&&typeof c==='object').map(c=>find(c,f)).find(Boolean);
 const tag=find($('#list'),n=>n.text==='unknown block');assert(tag,'tag');assert(tag.title.includes(raw),tag.title);
 tab='graph';sel={project:'p',id:'o'};const det=loadDetail(true);
 pending.get('/api/job?project=p&id=o')(o);await det;
 assert($('#detail').textContent.includes(raw+' — '+how),$('#detail').textContent);
})().catch(e=>{process.stderr.write(String(e.stack));process.exitCode=1});
"""
        result = subprocess.run(["node", "-e", self._UI_STUB + script + assertions], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_an_early_detail_event_keeps_the_restored_overview_until_the_job_list_loads(self):
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        ui = (Path(__file__).resolve().parents[1] / "bin" / "ui.html").read_text()
        script = ui.split("<script>", 1)[1].split("</script>", 1)[0]
        assertions = r"""
(async()=>{
 const overviews=()=>[...pending.keys()].filter(u=>u.startsWith('/api/overview'));
 let finished=false;process.on('exit',()=>{if(!finished)process.exitCode=1});  // a never-answered fetch hangs
 sel={project:'p',overview:true};$('#detail').textContent='restored';
 loadDetail();await new Promise(r=>setTimeout(r,0));  // a visibility or tick event before /api/jobs answered
 assert.deepEqual(overviews(),[]);assert.equal($('#detail').textContent,'restored');
 data={projects:[{name:'p'}],jobs:[],tasks:[]};const ld=loadDetail(true);
 assert.equal(overviews().length,1);pending.get(overviews()[0])({tasks:{total:3,done:0,rejected:0,open:3},usage:{}});
 await ld;assert.match($('#detail').textContent,/3 tasks/);finished=true;
})().catch(e=>{process.stderr.write(String(e.stack));process.exitCode=1});
"""
        result = subprocess.run(["node", "-e", self._UI_STUB + script + assertions], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_canvas_tab_shows_a_report_in_a_sandboxed_frame_and_keeps_the_version(self):
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        ui = (Path(__file__).resolve().parents[1] / "bin" / "ui.html").read_text()
        script = ui.split("<script>", 1)[1].split("</script>", 1)[0]
        steps = r"""
(async()=>{
 const settle=async()=>{for(let i=0;i<6;i++)await new Promise(r=>setTimeout(r,0))};
 const answer=async(url,body)=>{await settle();assert(pending.has(url),url+' not requested: '+[...pending.keys()]);
  pending.get(url)(body);pending.delete(url);await settle()};
 const tFind=(e,f)=>f(e)?e:(e.children||[]).filter(c=>c&&typeof c==='object').map(c=>tFind(c,f)).find(Boolean)||null;
 const frame=()=>tFind($('#detail'),e=>e.className==='canvas');
 const link=()=>tFind($('#detail'),e=>e.text==='Open in new window');
 const V=(n,head)=>({id:'20261224-10000'+n+'-reporter-000'+n,branch:'A',head:head.repeat(40),built:'2026-12-24T10:00:0'+n});
 const OV={tasks:{total:0,done:0,rejected:0,open:0},usage:{}};
 data={projects:[{name:'p'}],jobs:[],tasks:[]};F.branch.p='A';sel={project:'p',overview:true};
 loadDetail(true);await answer('/api/overview?project=p&days=&branch=A',OV);
 tFind($('#detail'),e=>e.text==='Canvas').onclick();
 assert.equal(JSON.parse(store['agenthub.overviewf']).view,'canvas');
 await answer('/api/reports?project=p&branch=A',{renderer:true,versions:[V(1,'a')]});
 const f=frame();
 assert.deepEqual(Object.entries(f.attrs),[['sandbox','allow-scripts'],['referrerpolicy','no-referrer'],['allow','fullscreen'],
  ['src','/canvas/p/20261224-100001-reporter-0001/en/index.html']]);  // sandbox first, src last
 assert.deepEqual(Object.entries(link().attrs),[['target','_blank'],['rel','noopener noreferrer'],['href',f.attrs.src]]);
 assert.match($('#detail').textContent,/report of aaaaaaaaaaaa · built 2026-12-24T10:00:01 · 1 of 1/);
 await loadDetail();assert(![...pending.keys()].some(u=>u.startsWith('/api/reports')));  // within 30 s: no refetch
 const l1=link();CV.at=0;loadDetail();await answer('/api/reports?project=p&branch=A',{renderer:true,versions:[V(2,'b'),V(1,'a')]});
 assert.equal(frame(),f);assert.match(f.attrs.src,/reporter-0001/);  // the version being read stays
 assert.equal(link(),l1);assert.equal(l1.attrs.href,f.attrs.src);  // and so does its link
 const newest=tFind($('#detail'),e=>e.text==='open newest');assert(newest);assert.match($('#detail').textContent,/newer: bbbbbbbbbbbb/);
 newest.onclick();await answer('/api/reports?project=p&branch=A',{renderer:true,versions:[V(2,'b'),V(1,'a')]});
 assert.notEqual(frame(),f);assert.match(frame().attrs.src,/reporter-0002\/en\//);assert.equal(link().attrs.href,frame().attrs.src);
 const ls=tFind($('#detail'),e=>e.value==='en'&&e.onchange);ls.value='uk';ls.onchange();
 assert.match(frame().attrs.src,/reporter-0002\/uk\/index.html$/);assert.equal(store['agenthub.canvaslang'],'uk');
 assert.equal(link().attrs.href,frame().attrs.src);assert.equal(link().attrs.rel,'noopener noreferrer');
 F.branch.p='B';loadDetail(true);await answer('/api/reports?project=p&branch=B',{renderer:true,versions:[]});
 assert.match($('#detail').textContent,/agent report B/);assert.equal(frame(),null);assert.equal(link(),null);
 loadDetail(true);await answer('/api/reports?project=p&branch=B',{renderer:false,versions:[]});
 assert.match($('#detail').textContent,/run bin\/install.sh/);
 tFind($('#detail'),e=>e.text==='Overview').onclick();await answer('/api/overview?project=p&days=&branch=B',OV);
 assert.equal(JSON.parse(store['agenthub.overviewf']).view,'overview');assert.match($('#detail').textContent,/0 tasks/);
})().catch(e=>{process.stderr.write(String(e.stack));process.exitCode=1});
"""
        result = subprocess.run(["node", "-e", self._UI_STUB + script + steps], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_branches_view_survives_reload_per_project(self):
        """Each page load is a fresh node process on the storage the previous one left: the view, each project's
        branch and the branch overview opened last come back; a broken stored value falls back to the Tasks view."""
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        ui = (Path(__file__).resolve().parents[1] / "bin" / "ui.html").read_text()
        script = ui.split("<script>", 1)[1].split("</script>", 1)[0]
        helpers = r"""
const tick=()=>new Promise(r=>setTimeout(r,0));
const answer=(url,body,ok)=>{assert(pending.has(url),url+' not requested: '+[...pending.keys()]);pending.get(url)(body,ok);pending.delete(url)};
const tJob=(id,project)=>({id,project,parent:null,role:'reviewer',harness:'codex',model:'m',ran_on:'A',task_file:'t.md',
 task_files:['t.md'],status:'done',first:'',task:'',job:{},created:'2026-12-22T10:00:00'});
const LIST={projects:[{name:'p'},{name:'q'}],jobs:[tJob('a','p'),tJob('b','q')],
 tasks:['p','q'].map(project=>({file:'t.md',title:'task of '+project,project,status:'done',mtime:0}))};
const tRow=(branch,state,ahead,signing)=>({branch,state,ahead,signing,last:'2026-12-22T10:00:00',
 tasks:{total:1,done:1,rejected:0,open:0},wall_seconds:60,agent_seconds:30,billed_usd:0.5,plan_usd:0});
const P_ROWS={project:'p',branches:[tRow('A','open',2,'mixed'),tRow('B','gone',null,null)]};
const Q_ROWS={project:'q',branches:[tRow('A','open',0,null)]};
const OV={tasks:{total:1,done:1,rejected:0,open:0},usage:{}};
const bRows=b=>$('#list').children.filter(x=>(x.className||'').startsWith('task')&&x.textContent.includes('⎇ '+b));
const tFind=(e,f)=>f(e)?e:(e.children||[]).filter(c=>c&&typeof c==='object').map(c=>tFind(c,f)).find(Boolean)||null;
const overviews=()=>[...pending.keys()].filter(u=>u.startsWith('/api/overview'));
"""

        def page(seed, steps):
            p = subprocess.run(["node", "-e", f"const SEED={json.dumps(seed)};" + self._UI_STUB + script + helpers
                                + "(async()=>{" + steps + "\nprocess.stdout.write(JSON.stringify(store))})()"
                                + ".catch(e=>{process.stderr.write(String(e.stack));process.exitCode=1});"],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(p.returncode, 0, p.stderr)
            return json.loads(p.stdout)
        # 1. fresh: switch to Branches, pick p's branch A: its tree under the row, its overview with the Canvas tab
        first = page({}, r"""
 F.branch={};$('#hideold').checked=false;
 answer('/api/jobs',LIST);await tick();assert.equal(F.view,'tasks');
 $('#vbranches').onclick();assert.equal(F.view,'branches');
 answer('/api/branches?project=p',P_ROWS);answer('/api/branches?project=q',Q_ROWS);await tick();
 let L=$('#list').textContent;
 for(const s of ['open · ahead 2 · mixed','gone','open · ahead 0','1 task (1 done, 0 rejected, 0 open)'])assert(L.includes(s),s);
 assert.doesNotMatch(L,/task of/);
 F.q='no such task';render();assert.equal(bRows('A').length,2);F.q='';  // search, status and role filter tasks only
 bRows('A')[0].onclick();assert.equal(F.branch.p,'A');assert.equal(F.bproj,'p');
 L=$('#list').textContent;assert.match(L,/task of p/);assert.doesNotMatch(L,/task of q/);assert.match(bRows('A')[0].className,/sel/);
 assert.deepEqual(overviews(),['/api/overview?project=p&days=&branch=A']);answer(overviews()[0],OV);await tick();
 const cv=tFind($('#detail'),e=>e.text==='Canvas');assert(cv&&!cv.disabled,'Canvas tab');""")
        self.assertEqual({k: v for k, v in json.loads(first["agenthub.filters"]).items() if k in ("view", "branch", "bproj")},
                         {"view": "branches", "branch": {"p": "A"}, "bproj": "p"})
        # 2. reload: the view, row A selected and p's overview on A again; 3. q's overview picker takes its own A
        second = page(first, r"""
 assert.equal(F.view,'branches');assert.deepEqual(sel,{project:'p',overview:true});
 answer('/api/jobs',LIST);await tick();assert.deepEqual(overviews(),['/api/overview?project=p&days=&branch=A']);
 answer('/api/branches?project=p',P_ROWS);answer('/api/branches?project=q',Q_ROWS);await tick();
 assert.match(bRows('A')[0].className,/sel/);assert.doesNotMatch(bRows('A')[1].className,/sel/);
 answer(overviews()[0],OV);await tick();
 openOverview('q');assert.equal(F.bproj,undefined);  // q has no branch: a reload would not reopen p's overview
 answer('/api/overview?project=q&days=',OV);await tick();
 const pick=tFind($('#detail'),e=>e.title==='tasks and jobs that ran on a branch, as the server recorded it');
 pick.value='A';pick.onchange();assert.equal(F.bproj,'q');assert.deepEqual(F.branch,{p:'A',q:'A'});
 answer('/api/overview?project=q&days=&branch=A',OV);await tick();""")
        # 3. reload: q's overview, p keeps A; 4. a click on q's selected row clears q's branch
        third = page(second, r"""
 assert.deepEqual(sel,{project:'q',overview:true});assert.equal(F.branch.p,'A');
 answer('/api/jobs',LIST);await tick();assert.deepEqual(overviews(),['/api/overview?project=q&days=&branch=A']);
 answer('/api/branches?project=q',Q_ROWS);await tick();assert.match($('#list').textContent,/loading branches…/);
 const qa=bRows('A');assert.equal(qa.length,1);assert.match(qa[0].className,/sel/);qa[0].onclick();
 assert.deepEqual(F.branch,{p:'A'});assert.equal(F.bproj,undefined);""")
        # 4. reload: nothing reopens; failed fetches say so and keep the last rows
        page(third, r"""
 assert.equal(sel,null);assert.equal(F.view,'branches');
 answer('/api/jobs',LIST);await tick();assert.deepEqual(overviews(),[]);
 answer('/api/branches?project=p',null,false);answer('/api/branches?project=q',Q_ROWS);await tick();
 assert.match($('#list').textContent,/branches unavailable — retrying/);
 BR.get('q').at=0;render();answer('/api/branches?project=q',null,false);await tick();
 assert.match($('#list').textContent,/branch list may be stale: last refresh failed/);assert.equal(bRows('A').length,1);""")
        # 5. broken stored values: the Tasks view, nothing selected, no exception
        page({"agenthub.filters": json.dumps({"view": "x", "branch": {"p": 5}, "bproj": {}})}, r"""
 assert.equal(F.view,'tasks');assert.equal(sel,null);
 answer('/api/jobs',LIST);await tick();assert.deepEqual(overviews(),[]);""")
        # Branch rows stay all-time, even for a project known only from old jobs.
        page({}, r"""
 LIST.projects[0].tags=['personal'];LIST.jobs.push({...tJob('c','archive'),created:'2000-01-01T00:00:00Z'});
 $('#hideold').checked=true;
 answer('/api/jobs',LIST);await tick();
 $('#fproj').onchange({target:{value:'archive'}});$('#vbranches').onclick();
 const url='/api/branches?project=archive';assert.deepEqual([...pending.keys()].filter(u=>u.startsWith('/api/branches')), [url]);
 answer(url,{project:'archive',branches:[tRow('old','unknown',null,null)]});await tick();
 assert.equal(bRows('old').length,1);
 F.tags=['personal'];
 $('#fproj').onchange({target:{value:''}});
 assert.equal(bRows('old').length,0);assert(!pending.has('/api/branches?project=q'));
 answer('/api/branches?project=p',P_ROWS);await tick();
 assert.equal(bRows('A').length,1);""")

    def test_the_ui_tag_filter_keeps_projects_with_any_chosen_tag(self):
        self.assertEqual(self._ui_render("out=[tagMatch({tags:['x']},[]),tagMatch({tags:['a']},['b','a']),"
                                         "tagMatch(undefined,['a']),tagMatch({tags:['c']},['a']),tagMatch({},['a'])]"),
                         [True, True, False, False, False])  # unregistered projects have no tags

    def test_the_ui_prints_usage_numbers_as_the_cli_does(self):
        n = [0, 7, 999, 1000, 1499, 1500, 2500, 3500, 999499, 999500, 999999, 1000000, 1234567, 1235000, 9995000, 123456789]
        n += [1124999, 1125000, 1125001, 1375000, 1625000, 1875000]
        s = [0, 59, 60, 61, 3599, 3661, 86399, 90061]
        c = [0.0001, 0.006, 0.012, 0.125, 0.9, 1.02, 12.3456, 0.1 + 0.2]
        got = self._ui_render("out=[d.n.map(cliTok),d.s.map(cliSecs),d.c.map(usd)]", n=n, s=s, c=c)
        self.assertEqual(got, [[usage.fmt_tokens(x) for x in n], [usage.fmt_secs(x) for x in s], [usage.fmt_usd(x) for x in c]])
        self.assertEqual((got[0][12], got[1][5]), ("1.23M", "61m01s"))  # not 1.2M and 1h01m
        ui = (Path(__file__).resolve().parents[1] / "bin" / "ui.html").read_text()
        views = ui[ui.index("function usageStrip("):ui.index("async function loadTask(")]  # usage strip, model table
        self.assertNotRegex(views, r"fmtTok\(|hms\(|dur\(|toFixed\(")  # they format only through cliSecs, cliTok, usd

    def test_pair_families_hold_whichever_half_is_routed_first(self):
        rules = {"constraints": {"architect.helper": {"other_family_than": "architect.main"},
                                 "reviewer.second": {"other_family_than": "implementer.main"}}}
        bound = {("architect", "helper"): {"claude-opus-5-5"}, ("reviewer", "second"): {"gpt-6.2-sol"}}
        old = routing.routing, routing.sibling_models
        routing.routing = lambda: rules
        routing.sibling_models = lambda job, role, slot: bound.get((role, slot), set())
        try:
            arch = {"role": "architect", "route": {"slot": "main"}}
            self.assertEqual(routing.route_problems(arch, {"model": "claude-sonnet-5-5"}),
                             "same model family as architect.helper")
            self.assertIsNone(routing.route_problems(arch, {"model": "gemini-4-neon-high"}))
            # a writer does not dodge its reviewers' families
            self.assertIsNone(routing.route_problems({"role": "implementer", "route": {"slot": "main"}},
                                                     {"model": "gpt-6.2-sol"}))
        finally:
            routing.routing, routing.sibling_models = old

    def test_family_flags_parse_to_families_and_reject_contradictions(self):
        self.assertEqual(routing.parse_families(["claude", "implementer=gpt,architect=gemini"], ["gemini"]),
                         {"prefer": {"*": ["anthropic"], "implementer": ["openai"], "architect": ["google"]},
                          "avoid": {"*": ["google"]}})
        self.assertEqual(routing.parse_families(None, None), {})
        for prefer, avoid, why in ((["acme"], None, "unknown model family"), (["coder=claude"], None, "unknown role"),
                                   (["claude"], ["anthropic"], "both preferred and avoided"),
                                   (["reviewer=gpt"], ["reviewer=openai"], "for reviewer")):
            with self.assertRaisesRegex(ValueError, why):
                routing.parse_families(prefer, avoid)
        self.assertEqual(routing.families_text({"prefer": {"*": ["anthropic"], "implementer": ["openai"]},
                                                "avoid": {"*": ["google"]}}),
                         "prefer anthropic, avoid google; implementer: prefer openai")
        self.assertEqual(routing.families_text({"prefer": 1, "avoid": {"*": ["google", 3], "implementer": 7}}),
                         "avoid google")

    def test_a_roles_own_family_entry_overrides_the_task_wide_one(self):
        f = {"prefer": {"*": ["anthropic"], "implementer": ["google"]}, "avoid": {"*": ["google"]}}
        self.assertEqual(routing.family_pref({"role": "implementer", "families": f}), ({"google"}, set()))
        self.assertEqual(routing.family_pref({"role": "explorer", "families": f}), ({"anthropic"}, {"google"}))
        self.assertEqual(routing.family_pref({"role": "explorer", "families": {"prefer": "x", "avoid": {"*": 3}}}),
                         (set(), set()))  # job.json is writable by agents: malformed means no preference

    def _route_with(self, rules, job, running=()):
        old = routing.routing, routing.sibling_models, routing.down_marks, routing.quota_low
        bound = rules.pop("_bound", {})
        routing.routing, routing.sibling_models = (lambda: rules), (lambda j, r, s: bound.get((r, s), set()))
        routing.down_marks, routing.quota_low = dict, (lambda c, rules=None: None)  # other tests leave marks and quota behind
        try:
            return routing.pick_route(job, {"name": "u", "repo": str(TMP)}, list(running))
        finally:
            routing.routing, routing.sibling_models, routing.down_marks, routing.quota_low = old

    # ------------------------------------------------------------ machine-local routing.local.json

    def _local_routing(self, data):
        """routing.local.json for one test: a dict as JSON, a str as written."""
        config.ROUTING_LOCAL_FILE.write_text(data if isinstance(data, str) else json.dumps(data))
        self.addCleanup(config.ROUTING_LOCAL_FILE.unlink, missing_ok=True)

    def test_routing_problem_accepts_the_shared_file_and_names_each_bad_shape(self):
        shared = json.loads((Path(__file__).resolve().parents[1] / "config" / "routing.json").read_text())
        self.assertIsNone(routing.routing_problem(shared))
        c = {"harness": "codex", "model": "m"}
        one = lambda cand=None, **k: {"roles": {"explorer": {"main": [{**c, **(cand or {})}]}}, **k}
        nan, inf = float("nan"), float("inf")
        bad = {
            "expected a JSON object": [[], "x", None],
            "unknown key rolez": [one(rolez={})],
            "roles must be a non-empty object": [{}, {"roles": {}}, {"roles": [c]}],
            "unknown role": [{"roles": {"coder": {"main": [c]}}}, one(projects={"p": {"coder": {"main": [c]}}})],
            "must be an object of slots": [{"roles": {"explorer": [c]}}],
            "must be a list of candidates": [{"roles": {"explorer": {"main": c}}}],
            "a candidate must be an object": [{"roles": {"explorer": {"main": ["codex/m"]}}}],
            "model must be a non-empty string": [one({"model": ""}), one({"model": ["m"]}),
                                                 {"roles": {"explorer": {"main": [{"harness": "codex"}]}}}],
            "unknown harness": [one({"harness": "cursor"}), one({"harness": ["codex"]})],
            "effort must be a string or null": [one({"effort": 3})],
            "contains a NUL or invalid Unicode": [one({"model": "m\x00"}), one({"effort": "\ud800"}),
                                                   one({"harness": "opencode", "provider": "p\x00"})],
            "codex has one provider": [one({"provider": "local"})],
            "must be a provider id": [one({"harness": "opencode", "provider": p}) for p in ("a/b", "", ["local"], "a b", 1)],
            "constraints must be an object": [one(constraints=[1]), one(constraints=[])],
            "constraints.reviewer.main must be an object": [one(constraints={"reviewer.main": "implementer.main"})],
            "other_family_than must be": [one(constraints={"reviewer.main": {"other_family_than": [1]}})],
            "projects must be an object": [one(projects=[1]), one(projects=False)],
            "projects.p must be an object of roles": [one(projects={"p": ["explorer"]})],
            "down_minutes must map": [one(down_minutes=v) for v in (
                [5], "", {"model": True}, {"model": nan}, {"model": 0}, {"model": 525601}, {"model": "60"},
                {"model": inf}, {"model": 10**400})],
            "quota_min_remaining_pct must be": [one(quota_min_remaining_pct=v) for v in (
                True, -1, 101, None, nan, "10", 10**400)],
            "when_busy must be": [one(when_busy="x"), one(when_busy=["wait"])],
        }
        for why, cases in bad.items():
            for r in cases:
                with self.subTest(why=why, r=r):
                    self.assertIn(why, routing.routing_problem(r) or "")
        for r in (one({"harness": "opencode", "provider": "local", "effort": None}),
                  one({"harness": "opencode", "provider": "llama.cpp", "model": "x-ai/grok-4.7"}),
                  one(down_minutes={"model": 525600, "quota": 0.5}, quota_min_remaining_pct=0, _doc="x"),
                  one(quota_min_remaining_pct=100, when_busy="next_subscription", projects=None, constraints={}),
                  one(constraints={"reviewer.main": {"other_family_than": "implementer.main"}})):
            with self.subTest(ok=r):
                self.assertIsNone(routing.routing_problem(r))

    def test_a_usable_local_routing_replaces_the_default_whole_and_a_broken_one_is_ignored(self):
        shared = {"roles": {"explorer": {"main": [{"harness": "codex", "model": "a"}]},
                            "tracker": {"main": [{"harness": "codex", "model": "a"}]}}}
        local = {"roles": {"explorer": {"main": [{"harness": "agy", "model": "b"}]}}, "down_minutes": {"model": 5}}
        with patch.object(routing, "default_routing", lambda: shared):
            self.assertEqual((routing.routing(), routing.local_routing()), (shared, (None, None)))  # no file
            self.assertEqual(routing.active_routing_file(), config.ROUTING_FILE)
            self._local_routing(local)
            self.assertEqual((routing.routing(), routing.active_routing_file()), (local, config.ROUTING_LOCAL_FILE))
            self.assertEqual((routing.candidates("tracker", "main"), routing.slots_of("tracker")), ([], []))  # no merge
            self.assertEqual(routing.candidates("tracker", "main", rules=shared), shared["roles"]["tracker"]["main"])
            for broken in ("{", "[]", "NaN", json.dumps({"roles": {"explorer": {"main": [{"harness": "codex"}]}}}),
                           json.dumps({"roles": {"explorer": {"\ud800": []}}}),
                           '{"roles": {"explorer": {"main": []}}, "down_minutes": {"model": NaN}}', "[" * 100000):
                with self.subTest(broken=broken[:60]):
                    self._local_routing(broken)
                    rules, problem = routing.local_routing()
                    self.assertIsNone(rules)
                    self.assertIn(f"{config.ROUTING_LOCAL_FILE} is not usable: ", problem)
                    self.assertEqual((routing.routing(), routing.active_routing_file()), (shared, config.ROUTING_FILE))
            config.ROUTING_LOCAL_FILE.write_bytes(b"\xff{")  # not UTF-8
            self.assertIn("is not usable", routing.local_routing()[1])
            config.ROUTING_LOCAL_FILE.unlink()
            config.ROUTING_LOCAL_FILE.mkdir()  # unreadable
            try:
                self.assertIn("is not usable", routing.local_routing()[1])
                self.assertEqual(routing.routing(), shared)
            finally:
                config.ROUTING_LOCAL_FILE.rmdir()

    def test_routing_gaps_lists_what_the_local_file_lacks(self):
        default = {"roles": {"explorer": {"main": []}, "reviewer": {"main": [], "third": []}, "tracker": {"main": []}},
                   "constraints": {"reviewer.second": {"other_family_than": "implementer.main",
                                                       "not_same_model_as": "reviewer.main"},
                                   "reviewer.third": {"not_same_model_as": "reviewer.main"}},
                   "down_minutes": {"quota": 60, "model": 1440}, "quota_min_remaining_pct": 10, "when_busy": "wait"}
        local = {"roles": {"explorer": {"main": []}, "reviewer": {"main": []}},
                 "constraints": {"reviewer.second": {"other_family_than": "implementer.main"}},
                 "down_minutes": {"quota": 30}, "when_busy": "wait"}
        self.assertEqual(routing.routing_gaps(local, default), [
            "no slot reviewer.third", "no role tracker: routed tracker jobs cannot start",
            "constraints.reviewer.second has no not_same_model_as", "no constraints entry reviewer.third",
            "no quota_min_remaining_pct: the code default applies", "down_minutes has no model: 60 minutes apply"])
        self.assertEqual(routing.routing_gaps(default, default), [])

    def test_the_server_logs_each_routing_change_once(self):
        logged = lambda: [l.split(" routing: ", 1)[1] for l in
                          (config.SERVER_LOG.read_text() if config.SERVER_LOG.exists() else "").splitlines()
                          if " routing: " in l]
        before = len(logged())
        routing._routing_noted[0] = (False, None)
        routing.note_routing_change(); routing.note_routing_change()  # no local file: silent
        self._local_routing("{")
        for _ in range(3):
            routing.note_routing_change()
        self._local_routing({"roles": {"explorer": {"main": [{"harness": "codex", "model": "m"}]}}})
        routing.note_routing_change(); routing.note_routing_change()
        config.ROUTING_LOCAL_FILE.unlink()
        routing.note_routing_change()
        new = logged()[before:]
        self.assertEqual(len(new), 3, new)
        self.assertTrue(new[0].startswith(f"{config.ROUTING_LOCAL_FILE} is not usable: "), new[0])
        self.assertTrue(new[0].endswith(f"; using {config.ROUTING_FILE}"), new[0])
        self.assertEqual(new[1:], [f"using {config.ROUTING_LOCAL_FILE}", f"using {config.ROUTING_FILE}"])

    def test_a_local_routing_read_by_the_real_loader_keeps_the_harness_limits(self):
        luna = {"harness": "codex", "model": "gpt-6-luna"}
        self._local_routing({"roles": {"explorer": {"main": [luna]}}})
        job = {"id": "j", "project": "u", "role": "explorer", "route": {"slot": "main"}}
        busy = [{"job": {"harness": "codex", "role": "explorer"}}] * projects.harness_limit("codex")
        with patch.object(routing, "down_marks", dict), patch.object(routing, "quota_low", lambda c, rules=None: None):
            self.assertEqual(routing.pick_route(job, {"name": "u", "repo": str(TMP)}, busy), (None, None))  # waits
            self.assertEqual(routing.pick_route(job, {"name": "u", "repo": str(TMP)}, []), (luna, None))

    # ------------------------------------------------------------ a provider per candidate

    @staticmethod
    def _oc(model, provider=None, **k):
        return {"harness": "opencode", "model": model, **({"provider": provider} if provider else {}), **k}

    def test_mark_keys_separate_providers_and_join_the_forms_of_one_model(self):
        oc = self._oc
        with patch.dict(config.OPENCODE, {"default_provider": "github-copilot"}):
            for c in (oc("gemini-4-neon"), oc("github-copilot/gemini-4-neon"), oc("gemini-4-neon", "github-copilot")):
                self.assertEqual(routing.mark_keys(c), ("opencode@github-copilot", "opencode@github-copilot/gemini-4-neon"))
            self.assertEqual(routing.mark_keys(oc("x-ai/grok-4.7", "openrouter")),
                             ("opencode@openrouter", "opencode@openrouter/x-ai/grok-4.7"))  # its model id as written
            # a default-provider model called local is not the provider local
            self.assertEqual(routing.mark_keys(oc("local")), ("opencode@github-copilot", "opencode@github-copilot/local"))
            self.assertEqual(routing.mark_keys(oc("qwen3:8b", "local")), ("opencode@local", "opencode@local/qwen3:8b"))
            self.assertEqual(routing.mark_keys({"harness": "codex", "model": "gpt-6.2-sol"}), ("codex", "codex/gpt-6.2-sol"))
            self.assertEqual([routing.ckey(oc("mai-code-2", p, effort="high")) for p in ("p1", "p2", None)],
                             ["opencode/p1/mai-code-2/high", "opencode/p2/mai-code-2/high", "opencode/mai-code-2/high"])
            self.assertEqual([routing.mark_label(k) for k in ("opencode@github-copilot", "opencode@github-copilot/m",
                                                              "opencode@github-copilot2/m", "opencode@local", "codex")],
                             ["opencode", "opencode/m", "opencode@github-copilot2/m", "opencode@local", "codex"])
        self.assertEqual(routing.mark_keys(oc("gemini-4-neon")), ("opencode", "opencode/gemini-4-neon"))  # no default

    def test_down_marks_hold_per_provider_and_marks_from_before_still_apply(self):
        import time
        oc, mark = self._oc, {"kind": "quota", "reason": "r", "until": time.time() + 600}
        with patch.dict(config.OPENCODE, {"default_provider": "github-copilot"}):
            marks = {"opencode@p1": mark, "opencode@local/qwen3:8b": mark}
            self.assertEqual([bool(routing.is_down(c, marks)) for c in (
                oc("m", "p1"), oc("p1/m"), oc("m", "p2"), oc("qwen3:8b", "local"), oc("llama3.1:8b", "local"), oc("m"))],
                [True, True, False, True, False, False])
            # before providers, `opencode` and `opencode/<model as written>` meant the default provider
            for old in ({"opencode": mark}, {"opencode/gemini-4-neon": mark}):
                self.assertEqual([bool(routing.is_down(c, old)) for c in (
                    oc("gemini-4-neon"), oc("gemini-4-neon", "github-copilot"), oc("gemini-4-neon", "local"))],
                    [True, True, False])
        with patch.dict(config.OPENCODE, {"default_provider": "openrouter"}):  # switched: Copilot's mark is not its own
            self.assertIsNone(routing.is_down(oc("gemini-4-neon"), {"opencode@github-copilot": mark}))

    def test_routing_clear_and_down_now_go_by_provider(self):
        import time
        until = time.time() + 600
        keys = {"opencode": "auth", "opencode@github-copilot/gemini-4-neon": "model", "opencode@local": "model",
                "opencode@local/qwen3:8b": "model", "codex": "quota"}
        write = lambda: config.DOWN_FILE.write_text(json.dumps(
            {k: {"kind": v, "reason": f"r {k}", "until": until, "since": "x"} for k, v in keys.items()}))
        config.RUN.mkdir(parents=True, exist_ok=True)
        self.addCleanup(config.DOWN_FILE.unlink, missing_ok=True)
        rules = {"roles": {"explorer": {"main": [self._oc("gemini-4-neon"), self._oc("llama3.1:8b", "local")]}}}

        def run(action="show", key=None):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.cmd_routing(argparse.Namespace(action=action, key=key, project=None, markdown=False))
            return out.getvalue()
        with patch.dict(config.OPENCODE, {"default_provider": "github-copilot"}), \
                patch.object(cli, "default_routing", lambda: rules):
            write()
            shown = run()
            hhmm = time.strftime("%H:%M", time.localtime(until))
            self.assertIn("explorer.main        opencode/gemini-4-neon [down: model until "
                          f"{hhmm}]  →  opencode/local/llama3.1:8b [down: model until {hhmm}]\n", shown)
            for label, kind in (("opencode", "auth"), ("opencode/gemini-4-neon", "model"), ("opencode@local", "model")):
                key = label.replace("opencode/", "opencode@github-copilot/")
                self.assertIn(f"  {label:<28} {kind:<6} until {hhmm}  r {key}\n", shown)  # the format of before
            self.assertEqual(run("clear", "opencode@local"), "cleared 2 mark(s)\n")  # Copilot's stay
            self.assertEqual(sorted(routing.down_marks()), ["codex", "opencode", "opencode@github-copilot/gemini-4-neon"])
            self.assertEqual(run("clear", "opencode/gemini-4-neon"), "cleared 1 mark(s)\n")  # as shown
            write()
            self.assertEqual(run("clear", "opencode"), "cleared 4 mark(s)\n")
            self.assertEqual(sorted(routing.down_marks()), ["codex"])

    def test_quota_is_checked_per_provider(self):
        oc, cfg = self._oc, {"name": "u", "repo": str(TMP)}
        old = quota.QUOTA_FILE.read_text() if quota.QUOTA_FILE.exists() else None
        self.addCleanup(lambda: quota.QUOTA_FILE.write_text(old) if old is not None
                        else quota.QUOTA_FILE.unlink(missing_ok=True))
        config.RUN.mkdir(parents=True, exist_ok=True)
        win = lambda resets: {"as_of": "2026-12-23T10:00:00", "source": "test",
                              "windows": {"5h": {"used": 100.0, "resets": resets, "status": "rejected"}}}
        store = lambda **q: quota.QUOTA_FILE.write_text(json.dumps({f"opencode@{p}": win(r) for p, r in q.items()}))
        far, past = "2099-01-01T00:00:00+00:00", "2020-01-01T00:00:00+00:00"
        rules = {"roles": {"explorer": {"main": [oc("mai-code-2"), oc("mai-code-2", "p2")]}}}
        job = lambda: {"id": "j", "project": "u", "role": "explorer", "route": {"slot": "main"}}
        with patch.dict(config.OPENCODE, {"default_provider": "github-copilot"}), \
                patch.object(routing, "routing", lambda: rules), patch.object(routing, "down_marks", dict):
            store(**{"github-copilot": far})
            for c in (oc("mai-code-2"), oc("github-copilot/mai-code-2"), oc("mai-code-2", "github-copilot")):
                self.assertEqual(routing.quota_low(c), "quota: 5h window 100% used")
            self.assertIsNone(routing.quota_low(oc("mai-code-2", "p2")))
            self.assertIsNone(routing.quota_low({"harness": "codex", "model": "m"}))
            self.assertEqual(routing.pick_route(job(), cfg, [])[0], oc("mai-code-2", "p2"))
            store(**{"github-copilot": far, "p2": far})  # every candidate low: tried anyway, in order
            self.assertEqual(routing.pick_route(job(), cfg, [])[0], oc("mai-code-2"))
            store(**{"github-copilot": past})  # its window has reset since
            self.assertIsNone(routing.quota_low(oc("mai-code-2")))
            self.assertTrue(quota.quota_view()["opencode@github-copilot"]["windows"]["5h"]["reset"])

    def test_opencode_runs_and_records_its_provider(self):
        def model_arg(**k):
            argv = server.harness_cmd({"harness": "opencode", "role": "explorer", "project": "u", "effort": "high", **k},
                                      "p", TMP, self.d)
            return argv[argv.index("-m") + 1]
        with patch.dict(config.OPENCODE, {"default_provider": "github-copilot"}):
            self.assertEqual([model_arg(model="mai-code-2", provider="local"), model_arg(model="x-ai/grok-4.7", provider="openrouter"),
                              model_arg(model="mai-code-2"), model_arg(model="openrouter/mai-code-2")],
                             ["local/mai-code-2#high", "openrouter/x-ai/grok-4.7#high", "github-copilot/mai-code-2#high",
                              "openrouter/mai-code-2#high"])
            job = {"harness": "opencode", "model": "x-ai/grok-4.7", "provider": "openrouter", "turn": 1}
            self.assertEqual(usage.run_record(self.d, job, "done")["provider"], "openrouter")
            self.assertEqual(usage.model_label(usage.model_key("opencode", "x-ai/grok-4.7", "openrouter")),
                             "opencode/openrouter/grok-4.7")
            self.assertEqual(stats.job_model_key({**job, "model": "qwen3:8b", "provider": "local"}),
                             ("opencode", "local", "qwen3:8b"))
            self.assertEqual(usage.run_record(self.d, {**job, "model": "mai-code-2", "provider": None}, "done")["provider"],
                             "github-copilot")
            # what a routed job keeps: a bare id the default now, a prefixed id nothing (never prefixed twice)
            self.assertEqual([routing.bound_provider(c) for c in (
                self._oc("mai-code-2"), self._oc("openrouter/mai-code-2"), self._oc("x-ai/grok-4.7", "openrouter"),
                {"harness": "codex", "model": "gpt-6-luna"})], ["github-copilot", None, "openrouter", None])
            self.assertEqual(model_arg(model="mai-code-2", provider=routing.bound_provider(self._oc("mai-code-2"))),
                             "github-copilot/mai-code-2#high")

    # ------------------------------------------------------------ local models

    def test_local_model_families_and_gpt_oss_is_openai(self):
        self.assertEqual({m: routing.family(m) for m in (
            "qwen3:8b", "qwen3-coder:30b", "deepseek-r1:14b", "llama3.1:8b", "mistral-small-3.2", "gemma3:12b", "glm-4.6",
            "phi4", "gpt-oss-20b", "openai/gpt-oss-20b", "gemini-4-neon", "mai-code-2", "halogen-7b", "kimi-k3.1-pro")}, {
            "qwen3:8b": "alibaba", "qwen3-coder:30b": "alibaba", "deepseek-r1:14b": "deepseek", "llama3.1:8b": "meta",
            "mistral-small-3.2": "mistral", "gemma3:12b": "google", "glm-4.6": "zhipu", "phi4": "microsoft",
            "gpt-oss-20b": "openai", "openai/gpt-oss-20b": "openai", "gemini-4-neon": "google", "mai-code-2": "microsoft",
            "halogen-7b": "local", "kimi-k3.1-pro": "moonshot"})
        self.assertEqual([routing.family_name(w) for w in ("qwen", "meta", "phi")], ["alibaba", "meta", "microsoft"])
        rules = {"constraints": {"reviewer.main": {"other_family_than": ["implementer.main", "researcher.main"]}}}
        bound = {("implementer", "main"): {"gpt-6.2-sol"}}
        with patch.object(routing, "routing", lambda: rules), \
                patch.object(routing, "sibling_models", lambda j, r, s: bound.get((r, s), set())):
            job = {"role": "reviewer", "route": {"slot": "main"}}
            self.assertEqual(routing.route_problems(job, self._oc("gpt-oss-20b", "local")),
                             "same model family as implementer.main")
            self.assertIsNone(routing.route_problems(job, self._oc("qwen3-coder:30b", "local")))

    def test_one_pick_reads_the_routing_once(self):
        """An edit between two reads cannot mix versions: candidates, constraints, quota threshold and busy policy of one
        pick come from the same one."""
        agy = {"harness": "agy", "model": "gemini-4-neon"}
        local = {"roles": {"reviewer": {"main": [self._oc("gpt-oss-20b", "local"), agy]}},
                 "constraints": {"reviewer.main": {"other_family_than": "implementer.main"}}}
        reads = []

        def read_routing():  # the file is edited right after the first read: no constraints any more
            reads.append(1)
            return local if len(reads) == 1 else {"roles": {}}
        bound = {("implementer", "main"): {"gpt-6.2-sol"}}
        with patch.object(routing, "routing", read_routing), patch.object(routing, "down_marks", dict), \
                patch.object(routing, "quota_view", dict), \
                patch.object(routing, "sibling_models", lambda j, r, s: bound.get((r, s), set())):
            job = {"id": "j", "project": "u", "role": "reviewer", "route": {"slot": "main"}}
            self.assertEqual(routing.pick_route(job, {"name": "u", "repo": str(TMP)}, []), (agy, None))
        self.assertEqual(len(reads), 1)

    def test_a_local_reviewer_of_the_writers_family_does_not_count_as_foreign(self):
        """A valid routing.local.json without reviewer constraints: the server's pipeline rule still flags the task."""
        self._local_routing({"roles": {"reviewer": {"main": [self._oc("gpt-oss-20b", "local")],
                                                    "second": [{"harness": "agy", "model": "gemini-4-neon-xhigh"}]}}})
        P = "localrev"
        mk = lambda i, **k: self._job_dir(P, i, {"id": i, "project": P, "branch": "feat/f", **k}, "done")
        mk("o", role="orchestrator", harness="codex", model="m", started="2026-12-22T10:00:00")
        mk("w", role="implementer", parent="o", harness="codex", model="gpt-6.2-sol", started="2026-12-22T10:01:00",
           finished="2026-12-22T10:05:00")
        for i, h, m in (("r1", "opencode", "gpt-oss-20b"), ("r2", "agy", "gemini-4-neon-xhigh")):
            mk(i, role="reviewer", parent="o", harness=h, model=m, **({"provider": "local"} if h == "opencode" else {}),
               started="2026-12-22T10:06:00", finished="2026-12-22T10:09:00")
        self.assertIn("was reviewed by 1 model(s) of another family than its own (openai)",
                      " ".join(server.pipeline_problems(P, "o")))

    def test_the_local_startup_watcher_stops_only_an_unanswered_local_run(self):
        start = json.dumps({"type": "step_start", "part": {"type": "step-start"}})
        err = json.dumps({"type": "error", "error": {"name": "APIError", "data": {
            "message": "Cannot connect to API: connect ECONNREFUSED 127.0.0.1:11434"}}})
        nested = json.loads(err)
        nested["error"]["message"] = "Provider request failed"
        said = json.dumps({"type": "text", "part": {"type": "text", "text": "the test prints connection refused"}})
        long_text = json.dumps({"type": "text", "part": {"type": "text", "text": "x" * 21000}})
        tool = json.dumps({"type": "tool_use", "part": {"type": "tool", "state": {"output": "connect ECONNREFUSED"}}})
        turn = "\n===== turn 1 10:00:00 =====\n"

        def watch(*lines, log=turn, provider="local", r=None):
            (self.d / "stdout.log").write_text("\n".join(lines) + "\n")
            (self.d / "run.log").write_text(log)
            r = r or {"d": self.d, "job": self._oc("qwen3:8b", provider)}
            return server.local_startup_failure(r), r
        refused = ("model", "local model server unreachable (cannot connect)")  # a fixed reason, not the error's text
        self.assertEqual(watch(start, err)[0], refused)
        self.assertEqual(watch(start, json.dumps(nested))[0], refused)
        for answered in ((start, said, err), (start, tool, err), (start, long_text, err),
                         (start, '{"type": "step-finish"}', err)):
            hf, r = watch(*answered)
            self.assertEqual((hf, r.get("answered")), (None, True))
        self.assertIsNone(watch(start, err, r=r)[0])  # and off for that run from then on
        self.assertIsNone(watch(start, err, provider="github-copilot")[0])
        self.assertIsNone(watch(start, said)[0])  # model text is not the harness's error
        earlier = "\n===== turn 1 10:00:00 =====\nError: connect ECONNREFUSED 127.0.0.1:11434\n\n===== turn 2 10:05:00 =====\n"
        self.assertIsNone(watch(start, log=earlier)[0])  # an earlier turn's run.log
        self.assertEqual(watch(start, log=earlier + "Error: fetch failed\n")[0],
                         ("model", "local model server unreachable (fetch failed)"))
        # at exit: the same errors classify a local run as a model error; nothing changes for other providers
        (self.d / "stdout.log").write_text(err + "\n")
        (self.d / "run.log").write_text(turn)
        (self.d / "result.md").write_text("SERVER: opencode error: unknown.\n")
        self.assertEqual(routing.harness_failure(self.d, "opencode error: unknown", self._oc("qwen3:8b", "local")), refused)
        for job in (self._oc("qwen3:8b", "github-copilot"), None):
            self.assertIsNone(routing.harness_failure(self.d, "opencode error: connect ECONNREFUSED", job))
        (self.d / "stdout.log").write_text(said + "\n")
        self.assertIsNone(routing.harness_failure(self.d, "opencode produced no output", self._oc("qwen3:8b", "local")))
        # the connection lost after real work (a tool call, a text): no model error at exit either, so no fresh retry
        for worked in (tool, said, long_text):
            (self.d / "stdout.log").write_text("\n".join([start, worked, err]) + "\n")
            self.assertIsNone(routing.harness_failure(self.d, "opencode error: Provider request failed",
                                                      self._oc("qwen3:8b", "local")))
        # a complete error event longer than any tail still counts, on both paths
        big = json.loads(err)
        big["error"]["data"]["detail"] = "y" * 30000
        (self.d / "stdout.log").write_text(start + "\n" + json.dumps(big) + "\n")
        self.assertEqual(routing.harness_failure(self.d, "opencode error: unknown", self._oc("qwen3:8b", "local")), refused)
        self.assertEqual(watch(start, json.dumps(big))[0], refused)

    def test_a_job_whose_worktree_is_gone_fails_and_is_not_restarted_there(self):
        gone = self.d / "wt-gone"
        base = {"id": "j", "project": "wg", "role": "reporter", "harness": "agy", "model": "m", "turn": 1,
                "route": {"bound": "agy/m"}, "started": "2026-12-24T10:00:00", "workdir": str(gone)}
        done = json.dumps({"event": "result", "result": {"status": "SUCCESS"}}) + "\n"
        for forced, want in ((None, "failed"), ("cancelled", "cancelled")):
            (self.d / "stdout.log").write_text(done); (self.d / "result.md").write_text("Summary: ok\n\nSTATUS: done\n")
            run = {"d": self.d, "job": dict(base), "p": subprocess.CompletedProcess([], 0), "files": (), "before": None,
                   "workdir": gone}
            with patch.object(server, "fallback") as fb, patch.object(server, "ReportBuild") as rb:
                self.assertIsNone(server.reap(run, forced))
            fb.assert_not_called(); rb.assert_not_called()
            self.assertEqual((self.d / "status").read_text(), want)
            self.assertIn(f"its work directory {gone} was removed while the job ran", (self.d / "result.md").read_text())
        root = self.d / "jobs"  # recovery after a restart: the finished output is collected, the job fails
        projects.save_project({**projects.PROJECT_DEFAULTS, "name": "wg", "repo": str(self.d)})
        d = root / "wg" / "j2"; d.mkdir(parents=True)
        jobs.save_job(d, {**base, "id": "j2", "role": "reviewer"}); (d / "status").write_text("running")
        (d / "stdout.log").write_text(done); (d / "result.md").write_text("Summary: ok\n\nSTATUS: done\n")
        with patch.object(server, "JOBS", root):
            server.recover([])
        self.assertEqual((d / "status").read_text(), "failed")
        job = {"repo": str(self.d), "project": "wg", "branch": "feat/gone", "role": "reviewer"}
        with self.assertRaisesRegex(RuntimeError, r"worktree .*feat-gone no longer exists .* delegate a new job on feat/gone"):
            server.workdir_for({**job, "started": "2026-12-24T10:00:00"})
        with self.assertRaisesRegex(RuntimeError, "repository .* does not exist"):
            server.workdir_for({**job, "repo": str(gone), "branch": None})

    def test_local_reap_rechecks_for_work_after_the_watcher_fires(self):
        job = {**self._oc("qwen3:8b", "local"), "role": "explorer", "turn": 1,
               "route": {"bound": "opencode/local/qwen3:8b"}}
        run = {"d": self.d, "job": job, "p": subprocess.CompletedProcess([], 1), "files": (), "before": None}
        stdout = self.d / "stdout.log"
        err = json.dumps({"type": "error", "sessionID": "s", "error": {"message": "connect ECONNREFUSED"}})
        stdout.write_text(err + "\n")
        failure = server.local_startup_failure(run)
        self.assertEqual(failure, ("model", "local model server unreachable (econnrefused)"))

        # The provider recovers long enough to start work before the stop takes effect.
        tool = json.dumps({"type": "tool_use", "part": {"type": "tool"}})
        stdout.write_text(err + "\n" + tool + "\n")
        with patch.object(server, "mark_down") as mark:
            server.reap(run, failure=failure)
        mark.assert_not_called()
        self.assertEqual((self.d / "status").read_text(), "failed")
        self.assertEqual(job["session"], "s")
        self.assertNotIn("fallbacks", job["route"])

    def test_a_local_connection_error_never_copies_its_text(self):
        """An endpoint URL with credentials in the error stays in stdout.log: results, marks and logs get a fixed reason."""
        secret = "http://u:SENTINEL-SECRET@10.0.0.5:8080/v1"
        err = json.dumps({"type": "error", "error": {"name": "APIError", "message": f"fetch failed for {secret}",
                                                     "data": {"message": f"connect ECONNREFUSED {secret}"}}})
        (self.d / "stdout.log").write_text(err + "\n")
        (self.d / "run.log").write_text(f"\n===== turn 1 10:00:00 =====\nError: unable to connect to {secret}\n")
        job = {**self._oc("qwen3:8b", "local"), "turn": 1}
        error = server.collect_result({"d": self.d, "job": job})
        why = "local model server unreachable (fetch failed)"
        self.assertEqual((error, routing.harness_failure(self.d, error, job)), (f"opencode error: {why}", ("model", why)))
        self.assertNotIn("SENTINEL", (self.d / "result.md").read_text())
        hf = server.local_startup_failure({"d": self.d, "job": job})
        self.assertEqual(hf[0], "model")
        self.assertRegex(hf[1], r"^local model server unreachable \((fetch failed|unable to connect|econnrefused)\)$")
        # other providers: their error text unchanged (no local endpoint; their classifiers as before)
        other = {**self._oc("qwen3:8b", "github-copilot"), "turn": 1}
        self.assertEqual(server.collect_result({"d": self.d, "job": other}), f"opencode error: fetch failed for {secret}")

        # The last error can echo the URL without repeating the connection reason.
        final = json.dumps({"type": "error", "error": {"message": f"Provider request failed for {secret}"}})
        for stdout, stderr, code in ((err + "\n" + final, "", "fetch failed"),
                                     (final, "Error: unable to connect\n", "unable to connect")):
            with self.subTest(code=code):
                (self.d / "stdout.log").write_text(stdout + "\n")
                (self.d / "run.log").write_text("\n===== turn 1 10:00:00 =====\n" + stderr)
                why = f"local model server unreachable ({code})"
                error = server.collect_result({"d": self.d, "job": job})
                self.assertEqual((error, routing.harness_failure(self.d, error, job)),
                                 (f"opencode error: {why}", ("model", why)))
                self.assertNotIn("SENTINEL", (self.d / "result.md").read_text())

    def test_the_local_provider_costs_nothing(self):
        P, T = "localfree", "2026-12-23T10:00:00"
        step = lambda cost, msg, **k: json.dumps({"type": "step_finish", "sessionID": "s", "part": {
            "type": "step-finish", "messageID": msg, "sessionID": "s", "cost": cost, **k,
            "tokens": {"input": 10, "output": 4}}})
        # a local message (named by its text event; its step names no provider) and a Copilot one in one run
        mixed = [json.dumps({"type": "text", "sessionID": "s", "part": {"type": "text", "messageID": "m1", "sessionID": "s",
                                                                       "text": "ok", "modelID": "qwen3:8b",
                                                                       "providerID": "local"}}),
                 step(0.1, "m1"), step(0.2, "m2", modelID="mai-code-2", providerID="github-copilot")]
        jobs_ = [("j1", "qwen3:8b", "local", mixed), ("j2", "qwen3:8b", "local", [step(0.05, "m1")]),
                 ("j3", "mai-code-2", None, [step(0.3, "m1")])]
        pairs = []
        with patch.object(usage, "METERED", {"opencode"}), patch.dict(config.OPENCODE, {"default_provider": "github-copilot"}):
            for jid, model, provider, out in jobs_:
                job = {"id": jid, "project": P, "role": "explorer", "harness": "opencode", "model": model, "turn": 1,
                       "started": T, **({"provider": provider} if provider else {})}
                d = self._job_dir(P, jid, job, "done")
                (d / "stdout.log").write_text("\n".join(out) + "\n")
                job["runs"] = [usage.run_record(d, job, "done")]
                server.collect_result({"d": d, "job": job})
                pairs.append((d, job))
            runs = {j["id"]: j["runs"][0] for _, j in pairs}
            self.assertEqual([(m["model"], m["provider"], m["cost_usd"]) for m in runs["j1"]["models"]],
                             [("qwen3:8b", "local", 0.0), ("mai-code-2", "github-copilot", 0.2)])
            self.assertEqual({i: r["cost_usd"] for i, r in runs.items()}, {"j1": 0.2, "j2": 0.0, "j3": 0.3})
            self.assertEqual([(d / "cost").read_text() for d, _ in pairs], ["0.2000", "0.0000", "0.3000"])  # agent wait
            s = usage.summarize(pairs)
            text = usage.usage_text(s)
        self.assertEqual([(p["provider"], p["runs"], p["cost_usd"], p["output"]) for p in s["by_provider"]],
                         [("local", 2, 0.0, 8), (usage.PROVIDERS["opencode"], 2, 0.5, 8)])
        self.assertEqual((s["totals"]["billed_usd"], s["totals"]["plan_usd"], s["totals"]["output"]), (0.5, 0.0, 16))
        self.assertEqual({m["label"]: m["billed_usd"] for m in s["by_model"]},
                         {"opencode/local/qwen3:8b": 0.0, "opencode/mai-code-2": 0.5})
        self.assertIn("| opencode — local | 2 |", text)

    def test_opencode_cost_and_usage_follow_a_provider_without_a_model_id(self):
        job = {**self._oc("qwen3:8b", "local"), "turn": 1}

        def step(cost, provider=None, model=None, message=None):
            return json.dumps({"type": "step_finish", "part": {"type": "step-finish", "cost": cost,
                                                               "providerID": provider, "modelID": model,
                                                               "messageID": message}})

        events = [step(0.5), step(0.00006, "p1"), step(0.00006, model="helper", message="m1"),
                  json.dumps({"type": "text", "messageID": "m1", "providerID": "p1"})]
        (self.d / "stdout.log").write_text("\n".join(events))
        server.collect_result({"d": self.d, "job": job})
        run = usage.run_record(self.d, job, "done")
        self.assertEqual((self.d / "cost").read_text(), "0.0001")
        self.assertEqual(run["cost_usd"], 0.0001)
        self.assertEqual([key for key, _ in usage.run_parts(run)],
                         [("opencode", "local", "qwen3:8b"), ("opencode", "p1", "qwen3:8b"),
                          ("opencode", "p1", "helper")])
        (self.d / "stdout.log").write_text("\n".join(events[:2]))
        run = usage.run_record(self.d, job, "done")
        costs = {key[1]: part["cost_usd"] for key, part in usage.run_parts(run)}
        self.assertEqual(costs, {"local": 0.0, "p1": 0.0001})

    def test_a_busy_first_candidate_falls_to_an_idle_local_model_not_a_metered_one(self):
        local = self._oc("qwen3-coder:30b", "local")
        rules = {"when_busy": "next_subscription", "roles": {"implementer": {"main": [
            {"harness": "claude-code", "model": "claude-opus-5-5"}, self._oc("mai-code-2"), local]}}}
        job = {"id": "j", "project": "u", "role": "implementer", "route": {"slot": "main"}}
        running = [{"job": {"harness": "claude-code", "role": "implementer"}}]
        with patch.object(routing, "METERED", {"opencode"}), patch.dict(config.OPENCODE, {"default_provider": "github-copilot"}):
            self.assertEqual(self._route_with(rules, job, running), (local, None))
            self.assertFalse(routing.metered(local))
            self.assertTrue(routing.metered(self._oc("mai-code-2")))

    def test_preference_reorders_only_usable_candidates_and_keeps_the_rules(self):
        c = lambda h, m: {"harness": h, "model": m}
        impl = [c("agy", "gemini-4-neon-high"), c("claude-code", "claude-opus-5-5"), c("codex", "gpt-6.2-sol"),
                c("opencode", "gemini-4-neon")]
        rules = lambda **k: {"roles": {"implementer": {"main": impl}, "reviewer": {"second": [
            c("agy", "gemini-4-hydrogen-xhigh"), c("claude-code", "claude-opus-5-5"), c("codex", "gpt-6.2-sol")]}},
            "constraints": {"reviewer.second": {"other_family_than": "implementer.main"}}, **k}
        job = lambda role, fam, slot="main", tried=(): {"id": "j", "project": "u", "role": role, "families": fam,
                                                        "route": {"slot": slot, "tried": list(tried)}}
        # prefer: Claude listed second runs first
        j = job("implementer", {"prefer": {"*": ["anthropic"]}})
        self.assertEqual(self._route_with(rules(), j), (impl[1], None))
        self.assertEqual((j["route"]["by_preference"], j["route"]["preference_note"]), (True, None))
        # stable partition: both Gemini candidates first, in routing.json order
        j = job("implementer", {"prefer": {"*": ["google"]}}, tried=["agy/gemini-4-neon-high"])
        self.assertEqual(self._route_with(rules(), j)[0], impl[3])
        # avoid: last, still the fallback when nothing else is usable, and the result says so
        j = job("implementer", {"avoid": {"*": ["google"]}})
        self.assertEqual(self._route_with(rules(), j)[0], impl[1])
        j = job("implementer", {"avoid": {"*": ["google"]}}, tried=["claude-code/claude-opus-5-5", "codex/gpt-6.2-sol"])
        self.assertEqual(self._route_with(rules(), j)[0], impl[0])
        self.assertIn("avoid google not honoured for implementer.main: claude-code/claude-opus-5-5 (tried)",
                      j["route"]["preference_note"])
        # per role: implementer=gpt overrides the task-wide claude
        j = job("implementer", {"prefer": {"*": ["anthropic"], "implementer": ["openai"]}})
        self.assertEqual(self._route_with(rules(), j)[0], impl[2])
        # a constraint wins over the preference: no Claude reviewer for a Claude implementer, and it is named
        j = job("reviewer", {"prefer": {"*": ["anthropic"]}}, "second")
        r = rules(_bound={("implementer", "main"): {"claude-opus-5-5"}})
        self.assertEqual(self._route_with(r, j)[0]["model"], "gemini-4-hydrogen-xhigh")
        self.assertFalse(j["route"]["by_preference"])
        self.assertEqual(j["route"]["preference_note"], "prefer anthropic not honoured for reviewer.second: "
                         "claude-code/claude-opus-5-5 (same model family as implementer.main)")
        # no preference: nothing recorded, the routing.json order holds
        j = job("implementer", None)
        self.assertEqual((self._route_with(rules(), j)[0], "by_preference" in j["route"]), (impl[0], False))
        # after fallbacks used every candidate, no note of the earlier pick is left for the blocked result
        j = job("implementer", {"prefer": {"*": ["anthropic"]}}, tried=[routing.ckey(x) for x in impl])
        j["route"].update(by_preference=True, preference_note="old")
        self.assertIn("no usable candidate", self._route_with(rules(), j)[1])
        self.assertEqual(set(j["route"]), {"slot", "tried"})

    def test_a_busy_harness_reaches_an_avoided_family_last(self):
        c = lambda h, m: {"harness": h, "model": m}
        rules = {"when_busy": "next_subscription", "roles": {"implementer": {"main": [
            c("claude-code", "claude-opus-5-5"), c("agy", "gemini-4-neon-high"), c("codex", "gpt-6.2-sol")]}}}
        busy = [{"job": {"harness": "claude-code", "role": "implementer"}}]
        job = lambda fam: {"id": "j", "project": "u", "role": "implementer", "families": fam, "route": {"slot": "main"}}
        self.assertEqual(self._route_with(dict(rules), job(None), busy)[0]["harness"], "agy")
        self.assertEqual(self._route_with(dict(rules), job({"avoid": {"*": ["google"]}}), busy)[0]["harness"], "codex")
        # nothing else idle: next_subscription still takes the avoided family as the last fallback, and says why
        j = job({"avoid": {"*": ["google", "openai"]}})
        self.assertEqual(self._route_with(dict(rules), j, busy)[0]["harness"], "agy")
        self.assertEqual(j["route"]["preference_note"], "avoid google, openai not honoured for implementer.main: "
                         "claude-code/claude-opus-5-5 (busy)")
        # with when_busy wait the job waits for the busy Claude instead
        self.assertEqual(self._route_with({**rules, "when_busy": "wait"}, job({"avoid": {"*": ["google", "openai"]}}),
                                          busy), (None, None))

    def test_a_blocked_job_names_the_preference_a_rule_kept(self):
        c = lambda h, m, e=None: {"harness": h, "model": m, **({"effort": e} if e else {})}
        second = [c("agy", "gemini-4-hydrogen-xhigh"), c("claude-code", "claude-opus-5-5", "high"),
                  c("codex", "gpt-6.2-sol", "high")]
        rules = lambda: {"roles": {"reviewer": {"second": second}}, "_bound": {("implementer", "main"): {"claude-opus-5-5"}},
                         "constraints": {"reviewer.second": {"other_family_than": "implementer.main"}}}
        job = lambda fam: {"id": "j", "project": "u", "role": "reviewer", "families": fam,
                           "route": {"slot": "second", "tried": ["agy/gemini-4-hydrogen-xhigh", "codex/gpt-6.2-sol/high"]}}
        c_, never = self._route_with(rules(), job({"prefer": {"reviewer": ["anthropic"]}}))
        self.assertIsNone(c_)
        self.assertTrue(never.startswith("no usable candidate: agy/gemini-4-hydrogen-xhigh (tried); "), never)
        self.assertTrue(never.endswith("; family preference prefer anthropic not honoured for reviewer.second: "
                                       "claude-code/claude-opus-5-5/high (same model family as implementer.main)"), never)
        self.assertNotIn("family preference", self._route_with(rules(), job(None))[1])

    def test_stats_count_a_preference_pick_on_the_attempt_that_started_it(self):
        run = lambda h, m, t, **k: {"turn": t, "harness": h, "model": m, "seconds": 1, "status": "done", **k}
        # Claude picked by preference failed on quota; the fallback to Gemini was normal routing
        self._job_dir("pf", "j1", {"id": "j1", "role": "implementer", "harness": "agy", "model": "g", "project": "pf",
                                   "created": "2026-12-23T10:00:00", "turn": 1, "route": {"slot": "main"},
                                   "runs": [run("claude-code", "c", 1, status="failed", by_preference=True),
                                            run("agy", "g", 1)]}, "done")
        # two turns of one attempt are one pick
        self._job_dir("pf", "j2", {"id": "j2", "role": "implementer", "harness": "codex", "model": "x", "project": "pf",
                                   "created": "2026-12-23T10:00:00", "turn": 2, "route": {"slot": "main", "by_preference": True},
                                   "runs": [run("codex", "x", 1, by_preference=True), run("codex", "x", 2, by_preference=True)]},
                      "done")
        rows = {r["model"]: r["by_preference"] for r in stats.collect(["pf"])}
        self.assertEqual(rows, {"claude-code/c": 1, "agy/g": 0, "codex/x": 1})
        job = {"turn": 1, "harness": "codex", "model": "x", "started": "2026-12-23T10:00:00", "route": {"by_preference": True}}
        self.assertTrue(usage.run_record(self.d, job, "done")["by_preference"])
        self.assertNotIn("by_preference", usage.run_record(self.d, {**job, "route": {}}, "done"))

    def test_stats_count_the_preference_once_on_the_recorded_provider(self):
        from unittest import mock

        started = "2026-12-23T10:00:00"
        job = {"id": "j", "role": "implementer", "harness": "opencode", "model": "grok-4.7",
               "project": "pref-provider", "created": started, "started": started, "turn": 1,
               "route": {"by_preference": True}}
        job["runs"] = [{"harness": "opencode", "provider": "github-copilot", "model": job["model"],
                        "started": started, "turn": 1, "seconds": 10, "output": 8, "cost_usd": 0.12,
                        "by_preference": True, "models": [{"model": "mai-code-2", "provider": "openrouter", "output": 8,
                                                              "cost_usd": 0.12}]}]
        self._job_dir(job["project"], "j", job, "done")

        with mock.patch.dict(usage.OPENCODE, {"default_provider": "openrouter"}):
            rows = {r["model"]: r for r in stats.collect([job["project"]])}
        self.assertEqual({m: (r["jobs"], r["by_preference"], r["seconds"], r["cost_usd"]) for m, r in rows.items()},
                         {"opencode/github-copilot/grok-4.7": (1, 1, 0, 0.0),
                          "opencode/mai-code-2": (0, 0, 10, 0.12)})

    def test_by_preference_tracks_changes_to_busy_routing(self):
        claude = {"harness": "claude-code", "model": "claude-opus-5-5"}
        gemini = {"harness": "agy", "model": "gemini-4-neon-high"}
        gpt = {"harness": "codex", "model": "gpt-6.2-sol"}
        running = [{"job": {"harness": "claude-code", "role": "implementer"}}]
        for when_busy, flags, expected, changed in (
            ("next_subscription", {"prefer": ["gemini"]}, gemini, False),
            ("next_subscription", {"avoid": ["gemini"]}, gpt, True),
            ("next_subscription", {"prefer": ["claude"]}, gemini, False),
            ("wait", {"prefer": ["gemini"]}, gemini, True),
        ):
            with self.subTest(when_busy=when_busy, flags=flags):
                rules = {"when_busy": when_busy, "roles": {"implementer": {"main": [claude, gemini, gpt]}}}
                families = routing.parse_families(flags.get("prefer"), flags.get("avoid"))
                job = {"id": "j", "project": "u", "role": "implementer", "families": families,
                       "route": {"slot": "main"}}
                self.assertEqual(self._route_with(rules, job, running), (expected, None))
                self.assertIs(job["route"]["by_preference"], changed)

    def test_preference_note_identifies_metered_busy_fallback_exclusion(self):
        claude = {"harness": "claude-code", "model": "claude-opus-5-5"}
        metered = {"harness": "opencode", "model": "claude-sonnet-5-5"}
        gpt = {"harness": "codex", "model": "gpt-6.2-sol"}
        rules = {"when_busy": "next_subscription", "roles": {"implementer": {"main": [claude, metered, gpt]}}}
        job = {"id": "j", "project": "u", "role": "implementer", "families": {"prefer": {"*": ["anthropic"]}},
               "route": {"slot": "main"}}
        running = [{"job": {"harness": "claude-code", "role": "implementer"}}]
        with patch.object(routing, "METERED", {"opencode"}):
            self.assertEqual(self._route_with(rules, job, running), (gpt, None))
        self.assertIn("claude-code/claude-opus-5-5 (busy)", job["route"]["preference_note"])
        self.assertIn("opencode/claude-sonnet-5-5 (metered fallback disabled)", job["route"]["preference_note"])

    def test_requeued_fallback_clears_the_previous_pick_before_scheduling(self):
        families = {"prefer": {"*": ["openai"]}}
        job = {"role": "implementer", "harness": "codex", "model": "gpt-6.2-sol", "turn": 1,
               "families": families, "route": {"slot": "main", "bound": "codex/gpt-6.2-sol",
                                             "by_preference": True, "preference_note": "previous pick"}}
        self.assertTrue(server.fallback(self.d, job, "quota", "quota exhausted"))
        self.assertEqual((self.d / "status").read_text(), "queued")
        saved = jobs.load_job(self.d)
        self.assertEqual((saved["harness"], saved["families"]), ("auto", families))
        self.assertEqual(set(saved["route"]), {"slot", "tried", "fallbacks"})
        self.assertTrue(saved["runs"][0]["by_preference"])  # the failed attempt keeps its attribution for stats

    def test_allowed_quota_telemetry_is_not_a_quota_error(self):
        (self.d / "stdout.log").write_text(json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "five_hour", "utilization": 0.2}}) + "\n")
        (self.d / "result.md").write_text("SERVER: claude-code error: no output\n")
        self.assertIsNone(routing.harness_failure(self.d, "claude-code error: no output"))
        (self.d / "run.log").write_text("Error: usage limit reached\n")
        self.assertEqual(routing.harness_failure(self.d, None)[0], "quota")

    def test_auth_failures_come_from_error_text_only(self):
        tele = json.dumps({"event": "step_update", "step_update": {"usage": {"output_tokens": 403}}})
        cases = [  # (run.log, stdout.log, expected kind)
            ("===== turn 1\nHTTP 403 forbidden\n===== turn 2\nstarting\n", "", None),  # the previous turn's stderr
            (f"===== turn 1\n{tele}\n", tele + "\n", None),
            ("", "y" * 1000 + " HTTP 403 forbidden " + "z" * 19000 + '\n{"event": "x", "note": "HTTP 403 forbidden', None),
            ("", json.dumps({"type": "error", "error": {"type": "provider.auth", "message": "HTTP 403: unauthorized"}}),
             "auth"),
            ("", tele + "\n" + json.dumps({"event": "result", "result": {"status": "ERROR", "error": "not licensed"}}),
             "auth"),
            # records end at LF only: a raw U+2028 does not split one, a raw control character does not hide one
            ("", json.dumps({"event": "step_update", "step_update": {"text_delta": "hi\u2028bye", "usage": {
                "output_tokens": 403}}}, ensure_ascii=False) + "\n", None),
            ("", '{"event": "result", "result": {"status": "ERROR", "error": "not licensed", "note": "a\tb"}}', "auth"),
        ]
        for log, out, want in cases:
            (self.d / "run.log").write_text(log); (self.d / "stdout.log").write_text(out)
            got = routing.harness_failure(self.d, "agy error: exit 1")
            self.assertEqual(got and got[0], want, (log[:40], out[:40]))
        self.assertEqual(routing.harness_failure(self.d, "agy error: exit 1")[1], "not licensed")

    def test_a_review_counts_only_if_it_saw_the_last_write(self):
        P = "fresh"
        mk = lambda i, **k: self._job_dir(P, i, {"id": i, "project": P, "branch": "feat/f", **k}, k.pop("st", "done"))
        mk("o", role="orchestrator", harness="codex", model="m", started="2026-12-22T10:00:00")
        mk("w", role="implementer", parent="o", harness="agy", model="gemini-4-neon-high",
           started="2026-12-22T10:01:00", finished="2026-12-22T10:05:00")
        for i, m in (("r1", "gpt-6.2-sol"), ("r2", "mai-code-2")):
            mk(i, role="reviewer", parent="o", harness="x", model=m, started="2026-12-22T10:06:00",
               finished="2026-12-22T10:09:00")
        self.assertEqual(server.pipeline_problems(P, "o"), [])
        mk("h", role="implementer", parent="o", harness="codex", model="gpt-6.2-sol", route={"slot": "helper"},
           started="2026-12-22T10:09:30", finished="2026-12-22T10:12:00")  # the helper committed after the review
        self.assertIn("has no successful review after its last turn", " ".join(server.pipeline_problems(P, "o")))

    def test_size_budget_comes_from_the_task_files_size_line(self):
        b = server.size_budget
        self.assertEqual(b("# T\nSize: small — about 150 lines of code plus tests; the rest is text.\n"), 150)
        self.assertEqual(b("- **Size:** about 300–500 lines\n"), 500)
        self.assertEqual(b("Size: 2 files, 1,200 to 1,500 lines\nSize: 10 lines\n"), 1500)  # the first Size line
        for text in ("# T\nno size\n", "Size: small\n", "Size: 3 files\n", "Resize: 100 lines\n", "", None):
            self.assertIsNone(b(text), text)
        self.assertEqual([server.line_kind(p) for p in ("lib/a.py", "tests/helpers.py", "src/x.test.ts", "pkg/x_test.go",
                                                         "test_y.py", "README.md", "docs/guide.html", "config/a.md")],
                         ["code", "tests", "tests", "tests", "tests", "docs", "docs", "docs"])

    def test_a_branch_over_the_size_budget_is_flagged(self):
        P = "sized"
        repo = self.d / "repo"
        repo.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
        env.update(GIT_CONFIG_GLOBAL=str(self.d / "gitconfig"), GIT_CONFIG_NOSYSTEM="1")
        g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True,
                                      env=env).stdout.strip()
        g("init", "-q", "-b", "main"); g("config", "user.name", "t"); g("config", "user.email", "t@example.invalid")
        g("config", "commit.gpgsign", "false")
        (repo / "lib").mkdir()
        (repo / "a.py").write_text("x = 1\n")
        (repo / "lib" / "helper.py").write_text("".join(f"h{i} = {i}\n" for i in range(10)))
        g("add", "."); g("commit", "-qm", "base")
        base = g("rev-parse", "HEAD")
        g("checkout", "-qb", "feat/s")
        (repo / "a.py").write_text("x = 1\n" + "".join(f"y{i} = {i}\n" for i in range(21)))  # 21 lines of code
        (repo / "tests").mkdir()
        (repo / "tests" / "test_a.py").write_text("t\n" * 100)
        (repo / "README.md").write_text("d\n" * 100)
        g("mv", "lib/helper.py", "tests/helper.py")  # numstat names it {lib => tests}/helper.py: one line of tests
        with (repo / "tests" / "helper.py").open("a") as f:
            f.write("h10 = 10\n")
        g("add", "."); g("commit", "-qm", "main implementer, first turn")
        after_main = g("rev-parse", "HEAD")
        g("commit", "-q", "--allow-empty", "-m", "helper")
        g("commit", "-q", "--allow-empty", "-m", "main implementer, resumed after its helper")
        g("checkout", "-q", "main")  # main moves on after the branch left it: not part of the branch
        (repo / "late.py").write_text("z = 0\n" * 50)
        g("add", "."); g("commit", "-qm", "later on main")
        g("checkout", "-q", "feat/s")
        tf = config.LOGS / P / "tasks" / "2026-12-23-s.md"
        tf.parent.mkdir(parents=True)
        def mk(i, st="done", **k):
            self._job_dir(P, i, {"id": i, "project": P, "branch": "feat/s", "repo": str(repo), **k}, st)

        mk("so", role="orchestrator", harness="codex", model="m", inputs=[str(tf)], started="2026-12-22T10:00:00")
        # the main implementer resumed after its helper: its `started` is its last turn, later than the helper's
        mk("sm", role="implementer", parent="so", harness="agy", model="gemini-4-neon-high", head_first=base,
           started="2026-12-22T10:20:00", finished="2026-12-22T10:25:00")
        mk("sh", role="implementer", parent="so", harness="codex", model="gpt-6.2-sol", route={"slot": "helper"},
           head_first=after_main, started="2026-12-22T10:10:00", finished="2026-12-22T10:15:00")
        for i, m in (("sr1", "gpt-6.2-sol"), ("sr2", "mai-code-2")):
            mk(i, role="reviewer", parent="so", harness="x", model=m, started="2026-12-22T10:26:00",
               finished="2026-12-22T10:29:00")

        def check(size):
            tf.write_text(f"# S\nStatus: in-progress\n## Brief (project-owner)\nGoal: x\n{size}\n")
            with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as ex:
                cli.cmd_check(argparse.Namespace(id="so"))
            self.assertEqual(out.getvalue().strip().splitlines(),
                             [f"pipeline rule: {p}" for p in server.pipeline_problems(P, "so")]
                             or ["no pipeline-rule problems"])
            return ex.exception.code, server.pipeline_problems(P, "so")

        code, over = check("Size: small — about 10–13 lines of code plus tests; the rest is text.")
        self.assertEqual((code, len(over)), (1, 1))  # once per branch, the whole branch since it left main
        self.assertEqual(over[0], "branch feat/s is over the size budget: 21 changed lines of code since the base "
                                  "branch (added + deleted; tests 101 and docs 100 not counted) > 19 = 1.5 × 13 from "
                                  "the task file's `Size:` line; escalate to the project-owner before reporting")
        self.assertEqual(check("Size: about 14 lines"), (0, []))  # 21 ≤ 1.5 × 14; main's later 50 lines not counted
        self.assertEqual(check("Pipeline: light"), (0, []))  # no Size line
        self.assertEqual(check("Size: small"), (0, []))  # no line count in it

    def _task(self, P, root):
        """A task file and its orchestrator job (done): (task file, orchestrator folder)."""
        tf = config.LOGS / P / "tasks" / "2026-12-24-t.md"
        tf.parent.mkdir(parents=True)
        return tf, self._job_dir(P, root, {"id": root, "project": P, "role": "orchestrator", "harness": "codex",
                                           "model": "m", "inputs": [str(tf)], "started": "2026-12-22T10:00:00"}, "done")

    def test_a_heavier_pipeline_than_the_hint_needs_an_upgrade_line(self):
        """AC1: the orchestrator may run the hint or something smaller; something heavier needs `upgrade: <reason>`."""
        P = "hinted"
        tf, o = self._task(P, "ho")
        brief = "# H\n## Brief (project-owner)\nGoal: x\n- **Pipeline hint:** standard (it changes a server rule)\n"
        tf.write_text(brief + "### Pipeline\nPipeline: explore:1 > design:pair > implement:single > review:triple > fix:2\n")
        want = ("the pipeline `explore:1 > design:pair > implement:single > review:triple > fix:2` is heavier than the "
                "brief's `Pipeline hint: explore:1 > design:single > implement:single > review:pair > fix:2` "
                "(design:pair, review:triple) but progress.md has no `upgrade: <reason>` line")
        self.assertEqual(server.pipeline_problems(P, "ho"), [want])
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as ex:
            cli.cmd_check(argparse.Namespace(id="ho"))
        self.assertEqual((ex.exception.code, out.getvalue().strip()), (1, f"pipeline rule: {want}"))
        (o / "progress.md").write_text("10:00 explore — 1 brief\n10:02 upgrade: the server rule needs a design pair\n")
        self.assertEqual(server.pipeline_problems(P, "ho"), [])
        for progress in ("10:02 upgrade:\n", "10:02 upgrade:\n10:05 explore — 1 brief\n"):  # no reason on its line
            (o / "progress.md").write_text(progress)
            self.assertEqual(server.pipeline_problems(P, "ho"), [want], progress)
        # an earlier orchestrator of the same task that was forced (and cancelled) does not exempt this one
        self._job_dir(P, "20261224-000000-orchestrator-old0", {"id": "20261224-000000-orchestrator-old0", "project": P,
                                                               "role": "orchestrator", "pipeline": pipeline.PRESETS["light"],
                                                               "inputs": [str(tf)]}, "cancelled")
        self.assertEqual(server.pipeline_problems(P, "ho"), [want])
        for text in (brief + "### Pipeline\nPipeline: light\n",  # smaller than the hint
                     "# H\nPipeline: heavy\n" + brief,  # forced in the brief: never compared with the hint
                     brief.replace("standard", "nonsense") + "### Pipeline\nPipeline: heavy\n"):  # no valid hint
            tf.write_text(text)
            self.assertEqual(server.pipeline_problems(P, "ho"), [], text)

    def test_one_model_through_two_harnesses_is_one_model(self):
        c = routing.canonical_model
        self.assertEqual({c("gemini-4-neon-high"), c("github-copilot/gemini-4-neon"), c("gemini-4-neon#high"),
                          c("gemini-4-neon:xhigh"), c(" Gemini-4-Neon ")}, {"gemini-4-neon"})
        self.assertEqual(c("gpt-6.2-sol"), c("github-copilot/gpt-6.2-sol#high"))
        self.assertEqual(c("claude-opus-5-5"), c("github-copilot/claude-opus-5.5"))
        self.assertEqual((c("claude-haiku-4-5-20251001"), c("gpt-5-2025-08-07"), c("m-thinking-high")),
                         ("claude-haiku-4.5", "gpt-5", "m"))
        self.assertNotEqual(c("gpt-6.2-codex-max"), c("gpt-6.2-codex"))  # -max names a model, #max is an effort
        self.assertEqual(c("gpt-6.2-codex#max"), "gpt-6.2-codex")
        self.assertNotEqual(c("gemini-4-neon"), c("gemini-4-hydrogen"))
        self.assertEqual((c("qwen3:8b"), c(None), c("")), ("qwen3:8b", "", ""))
        self.assertEqual(routing.family("github-copilot/gemini-4-neon#high"), "google")

    def test_reviewer_slots_never_get_the_same_model_through_another_harness(self):
        P = "canon"
        rules = {"constraints": {"reviewer.second": {"not_same_model_as": "reviewer.main"},
                                 "reviewer.third": {"not_same_model_as": ["reviewer.main", "reviewer.second"]}},
                 "roles": {"reviewer": {"third": [{"harness": "opencode", "model": "gpt-6.2-sol"},
                                                  {"harness": "opencode", "model": "gemini-4-neon"},
                                                  {"harness": "opencode", "model": "grok-4.7"}],
                                        "second": [{"harness": "opencode", "model": "github-copilot/gpt-6.2-sol"},
                                                   {"harness": "agy", "model": "gemini-4-neon-high"}]}}}
        base = {"project": P, "role": "reviewer", "parent": "o", "branch": "feat/x"}
        self._job_dir(P, "r1", {**base, "id": "r1", "harness": "codex", "model": "gpt-6.2-sol",
                                "route": {"slot": "main"}}, "running")
        second = {**base, "id": "r2", "harness": "auto", "model": "reviewer.second", "route": {"slot": "second"}}
        third = {**base, "id": "r3", "harness": "auto", "model": "reviewer.third", "route": {"slot": "third"}}
        cfg = {"name": P, "repo": str(TMP / "canon-repo")}
        old = routing.routing
        routing.routing = lambda: rules
        try:
            c, _ = routing.pick_route(second, cfg, [])  # codex Sol is bound: opencode Sol is the same model
            self.assertEqual((c["harness"], c["model"]), ("agy", "gemini-4-neon-high"))
            self._job_dir(P, "r2", {**second, "harness": "agy", "model": "gemini-4-neon-high"}, "running")
            self.assertEqual(routing.route_problems(third, {"model": "gpt-6.2-sol"}), "same model as reviewer.main")
            self.assertEqual(routing.route_problems(third, {"model": "github-copilot/gemini-4-neon#high"}),
                             "same model as reviewer.second")
            c, _ = routing.pick_route(third, cfg, [])
            self.assertEqual((c["harness"], c["model"]), ("opencode", "grok-4.7"))
            # the other way round: main falls back after both others are bound
            main = {**base, "id": "r0", "harness": "auto", "model": "reviewer.main", "route": {"slot": "main"}}
            self.assertEqual(routing.route_problems(main, {"model": "github-copilot/gemini-4-neon"}),
                             "same model as reviewer.second")
        finally:
            routing.routing = old

    def test_reviewer_rules_count_a_model_once_whatever_harness_ran_it(self):
        P = "canon2"
        mk = lambda i, **k: self._job_dir(P, i, {"id": i, "project": P, "branch": "feat/f", **k}, "done")
        mk("o", role="orchestrator", harness="codex", model="m", started="2026-12-22T10:00:00")
        mk("w", role="implementer", parent="o", harness="claude-code", model="claude-opus-5-5",
           started="2026-12-22T10:01:00", finished="2026-12-22T10:05:00")
        rv = lambda i, h, m: mk(i, role="reviewer", parent="o", harness=h, model=m, started="2026-12-22T10:06:00",
                                finished="2026-12-22T10:09:00")
        rv("r1", "agy", "gemini-4-hydrogen-xhigh")
        rv("r2", "opencode", "github-copilot/gemini-4-hydrogen")
        self.assertIn("was reviewed by 1 model(s) of another family", " ".join(server.pipeline_problems(P, "o")))
        rv("r3", "codex", "gpt-6.2-sol")
        self.assertEqual(server.pipeline_problems(P, "o"), [])
        rv("r4", "opencode", "gpt-6.2-sol")
        old = server.change_size
        server.change_size = lambda w: (16, 500)
        try:  # a large change: four reviewer jobs, but only two models
            self.assertIn("reviewed by 2 model(s) of another family; use review:triple", " ".join(server.pipeline_problems(P, "o")))
            rv("r5", "opencode", "mai-code-2")
            self.assertEqual(server.pipeline_problems(P, "o"), [])
        finally:
            server.change_size = old

    @staticmethod
    def _ran(h, m, *models):
        """Runs of a job routed to h/m whose harness reported these (model, output tokens), the first named one as the
        model that ran the session (primary_model)."""
        primary = next((x for x, _ in models if x), None)
        return [{"turn": 1, "harness": h, "model": m, "seconds": 5, "status": "done", "input": 10, "cached": 0,
                 "output": sum(o for _, o in models), "cost_usd": 0.0, **({"primary_model": primary} if primary else {}),
                 "models": [{"model": x, "provider": None, "input": 5, "cached": 0, "output": o, "cost_usd": 0.0}
                            for x, o in models]}]

    def test_a_reviewer_counts_once_as_the_model_it_reported(self):
        self.assertEqual(routing.job_model({"harness": "opencode", "model": "mai-code-2",
                                            "runs": self._ran("opencode", "mai-code-2", ("gpt-6.2-sol", 50))}),
                         "gpt-6.2-sol")
        opus = self._ran("claude-code", "claude-opus-5-5", ("claude-opus-5-5", 300), ("claude-haiku-4-5-20251001", 100))
        self.assertEqual(routing.job_model({"harness": "claude-code", "model": "claude-opus-5-5", "runs": opus}),
                         "claude-opus-5.5")  # the model that did most of the work, not every model it named
        fell_back = self._ran("opencode", "grok-4.7", ("grok-4.7", 9))  # an earlier attempt on another candidate
        self.assertEqual(routing.job_model({"harness": "codex", "model": "gpt-6.2-sol", "runs": fell_back}), "gpt-6.2-sol")
        P = "seen"
        mk = lambda i, **k: self._job_dir(P, i, {"id": i, "project": P, "branch": "feat/f", **k}, "done")
        mk("o", role="orchestrator", harness="codex", model="m", started="2026-12-22T10:00:00")
        mk("w", role="implementer", parent="o", harness="agy", model="gemini-4-neon-high",
           started="2026-12-22T10:01:00", finished="2026-12-22T10:05:00")
        rv = lambda i, h, m, runs=(): mk(i, role="reviewer", parent="o", harness=h, model=m, runs=list(runs),
                                         started="2026-12-22T10:06:00", finished="2026-12-22T10:09:00")
        problems = lambda: " ".join(server.pipeline_problems(P, "o"))
        rv("r1", "claude-code", "claude-opus-5-5", opus)  # Opus with Haiku inside: one reviewer, one model
        self.assertIn("was reviewed by 1 model(s) of another family", problems())
        rv("r2", "opencode", "kimi-k3.1-pro", self._ran("opencode", "kimi-k3.1-pro", ("claude-opus-5-5", 40)))
        self.assertIn("was reviewed by 1 model(s) of another family", problems())  # routed as Kimi, ran Opus
        rv("r3", "codex", "gpt-6.2-sol")
        self.assertEqual(server.pipeline_problems(P, "o"), [])
        old = server.change_size
        server.change_size = lambda w: (16, 500)
        try:  # a large change: three reviewer jobs, two models (Opus twice, Sol)
            self.assertIn("reviewed by 2 model(s) of another family; use review:triple", problems())
            rv("r4", "opencode", "mai-code-2", self._ran("opencode", "mai-code-2", ("gpt-6.2-sol", 50)))
            self.assertIn("reviewed by 2 model(s) of another family; use review:triple", problems())  # routed as MAI, ran Sol
            rv("r5", "opencode", "grok-4.7")  # names no model: counts as routed
            self.assertEqual(server.pipeline_problems(P, "o"), [])
        finally:
            server.change_size = old
        # the family of a writer that reported another model than its route: Sol no longer counts as foreign
        jobs.save_job(config.JOBS / P / "w", {"id": "w", "project": P, "branch": "feat/f", "role": "implementer",
                                              "parent": "o", "harness": "opencode", "model": "grok-4.7",
                                              "started": "2026-12-22T10:01:00", "finished": "2026-12-22T10:05:00",
                                              "runs": self._ran("opencode", "grok-4.7", ("gpt-6.3-astra", 70))})
        self.assertEqual(server.pipeline_problems(P, "o"), [])  # Opus and Grok are foreign to an OpenAI writer
        (config.JOBS / P / "r5" / "status").write_text("failed")
        self.assertIn("was reviewed by 1 model(s) of another family than its own (openai)", problems())

    def test_a_job_counts_as_its_latest_successful_run(self):
        job = {"harness": "opencode", "model": "mai-code-2", "effort": "high"}
        run = lambda turn, status, *models, **k: {**self._ran("opencode", "mai-code-2", *models)[0], "effort": "high",
                                                  "turn": turn, "status": status, **k}
        sol = run(1, "done", ("gpt-6.2-sol", 900))
        jm = lambda *runs: routing.job_model({**job, "runs": list(runs)})
        self.assertEqual(jm(sol), "gpt-6.2-sol")
        # the latest successful run decides, however much an older turn did
        self.assertEqual(jm(sol, run(2, "done")), "mai-code-2")  # it named no model: the route
        self.assertEqual(jm(sol, run(2, "done", ("kimi-k3.1-pro", 0))), "kimi-k3.1-pro")  # named, even without tokens
        self.assertEqual(jm(sol, run(2, "failed", ("grok-4.7", 5)), run(3, "interrupted", ("grok-4.7", 5))), "gpt-6.2-sol")
        self.assertEqual(jm(run(1, "done", ("gpt-6.2-sol", 2), ("grok-4.7", 900))), "gpt-6.2-sol")  # never token volume
        unmarked = {k: v for k, v in run(1, "done", ("gpt-6.2-sol", 50)).items() if k != "primary_model"}
        self.assertEqual(jm(unmarked), "mai-code-2")  # models without a primary one: the route
        self.assertEqual(jm(run(1, "done", ("grok-4.7", 200), effort="medium")), "mai-code-2")  # an earlier candidate
        self.assertEqual(jm(), "mai-code-2")
        # the pipeline: a re-review after the final write counts as what that turn ran, not as the longer first turn
        P = "latest"
        mk = lambda i, **k: self._job_dir(P, i, {"id": i, "project": P, "branch": "feat/f", "parent": "o", **k}, "done")
        mk("o", role="orchestrator", harness="codex", model="m", started="2026-12-22T10:00:00", parent=None)
        mk("w", role="implementer", harness="claude-code", model="claude-opus-5-5", started="2026-12-22T10:01:00",
           finished="2026-12-22T10:20:00")
        rv = lambda i, h, m, runs, **k: mk(i, role="reviewer", harness=h, model=m, runs=runs, started="2026-12-22T10:21:00",
                                           finished="2026-12-22T10:25:00", **k)
        reviewer = rv("a", "opencode", "mai-code-2", [sol], effort="high", turn=2)
        r = jobs.load_job(reviewer)
        rv("b", "opencode", "mai-code-2", [run(1, "done")], effort="high")
        self.assertIn("was reviewed by 1 model(s) of another family", " ".join(server.pipeline_problems(P, "o")))
        stale = run(2, "done", ("gpt-6.2-sol", 900), started="2026-12-22T10:10:00")
        jobs.save_job(reviewer, {**r, "runs": [sol, stale]})
        self.assertIn("was reviewed by 1 model(s) of another family", " ".join(server.pipeline_problems(P, "o")))
        current = run(2, "done", ("mai-code-2", 30), started="2026-12-22T10:21:00")
        jobs.save_job(reviewer, {**r, "runs": [sol, current]})
        self.assertIn("was reviewed by 1 model(s) of another family", " ".join(server.pipeline_problems(P, "o")))
        rv("c", "codex", "gpt-6.2-sol", [])
        self.assertEqual(server.pipeline_problems(P, "o"), [])

    def _review_repo(self):
        """A repo on branch feat/r and commit(path, lines) → new head (appends `lines` lines of code to path)."""
        repo = self.d / "rrepo"
        repo.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
        env.update(GIT_CONFIG_GLOBAL=str(self.d / "gitconfig"), GIT_CONFIG_NOSYSTEM="1")
        g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True,
                                      env=env).stdout.strip()
        g("init", "-q", "-b", "main")
        for k, v in (("user.name", "t"), ("user.email", "t@example.invalid"), ("commit.gpgsign", "false")):
            g("config", k, v)

        def commit(path, lines):
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            with (repo / path).open("a") as f:
                f.write("".join(f"v{i} = {i}\n" for i in range(lines)))
            g("add", ".")
            g("commit", "-qm", f"{path} +{lines}")
            return g("rev-parse", "HEAD")
        commit("lib/a.py", 1)
        g("checkout", "-qb", "feat/r")
        return repo, commit

    @staticmethod
    def _review_jobs(P, repo):
        """run(turn, minute, head, scope=None, status="done", **k) → a run record (3 minutes long); put(id, role,
        model, runs, st="done", results={turn: text}, **job fields) writes the job on feat/r."""
        T = lambda m: f"2026-12-22T10:{m:02d}:00"
        run = lambda turn, a, head, scope=None, status="done", **k: {
            "turn": turn, "harness": "x", "started": T(a), "finished": T(a + 3), "status": status, "head": head,
            **({"scope": scope} if scope else {}), **k}

        def put(i, role, model, runs, st="done", results=None, **k):
            d = config.JOBS / P / i
            (d / "history").mkdir(parents=True, exist_ok=True)
            last = runs[-1]
            jobs.save_job(d, {"id": i, "project": P, "branch": "feat/r", "repo": str(repo), "parent": "o", "role": role,
                              "harness": "x", "model": model, "turn": last["turn"], "started": last["started"],
                              "finished": last["finished"], "runs": [dict(r, model=model) for r in runs], **k})
            (d / "status").write_text(st)
            for t, text in (results or {}).items():
                (d / "history" / f"turn-{t}-result.md").write_text(text + "\nSTATUS: done\n")
        return run, put

    def test_targeted_rereview_rule(self):
        """AC2 / addendum C: after a fix, each reviewer whose blocker or major it fixed confirms it on the final head;
        the others rerun only when the diff from the last head a foreign pair fully reviewed has more than 80 lines of
        code or adds a path outside planned-paths.txt. Decided from runs (heads, scope) and git only."""
        P = "rereview"
        repo, commit = self._review_repo()
        run, put = self._review_jobs(P, repo)
        led = config.JOBS / P / "o" / "outcomes.jsonl"
        problems = lambda: server.pipeline_problems(P, "o")
        put("o", "orchestrator", "m", [run(1, 0, None)], branch=None)
        h1, h2 = commit("lib/a.py", 40), commit("lib/a.py", 10)
        writes = [run(1, 1, h1), run(2, 20, h2)]
        put("w", "implementer", "gemini-4-neon-high", writes, results={2: "[F1] fixed in abc1234"})
        r1 = [run(1, 6, h1)]
        put("r1", "reviewer", "gpt-6.2-sol", r1, results={1: "- [F1] blocker `lib/a.py:3` — wrong"})
        put("r2", "reviewer", "mai-code-2", [run(1, 6, h1)], results={1: "- [F1] minor — name"})
        # unconfirmed: r1's blocker was fixed after its review; r2 has only a minor and is never asked
        got = problems()
        self.assertEqual(len(got), 2, got)
        self.assertEqual(got[0], f"implementer w on feat/r has no successful review after its last turn (10 lines of "
                                 f"code since the last fully reviewed head {h1[:7]})")
        self.assertIn("reviewer r1 (gpt-6.2-sol) raised [F1] blocker and has no done turn after the last write; reply "
                      "to it: verify the fix of F1 and the lines it touched (10 lines of code", got[1])
        put("r1", "reviewer", "gpt-6.2-sol", r1 := r1 + [run(2, 26, h2)])  # its verification turn on the final head
        self.assertEqual(problems(), [])  # confirmed: r2 is not rerun
        # cumulative fixes: 10 + 70 = 80 lines since h1 is still targeted; one more line is not
        h3 = commit("lib/a.py", 70)
        put("w", "implementer", "gemini-4-neon-high", writes := writes + [run(3, 30, h3)])
        put("r1", "reviewer", "gpt-6.2-sol", r1 := r1 + [run(3, 34, h3)])
        self.assertEqual(problems(), [])
        h4 = commit("lib/a.py", 1)
        put("w", "implementer", "gemini-4-neon-high", writes := writes + [run(4, 40, h4)])
        put("r1", "reviewer", "gpt-6.2-sol", r1 := r1 + [run(4, 44, h4)])
        self.assertEqual(problems(), [f"implementer w on feat/r needs a full re-review after the last write by at least "
                                      f"2 models of another family than google (has 0): 81 lines of code since the last "
                                      f"fully reviewed head {h1[:7]}; a targeted re-review (`agent reply`) allows 80 lines "
                                      "of code and no added path outside planned-paths.txt (new test files excepted)"])
        put("r1", "reviewer", "gpt-6.2-sol", r1 := r1 + [run(5, 48, h4, "full")])
        self.assertIn("(has 1)", " ".join(problems()))
        put("r2", "reviewer", "mai-code-2", r2 := [run(1, 6, h1), run(2, 48, h4, "full")])
        self.assertEqual(problems(), [])  # a fresh full pair at the same head
        # a new path outside the plan forces a full pair even with one line; listed exactly, it does not; a new test
        # file never does (m2: it is neither listed nor named)
        (repo / "tests").mkdir()
        (repo / "tests" / "test_new.py").write_text("t = 1\n")  # committed with docs/new.md
        h5 = commit("docs/new.md", 1)
        put("w", "implementer", "gemini-4-neon-high", writes := writes + [run(5, 52, h5)])
        put("r1", "reviewer", "gpt-6.2-sol", r1 := r1 + [run(6, 56, h5)])
        self.assertIn(f"0 lines of code since the last fully reviewed head {h4[:7]}; added outside the plan: "
                      "docs/new.md; a targeted re-review", " ".join(problems()))
        (config.JOBS / P / "o" / "planned-paths.txt").write_text("docs/new\ndocs/new.md\n")
        self.assertEqual(problems(), [])
        # a reviewer that ended blocked is continued until a later turn ends done on the final head: a queued or
        # failed retry does not clear it (ce6f F2); the message carries the diff since the last fully reviewed head
        blocked = ["implementer w on feat/r: reviewer r2 (mai-code-2) ended its last turn blocked; continue it with "
                   f"`agent reply` until it ends done on the final head (0 lines of code since the last fully reviewed "
                   f"head {h4[:7]})"]
        put("r2", "reviewer", "mai-code-2", r2 + [run(3, 56, h5, status="blocked")], st="blocked")
        self.assertEqual(problems(), blocked)
        (config.JOBS / P / "r2" / "status").write_text("queued")  # `agent reply` queued the retry
        self.assertEqual(problems(), blocked)
        put("r2", "reviewer", "mai-code-2", r2 + [run(3, 56, h5, status="blocked"), run(4, 57, h5, status="failed")],
            st="failed")
        self.assertEqual(problems(), blocked)
        put("r2", "reviewer", "mai-code-2", r2 + [run(3, 56, h5, status="blocked"), run(4, 57, h5)])
        self.assertEqual(problems(), [])
        put("r2", "reviewer", "mai-code-2", r2)
        # (c): the final head is seen by a live reviewer of another family, not only by one of the writer's family
        led.write_text(json.dumps({"ref": "r1#F1", "outcome": "rejected", "note": "x"}) + "\n")
        put("r1", "reviewer", "gpt-6.2-sol", r1[:-1])
        put("g", "reviewer", "gemini-4-hydrogen", [run(1, 56, h5)])
        self.assertEqual(problems(), [f"implementer w on feat/r: no reviewer of another family than google has a done "
                                      f"turn after the last write (0 lines of code since the last fully reviewed head "
                                      f"{h4[:7]})"])
        put("r1", "reviewer", "gpt-6.2-sol", r1)
        self.assertEqual(problems(), [])
        # duplicates confirm too, unless their target is rejected or deferred; deferred majors and minors never do
        # (raised in r2's full turn on h4: findings of its turn 1 count as confirmed by that turn, M2)
        put("r2", "reviewer", "mai-code-2", r2, results={2: "- [F2] major — same\n- [F3] major — x"})
        led.write_text("".join(json.dumps(o) + "\n" for o in (
            {"ref": "r1#F1", "outcome": "fixed"}, {"ref": "r2#F2", "outcome": "duplicate", "same_as": "r1#F1"},
            {"ref": "r2#F3", "outcome": "deferred"})))
        self.assertEqual(len(problems()), 1)
        self.assertIn("reviewer r2 (mai-code-2) raised [F2] major and has no done turn", problems()[0])
        led.write_text("".join(json.dumps(o) + "\n" for o in (
            {"ref": "r1#F1", "outcome": "deferred"}, {"ref": "r2#F2", "outcome": "duplicate", "same_as": "r1#F1"},
            {"ref": "r2#F3", "outcome": "deferred"})))
        self.assertEqual(problems(), [])
        # a large change needs three full reviews by models of another family over the branch (a fresh pair is
        # enough after that); a third of the writer's family does not count
        with patch.object(server, "change_size", lambda w: (16, 500)):
            self.assertIn("is a large change (16 files, 500 lines) reviewed by 2 model(s) of another family; use "
                          "review:triple (at least 3 of another family than google)", " ".join(problems()))
            put("g", "reviewer", "gemini-4-hydrogen", [run(1, 56, h5)])
            self.assertIn("is a large change", " ".join(problems()))
            put("k", "reviewer", "kimi-k3.1-pro", [run(1, 9, h1)])
            self.assertEqual(problems(), [])

    def test_review_evidence_is_per_turn_and_per_branch(self):
        """Round 1 regressions of the review rule: each count uses the model the qualifying turn ran (ce6f F1); a fresh
        turn started after the last write as well as on the head (ce6f F8); the delta is named also next to a fresh
        full pair (ce6f F8); a large change is measured from the base branch (ce6f F4); an explicit `head: None` on
        a recorded run is kept (3394 F7)."""
        P = "evidence"
        repo, commit = self._review_repo()
        run, put = self._review_jobs(P, repo)
        problems = lambda: server.pipeline_problems(P, "o")
        put("o", "orchestrator", "m", [run(1, 0, None)], branch=None)
        h1, h2 = commit("lib/a.py", 40), commit("lib/a.py", 10)
        put("w", "implementer", "gemini-4-neon-high", [run(1, 1, h1), run(2, 20, h2)])
        sol = {"primary_model": "gpt-6.2-sol"}
        put("ra", "reviewer", "kimi-k3.1-pro", [run(1, 6, h1, **sol)])
        # rb ran Sol for its full review of h1, then MAI for a targeted check of h2: never a pair at h1
        put("rb", "reviewer", "kimi-k3.1-pro", [run(1, 6, h1, **sol), run(2, 26, h2, primary_model="mai-code-2")])
        self.assertIn("was reviewed by 1 model(s) of another family than its own (google)", " ".join(problems()))
        put("ra", "reviewer", "mai-code-2", [run(1, 6, h1)])
        self.assertEqual(problems(), [])
        # a turn on the current head that started before the last write is not fresh (the write made no commit)
        put("w", "implementer", "gemini-4-neon-high", [run(1, 1, h1), run(2, 20, h2), run(3, 30, h2)])
        self.assertEqual(problems(), [f"implementer w on feat/r has no successful review after its last turn (10 lines "
                                      f"of code since the last fully reviewed head {h1[:7]})"])
        # a fresh full pair on the final head; a third reviewer still owes a confirmation, with the delta named
        put("w", "implementer", "gemini-4-neon-high", [run(1, 1, h1), run(2, 20, h2)])
        put("ra", "reviewer", "mai-code-2", [run(1, 6, h1), run(2, 26, h2, "full")])
        put("rb", "reviewer", "gpt-6.2-sol", [run(1, 6, h1), run(2, 26, h2, "full")])
        put("rc", "reviewer", "kimi-k3.1-pro", [run(1, 6, h1)], results={1: "- [F1] major — x"})
        self.assertEqual(problems(), [f"implementer w on feat/r: reviewer rc (kimi-k3.1-pro) raised [F1] major and has "
                                      f"no done turn after the last write; reply to it: verify the fix of F1 and the "
                                      f"lines it touched (10 lines of code since the last fully reviewed head {h1[:7]})"])
        # the large-change size covers the whole branch, also for a writer job that resumed it at its last head
        self.assertEqual(server.change_size({"repo": str(repo), "branch": "feat/r", "head_first": h2}), (1, 50))
        self.assertEqual(server.change_size({"branch": "feat/r", "head_first": h2, "repo": str(self.d / "none")}), None)
        # an explicit head of None (a turn whose work directory was gone) is never back-filled from the job
        job = {"harness": "x", "model": "m", "turn": 2, "started": "s", "head_before": h1, "head_after": h2,
               "runs": [{"turn": 2, "harness": "x", "model": "m", "started": "s", "status": "failed", "head": None}]}
        self.assertIsNone(server.turn_records(job, "failed")[-1]["head"])

    def test_a_resolved_block_stays_resolved(self):
        """Round 2 (ce6f F9, 3394 F8): a block a later done turn cleared is not revived by later writes, and cancelled
        or rejected reviewers are skipped; the freshness rules still apply on their own."""
        P = "resolved"
        repo, commit = self._review_repo()
        run, put = self._review_jobs(P, repo)
        problems = lambda: server.pipeline_problems(P, "o")
        put("o", "orchestrator", "m", [run(1, 0, None)], branch=None)
        h1 = commit("lib/a.py", 10)
        put("w", "implementer", "gemini-4-neon-high", [run(1, 1, h1)])
        put("r1", "reviewer", "gpt-6.2-sol", [run(1, 6, h1)])
        put("r2", "reviewer", "mai-code-2", [run(1, 6, h1, status="blocked"), run(2, 10, h1, "full")])
        self.assertEqual(problems(), [])
        h2 = commit("lib/a.py", 2)
        put("w", "implementer", "gemini-4-neon-high", [run(1, 1, h1), run(2, 20, h2)])
        put("r1", "reviewer", "gpt-6.2-sol", [run(1, 6, h1), run(2, 26, h2)])  # a targeted re-review of the fix
        self.assertEqual(problems(), [])
        for st in ("cancelled", "rejected"):
            put("r3", "reviewer", "kimi-k3.1-pro", [run(1, 26, h2, status="blocked")], st=st)
            self.assertEqual(problems(), [])
        (config.JOBS / P / "r3" / "status").write_text("blocked")
        self.assertEqual(len(problems()), 1)  # the same turn of a live reviewer still holds
        put("r1", "reviewer", "gpt-6.2-sol", [run(1, 6, h1)])
        self.assertIn("has no successful review after its last turn", problems()[0])

    def test_a_confirmed_finding_is_not_asked_again(self):
        """M2 (external review): on fix round 2 only the reviewer whose finding that round fixed confirms it. A finding
        counts as confirmed by a later done turn of its reviewer whose last write before it came after the finding's
        turn, on that write's head; never by a reply on the same head before the fix, a failed retry, a turn on a stale
        head, or the turn that raised it (a new finding on a confirmation turn waits for the next one); nor after a
        writer turn that kept the finding's head (blocked, no commit) or recorded none (reviewer d66c F1)."""
        P = "confirmed"
        repo, commit = self._review_repo()
        run, put = self._review_jobs(P, repo)
        problems = lambda: server.pipeline_problems(P, "o")
        asked = lambda: [re.search(r"reviewer (\S+) .* raised (.*) and has no done turn", p).groups()
                         for p in problems() if " raised " in p]
        put("o", "orchestrator", "m", [run(1, 0, None)], branch=None)
        h1, h2 = commit("lib/a.py", 40), commit("lib/a.py", 10)
        writes = [run(1, 1, h1), run(2, 20, h2)]
        f1 = {1: "- [F1] major `lib/a.py:3` — wrong"}
        # round 1: r1's F1 fixed on h2 and confirmed there; r2's verification turn on h2 finds a regression, F2
        put("r1", "reviewer", "gpt-6.2-sol", [run(1, 6, h1), run(2, 26, h2)], results={**f1, 2: "F1: confirmed — ok"})
        put("r2", "reviewer", "mai-code-2", r2 := [run(1, 6, h1), run(2, 26, h2)], results={2: "- [F2] major — regression"})
        # round 2: F2 fixed on h3; only r2 confirms
        h3 = commit("lib/a.py", 5)
        put("w", "implementer", "gemini-4-neon-high", writes + [run(3, 30, h3)])
        self.assertEqual(asked(), [("r2", "[F2] major")])
        put("r2", "reviewer", "mai-code-2", r2 + [run(3, 34, h3)])
        self.assertEqual(problems(), [])
        for name, turns, st, results in (
                ("a reply on the same head before the fix", [run(1, 6, h1), run(2, 12, h1)], "done", f1),
                ("a failed retry", [run(1, 6, h1), run(2, 26, h2, status="failed")], "failed", f1),
                ("a stale head", [run(1, 6, h1), run(2, 26, h1)], "done", f1),
                ("a new finding on the confirmation turn", [run(1, 6, h1), run(2, 26, h2)], "done",
                 {**f1, 2: "F1: confirmed — ok\n- [F3] major — regression"})):
            put("r1", "reviewer", "gpt-6.2-sol", turns, st=st, results=results)
            self.assertEqual(asked(), [("r1", "[F3] major" if "new finding" in name else "[F1] major")], name)
            self.assertEqual(len(problems()), 1, name)
        # a writer turn that ended blocked, made no commit or recorded no head is no fix: r1's done reply after it
        # does not confirm F1 when the real fix lands on h2 and only r2 sees it; nor does a turn without a head
        noted = {**f1, 2: "F1: noted"}
        for name, w2, turns in (
                ("a blocked writer turn", run(2, 10, h1, status="blocked"), [run(1, 6, h1), run(2, 14, h1)]),
                ("a writer turn without a commit", run(2, 10, h1), [run(1, 6, h1), run(2, 14, h1)]),
                ("a writer turn without a head", run(2, 10, None, status="failed"), [run(1, 6, h1), run(2, 14, h1)]),
                ("a reply without a head", run(2, 10, h1), [run(1, 6, h1), run(2, 26, None)]),
                ("a finding without a head", run(2, 10, h1), [run(1, 6, None), run(2, 26, h2)])):
            put("w", "implementer", "gemini-4-neon-high", [run(1, 1, h1), w2, run(3, 20, h2), run(4, 30, h3)])
            put("r1", "reviewer", "gpt-6.2-sol", turns, results=noted)
            self.assertEqual(asked(), [("r1", "[F1] major")], name)
        # its reply on the fix's head h2 confirms F1, also after h3
        put("r1", "reviewer", "gpt-6.2-sol", [run(1, 6, h1), run(2, 14, h1), run(3, 26, h2)],
            results={**noted, 3: "F1: confirmed — ok"})
        self.assertEqual(problems(), [])

    def test_routing_avoids_the_model_a_sibling_reported(self):
        P = "seenr"
        rules = {"constraints": {"reviewer.main": {"other_family_than": "implementer.main"},
                                 "reviewer.second": {"not_same_model_as": "reviewer.main"}}}
        base = {"project": P, "parent": "o", "branch": "feat/x"}
        self._job_dir(P, "w", {**base, "id": "w", "role": "implementer", "harness": "opencode", "model": "grok-4.7",
                               "runs": self._ran("opencode", "grok-4.7", ("claude-opus-5-5", 90))}, "done")
        self._job_dir(P, "r1", {**base, "id": "r1", "role": "reviewer", "harness": "opencode", "model": "mai-code-2",
                                "route": {"slot": "main"}, "turn": 2,
                                "runs": self._ran("opencode", "mai-code-2", ("gpt-6.2-sol", 50))}, "running")
        main = {**base, "id": "r0", "role": "reviewer", "harness": "auto", "model": "reviewer.main", "route": {"slot": "main"}}
        second = {**base, "id": "r2", "role": "reviewer", "harness": "auto", "model": "reviewer.second",
                  "route": {"slot": "second"}}
        old = routing.routing
        routing.routing = lambda: rules
        try:
            self.assertEqual(routing.route_problems(main, {"model": "claude-sonnet-5-5"}),
                             "same model family as implementer.main")  # the writer ran Opus, not Grok
            self.assertIsNone(routing.route_problems(main, {"model": "grok-4.7"}))
            self.assertEqual(routing.route_problems(second, {"model": "gpt-6.2-sol"}), "same model as reviewer.main")
            # main runs its turn 2 on its route, or waits to: MAI is held too, whatever turn 1 ran
            for status in ("running", "queued", "interrupted"):
                (config.JOBS / P / "r1" / "status").write_text(status)
                self.assertEqual(routing.route_problems(second, {"model": "mai-code-2"}), "same model as reviewer.main")
            sibling = config.JOBS / P / "r1"
            finished = json.loads((sibling / "job.json").read_text())
            finished["runs"].append({**finished["runs"][0], "turn": 2})
            jobs.save_job(sibling, finished)
            (sibling / "status").write_text("done")  # finished without a session: only what it ran
            self.assertIsNone(routing.route_problems(second, {"model": "mai-code-2"}))
            self.assertEqual(routing.route_problems(second, {"model": "gpt-6.2-sol"}), "same model as reviewer.main")
            # with its session `agent reply` can resume it on MAI: held while it is done, blocked, failed or timed out
            jobs.save_job(sibling, {**finished, "session": "ses_1"})
            for status in ("done", "blocked", "failed", "timeout"):
                (sibling / "status").write_text(status)
                self.assertEqual(routing.route_problems(second, {"model": "mai-code-2"}), "same model as reviewer.main",
                                 status)
            for status in ("cancelled", "rejected"):  # a reply never continues these
                (sibling / "status").write_text(status)
                self.assertIsNone(routing.route_problems(second, {"model": "mai-code-2"}), status)
        finally:
            routing.routing = old

    def test_a_helper_model_never_becomes_the_reviewer(self):
        ev = lambda *es: "\n".join(json.dumps(e) for e in es)
        cc = usage.run_usage("claude-code", ev(
            {"type": "system", "subtype": "init", "session_id": "s", "model": "claude-opus-5-5"},
            {"type": "result", "total_cost_usd": 0.5, "usage": {"input_tokens": 10, "output_tokens": 1000},
             "modelUsage": {"claude-opus-5-5": {"inputTokens": 5, "outputTokens": 100, "costUSD": 0.4},
                            "claude-haiku-4-5-20251001": {"inputTokens": 5, "outputTokens": 900, "costUSD": 0.1}}}))
        self.assertEqual(cc["primary_model"], "claude-opus-5-5")
        self.assertEqual({m["model"]: (m["output"], m["cost_usd"]) for m in cc["models"]},  # its usage is kept
                         {"claude-opus-5-5": (100, 0.4), "claude-haiku-4-5-20251001": (900, 0.1)})
        step = lambda sid, mid: {"type": "step_finish", "sessionID": sid, "part": {
            "type": "step-finish", "sessionID": sid, "messageID": f"msg_{sid}", "modelID": mid, "tokens": {"output": 9}}}
        text = lambda sid: {"type": "text", "sessionID": sid, "part": {"type": "text", "messageID": f"msg_{sid}"}}
        oc = usage.run_usage("opencode", ev({"type": "step_start", "sessionID": "ses_main", "part": {"type": "step-start"}},
                                            text("ses_child"), step("ses_child", "grok-4.7"),
                                            text("ses_main"), step("ses_main", "gpt-6.2-sol")))
        self.assertEqual(oc["primary_model"], "gpt-6.2-sol")  # its own session, not a helper session that spoke first
        self.assertNotIn("primary_model", usage.run_usage("codex", ev({"type": "turn.completed", "usage": {}})))
        # a Gemini writer reviewed by Opus (with a busier Haiku helper) and by Opus again through opencode: one model
        P = "helper"
        mk = lambda i, **k: self._job_dir(P, i, {"id": i, "project": P, "branch": "feat/f", "parent": "o", "turn": 1,
                                                 "started": "2026-12-22T10:06:00", **k}, "done")
        mk("o", role="orchestrator", harness="codex", model="m", parent=None)
        mk("w", role="implementer", harness="agy", model="gemini-4-neon-high", started="2026-12-22T10:01:00",
           finished="2026-12-22T10:05:00")
        mk("r1", role="reviewer", harness="claude-code", model="claude-opus-5-5",
           runs=[{"turn": 1, "harness": "claude-code", "model": "claude-opus-5-5", "status": "done", **cc}])
        mk("r2", role="reviewer", harness="opencode", model="kimi-k3.1-pro",
           runs=self._ran("opencode", "kimi-k3.1-pro", ("claude-opus-5-5", 40)))
        self.assertIn("was reviewed by 1 model(s) of another family", " ".join(server.pipeline_problems(P, "o")))
        mk("r3", role="reviewer", harness="codex", model="gpt-6.2-sol")
        self.assertEqual(server.pipeline_problems(P, "o"), [])

    def test_an_opencode_model_switch_counts_as_the_model_that_answered(self):
        """[F9] Kimi sets up, Sol writes the review in the same session: the reviewer is Sol, each step's usage goes to
        the model of its own event or its message, and a final message that names no model counts as the route."""
        S = "ses_main"
        named = lambda m: {"modelID": m} if m else {}
        text = lambda msg, body, m=None, sid=S: {"type": "text", "sessionID": sid, "part": {
            "type": "text", "sessionID": sid, "messageID": msg, "text": body, **named(m)}}
        step = lambda msg, out, m=None: {"type": "step_finish", "sessionID": S, "part": {
            "type": "step-finish", "sessionID": S, "messageID": msg, "tokens": {"output": out}, **named(m)}}
        raw = lambda final_model: "\n".join(json.dumps(e) for e in (
            text("msg_setup", "reading the diff"), step("msg_setup", 900, "kimi-k3.1-pro"),
            text("msg_final", "Summary: review\n\nSTATUS: done", final_model),
            {**step("msg_final", 30), "providerID": "openrouter"},
            text("msg_final", "helper output", "grok-4.7", "ses_child")))
        (self.d / "stdout.log").write_text(raw("gpt-6.2-sol"))
        self.assertIsNone(server.collect_result({"d": self.d, "job": {"harness": "opencode", "turn": 1}}))
        self.assertEqual((self.d / "result.md").read_text(), "Summary: review\n\nSTATUS: done\n")
        u = usage.run_usage("opencode", raw("gpt-6.2-sol"))
        self.assertEqual(u["primary_model"], "gpt-6.2-sol")  # its step names no model, its message does
        self.assertEqual({m["model"]: m["output"] for m in u["models"]}, {"kimi-k3.1-pro": 900, "gpt-6.2-sol": 30})
        self.assertEqual(u["models"][1]["provider"], "openrouter")
        run = {"turn": 1, "harness": "opencode", "model": "kimi-k3.1-pro", "status": "done", **u}
        self.assertEqual(routing.job_model({"harness": "opencode", "model": "kimi-k3.1-pro", "runs": [run]}),
                         "gpt-6.2-sol")
        unnamed = usage.run_usage("opencode", raw(None))
        self.assertNotIn("primary_model", unnamed)  # not the earlier Kimi message: the forced or routed model
        self.assertEqual(routing.run_model({"model": "mai-code-2", **unnamed}), "mai-code-2")
        self.assertEqual({m["model"]: m["output"] for m in unnamed["models"]}, {"kimi-k3.1-pro": 900, None: 30})
        # a resumed turn (--session root): a child event printed first never becomes the session or the answer
        (self.d / "stdout.log").write_text("\n".join(json.dumps(e) for e in (
            text("c1", "child chatter", "grok-4.7", "child"), text("r1", "Summary: again", "gpt-6.2-sol", "root"))))
        job = {"harness": "opencode", "turn": 2, "session": "root"}
        server.collect_result({"d": self.d, "job": job})
        self.assertEqual(((self.d / "result.md").read_text(), job["session"]), ("Summary: again\n", "root"))
        self.assertEqual(usage.run_record(self.d, job, "done")["primary_model"], "gpt-6.2-sol")

    def test_a_forced_slot_job_starts_only_while_its_rules_hold(self):
        repo = TMP / "forcedrepo"
        repo.mkdir()
        projects.save_project({**projects.PROJECT_DEFAULTS, "name": "fr", "repo": str(repo), "parallel": 5})
        base = {"project": "fr", "repo": str(repo), "role": "reviewer", "parent": "o", "turn": 0}
        self._job_dir("fr", "m", {**base, "id": "m", "harness": "codex", "model": "gpt-6.2-sol",
                                  "route": {"slot": "main"}}, "done")  # bound after the forced job was accepted
        f = self._job_dir("fr", "f", {**base, "id": "f", "harness": "opencode", "model": "gpt-6.2-sol",
                                      "route": {"slot": "second", "forced": True}})
        started, old = [], (server.start_job, routing.routing)
        server.start_job = lambda d, job, cfg, given=None: started.append(job["id"])
        routing.routing = lambda: {"constraints": {"reviewer.second": {"not_same_model_as": "reviewer.main"}}}
        try:
            server.schedule([], [None])
            self.assertEqual((started, (f / "status").read_text()), ([], "blocked"))
            self.assertIn("not started: its route opencode/gpt-6.2-sol breaks a routing rule now (same model as "
                          "reviewer.main)", (f / "result.md").read_text())
            self.assertEqual(routing.bound_models(jobs.load_job(f), "blocked"), set())
        finally:
            server.start_job, routing.routing = old
            (f / "status").write_text("blocked")

    def test_a_reply_never_resumes_a_route_another_slot_holds(self):
        repo = TMP / "replyrepo"
        repo.mkdir()
        projects.save_project({**projects.PROJECT_DEFAULTS, "name": "rp", "repo": str(repo), "parallel": 5})
        base = {"project": "rp", "repo": str(repo), "role": "reviewer", "parent": "o", "session": "ses", "turn": 1}
        # main was routed to MAI and ran Sol; second got MAI (bound before routes of finished jobs were held)
        m1 = self._job_dir("rp", "m1", {**base, "id": "m1", "harness": "opencode", "model": "mai-code-2",
                                        "route": {"slot": "main"},
                                        "runs": self._ran("opencode", "mai-code-2", ("gpt-6.2-sol", 50))}, "done")
        s1 = self._job_dir("rp", "s1", {**base, "id": "s1", "harness": "opencode", "model": "mai-code-2",
                                        "route": {"slot": "second"}}, "done")
        (m1 / "result.md").write_text("Summary: review\n\nSTATUS: done\n")
        (m1 / "pending_reply.json").write_text(json.dumps({"message": "recheck", "inputs": [], "from": "o", "at": "t"}))
        (m1 / "status").write_text("queued")  # what `agent reply` leaves
        rules = {"constraints": {"reviewer.second": {"not_same_model_as": "reviewer.main"}}}
        started, old = [], (server.start_job, routing.routing)
        server.start_job = lambda d, job, cfg, given=None: started.append(job["id"])
        routing.routing = lambda: rules
        try:
            server.schedule([], [None])
            self.assertEqual((started, (m1 / "status").read_text()), ([], "blocked"))  # no harness ran
            self.assertIn("breaks a routing rule now (same model as reviewer.second)", (m1 / "result.md").read_text())
            self.assertTrue((m1 / "pending_reply.json").exists())  # delivered once the conflict is gone
            jobs.save_job(s1, {**jobs.load_job(s1), "model": "kimi-k3.1-pro"})
            (m1 / "status").write_text("queued")
            server.schedule([], [None])
            self.assertEqual(started, ["m1"])
        finally:
            server.start_job, routing.routing = old
            (m1 / "status").write_text("done")  # the stub never started it: keep it out of later queues

    def test_no_bound_restart_starts_on_a_held_route(self):
        repo = TMP / "restartrepo"
        repo.mkdir()
        projects.save_project({**projects.PROJECT_DEFAULTS, "name": "rs", "repo": str(repo), "parallel": 5})
        base = {"project": "rs", "repo": str(repo), "role": "reviewer", "parent": "o", "harness": "opencode",
                "model": "mai-code-2", "turn": 1}
        self._job_dir("rs", "s1", {**base, "id": "s1", "route": {"slot": "second"}, "session": "ses"}, "running")
        # main was interrupted before its harness printed a session: recovery reruns it on its bound route
        m1 = self._job_dir("rs", "m1", {**base, "id": "m1", "route": {"slot": "main"}}, "interrupted")
        server.requeue(m1, jobs.load_job(m1), "server stopped")
        self.assertEqual(((m1 / "status").read_text(), jobs.load_job(m1).get("restarted"),
                          (m1 / "pending_reply.json").exists()), ("queued", True, False))
        rules = {"constraints": {"reviewer.second": {"not_same_model_as": "reviewer.main"}}}
        started, old = [], (server.start_job, routing.routing, server.route_problems)
        server.start_job = lambda d, job, cfg, given=None: started.append(job["id"]) if job["project"] == "rs" else None
        routing.routing = lambda: rules
        try:
            server.schedule([], [None])
            self.assertEqual((started, (m1 / "status").read_text()), ([], "blocked"))
            self.assertIn("not restarted: its route opencode/mai-code-2 breaks a routing rule now "
                          "(same model as reviewer.second)", (m1 / "result.md").read_text())
            # `agent cancel` wins when it runs while the server checks the route: the job stays cancelled (a reply to
            # main, which ran Sol in its session: cancelled, it no longer holds its MAI route)
            jobs.save_job(m1, {**jobs.load_job(m1), "session": "ses_m",
                               "runs": self._ran("opencode", "mai-code-2", ("gpt-6.2-sol", 50))})
            (m1 / "pending_reply.json").write_text(json.dumps({"message": "recheck", "inputs": [], "from": "o"}))
            (m1 / "result.md").write_text("earlier result\n")
            (m1 / "status").write_text("queued")

            def cancelled_meanwhile(job, c):
                (m1 / "status").write_text("cancelled")
                return old[2](job, c)
            server.route_problems = cancelled_meanwhile
            server.schedule([], [None])
            self.assertEqual((started, (m1 / "status").read_text(), (m1 / "result.md").read_text()),
                             ([], "cancelled", "earlier result\n"))
            self.assertEqual(routing.sibling_models({**base, "id": "s2", "route": {"slot": "second"}}, "reviewer", "main"),
                             {"gpt-6.2-sol"})
        finally:
            server.start_job, routing.routing, server.route_problems = old

    def test_a_clean_stop_records_the_run_when_it_stops(self):
        job = {"id": "s1", "role": "explorer", "harness": "codex", "model": "m", "turn": 1,
               "started": "2026-12-22T10:00:00"}
        d = self._job_dir("stop", "s1", job, "running")
        server.interrupt({"files": (), "d": d, "job": job}, "server stopped")
        runs = jobs.load_job(d)["runs"]
        self.assertEqual([r["status"] for r in runs], ["interrupted"])
        server.requeue(d, jobs.load_job(d), "server stopped")
        self.assertEqual(len(jobs.load_job(d)["runs"]), 1)  # recovery does not add it again

    def test_drain_still_starts_children_of_running_orchestrators(self):
        repo = TMP / "drainrepo"
        repo.mkdir()
        projects.save_project({**projects.PROJECT_DEFAULTS, "name": "dr", "repo": str(repo), "parallel": 5})
        base = {"project": "dr", "repo": str(repo), "role": "explorer", "harness": "codex", "model": "m"}
        self._job_dir("dr", "o", {**base, "id": "o", "role": "orchestrator"}, "running")
        self._job_dir("dr", "child", {**base, "id": "child", "parent": "o"})
        self._job_dir("dr", "other", {**base, "id": "other"})
        started, old = [], server.start_job
        server.start_job = lambda d, job, cfg, given=None: started.append(job["id"])
        try:
            server.schedule([{"job": {"id": "o", "project": "dr", "role": "orchestrator", "harness": "codex"}}],
                            [None], drain=True)
        finally:
            server.start_job = old
        self.assertEqual(started, ["child"])

    def test_docs_state_the_rules_and_the_licence(self):
        root = Path(__file__).resolve().parents[1]
        text = lambda p: (root / p).read_text()
        self.assertIn("Merge or rebase main into the feature branch (no merge commits)", text("config/roles/implementer.md"))
        self.assertIn("follows directly from an acceptance criterion", text("config/roles/orchestrator.md"))
        self.assertIn("follow directly from an acceptance criterion", text("config/skills/design.md"))
        import tomllib
        self.assertEqual(tomllib.loads(text("pyproject.toml"))["project"]["license"], "MIT")
        self.assertIn("## License\n\nMIT — see [LICENSE](LICENSE).", text("README.md"))
        self.assertTrue(text("LICENSE").startswith("MIT License"))

    def test_the_architect_helper_prompt_is_blind(self):
        """AC4: in design:pair the helper's first turn writes its own pitch from the spec and the exploration; the main
        plan reaches it only later, through `agent reply`. Other helpers still check the main agent's work."""
        base = {"id": "a", "project": "u", "branch": None, "parent": "o", "task": "design it", "inputs": ["/x/spec.md"],
                "repo": str(self.d)}
        prompt = lambda role, slot: server.build_prompt({**base, "role": role, "route": {"slot": slot}}, self.d, self.d)
        helper = prompt("architect", "helper")
        self.assertIn("independent half of a design pair. In this first turn, using only the spec and the exploration, "
                      "write a short design pitch (20–30 lines)", helper)
        self.assertIn("Do not read the main architect's options or plan", helper)
        self.assertNotIn("check and correct the main agent's work", helper)
        self.assertIn("check and correct the main agent's work", prompt("implementer", "helper"))
        self.assertNotIn("# Pair helper", prompt("architect", "main"))
        orch = prompt("orchestrator", "main")
        self.assertIn("the helper with the spec and the exploration only (it writes a blind pitch first)", orch)
        self.assertIn("upgrade: <reason>", orch)
        # ce6f F7: a reviewer's first turn, and a replacement reviewer, is a full review of the whole branch
        self.assertIn("This first turn is a full review: the whole branch diff against the spec, also when the task "
                      "asks you to verify one fix", prompt("reviewer", "second"))
        self.assertIn("A new reviewer job is always a full review", orch)
        self.assertNotIn("# Review scope", helper)

    def test_reply_flags_travel_and_merge_with_a_held_message(self):
        jobs.save_job(self.d, {"id": "j", "project": "u", "role": "reviewer", "session": "s"})
        pending = lambda: json.loads((self.d / "pending_reply.json").read_text())
        reply = lambda **k: cli.reply_locked(argparse.Namespace(id="j", message="m", inputs=[], **k), self.d)
        with patch.object(cli, "validate", return_value=(None, None)), contextlib.redirect_stdout(io.StringIO()), \
                patch.dict(os.environ, {"AGENT_JOB_ID": "o"}):
            (self.d / "status").write_text("done")
            reply(full=False)
            self.assertEqual(pending()["scope"], "verify")
            (self.d / "status").write_text("blocked")  # held by the server: the next reply adds to it
            reply(full=True)
            self.assertEqual(pending()["scope"], "full")
            (self.d / "pending_reply.json").unlink()
            (self.d / "status").write_text("done")
            os.environ.pop("AGENT_JOB_ID")
            reply()  # the project-owner itself
            self.assertEqual((pending()["scope"], pending()["from"]), ("verify", "project-owner"))
            self.assertNotIn("owner", pending())  # m1: no owner flag

    def test_cancel_ends_blocked_jobs_and_keeps_final_ones(self):
        (self.d / "job.json").write_text(json.dumps({"id": "j", "role": "orchestrator", "session": "s"}))
        (self.d / "pending_reply.json").write_text("{}")  # a held child, never started
        out = io.StringIO()
        with patch.object(cli, "find_job", return_value=self.d), contextlib.redirect_stdout(out):
            for st in ("blocked", "done"):
                (self.d / "status").write_text(st)
                cli.cmd_cancel(argparse.Namespace(id="j"))
            (self.d / "status").write_text("blocked")
            cli.cmd_cancel(argparse.Namespace(id="j"))
            with self.assertRaisesRegex(SystemExit, "job is cancelled"):
                cli.reply_locked(argparse.Namespace(id="j", message="go on", inputs=None), self.d)
        self.assertEqual(out.getvalue().splitlines(), ["cancelled", "job already done", "cancelled"])
        self.assertEqual((self.d / "status").read_text(), "cancelled")
        self.assertFalse((self.d / "pending_reply.json").exists())

    def test_resign_refuses_failed_git_safety_checks(self):
        repo, g = self._make_branch_repo()
        branch = "feat/u"
        g("checkout", branch)
        old = g("rev-parse", "HEAD")
        args = argparse.Namespace(project="fixture", branch=branch, onto="main", yes=True)
        git = cli.git
        for command, reason in (("rev-parse", "git rev-parse failed"), ("--remotes", "already on a remote"),
                                ("worktree", "git worktree failed"), ("status", "git status failed")):
            def fail_one(path, *argv, command=command):
                if command in argv:
                    return subprocess.CompletedProcess(argv, 128, old if command == "rev-parse" else "", "lookup failed")
                return git(path, *argv)

            with self.subTest(command=command), patch.object(cli, "load_project", return_value={"repo": str(repo),
                                                                                              "name": "fixture"}), \
                    patch.object(cli, "git", side_effect=fail_one), patch.object(cli, "RUN", self.d / "run"):
                with self.assertRaisesRegex(SystemExit, reason):
                    cli.cmd_resign(args)
            self.assertEqual(g("rev-parse", "HEAD"), old)
            self.assertFalse((self.d / "run").exists())

    def test_live_output_masks_credentials(self):
        ghp, sk = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2", "sk-proj-Zq9Xw8Vu7Ts6Rr5"
        secrets_ = ["abc123def456ghi789", ghp, "opk-9f8e7d6c5b4a", "hunter2xyz", "tok_live_77aa88bb99", sk,
                    "s3cretpw42", "hunter2plain", "errtok-5566778899", "abcdefghijk", "digest-user", "digest-response",
                    "nested-user", "nested-response", "spaces 'and' quotes", 'spaces "and" quotes']
        ev = [
            {"type": "item.started", "item": {"type": "command_execution",
                                              "command": 'curl -H "Authorization: Bearer abc123def456ghi789" https://x.io'}},
            {"type": "item.completed", "item": {"type": "command_execution", "exit_code": 0,
                                                "aggregated_output": "y" * 1480 + f" {ghp} " + "z" * 50}},  # clip crosses the token
            {"type": "tool_use", "part": {"type": "tool", "tool": "webfetch", "state": {
                "status": "running", "input": {"api_key": "opk-9f8e7d6c5b4a", "q": "q" * 300}}}},
            {"type": "tool_use", "part": {"type": "tool", "tool": "bash", "state": {
                "status": "running", "input": {"command": 'export PASSWORD="hunter2xyz"'}}}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "token=tok_live_77aa88bb99"}]}},
            {"event": "step_update", "step_update": {"step_type": "agent_response", "step_index": 1, "text_delta": "key sk-proj-Zq9X"}},
            {"event": "step_update", "step_update": {"step_type": "agent_response", "step_index": 1, "state": "DONE",
                                                     "text_delta": "w8Vu7Ts6Rr5 done"}},
            {"type": "error", "detail": {"token": "errtok-5566778899"}},
            {"type": "turn.completed", "usage": {"input_tokens": 403, "output_tokens": 429}},
        ]
        masked = {"Bearer " + "a" * 20: "Bearer [redacted]", 'password="two words"': 'password="[redacted]"',
                  "password='two words'": "password='[redacted]'", "Authorization: Custom aaaaaaaaaaaa": "Authorization: [redacted]",
                  "token=x": "token=[redacted]", "Bearer abc123": "Bearer [redacted]", "sk-abc123": "[redacted]",
                  "ghp_abc123": "[redacted]", "DB_URL=postgres://u:s3cretpw42@h/db": "DB_URL=postgres://u:[redacted]@h/db",
                  "password=hunter2plain": "password=[redacted]"}
        masked.update({
            "Bearer abcdefghijk": "Bearer [redacted]",
            'Authorization: Digest username="digest-user", response="digest-response"': "Authorization: [redacted]",
            "curl -H 'Authorization: Digest username=\"nested-user\", response=\"nested-response\"' https://x.io":
                "curl -H 'Authorization: [redacted]' https://x.io",
            'password="spaces \'and\' quotes" after password': 'password="[redacted]" after password',
            "password='spaces \"and\" quotes' after password": "password='[redacted]' after password",
        })
        masked["DB_URL=postgres://u:" + "P" * 201 + "@h/db"] = "DB_URL=postgres://u:[redacted]@h/db"  # no length cap
        masked["https://" + "u" * 150 + ":" + "R" * 30 + "@h"] = "https://" + "u" * 150 + ":[redacted]@h"
        secrets_ += ["P" * 201, "R" * 30]
        masked["Bearer " + "B" * 140000] = "Bearer [redacted]"
        masked['Authorization: Digest response="' + "D" * 140000 + '"'] = "Authorization: [redacted]"
        controls = ["Bearer authentication", "Using Bearer tokens.", '"output_tokens":403', "max_tokens: 100", "commit 3f2a9c1d4e5b",
                    "see https://example.com/docs?a=1"]
        (self.d / "stdout.log").write_text("\n".join([json.dumps(e) for e in ev] + list(masked) + controls) + "\n")
        (self.d / "status").write_text("done")
        (self.d / "job.json").write_text(json.dumps({"turn": 1}))
        out = io.StringIO()
        with patch.object(cli, "find_job", return_value=self.d), contextlib.redirect_stdout(out):
            cli.cmd_tail(argparse.Namespace(id="j", new=False, no_color=True))
        views = {"readable_lines": "\n".join(t for _, t in live.readable_lines((self.d / "stdout.log").read_text())),
                 "activity": "\n".join(live.activity(self.d, {})), "agent tail": out.getvalue()}
        for name, text in views.items():
            with self.subTest(view=name):
                for s in secrets_:
                    self.assertNotIn(s[-8:], text, name)
                for want in [*masked.values(), "Bearer [redacted]", '"api_key": "[redacted]"', 'PASSWORD="[redacted]"',
                             "key [redacted] done", "403 in / 429 out tokens", *controls]:
                    self.assertIn(want, text, name)
        # a window that starts inside a line drops that fragment: Activity (400 KB) and `agent tail --new`
        (self.d / "stdout.log").write_text('{"type": "x", "password": "' + "Q7" * 200100 + '"}\nordinary line\n')
        self.assertEqual(live.activity(self.d, {}), ["  ordinary line"])
        (self.d / "stdout.log").write_text('first\n{"password": "' + "Q7" * 50)
        (self.d / "status").write_text("running")
        lines = live.follow(self.d, from_start=False, poll=0.01)
        self.assertEqual(next(lines), ("tick", ""))
        with open(self.d / "stdout.log", "a") as f:
            f.write("Q7" * 50 + '"}\nafter\n')
        (self.d / "status").write_text("done")
        self.assertEqual([x for x in lines if x[0] != "tick"], [("out", "after"), ("end", "done")])

    def test_live_views_assemble_an_agy_message_begun_before_their_start(self):
        ev = lambda i, text, st="ACTIVE", **pad: json.dumps({**pad, "event": "step_update", "step_update": {
            "step_index": i, "step_type": "agent_response", "state": st, "text_delta": text}})
        earlier = ev(1, "earlier answer") + "\n" + ev(1, "", "DONE")  # finished before the start: never replayed
        later = "\n".join([ev(2, "w8Vu7Ts6Rr5sampleTail42 done"), ev(2, "", "DONE"), ev(3, "ordinary completed text"),
                           ev(3, "", "DONE"), "plain line done"]) + "\n"
        log, status = self.d / "stdout.log", self.d / "status"
        (self.d / "job.json").write_text(json.dumps({"turn": 1}))
        hidden = ("earlier answer", "Zq9X", "w8Vu7", "sampleTail42")
        # Activity: the 400 KB window starts between the two pieces, or inside the record of the first piece
        status.write_text("running")
        for first in (ev(2, "key sk-proj-Zq9X") + "\n" + json.dumps({"event": "x", "pad": "p" * 400100}),
                      ev(2, "key sk-proj-Zq9X", pad="p" * 400100)):
            log.write_text(earlier + "\n" + first + "\n" + later)
            shown = live.activity(self.d, {})
            self.assertEqual(shown, ["» key [redacted] done", "» ordinary completed text", "  plain line done"])
        partial = ev(4, "export TOKEN=abcdef")[:-12]  # a record still being written
        for tail, want in ((partial, []), ("progress 50% sk-ab", ["  progress 50% "])):  # its last word held back
            log.write_text(later + tail)
            self.assertEqual(live.activity(self.d, {})[3:], want)
        status.write_text("done")  # agy's json mode prints one record without a newline at the end
        log.write_text(json.dumps({"conversation_id": "c", "response": "final answer"}))
        self.assertEqual(live.activity(self.d, {}), ["» final answer"])
        # agent tail --new: started after the first piece, or inside its record; a record cut at the end is not shown
        record = ev(2, "key sk-proj-Zq9X")
        for head, rest in ((record + "\n", ""), (record[:record.index("sk-pr") + 5], record[record.index("sk-pr") + 5:] + "\n")):
            log.write_text(earlier + "\n" + head)
            status.write_text("running")

            def finish(_, rest=rest):
                with log.open("a") as stream:
                    stream.write(rest + later + ev(5, "token=abcdef")[:-8])
                status.write_text("done")

            out = io.StringIO()
            with patch.object(cli, "find_job", return_value=self.d), patch.object(live, "time") as clock, \
                    contextlib.redirect_stdout(out):
                clock.sleep.side_effect = finish
                cli.cmd_tail(argparse.Namespace(id="j", new=True, no_color=True))
            self.assertEqual(out.getvalue().splitlines()[1:],
                             ["» key [redacted] done", "» ordinary completed text", "plain line done", "", "── job done ──"])
            self.assertFalse(any(h in out.getvalue() for h in hidden))

    def test_live_views_show_an_agy_message_that_a_cut_record_completes(self):
        ev = lambda i, text, st="ACTIVE", **pad: json.dumps({**pad, "event": "step_update", "step_update": {
            "step_index": i, "step_type": "agent_response", "state": st, "text_delta": text}})
        log, status = self.d / "stdout.log", self.d / "status"
        (self.d / "job.json").write_text(json.dumps({"turn": 1}))
        earlier = ev(1, "earlier answer") + "\n" + ev(1, "", "DONE") + "\n"  # whole before the boundary: never shown
        pad = json.dumps({"event": "x", "pad": "p" * 400100})  # an unrelated record cut by Activity's window

        def tail_new(head, rest):  # agent tail --new started after `head`
            log.write_text(head); status.write_text("running")
            lines = live.follow(self.d, from_start=False, poll=0.001)
            self.assertEqual(next(lines), ("tick", ""))
            with log.open("a") as stream:
                stream.write(rest)
            status.write_text("done")
            return [t for k, t in lines if k not in ("tick", "end")]

        for first, second, want in (("ordinary ", "completed text", "ordinary completed text"),
                                    ("key sk-proj-Zq9X", "w8Vu7Ts6Rr5sampleTail42 done", "key [redacted] done"),
                                    ('password="SAMPLE_FIRST\n', 'SAMPLE_END" done', 'password="[redacted]" done'),
                                    ('Authorization: Digest response="sample\\\"\n', 'sampleDigestTail" ok',
                                     'Authorization: [redacted]')):
            with self.subTest(want=want):
                head, done = earlier + ev(2, first) + "\n", ev(2, second, "DONE")
                k = done.index(json.dumps(second)[1:-1]) + 3  # inside the DONE record's text
                status.write_text("running")
                for cut in (pad + "\n" + done, ev(2, second, "DONE", pad="p" * 400100)):  # between pieces, inside DONE
                    log.write_text(head + cut + "\nafter\n")
                    self.assertEqual(live.activity(self.d, {}), ["» " + want, "  after"])
                for h, rest in (("", done + "\nafter\n"), (done[:k], done[k:] + "\nafter\n")):
                    self.assertEqual(tail_new(head + h, rest), [want, "after"])
                self.assertEqual(tail_new(head + done[:k], done[k:]), [want])  # the final record, without a newline
                status.write_text("done"); log.write_text(head + ev(2, second, "DONE", pad="p" * 400100))
                self.assertEqual(live.activity(self.d, {}), ["» " + want])
        # a cut record that ends no agy message, and a message whole before the start, stay hidden
        tool = json.dumps({"event": "step_update", "step_update": {
            "step_index": 9, "step_type": "tool", "state": "DONE", "tool_name": "run_command",
            "tool_info": {"output": "Command exited with code 0. " + "o" * 400100}}})
        status.write_text("running"); log.write_text(earlier + tool + "\nafter\n")
        self.assertEqual(live.activity(self.d, {}), ["  after"])
        self.assertEqual(tail_new(earlier + tool[:50], tool[50:] + "\nafter\n"), ["after"])
        self.assertEqual(tail_new(earlier[:-1], ""), [])  # its newline is never written
        # a quoted value is masked to its closing quote within one decoded string; raw log lines are masked apart
        self.assertEqual(live.redact('Authorization: Digest response="r1\nr2" ok'), "Authorization: [redacted]")
        log.write_text('password="open line\nnext line" stays\n')
        self.assertEqual(live.activity(self.d, {}), ['  password="[redacted]', '  next line" stays'])

    def test_follow_reads_a_new_turn_from_its_first_line(self):
        out = self.d / "stdout.log"
        (self.d / "job.json").write_text(json.dumps({"turn": 1}))
        (self.d / "status").write_text("running")
        out.write_text("turn one\n")
        lines = live.follow(self.d, poll=0.01)
        self.assertEqual(next(lines), ("out", "turn one"))
        out.unlink()  # what start_job does for a new turn; the new file is already longer than the old one
        out.write_text("turn two first line\nturn two second line\n")
        (self.d / "job.json").write_text(json.dumps({"turn": 2}))
        (self.d / "status").write_text("done")
        rest = [x for x in lines]
        self.assertIn(("out", "turn two first line"), rest)
        self.assertEqual(rest[-1], ("end", "done"))

    def test_live_views_preserve_ordinary_unterminated_text(self):
        log, status = self.d / "stdout.log", self.d / "status"
        status.write_text("running")
        for tail, want in (("ordinary completed text", ["  ordinary completed text"]),
                           ("see http://localhost:8765/", ["  see http://localhost:8765/"]),
                           ("ordinary " + "a" * 8000 + " ", ["  ordinary " + "a" * 1991]),
                           ("progress sk-ab", ["  progress "]),
                           ("progress https://user:partial", ["  progress https://user:"]),
                           ("progress https://user:13579", ["  progress https://user:"]),
                           ("progress https://user:" + "P" * 250, ["  progress https://user:"]),
                           ("progress sk-ab\r", ["  progress "]),  # a carriage return ends a redrawn progress line
                           ("progress https://user:secret\r", ["  progress https://user:"]),
                           ("10%\r20%\r\nfinished", ["  10%", "  20%", "  finished"]),
                           ("progress https://user:SAMPLE_PART\rfinished\n", ["  progress https://user:", "  finished"]),
                           ("progress sk-ab\rfinished\n", ["  progress ", "  finished"]),  # a redraw is not complete
                           ("progress sk-ab  \rfinished\n", ["  progress   ", "  finished"]),
                           ("at http://localhost:8080\rready\n", ["  at http://localhost:", "  ready"]),  # no port check
                           ("at http://localhost:8080\nready\n", ["  at http://localhost:8080", "  ready"])):
            with self.subTest(tail=tail[:40]):
                log.write_text(tail)
                self.assertEqual(live.activity(self.d, {}), want)
        log.write_bytes(b'ordinary line\n{"event":"result","text":"\xe2\x82')
        self.assertEqual(live.activity(self.d, {}), ["  ordinary line"])
        log.write_bytes(b"progress sk-ab\xe2\x82")
        self.assertEqual(live.activity(self.d, {}), ["  progress "])

        # Preserve bracketed log lines and final URL ports. Hold an unfinished event or URL password.
        completed = ("See http://localhost:8080?view=logs", "See http://localhost:8080#anchor", "See http://[::1]:8080",
                     "See http://localhost:8080.", "Open the viewer (http://[::1]:8080).")
        event = '{"type": "item.completed", "item": {"type": "agent_message", "text": "key sk-proj-Zq'
        for st, tail, want in (("running", "[INFO] job running", ["  [INFO] job running"]), ("running", event, []),
                               ("running", "at http://localhost:8080", ["  at http://localhost:"]),
                               ("done", "[INFO] job complete", ["  [INFO] job complete"]), ("done", "[1, 2", ["  [1, 2"]),
                               ("done", "at http://localhost:8080", ["  at http://localhost:8080"]), ("done", event, []),
                               ("done", "progress https://user:partial\r", ["  progress https://user:"]),
                               ("done", "progress https://user:999999\r", ["  progress https://user:"]),
                               ("done", "at http://localhost:8080\r", ["  at http://localhost:"]),
                               ("done", "progress https://user:" + "P" * 250, ["  progress https://user:"]),
                               ("done", "progress sk-ab", ["  progress "]),
                               *(("done", url, ["  " + url]) for url in completed),
                               ("done", "See http://u:pw@localhost:8080?view=logs", ["  See http://u:[redacted]@localhost:8080?view=logs"]),
                               ("done", "db postgres://admin:hunter2?sslmode=require", ["  db postgres://admin:"])):
            with self.subTest(status=st, tail=tail[:40]):
                status.write_text(st); log.write_text(tail)
                self.assertEqual(live.activity(self.d, {}), want)
        for tail, want in (("ordinary completed text", "ordinary completed text"), ("progress sk-ab", "progress "),
                           ("progress sk-ab\r", "progress "),
                           ("progress https://user:partial\r", "progress https://user:"),
                           ("progress https://user:" + "P" * 250, "progress https://user:"),
                           ("[INFO] job complete", "[INFO] job complete"),
                           ("at http://localhost:8080", "at http://localhost:8080"), *((url, url) for url in completed),
                           ("See http://u:pw@localhost:8080.", "See http://u:[redacted]@localhost:8080."),
                           ("progress https://user:SAMPLE_PART\rfinished\n", "progress https://user:\rfinished"),
                           ("progress sk-ab\rfinished\n", "progress \rfinished"),
                           ("progress sk-ab  \rfinished\n", "progress   \rfinished"),
                           ("progress https://user:999999\r", "progress https://user:"),
                           ("at http://localhost:8080\r", "at http://localhost:"),
                           ("at http://localhost:8080\rready\n", "at http://localhost:\rready"),
                           ("at http://localhost:8080\n", "at http://localhost:8080")):
            log.write_text("earlier line\n")
            status.write_text("running")
            lines = live.follow(self.d, from_start=False, poll=0.001)
            self.assertEqual(next(lines), ("tick", ""))
            with log.open("a") as stream:
                stream.write(tail)
            status.write_text("done")
            self.assertEqual(list(lines), [("out", want), ("end", "done")])
        # a redraw split over reads, and one inside decoded command output
        log.write_text("earlier line\n"); status.write_text("running")
        lines = live.follow(self.d, from_start=False, poll=0.001)
        for part, want in (("progress https://user:SAMPLE_PART\r", ("tick", "")),
                           ("finished\n", ("out", "progress https://user:\rfinished"))):
            self.assertEqual(next(lines), ("tick", ""))
            with log.open("a") as stream:
                stream.write(part)
            self.assertEqual(next(lines), want)
        status.write_text("done")
        self.assertEqual([x for x in lines if x[0] != "tick"], [("end", "done")])
        output = json.dumps({"type": "item.completed", "item": {"type": "command_execution", "exit_code": 0,
                                                                "aggregated_output": "get https://u:SAMPLE_PART\rdone"}})
        self.assertEqual(live.readable_lines(output), [("out", "get https://u:\rdone")])

    def test_live_views_mask_redraw_fragments_before_formatting(self):
        log, status = self.d / "stdout.log", self.d / "status"
        for record, secret in (
            ("x" * 1960 + " https://u:" + "SAMPLE_RAW" * 8 + "\rraw done", "SAMPLE_RAW"),
            (json.dumps({"type": "item.completed", "item": {"type": "command_execution", "exit_code": 0,
              "aggregated_output": "other line\n" * 12 + "get https://u:SAMPLE_CODEX\rcodex done"}}), "SAMPLE_CODEX"),
            (json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "run_command",
              "state": "DONE", "tool_info": {"output": "get https://u:SAMPLE_TOOL\rtool done"}}}), "SAMPLE_TOOL"),
            (json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "step_index": 1,
              "state": "DONE", "text_delta": "get https://u:SAMPLE_AGY\r"}}), "SAMPLE_AGY"),
        ):
            with self.subTest(record=secret):
                log.write_text("earlier line\n")
                status.write_text("running")
                stream = live.follow(self.d, from_start=False, poll=0.001)
                self.assertEqual(next(stream), ("tick", ""))
                with log.open("a") as f:
                    f.write(record + "\nafter\n")
                status.write_text("done")
                for view in (live.activity(self.d, {}), [text for _, text in stream]):
                    text = "\n".join(view)
                    self.assertNotIn(secret, text)
                    self.assertIn("https://u:", text)
                    self.assertIn("after", text)

    def test_live_views_prime_only_whole_agy_events(self):
        log, status = self.d / "stdout.log", self.d / "status"
        ev = lambda text, state: json.dumps({"event": "step_update", "step_update": {
            "step_index": 1, "step_type": "agent_response", "state": state, "text_delta": text}}, ensure_ascii=False)
        prefix = '{"event":"result","result":{"duration_seconds":"agent_response"}}\n'
        prefix += ev("ordinary\u2028key sk-proj-Zq9X", "ACTIVE") + "\n"
        last = ev("w8Vu7Ts6Rr5sampleTail42 done", "DONE") + "\n"
        log.write_text(prefix + "p" * 400000 + "\n" + last)
        status.write_text("running")
        self.assertEqual(live.activity(self.d, {}), ["» ordinary", "» key [redacted] done"])

        log.write_text(prefix)
        lines = live.follow(self.d, from_start=False, poll=0.001)
        self.assertEqual(next(lines), ("tick", ""))
        with log.open("a") as stream:
            stream.write(last)
        status.write_text("done")
        self.assertEqual(list(lines), [("msg", "ordinary\u2028key [redacted] done"), ("end", "done")])

    def test_follow_reads_the_replacement_log_without_the_old_offset(self):
        log, status = self.d / "stdout.log", self.d / "status"
        log.write_text("earlier line\n")
        status.write_text("running")
        lines = live.follow(self.d, from_start=False, poll=0.001)
        self.assertEqual(next(lines), ("tick", ""))
        with log.open("a") as stream:
            stream.write("rotation pending\n")

        open_log = open

        def rotate(path, *args, **kwargs):
            if path == log:
                log.rename(self.d / "old.stdout.log")
                log.write_text("Authorization: Basic sampleSecret42\nsecond line\n")
                status.write_text("done")
            return open_log(path, *args, **kwargs)

        # Rotate once, immediately before the reader opens the file to read new bytes.
        with patch.object(live, "open", side_effect=rotate, create=True):
            self.assertEqual(next(lines), ("out", "Authorization: [redacted]"))
        self.assertEqual(list(lines), [("out", "second line"), ("end", "done")])

    def test_follow_reads_the_final_bytes_when_completion_races_the_poll(self):
        log, status = self.d / "stdout.log", self.d / "status"
        log.write_text("earlier line\n")
        status.write_text("running")
        lines = live.follow(self.d, from_start=False, poll=0.001)
        self.assertEqual(next(lines), ("tick", ""))
        read = live.read

        def finish(path, *args):
            if path == status and status.read_text() == "running":
                with log.open("a") as stream:
                    stream.write("last line\n")
                status.write_text("done")
            return read(path, *args)

        with patch.object(live, "read", side_effect=finish):
            self.assertEqual(list(lines), [("out", "last line"), ("end", "done")])

    def _make_preview_repo(self):
        repo = self.d / "preview-repo"
        repo.mkdir()
        gcfg = self.d / "gitconfig"
        gcfg.write_text("")
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(gcfg), "GIT_CONFIG_NOSYSTEM": "1"}
        for k in list(env):
            if k.startswith("GIT_CONFIG_COUNT") or k.startswith("GIT_CONFIG_KEY_") or k.startswith("GIT_CONFIG_VALUE_"):
                env.pop(k)
        g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True, env=env)
        g("init", "-q", "-b", "main")
        g("config", "user.name", "test")
        g("config", "user.email", "test@example.invalid")
        g("config", "commit.gpgsign", "false")
        (repo / "bin").mkdir()
        (repo / "bin" / "ui.html").write_text(
            "<!DOCTYPE html><html><body><h1>MAIN_UI</h1><script>fetch('/api/jobs')</script></body></html>"
        )
        g("add", ".")
        g("commit", "-qm", "main ui")
        main_sha = g("rev-parse", "HEAD").stdout.strip()
        g("checkout", "-qb", "feat/ui-change")
        (repo / "bin" / "ui.html").write_text(
            "<!DOCTYPE html><html><body><h1>BRANCH_UI</h1><script>fetch('/api/jobs')</script></body></html>"
        )
        g("add", ".")
        g("commit", "-qm", "branch ui")
        branch_sha = g("rev-parse", "HEAD").stdout.strip()
        # tag with same name as branch `main` (ambiguous short ref) + distinct tag + remote ref
        g("tag", "main", branch_sha)
        g("tag", "v1", branch_sha)
        g("update-ref", "refs/remotes/origin/remote-only", branch_sha)
        # branch without bin/ui.html
        g("checkout", "-qb", "feat/no-ui", main_sha)
        (repo / "bin" / "ui.html").unlink()
        g("add", "-A")
        g("commit", "-qm", "remove ui")
        # branch where bin/ui.html is a symlink
        g("checkout", "-qb", "feat/symlink-ui", main_sha)
        (repo / "bin" / "ui.html").unlink()
        (repo / "bin" / "ui.html").symlink_to("/etc/passwd")
        g("add", "-A")
        g("commit", "-qm", "symlink ui")
        # valid git branch names with UTF-8, `#`, and intermediate trailing dot
        g("branch", "feat/превʼю", branch_sha)
        g("branch", "feat/ui#demo", branch_sha)
        g("branch", "feat/ui./demo", branch_sha)
        g("checkout", "-q", "main")
        return repo, main_sha, branch_sha, g

    def _http_req(self, handler_cls, method, path, host="127.0.0.1:8765"):
        raw_req = f"{method} {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
        out = io.BytesIO()

        class FakeSock:
            def makefile(self, mode, *a, **kw):
                return io.BytesIO(raw_req) if "r" in mode else out

            def sendall(self, data):
                out.write(data)

        handler_cls(FakeSock(), ("127.0.0.1", 0), None)
        head, _, body = out.getvalue().partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").splitlines()
        code = int(lines[0].split(" ", 2)[1])
        headers = {k.lower(): v.strip() for l in lines[1:] if ":" in l for k, v in [l.split(":", 1)]}
        return code, headers, body.decode("utf-8", errors="replace")

    def _http_get(self, handler_cls, path, host="127.0.0.1:8765"):
        return self._http_req(handler_cls, "GET", path, host=host)

    def _tree_snapshot(self, root):
        root = Path(root)
        if not root.exists():
            return {}
        snap = {}
        for p in sorted(root.rglob("*")):
            rel = str(p.relative_to(root))
            if p.is_symlink():
                snap[rel] = ("link", os.readlink(p))
            elif p.is_dir():
                snap[rel] = ("dir", 0)
            else:
                snap[rel] = ("file", hashlib.sha256(p.read_bytes()).hexdigest())
        return snap

    def test_preview_serves_branch_ui_with_banner_and_live_data(self):
        repo, main_sha, branch_sha, g = self._make_preview_repo()
        self._job_dir("pv", "20261222-100000-explorer-ab12", {
            "id": "20261222-100000-explorer-ab12", "project": "pv", "role": "explorer",
            "harness": "codex", "model": "m", "task": "check", "created": "2026-12-22T10:00:00",
        }, "done")
        old_ui = web.UI_FILE
        web.UI_FILE = repo / "bin" / "ui.html"
        try:
            H = web.make_ui_handler(8765, repo=repo)
            code, _, live_body = self._http_get(H, "/")
            self.assertEqual(code, 200)
            self.assertIn("MAIN_UI", live_body)
            self.assertNotIn("BRANCH_UI", live_body)
            self.assertNotIn("preview-banner", live_body)

            # uncommitted edit on main working tree must not affect /preview/main/
            (repo / "bin" / "ui.html").write_text("<!DOCTYPE html><html><body>DIRTY_TREE</body></html>")
            code, hdrs, pv_body = self._http_get(H, "/preview/feat/ui-change/")
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(hdrs.get("content-security-policy"), web._PREVIEW_CSP)
            self.assertIn("position:fixed;", pv_body)
            self.assertIn("BRANCH_UI", pv_body)
            self.assertIn(f"preview feat/ui-change@{branch_sha[:7]}", pv_body)
            self.assertIn("fetch('/api/jobs')", pv_body)
            self.assertNotIn("DIRTY_TREE", pv_body)

            # live `/` keeps its default CSP, unaffected by preview CSP
            _, live_hdrs, _ = self._http_get(H, "/")
            self.assertEqual(live_hdrs.get("content-security-policy"), web._DEFAULT_CSP)

            # valid UTF-8, `#`, and intermediate-dot git branch names work
            u_code, _, u_body = self._http_get(H, "/preview/feat/%D0%BF%D1%80%D0%B5%D0%B2%CA%BC%D1%8E/")
            self.assertEqual(u_code, 200)
            self.assertIn(f"preview feat/превʼю@{branch_sha[:7]}", u_body)
            h_code, _, h_body = self._http_get(H, "/preview/feat/ui%23demo/")
            self.assertEqual(h_code, 200)
            self.assertIn(f"preview feat/ui#demo@{branch_sha[:7]}", h_body)
            d_code, _, d_body = self._http_get(H, "/preview/feat/ui./demo/")
            self.assertEqual(d_code, 200)
            self.assertIn(f"preview feat/ui./demo@{branch_sha[:7]}", d_body)
            self.assertIn("BRANCH_UI", d_body)

            # without trailing slash also works
            code2, _, pv_body2 = self._http_get(H, "/preview/feat/ui-change")
            self.assertEqual(code2, 200)
            self.assertEqual(pv_body2, pv_body)

            # same live /api/jobs endpoint serves the live jobs
            jcode, _, jbody = self._http_get(H, "/api/jobs")
            self.assertEqual(jcode, 200)
            self.assertIn("20261222-100000-explorer-ab12", [j["id"] for j in json.loads(jbody)["jobs"]])

            # ambiguous ref name `main` (tag `main` points to branch_sha) resolves strictly to refs/heads/main
            mcode, _, mbody = self._http_get(H, "/preview/main/")
            self.assertEqual(mcode, 200)
            self.assertIn("MAIN_UI", mbody)
            self.assertIn(f"preview main@{main_sha[:7]}", mbody)
            self.assertNotIn("BRANCH_UI", mbody)
            self.assertNotIn("DIRTY_TREE", mbody)

            # git replace objects must NOT substitute HTML under the original commit's banner
            g("replace", main_sha, branch_sha)
            rc, _, rbody = self._http_get(H, "/preview/main/")
            self.assertEqual(rc, 200)
            self.assertIn("MAIN_UI", rbody)
            self.assertNotIn("BRANCH_UI", rbody)
            g("replace", "-d", main_sha)

            # new commit on branch is immediately visible in preview, not in live `/`
            g("checkout", "--", "bin/ui.html")
            g("checkout", "-q", "feat/ui-change")
            (repo / "bin" / "ui.html").write_text("<!DOCTYPE html><html><body>BRANCH_UI_V2</body></html>")
            g("add", ".")
            g("commit", "-qm", "branch ui v2")
            v2_sha = g("rev-parse", "HEAD").stdout.strip()
            g("checkout", "-q", "main")
            code3, _, pv_v2 = self._http_get(H, "/preview/feat/ui-change/")
            self.assertEqual(code3, 200)
            self.assertIn("BRANCH_UI_V2", pv_v2)
            self.assertIn(f"preview feat/ui-change@{v2_sha[:7]}", pv_v2)
            _, _, live_after = self._http_get(H, "/")
            self.assertNotIn("BRANCH_UI_V2", live_after)

            # Host header check still blocks DNS rebinding and sends preview CSP + nosniff
            fcode, fhdrs, _ = self._http_get(H, "/preview/feat/ui-change/", host="evil.example")
            self.assertEqual(fcode, 403)
            self.assertEqual(fhdrs.get("content-security-policy"), web._PREVIEW_CSP)
            self.assertEqual(fhdrs.get("x-content-type-options"), "nosniff")

            # stdlib errors (HEAD/POST 501, 414 URI too long) on /preview/ still send preview CSP + nosniff
            for method, path, want in (("HEAD", "/preview/main/", 501), ("POST", "/preview/main/", 501),
                                       ("GET", "/preview/" + "a" * 70000, 414)):
                with self.subTest(method=method, want=want):
                    ecode, ehdrs, _ = self._http_req(H, method, path)
                    self.assertEqual(ecode, want)
                    self.assertEqual(ehdrs.get("content-security-policy"), web._PREVIEW_CSP)
                    self.assertEqual(ehdrs.get("x-content-type-options"), "nosniff")

            # non-UTF-8 ref in packed-refs (must stay sorted) must not break valid previews or return 500
            g("pack-refs", "--all")
            pr = repo / ".git" / "packed-refs"
            pr_lines = pr.read_bytes().splitlines(keepends=True)
            bad_line = f"{branch_sha} refs/heads/bad-".encode("ascii") + b"\xff\n"
            hdr = [l for l in pr_lines if l.startswith(b"#")]
            body = [l for l in pr_lines if not l.startswith(b"#")]
            pr.write_bytes(b"".join(hdr + [bad_line] + body))
            raw_refs = subprocess.run(["git", "-C", str(repo), "for-each-ref", "refs/heads"],
                                      capture_output=True, check=True).stdout
            self.assertIn(b"refs/heads/bad-\xff", raw_refs)
            ok_code, _, ok_body = self._http_get(H, "/preview/main/")
            self.assertEqual(ok_code, 200)
            self.assertIn("MAIN_UI", ok_body)
            bad_code, bad_hdrs, _ = self._http_get(H, "/preview/bad-%ff/")
            self.assertEqual(bad_code, 404)
            self.assertEqual(bad_hdrs.get("content-security-policy"), web._PREVIEW_CSP)
            self.assertEqual(bad_hdrs.get("x-content-type-options"), "nosniff")
        finally:
            web.UI_FILE = old_ui

    def test_preview_rejects_malformed_case_mismatch_and_non_branch_refs(self):
        repo, _, branch_sha, _ = self._make_preview_repo()
        H = web.make_ui_handler(8765, repo=repo)
        calls = []
        orig_run = web.subprocess.run

        def spy(cmd, *a, **kw):
            calls.append((list(cmd), kw))
            return orig_run(cmd, *a, **kw)

        web.subprocess.run = spy
        try:
            malformed = [
                "/preview/", "/preview", "/preview/..", "/preview/../", "/preview/%2e%2e/",
                "/preview/a/../main/", "/preview/-x/", "/preview/--all/", "/preview/%2dx/",
                "/preview//etc/passwd", "/preview/./main/", "/preview/main//", "/preview/a//b/",
                "/preview/a/.git/", "/preview/a/b.lock/", "/preview/feat/ui./",
                "/preview/refs/heads/main/",
                "/preview/refs/tags/v1/", "/preview/refs/remotes/origin/remote-only/",
                "/preview/HEAD/", "/preview/@/", "/preview/main~1/", "/preview/main^/",
                "/preview/main@{0}/", "/preview/main:bin/ui.html/", "/preview/a%20b/",
                "/preview/a%5cb/", "/preview/%ff/", "/preview/feat/ui-change%2f",
            ]
            for path in malformed:
                with self.subTest(malformed=path):
                    code, hdrs, _ = self._http_get(H, path)
                    self.assertEqual(code, 404)
                    self.assertEqual(hdrs.get("content-security-policy"), web._PREVIEW_CSP)
                    self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(calls, [], f"git should never be called for malformed paths: {calls}")

            non_branches = [
                "/preview/does-not-exist/", "/preview/v1/", "/preview/origin/remote-only/",
                f"/preview/{branch_sha}/", f"/preview/{branch_sha[:7]}/",
                "/preview/bin/ui.html/", "/preview/feat/no-ui/", "/preview/feat/symlink-ui/",
                "/preview/MAIN/", "/preview/FEAT/UI-CHANGE/",
                "/preview/feat/ui-change;not-a-branch", "/preview/feat/ui-change#extra",
            ]
            for path in non_branches:
                with self.subTest(non_branch=path):
                    code, hdrs, _ = self._http_get(H, path)
                    self.assertEqual(code, 404)
                    self.assertEqual(hdrs.get("content-security-policy"), web._PREVIEW_CSP)
                    self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            # user input is never passed as a git ref argument: for-each-ref always takes literal refs/heads
            self.assertTrue(calls)
            for cmd, _ in calls:
                if "for-each-ref" in cmd:
                    self.assertIn("--end-of-options", cmd)
                    self.assertEqual(cmd[-1], "refs/heads")
        finally:
            web.subprocess.run = orig_run

    def test_preview_refuses_partial_clone_with_missing_blob(self):
        src, _, _, g_src = self._make_preview_repo()
        g_src("config", "uploadpack.allowfilter", "true")
        partial = self.d / "partial-repo"
        gcfg = self.d / "gitconfig"
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(gcfg), "GIT_CONFIG_NOSYSTEM": "1"}
        subprocess.run(
            ["git", "clone", "-q", "--no-checkout", "--filter=blob:none", f"file://{src}", str(partial)],
            check=True, capture_output=True, text=True, env=env,
        )
        before = self._tree_snapshot(partial)
        H = web.make_ui_handler(8765, repo=partial)
        calls = []
        orig_run = web.subprocess.run

        def spy(cmd, *a, **kw):
            calls.append(list(cmd))
            return orig_run(cmd, *a, **kw)

        web.subprocess.run = spy
        try:
            code, hdrs, _ = self._http_get(H, "/preview/main/")
        finally:
            web.subprocess.run = orig_run
        self.assertEqual(code, 404)
        self.assertEqual(hdrs.get("content-security-policy"), web._PREVIEW_CSP)
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        # refused before any object read (ls-tree / cat-file) and no objects fetched or written
        for cmd in calls:
            self.assertNotIn("ls-tree", cmd)
            self.assertNotIn("cat-file", cmd)
        self.assertEqual(self._tree_snapshot(partial), before)

        # config-only promisor remote (e.g. worktree without local pack dir) is also refused before object reads
        g_src("config", "remote.origin.promisor", "true")
        src_calls = []
        web.subprocess.run = lambda cmd, *a, **kw: (src_calls.append(list(cmd)), orig_run(cmd, *a, **kw))[1]
        try:
            code2, hdrs2, _ = self._http_get(web.make_ui_handler(8765, repo=src), "/preview/main/")
        finally:
            web.subprocess.run = orig_run
        self.assertEqual(code2, 404)
        self.assertEqual(hdrs2.get("content-security-policy"), web._PREVIEW_CSP)
        self.assertEqual(hdrs2.get("x-content-type-options"), "nosniff")
        for cmd in src_calls:
            self.assertNotIn("ls-tree", cmd)
            self.assertNotIn("cat-file", cmd)

    def test_preview_is_read_only_disables_lazy_fetch_and_leaves_no_files_refs_or_children(self):
        repo, _, _, g = self._make_preview_repo()
        H = web.make_ui_handler(8765, repo=repo)
        repo_before = self._tree_snapshot(repo)
        hub_before = self._tree_snapshot(config.HOME)
        refs_before = g("for-each-ref").stdout
        head_before = g("rev-parse", "HEAD").stdout
        status_before = g("status", "--porcelain").stdout
        cfg_before = g("config", "--list", "--local").stdout

        calls = []
        orig_run = web.subprocess.run

        def spy(cmd, *a, **kw):
            calls.append((list(cmd), kw))
            return orig_run(cmd, *a, **kw)

        web.subprocess.run = spy
        try:
            code, _, _ = self._http_get(H, "/preview/feat/ui-change/")
            self.assertEqual(code, 200)
            self.assertEqual(self._http_get(H, "/preview/unknown/")[0], 404)
            self.assertEqual(self._http_get(H, "/preview/-x/")[0], 404)
        finally:
            web.subprocess.run = orig_run

        self.assertTrue(calls)
        allowed_subcmds = {"config", "for-each-ref", "ls-tree", "cat-file"}
        for cmd, kw in calls:
            self.assertEqual(cmd[0], "git")
            self.assertIn("--no-optional-locks", cmd)
            self.assertIn("--no-replace-objects", cmd)
            self.assertIn("protocol.allow=never", cmd)
            subcmd = cmd[cmd.index("-C") + 2]
            self.assertIn(subcmd, allowed_subcmds)
            if subcmd != "config":
                self.assertIn("--end-of-options", cmd)
            env = kw.get("env") or {}
            self.assertEqual(env.get("GIT_NO_LAZY_FETCH"), "1")
            self.assertEqual(env.get("GIT_OPTIONAL_LOCKS"), "0")
            self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")
            self.assertEqual(env.get("GIT_NO_REPLACE_OBJECTS"), "1")
            self.assertEqual(kw.get("stdin"), subprocess.DEVNULL)
            self.assertGreater(kw.get("timeout", 0), 0)

        self.assertEqual(self._tree_snapshot(repo), repo_before)
        self.assertEqual(self._tree_snapshot(config.HOME), hub_before)
        self.assertEqual(g("for-each-ref").stdout, refs_before)
        self.assertEqual(g("rev-parse", "HEAD").stdout, head_before)
        self.assertEqual(g("status", "--porcelain").stdout, status_before)
        self.assertEqual(g("config", "--list", "--local").stdout, cfg_before)
        with self.assertRaises(ChildProcessError):
            os.waitpid(-1, os.WNOHANG)

    def _make_branch_repo(self):
        """main; feat/u: 2 unsigned commits; feat/s, feat/ssh, feat/x509: 1 commit each with a synthetic OpenPGP, SSH
        or X.509 signature header; feat/m: signed, then unsigned; feat/z = main. Isolated git config."""
        repo = self.d / "branch-repo"
        repo.mkdir()
        gcfg = self.d / "gitconfig"
        gcfg.write_text("")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
        env.update(GIT_CONFIG_GLOBAL=str(gcfg), GIT_CONFIG_NOSYSTEM="1")
        g = lambda *a, inp=None: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True,
                                                text=True, input=inp, env=env).stdout.strip()
        g("init", "-q", "-b", "main")
        for k, v in (("user.name", "test"), ("user.email", "test@example.invalid"), ("commit.gpgsign", "false")):
            g("config", k, v)
        (repo / "f").write_text("x\n")
        g("add", ".")
        g("commit", "-qm", "main")
        main, tree = g("rev-parse", "HEAD"), g("rev-parse", "HEAD^{tree}")
        who = "test <test@example.invalid> 1700000000 +0000"

        def commit(parent, msg, sig=None):
            if not sig:
                return g("commit-tree", tree, "-p", parent, "-m", msg)
            head = f"tree {tree}\nparent {parent}\nauthor {who}\ncommitter {who}\ngpgsig {sig[0]}\n"
            return g("hash-object", "-t", "commit", "-w", "--stdin",
                     inp=head + "".join(f" {l}\n" for l in sig[1:]) + f"\n{msg}\n")
        pgp = ["-----BEGIN PGP SIGNATURE-----", "", "iQEzBAABCAAdFiEE", "-----END PGP SIGNATURE-----"]
        ssh = ["-----BEGIN SSH SIGNATURE-----", "U1NIU0lHAAAAAQ", "-----END SSH SIGNATURE-----"]
        x509 = ["-----BEGIN SIGNED MESSAGE-----", "MIAGCSqGSIb3DQEHAqCAMIACAQEx", "-----END SIGNED MESSAGE-----"]
        u1 = commit(main, "u1")
        m1 = commit(main, "m1", pgp)
        for b, oid in (("feat/u", commit(u1, "u2")), ("feat/s", commit(main, "s", pgp)),
                       ("feat/ssh", commit(main, "ssh", ssh)), ("feat/x509", commit(main, "x509", x509)),
                       ("feat/m", commit(m1, "m2")), ("feat/z", main)):
            g("update-ref", f"refs/heads/{b}", oid)
        return repo, g

    def test_branch_git_reads_presence_and_runs_no_verifier(self):
        repo, g = self._make_branch_repo()
        trap, marker, allowed = self.d / "trap.sh", self.d / "verifier-ran", self.d / "allowed-signers"
        trap.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
        trap.chmod(0o755)
        allowed.write_text("")
        for k in ("gpg.program", "gpg.openpgp.program", "gpg.ssh.program", "gpg.x509.program"):
            g("config", k, str(trap))
        g("config", "gpg.ssh.allowedSignersFile", str(allowed))
        g("config", "log.showSignature", "true")
        for b in ("feat/s", "feat/ssh", "feat/x509"):  # control: a plain %G? runs the repository's verifier
            g("log", "-1", "--format=%G?", b)
            self.assertTrue(marker.exists(), b)
            marker.unlink()
        repo_before, hub_before = self._tree_snapshot(repo), self._tree_snapshot(config.HOME)
        refs_before, cfg_before = g("for-each-ref"), g("config", "--list", "--local")
        names = ["feat/u", "feat/s", "feat/ssh", "feat/x509", "feat/m", "feat/z", "feat/gone", jobs.NO_BRANCH]
        calls, orig = [], web.subprocess.Popen
        with patch.object(web.subprocess, "Popen", lambda cmd, *a, **kw: (calls.append((list(cmd), kw)),
                                                                          orig(cmd, *a, **kw))[1]):
            got = web.branch_git(repo, names)
        row = lambda state, ahead=None, signing=None: {"state": state, "ahead": ahead, "signing": signing}
        self.assertEqual(got, {"feat/u": row("open", 2, "unsigned"), "feat/s": row("open", 1, "signed"),
                               "feat/ssh": row("open", 1, "signed"), "feat/x509": row("open", 1, "signed"),
                               "feat/m": row("open", 2, "mixed"), "feat/z": row("open", 0),
                               "feat/gone": row("gone"), jobs.NO_BRANCH: row("unknown")})
        self.assertFalse(marker.exists())
        inert = [f"{k}=/usr/bin/false" for k in ("gpg.program", "gpg.openpgp.program", "gpg.ssh.program",
                                                 "gpg.x509.program")]
        for cmd, kw in calls:
            self.assertEqual(kw.get("env"), {**web._GIT_SAFE_ENV, "GIT_CEILING_DIRECTORIES": str(repo.parent)})
            self.assertEqual(kw.get("stderr"), subprocess.DEVNULL)
            for flag in ("--no-pager", "protocol.allow=never", "log.showSignature=false", *inert):
                self.assertIn(flag, cmd)
            sub = cmd[cmd.index("-C") + 2]
            self.assertIn(sub, {"config", "for-each-ref", "log", "cat-file"})
            self.assertEqual(kw.get("stdin"), subprocess.PIPE if sub == "cat-file" else subprocess.DEVNULL)
            self.assertFalse([a for a in cmd if "feat/" in a or jobs.NO_BRANCH in a], cmd)  # no branch name, ever
            if "--end-of-options" in cmd:
                for a in cmd[cmd.index("--end-of-options") + 1:]:
                    self.assertTrue(a in ("refs/heads", "refs/remotes/origin/HEAD", "--")
                                    or re.fullmatch(r"[0-9a-f]{40}\.\.[0-9a-f]{40}", a), cmd)
            if sub == "log":
                for a in ("--no-show-signature", "--format=%H %G?", "--max-count=1001", "--end-of-options"):
                    self.assertIn(a, cmd)
        self.assertEqual({c[c.index("-C") + 2] for c, _ in calls}, {"config", "for-each-ref", "log", "cat-file"})
        self.assertEqual((self._tree_snapshot(repo), self._tree_snapshot(config.HOME)), (repo_before, hub_before))
        self.assertEqual((g("for-each-ref"), g("config", "--list", "--local")), (refs_before, cfg_before))
        with self.assertRaises(ChildProcessError):
            os.waitpid(-1, os.WNOHANG)

    def test_branch_git_kills_a_wrapper_that_keeps_stdout_open_and_reads_refs_names(self):
        repo, g = self._make_branch_repo()
        for n in ("refs/feature", "refs/refs/feature"):
            g("update-ref", f"refs/heads/{n}", "main")
        self.assertEqual({n: s["state"] for n, s in web.branch_git(repo, ["refs/feature", "refs/refs/feature"]).items()},
                         {"refs/feature": "open", "refs/refs/feature": "open"})
        self.assertFalse(web.valid_branch("refs/feature"))  # preview and canvas callers keep the strict check
        pidfile = self.d / "wrapper.pid"
        wrapper = self.d / "git-wrapper"
        wrapper.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nsleep 30 &\necho x\n")  # the leader exits, sleep holds stdout
        wrapper.chmod(0o755)
        t0 = time.monotonic()
        with patch.object(web.shutil, "which", lambda _name: str(wrapper)):
            got = web.branch_git(repo, ["feat/u"], budget=0.5)
        self.assertLess(time.monotonic() - t0, 2)
        self.assertEqual(got, {"feat/u": {"state": "unknown", "ahead": None, "signing": None}})
        with self.assertRaises(ChildProcessError):  # the leader is reaped
            os.waitpid(-1, os.WNOHANG)
        group, end = int(pidfile.read_text()), time.monotonic() + 2
        while time.monotonic() < end:  # and its background child is killed with the group
            try:
                os.killpg(group, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("the wrapper's process group is still alive")

    def test_branch_git_degrades_on_limits_timeouts_and_bad_output(self):
        import time
        repo, g = self._make_branch_repo()
        unknown = {"state": "unknown", "ahead": None, "signing": None}
        with patch.object(web, "_AHEAD_MAX", 1):  # more commits than counted: no truncated number
            self.assertEqual(web.branch_git(repo, ["feat/u"]), {"feat/u": {**unknown, "state": "open"}})
        with patch.object(web, "_HDR_CAP", 100):  # the header fallback overflows: ahead kept, signing unknown
            self.assertEqual(web.branch_git(repo, ["feat/s"]), {"feat/s": {**unknown, "state": "open", "ahead": 1}})
        with patch.object(web, "_REF_CAP", 10):  # truncated ref listing: unknown, never gone
            self.assertEqual(web.branch_git(repo, ["feat/u", "feat/gone"]), {"feat/u": unknown, "feat/gone": unknown})
        g("config", "remote.origin.promisor", "true")
        self.assertEqual(web.branch_git(repo, ["feat/u", "feat/gone"]), {"feat/u": unknown, "feat/gone": unknown})
        g("config", "--unset", "remote.origin.promisor")
        for missing in (self.d / "nope", self.d, None):  # no such path, a folder without .git, no repo registered
            self.assertEqual(web.branch_git(missing, ["feat/u"]), {"feat/u": unknown})
        nested = repo / "nested"
        (nested / ".git").mkdir(parents=True)
        self.assertEqual(web.branch_git(nested, ["feat/u", "feat/gone"]), {"feat/u": unknown, "feat/gone": unknown})
        worktree = self.d / "linked"
        g("worktree", "add", "--detach", str(worktree))
        self.assertEqual(web.branch_git(worktree, ["feat/u"]), web.branch_git(repo, ["feat/u"]))
        slow = self.d / "slow-git"
        slow.write_text("#!/bin/sh\nexec sleep 30\n")
        slow.chmod(0o755)
        t0 = time.monotonic()
        with patch.object(web.shutil, "which", lambda _name: str(slow)):
            got = web.branch_git(repo, ["feat/u"], budget=0.5)
        self.assertLess(time.monotonic() - t0, 2)
        self.assertEqual(got, {"feat/u": unknown})
        with self.assertRaises(ChildProcessError):  # killed and reaped
            os.waitpid(-1, os.WNOHANG)
        # A ready pipe is still outside the budget when launching git used the remaining time.
        with patch.object(web, "time") as clock, patch.object(web.selectors, "DefaultSelector") as selector:
            clock.monotonic.side_effect = (0, 2, 2)
            self.assertIsNone(web._git_capped(repo, ["version"], 1024, deadline=1))
            selector.return_value.__enter__.return_value.select.assert_not_called()
        oid, oid2, tree = b"a" * 40, b"c" * 40, b"b" * 40
        out = lambda data, code=0: lambda args, cap, inp=None: subprocess.CompletedProcess(args, code, data, b"")
        obj = lambda o, body, kind=b"commit", size=None: \
            b"%s %s %d\n%s\n" % (o, kind, len(body) if size is None else size, body)
        signed = b"tree " + tree + b"\ngpgsig -----BEGIN PGP SIGNATURE-----\n x\n -----END PGP SIGNATURE-----\n\nmsg\n"
        cr = b"tree " + tree + b"\nauthor a <a> 1 +0000\rgpgsig x\n\nmsg\n\rgpgsig y\n"  # CR is not a line break
        self.assertEqual(web._signed_headers(out(obj(oid, signed) + obj(oid2, cr)), [oid, oid2]),
                         {oid: True, oid2: False})
        for bad in (obj(oid2, signed), obj(oid, signed, kind=b"tree"), obj(oid, signed, size=len(signed) + 1),
                    obj(oid, signed) + b"x", oid + b" missing\n", b""):
            self.assertIsNone(web._signed_headers(out(bad), [oid]), bad)
        self.assertIsNone(web._signed_headers(out(obj(oid, signed), 128), [oid]))
        self.assertIsNone(web._signed_headers(lambda *a: None, [oid]))
        self.assertEqual(web._ahead_signing(out(oid + b" G\n" + oid2 + b" U\n"), "x", "y"),
                         {"ahead": 2, "signing": "signed"})  # %G? statuses other than N and E are a signature
        for bad in (oid + b" Z\n", oid + b" G", b"x G\n"):  # unexpected status, incomplete output, not an oid
            self.assertEqual(web._ahead_signing(out(bad), "x", "y"), {})

    def test_cmd_ui_preview_prints_opens_validates_and_never_starts_server(self):
        import urllib.error
        import urllib.request

        opened, fetched, started = [], [], []
        old_open, old_run, old_start = urllib.request.urlopen, cli.subprocess.run, cli.start_ui

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(url, timeout=2):
            fetched.append((url, timeout))
            if url.endswith("/preview/missing/"):
                raise urllib.error.HTTPError(url, 404, "not found", {}, None)
            if url.endswith("/preview/slow/"):
                raise TimeoutError("timed out")
            return _Resp()

        urllib.request.urlopen = fake_urlopen
        cli.subprocess.run = lambda cmd, *a, **kw: opened.append(cmd)
        cli.start_ui = lambda p: started.append(p)
        try:
            # valid branch with --no-open: prints URL, does not call open
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cli.cmd_ui(argparse.Namespace(port=8765, no_open=True, preview="feat/ui-change"))
            self.assertEqual(buf.getvalue().strip(), "http://127.0.0.1:8765/preview/feat/ui-change/")
            self.assertEqual(opened, [])
            self.assertEqual([u for u, _ in fetched],
                             ["http://127.0.0.1:8765/api/jobs", "http://127.0.0.1:8765/preview/feat/ui-change/"])
            self.assertGreaterEqual(fetched[1][1], 10)

            # valid branch without --no-open: prints and calls open
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cli.cmd_ui(argparse.Namespace(port=8765, no_open=False, preview="feat/ui-change"))
            self.assertEqual(opened, [["open", "http://127.0.0.1:8765/preview/feat/ui-change/"]])

            # unknown branch returns 404 from server -> SystemExit, never opens or starts server
            opened.clear()
            with self.assertRaises(SystemExit) as cm:
                cli.cmd_ui(argparse.Namespace(port=8765, no_open=False, preview="missing"))
            self.assertIn("HTTP 404", str(cm.exception))
            self.assertEqual(opened, [])
            self.assertEqual(started, [])

            # preview timeout/OSError after /api/jobs succeeded -> SystemExit, never starts server
            with self.assertRaises(SystemExit) as cm:
                cli.cmd_ui(argparse.Namespace(port=8765, no_open=False, preview="slow"))
            self.assertIn("preview check failed", str(cm.exception))
            self.assertEqual(opened, [])
            self.assertEqual(started, [])

            # malformed branches exit immediately without network, open, or server start
            fetched.clear()
            for bad in ("", "..", "-x", "refs/tags/v1", "HEAD", "a/../b"):
                with self.subTest(bad=bad), self.assertRaises(SystemExit) as cm:
                    cli.cmd_ui(argparse.Namespace(port=8765, no_open=False, preview=bad))
                self.assertIn("invalid branch name", str(cm.exception))
            self.assertEqual(fetched, [])
            self.assertEqual(opened, [])
            self.assertEqual(started, [])

            # unreachable live server -> exits cleanly and NEVER starts foreground server
            def offline_urlopen(url, timeout=2):
                raise OSError("connection refused")

            urllib.request.urlopen = offline_urlopen
            with self.assertRaises(SystemExit) as cm:
                cli.cmd_ui(argparse.Namespace(port=8765, no_open=True, preview="feat/ui-change"))
            self.assertIn("live UI server not reachable", str(cm.exception))
            self.assertEqual(started, [])
            self.assertEqual(opened, [])
        finally:
            urllib.request.urlopen, cli.subprocess.run, cli.start_ui = old_open, old_run, old_start


class Reports(unittest.TestCase):
    """Canvas reports: the reporter role, the pinned renderer, checked inputs, restricted builds, the Canvas route."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(dir=TMP))
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENT_JOB_ID", None)  # this suite may itself run inside an agent job

    def _repo(self, name):
        """A repository with main and a branch feat/sum that fixes calc.py: (repo, base, head, git)."""
        repo = self.d / name
        repo.mkdir()
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True,
                                      env=env).stdout.strip()
        g("init", "-q", "-b", "main"); g("config", "user.name", "t"); g("config", "user.email", "t@example.invalid")
        g("config", "commit.gpgsign", "false")
        (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
        g("add", "."); g("commit", "-qm", "init")
        base = g("rev-parse", "HEAD")
        g("checkout", "-qb", "feat/sum")
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        g("commit", "-qam", "fix: sum")
        return repo, base, g("rev-parse", "HEAD"), g

    def _project(self, name, repo, tags=()):
        projects.save_project({"name": name, "repo": str(repo), "tags": list(tags), **config.PROJECT_DEFAULTS})
        return projects.load_project(name)

    @staticmethod
    def _job_dir(project, job_id, job, status="queued"):
        d = config.JOBS / project / job_id
        d.mkdir(parents=True)
        jobs.save_job(d, job)
        (d / "status").write_text(status)
        return d

    def test_the_reporter_is_started_and_continued_by_the_project_owner_only(self):
        repo, *_ = self._repo("r1")
        cfg = self._project("rep1", repo)
        orch = "20261224-000000-orchestrator-abcd"
        self.assertIsNone(projects.role_refusal("reporter", cfg, None))
        self.assertIn("project-owner only", projects.role_refusal("reporter", cfg, orch))
        self.assertIsNone(projects.harness_refusal("claude-code", cfg, "reporter"))
        try:  # a work project never gets claude-code, as for every role
            config.LOCAL_FILE.write_text(json.dumps({"tag_policies": {"work": {"forbidden_harnesses": ["claude-code"]}}}))
            self.assertIn("work repositories", projects.harness_refusal("claude-code", {**cfg, "tags": ["work"]}, "reporter"))
        finally:
            config.LOCAL_FILE.write_text("{}")
        with self.assertRaises(SystemExit) as cm:
            cli.cmd_delegate(argparse.Namespace(role="reporter", repo=str(repo)))
        self.assertIn("agent report", str(cm.exception))
        rid = "20261224-000000-reporter-abcd"
        d = self._job_dir("rep1", rid, {"id": rid, "project": "rep1", "role": "reporter", "repo": str(repo),
                                        "branch": "feat/sum", "session": "s", "harness": "codex", "model": "m"}, "done")
        job = jobs.load_job(d)
        self.assertEqual(jobs.validate(job, d), (None, "no provenance record matches this reporter job"))
        req = config.REPORTS / "rep1" / "requests" / f"{rid}.json"
        req.parent.mkdir(parents=True)
        req.write_text(json.dumps({"branch": "feat/sum", "base": "a" * 40, "head": "b" * 40}))
        self.assertEqual(jobs.validate(job, d), (cfg, None))
        self.assertIsNone(jobs.validate({**job, "branch": "feat/other"}, d)[0])
        moved = d.rename(self.d / "job")
        d.symlink_to(moved, target_is_directory=True)
        self.assertIsNone(jobs.validate(job, d)[0])
        d.unlink()
        moved.rename(d)
        a = argparse.Namespace(id=rid, message="fix the block", inputs=[])
        with patch.dict(os.environ, {"AGENT_JOB_ID": orch}), self.assertRaises(SystemExit) as cm:
            cli.reply_locked(a, d)
        self.assertIn("project-owner only", str(cm.exception))
        (config.REPORTS / "rep1" / rid).mkdir(parents=True)
        with self.assertRaises(SystemExit) as cm:
            cli.reply_locked(a, d)
        self.assertIn("already published (versions are immutable)", str(cm.exception))
        self.assertFalse((d / "pending_reply.json").exists())
        self.assertEqual(server.workdir_for({"project": "rep1", "role": "reporter", "repo": str(repo),
                                             "branch": "feat/sum"}), repo)  # no worktree, no checkout
        self.assertFalse((config.WORKTREES / "rep1").exists())

    # ------------------------------------------------------------ the pinned renderer

    def _pin(self, renderer=b"// renderer\n", extra=(), **over):
        """A test ZIP and a canvas.json that pins it, no renderer installed: (zip bytes, pin)."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z, warnings.catch_warnings():
            warnings.simplefilter("ignore")  # duplicate names on purpose
            z.writestr(report.RENDERER, renderer)
            z.writestr("LICENSE", "MIT")
            for name, data in extra:
                z.writestr(name, data)
        data = buf.getvalue()
        pin = {"tag": "v0.0.1-test.1", "url": "https://example.invalid/renderer.zip",
               "sha256": hashlib.sha256(data).hexdigest(), "renderer_sha256": hashlib.sha256(renderer).hexdigest(), **over}
        config.CANVAS_FILE.parent.mkdir(parents=True, exist_ok=True)
        config.CANVAS_FILE.write_text(json.dumps(pin))
        self._no_vendor()
        self.addCleanup(self._no_vendor)
        self.addCleanup(config.CANVAS_FILE.unlink, missing_ok=True)
        return data, pin

    @staticmethod
    def _no_vendor():
        p = config.VENDOR.parent
        p.unlink() if p.is_symlink() else shutil.rmtree(p, ignore_errors=True)

    def test_install_checks_both_digests_and_keeps_a_good_install(self):
        data, pin = self._pin()
        offline = lambda url: (_ for _ in ()).throw(OSError("offline"))
        self.assertEqual(report.verified_renderer()[0], None)
        self.assertFalse(report.install_renderer(fetch=offline)[0])  # offline, nothing installed: not ok, no traceback
        self.assertTrue(report.install_renderer(fetch=lambda url: data)[0])
        f = config.VENDOR / pin["tag"] / report.RENDERER
        self.assertEqual(report.verified_renderer(), (f, None))
        self.assertEqual(sorted(p.name for p in f.parent.iterdir()), ["LICENSE", report.RENDERER])
        self.assertEqual(report.install_renderer(fetch=offline), (True, f"ok      renderer {pin['tag']}"))  # no download
        f.write_bytes(b"tampered")  # a bad install is replaced only by a verified download, never removed first
        self.assertIn("does not match", report.verified_renderer()[1])
        self.assertFalse(report.install_renderer(fetch=offline)[0])
        self.assertFalse(report.install_renderer(fetch=lambda url: data + b"x")[0])
        self.assertEqual(f.read_bytes(), b"tampered")
        self.assertTrue(report.install_renderer(fetch=lambda url: data)[0])
        self.assertEqual(report.verified_renderer()[0], f)
        f.unlink(); f.symlink_to(self.d / "elsewhere.mjs")
        (self.d / "elsewhere.mjs").write_bytes(b"// renderer\n")  # right digest, but through a symlink
        self.assertIn("symlink", report.verified_renderer()[1])

    def test_install_refuses_a_bad_zip_or_pin_and_unpacks_nothing(self):
        data, pin = self._pin()
        self.assertIn("pinned sha256", report.install_renderer(fetch=lambda url: data + b"x")[1])
        link = zipfile.ZipInfo("link.mjs")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        cases = [({"renderer_sha256": "0" * 64}, (), "renderer_sha256"),
                 ({}, [("../evil.mjs", "x")], "unexpected members"), ({}, [("sub/x.mjs", "x")], "unexpected members"),
                 ({}, [("dir/", "")], "unexpected members"), ({}, [(link, "/etc/passwd")], "unexpected members"),
                 ({}, [(report.RENDERER, "// other")], "unexpected members"),  # a duplicate member
                 ({}, [(f"f{i}", "x") for i in range(10)], "unexpected members")]
        for over, extra, why in cases:
            with self.subTest(why=why, extra=[getattr(n, "filename", n) for n, _ in extra][:2]):
                data, pin = self._pin(extra=extra, **over)
                ok, msg = report.install_renderer(fetch=lambda url, data=data: data)
                self.assertFalse(ok)
                self.assertIn(why, msg)
                self.assertFalse((config.VENDOR / pin["tag"]).exists())
        for bad in ({"url": "http://example.invalid/r.zip"}, {"tag": "../x"}, {"sha256": "x"}):
            with self.subTest(pin=bad):
                data, pin = self._pin(**bad)
                self.assertFalse(report.install_renderer(fetch=lambda url, data=data: data)[0])
                self.assertIn("canvas.json", report.verified_renderer()[1])
        data, pin = self._pin()
        other = self.d / "other"
        other.mkdir()
        config.VENDOR.parent.mkdir(parents=True)
        config.VENDOR.symlink_to(other)
        ok, msg = report.install_renderer(fetch=lambda url: data)
        self.assertEqual((ok, list(other.iterdir())), (False, []))
        self.assertIn("symlink", msg)

    def test_install_sh_goes_on_when_the_renderer_cannot_be_installed(self):
        """The install.sh section as written: an unreachable download warns and the script continues (set -e)."""
        root = Path(__file__).resolve().parents[1]
        sh = (root / "bin" / "install.sh").read_text()
        block = sh[sh.index('echo "== Canvas renderer'):]
        block = block[:block.index("\nfi\n") + 4]
        hub = self.d / "hub"
        (hub / "config").mkdir(parents=True)
        (hub / "local.json").write_text("{}")
        pin = json.loads((root / "config" / "canvas.json").read_text())
        (hub / "config" / "canvas.json").write_text(json.dumps({**pin, "url": "https://127.0.0.1:9/renderer.zip"}))
        r = subprocess.run(["bash", "-c", "set -euo pipefail\nDRY=0\n" + block + "echo after"], capture_output=True,
                           text=True, timeout=120, env={**os.environ, "REPO": str(root), "HUB": str(hub)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("renderer not installed", r.stdout)
        self.assertTrue(r.stdout.rstrip().endswith("after"), r.stdout)
        self.assertFalse((hub / "vendor" / "context-canvas" / pin["tag"]).exists())

    def _install_real(self):
        """The real pinned renderer from AGENT_CANVAS_ZIP, or skip."""
        z = os.environ.get("AGENT_CANVAS_ZIP")
        if not z:
            self.skipTest("AGENT_CANVAS_ZIP is not set (path of the real renderer ZIP)")
        config.CANVAS_FILE.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(Path(__file__).resolve().parents[1] / "config" / "canvas.json", config.CANVAS_FILE)
        self.addCleanup(config.CANVAS_FILE.unlink, missing_ok=True)
        self._no_vendor()
        self.addCleanup(self._no_vendor)
        ok, msg = report.install_renderer(fetch=lambda url: Path(z).read_bytes())
        self.assertTrue(ok, msg)
        return report.verified_renderer()[0]

    def test_install_of_the_real_pinned_zip(self):
        f = self._install_real()
        self.assertEqual(sorted(p.name for p in f.parent.iterdir()),
                         ["INTEGRATION.md", "LICENSE", "canvas-build.mjs", "canvas-review-1.schema.json"])

    # ------------------------------------------------------------ the renderer's input

    RV, IMP = "20261224-010000-reviewer-0001", "20261224-020000-implementer-0002"

    def _inputs(self, name):
        repo, base, head, g = self._repo(name)
        cfg = self._project(name, repo)
        return cfg, {"branch": "feat/sum", "base": base, "head": head}, g

    @staticmethod
    def _src(*more, **over):
        return {"title": {"en": "Sum fix", "uk": "Виправлення суми"},
                "blocks": [{"id": "E1", "kind": "explain", "refs": ["C1"],
                            "text": {"en": "`add` <b>fixed</b> [[C1:2|here]]\n\nnext", "uk": "`add` виправлено"}},
                           {"id": "C1", "kind": "code", "path": "calc.py", "lines": [[1, 2]], "note": "n"}, *more],
                **over}

    @staticmethod
    def _v3(src, findings=()):
        """A source of the tests before format 3, with sections: cards by their finding's outcome or item, other blocks
        in the description, and a tests and an appendix block when none is given. Explicit sections are kept; without
        arrange.columns it gets one column in section order (the blocks list keeps its order: refusals name blocks[i])."""
        out = {f"{f['job']}#{f['ref']}": report._out(f) for f in findings}
        blocks = src.get("blocks")
        if not isinstance(blocks, list) or not blocks or not all(isinstance(b, dict) for b in blocks):
            return src
        sec = lambda b: ("problems" if out.get(report._ids(b)[0]) in ("open", "deferred") else "appendix") \
            if report._ids(b) and isinstance(report._ids(b)[0], str) else {"P": "problems", "S": "suggestions"}.get(
                str(b.get("item", "-"))[0], "description")
        blocks = [b if "section" in b else {**b, "section": sec(b)} for b in blocks]
        have = {b.get("section") for b in blocks}
        blocks += [{"id": "Y98", "kind": "explain", "section": "tests", "text": {"en": "2 passed", "uk": "2 пройшли"}}] * ("tests" not in have) + \
            [{"id": "Y99", "kind": "explain", "section": "appendix", "text": {"en": "process", "uk": "процес"}}] * (
                "appendix" not in have)
        arr = src.get("arrange", {})
        if isinstance(arr, dict) and "columns" not in arr and all(  # else a refusal names the block or field as given
                isinstance(b.get("id"), str) and b.get("section") in report.SECTIONS for b in blocks):
            near = arr.get("near") if isinstance(arr.get("near"), dict) else {}
            src = {**src, "arrange": {**arr, "columns": [[b["id"] for b in sorted(
                blocks, key=lambda b: report.SECTIONS.index(b["section"])) if b["id"] not in near]]}}
        return {**src, "blocks": blocks}

    @classmethod
    def _docs(cls, cfg, rec, src, findings=(), pair=None):
        return report.build_docs(cls._v3(src, findings), list(findings), cfg, rec, report.path_forms(cfg),
                                 report.private_names(cfg), pair)

    @staticmethod
    def _b(doc, bid):
        return next(b for b in doc["blocks"] if b["id"] == bid)

    @staticmethod
    def _facts(*ids, path="calc.py"):
        """pair_facts with problems (P…) in path and suggestions (S…), each proposed and answered by a named job."""
        p = lambda i: {"id": i, "path": path, "lines": [2, 2], "severity": "minor", "what": f"what {i}",
                       "why": f"why {i}", "proposed_by": "reviewer.main · codex/gpt-6.2-sol", "verdict": "agree",
                       "reason": "plausible", "verdict_by": "reviewer.second · agy/gemini-4-neon"}
        s = lambda i: {"id": i, "area": "tests", "what": f"what {i}", "why": f"why {i}", "effort": "small",
                       "proposed_by": "architect.main · codex/gpt-6.3-astra", "verdict": "dispute",
                       "reason": "not needed", "verdict_by": "reviewer.third · opencode/mai-code-2"}
        return {"review": {"available": True, "problems": [p(i) for i in ids if i[0] == "P"], "notes": []},
                "suggestions": {"available": True, "items": [s(i) for i in ids if i[0] == "S"]}}

    def _finding(self, ref="F1", **over):
        return {"job": self.RV, "ref": ref, "role": "reviewer", "model": "codex/gpt-6.2-sol", "severity": "major",
                "text": "naming", "outcome": None, "by": None, "commits": [], "commits_exact": False, "same_as": None,
                **over}

    def test_inputs_are_rebuilt_from_the_allowlist_with_code_frozen_from_git(self):
        cfg, rec, _ = self._inputs("in1")
        (Path(cfg["repo"]) / "calc.py").write_text("uncommitted\n")  # the working tree is never read
        docs = self._docs(cfg, rec, self._src(
            {"id": "T1", "kind": "text", "section": "tests", "title": {"en": "Tests", "uk": "Тести"}, "content": "2 passed"},
            {"id": "E2", "kind": "explain", "text": {"en": "beside", "uk": "поруч"}},
            {"id": "A1", "kind": "explain", "section": "appendix", "text": {"en": "process", "uk": "процес"}},
            tours=[{"id": "walk", "steps": [{"caption": {"en": "Here.", "uk": "Тут."}, "focus": ["C1:2", ["C1", 1, 2]]}]}],
            arrange={"columns": [["E1", "C1"], ["T1", "A1"]], "near": {"E2": "C1:2"}}))
        en, uk = docs["en"], docs["uk"]
        self.assertEqual((en["format"], en["id"], en["title"], uk["title"]),
                         ("canvas-review/1", f"report-{rec['head'][:12]}", "Sum fix", "Виправлення суми"))
        self.assertEqual(en["authors"], {"reporter": {"name": "reporter"}})
        self.assertEqual(self._b(en, "E1"), {"id": "E1", "kind": "explain", "refs": ["C1"], "html":
                         "<p><code>add</code> &lt;b&gt;fixed&lt;/b&gt; [[C1:2|here]]</p><p>next</p>"})
        self.assertEqual(self._b(uk, "E1")["html"], "<p><code>add</code> виправлено</p>")
        self.assertEqual(self._b(en, "C1"), {
            "id": "C1", "kind": "code", "note": "n", "path": "calc.py", "stamp": rec["head"][:12], "lang": "py",
            "segments": [{"start": 1, "lines": [{"n": 1, "text": "def add(a, b):", "added": False},
                                                {"n": 2, "text": "    return a + b", "added": True}]}]})
        self.assertEqual((self._b(en, "T1")["content"], self._b(en, "T1")["title"], self._b(uk, "T1")["title"]),
                         ("2 passed", "Tests", "Тести"))
        # the changed line 2: its old form in the inline diff after the code block, numbered at base only
        span = f"{rec['base'][:12]}..{rec['head'][:12]}"
        self.assertEqual(self._b(en, "Z101"), {"id": "Z101", "kind": "explain", "width": "wide", "title": "Diff of calc.py",
                                               "meta": span, "html": "<pre>1 1   def add(a, b):\n2   -     return a - b\n"
                                                                     "  2 +     return a + b</pre>"})
        self.assertEqual(self._b(uk, "Z101")["title"], "Зміни в calc.py")
        self.assertEqual(uk["tours"], [{"id": "walk", "steps": [{"caption": "Тут.", "focus": ["C1:2", ["C1", 1, 2],
                                                                                              "Z101"]}]}])
        # the reading order: the server's headings at each section start, near blocks after their target
        self.assertEqual([b["id"] for b in en["blocks"]],
                         ["Z1", "E1", "C1", "E2", "Z101", "Z2", "Z3", "Z4", "T1", "Z5", "A1"])
        self.assertEqual(en["arrange"], {"columns": [["Z1", "E1", "C1", "Z101"], ["Z2", "Z3", "Z4", "T1", "Z5", "A1"]],
                                         "near": {"E2": "C1:2"}})
        self.assertNotIn("layout", en)

    def test_inputs_refuse_what_the_renderer_would_read_or_print_raw(self):
        cfg, rec, _ = self._inputs("in2")
        e1 = lambda **kw: {"id": "E1", "kind": "explain", "text": {"en": "a", "uk": "б"}, **kw}
        cases = [({"layout": "layout.json"}, "layout"), ({"layout": {"en": {}, "uk": {}}}, "layout"),
                 ({"layout": {"C1": {"x": "1", "y": 0}}}, "layout"), ({"layout": {"C1": {"x": 1e9, "y": 0}}}, "layout"),
                 ({"authors": {"x": {"color": "red"}}}, "top level: unexpected field"), ({"sources": {}}, "top level"),
                 ({"blocks": [e1(refs=[["E1", "<b>label</b>"]])]}, "blocks[0].refs"),
                 ({"blocks": [e1(refs=["E1:0"])]}, "blocks[0].refs"), ({"blocks": [e1(html="<p>x</p>")]}, "unexpected field"),
                 ({"blocks": [{"id": "T1", "kind": "text", "file": "x.md"}]}, "blocks[0]: unexpected field"),
                 ({"blocks": [{"id": "C1", "kind": "code", "path": "calc.py", "lines": [[1, 1]], "content": "x"}]},
                  "blocks[0]: unexpected field"),
                 ({"blocks": [e1(id="P1")]}, "blocks[0].id"), ({"blocks": [e1(), e1()]}, "used twice"),
                 ({"blocks": [e1(id="E١")]}, "blocks[0].id"), ({"blocks": [e1(refs=["E1:1٢"])]}, "blocks[0].refs"),
                 ({"blocks": [e1(width=50)]}, "blocks[0].width"), ({"blocks": [{**e1(), "kind": "html"}]}, ".kind"),
                 ({"blocks": [{**e1(), "kind": []}]}, "blocks[0].kind"),
                 ({"blocks": [e1(text="english only")]}, "blocks[0].text: must be"),
                 ({"blocks": [e1(text={"en": "a", "uk": "\ud800"})]}, "blocks[0].text.uk: must be valid Unicode"),
                 ({"blocks": [e1(text={"en": "a"})]}, "blocks[0].text"), ({"blocks": [e1(title=["x"])]}, ".title"),
                 ({"blocks": [e1(text={"en": "a", "uk": "x" * 8001})]}, "blocks[0].text.uk"),
                 ({"blocks": [e1(id=f"E{i}") for i in range(121)]}, "blocks: 1 to 120"), ({"blocks": []}, "blocks"),
                 ({"layout": {f"E{i}": {"x": 0, "y": 0} for i in range(121)}}, "layout"),
                 ({"arrange": {"columns": [["E1"]] * 121}}, "arrange: rows and columns"),
                 ({"arrange": {"rows": [["E1"] * 121]}}, "arrange: rows and columns"),
                 ({"arrange": {"rows": [["E1"]]}}, "arrange.rows: not in report format 3"),
                 ({"arrange": {"columns": [["E1"]], "near": {"C1": "E9"}}}, "arrange.near.C1: E9 is not in"),
                 ({"tours": [{"id": "t", "steps": [{"caption": {"en": "a"}, "focus": ["E1"]}]}]},
                  "tours[0].steps[0].caption"),
                 ({"tours": [{"id": "t", "steps": [{"caption": "a", "focus": ["E1"]}]}]}, "tours[0].steps[0].caption"),
                 ({"tours": [{"id": "t", "steps": [{"caption": {"en": "a", "uk": "б"}, "focus": ["E1:x"]}]}]}, "focus"),
                 ({"tours": [{"id": "T", "steps": []}]}, "tours[0].id"),
                 ({"arrange": {"rows": [["E1"]], "x": 1}}, "arrange"), ({"arrange": {"near": {"E1": "<b>"}}}, "near")]
        for over, field in cases:
            with self.subTest(field=field, over=str(over)[:60]):
                src = {"blocks": [e1()], **over}
                with self.assertRaises(report.Refused) as cm:
                    self._docs(cfg, rec, src)
                self.assertIn(field, str(cm.exception))
        ids = [f"E{i}" for i in range(120)]  # at the limits: 120 blocks, columns and ids per column
        ns = [{"path": "calc.py", "why": "x"}]  # the changed file, listed rather than shown
        sec = {"E118": "tests", "E119": "appendix"}
        full = [e1(id=i, section=sec.get(i, "description"), **({"not_shown": ns} if i == "E7" else {})) for i in ids]
        for cols in ([ids], [[i] for i in ids]):  # the server's 5 headings come on top
            self.assertEqual(len(self._docs(cfg, rec, {"blocks": full, "arrange": {"columns": cols}})["en"]["blocks"]),
                             125)

    def test_sections_keep_their_order_and_cards_under_the_server_headings(self):
        cfg, rec, _ = self._inputs("sc1")
        build = lambda src, fs=(), pair=None: report.build_docs(src, list(fs), cfg, rec, report.path_forms(cfg),
                                                                report.private_names(cfg), pair)
        ex = lambda i, sec, **kw: {"id": i, "kind": "explain", "section": sec, "text": {"en": "a", "uk": "б"}, **kw}
        cd = lambda i, sec, **kw: {"id": i, "kind": "comment", "section": sec, "text": {"en": "c", "uk": "ц"}, **kw}
        c1 = {"id": "C1", "kind": "code", "section": "description", "path": "calc.py", "lines": [[1, 2]]}
        k1, k2 = cd("K1", "problems", item="P1", refs=["C1:2"]), cd("K2", "suggestions", item="S1")
        t1, a1 = ex("T1", "tests"), ex("A1", "appendix")
        src = lambda *mid, **kw: {"blocks": [ex("E1", "description", refs=["C1"]), c1, *mid], **kw}
        fx, f1 = self._facts("P1", "S1"), self._finding()  # f1: open
        ids = lambda doc: [b["id"] for b in doc["blocks"]]
        self.assertEqual(ids(build(src(k1, k2, t1, a1), (), fx)["en"]),  # Z101: C1's inline diff
                         ["Z1", "E1", "C1", "Z101", "Z2", "K1", "Z3", "K2", "Z4", "T1", "Z5", "A1"])
        one = build(src(k1, k2, t1, a1), (), fx)["en"]  # without columns: the blocks list, in its order, is one column
        self.assertEqual(one["arrange"], {"columns": [ids(one)]})
        beside = build(src(k1, k2, t1, a1, ex("K3", "problems"), arrange={"near": {"K3": "K1"}}), (), fx)["en"]
        self.assertEqual((ids(beside), beside["arrange"]["near"]), (  # a near key may stand anywhere in the list
            ["Z1", "E1", "C1", "Z101", "Z2", "K1", "K3", "Z3", "K2", "Z4", "T1", "Z5", "A1"], {"K3": "K1"}))
        cols = lambda *c: {"arrange": {"columns": [list(x) for x in c]}}
        fixed = {**f1, "outcome": "fixed"}
        cases = [(src({**k1, "section": None}, k2, t1, a1), (), fx, "blocks[2].section: description, problems"),
                 (src(k1, k2, ex("T1", "risks"), a1), (), fx, "blocks[4].section"),
                 (src(k1, k2, t1, ex("Z9", "appendix")), (), fx, "blocks[5].id: a capital letter (not P or Z"),
                 (src({**k1, "item": "P9"}, k2, t1, a1), (), fx, "blocks[2].item: a problem or suggestion"),
                 (src({**k1, "finding": f"{self.RV}#F1"}, k2, t1, a1), [f1], fx, "blocks[2].item"),
                 (src(k1, k2, t1, a1), (), None, "blocks[2].item"),  # no review: there is no P1
                 (src(k2, t1, a1), (), fx, "every finding, problem and suggestion needs exactly one card; missing: P1"),
                 (src(k1, {**k1, "id": "K3"}, k2, t1, a1), (), fx, "has more than one card"),
                 (src({**k1, "section": "suggestions"}, k2, t1, a1), (), fx, "blocks[2].section: problems for this card"),
                 (src(k1, {**k2, "section": "problems"}, t1, a1), (), fx, "blocks[3].section: suggestions for this"),
                 (src(k1, k2, t1, a1, cd("K3", "appendix", finding=f"{self.RV}#F1")), [f1], fx,
                  "blocks[6].section: problems for this card"),
                 (src(k1, cd("K3", "problems", finding=f"{self.RV}#F1"), k2, t1, a1), [fixed], fx,
                  "blocks[3].section: appendix for this card"),
                 (src(k1, cd("K3", "problems"), k2, t1, a1), (), fx, "blocks[3].item: a card in problems or suggestions"),
                 (src(k1, k2, cd("K3", "suggestions"), t1, a1), (), fx, "blocks[4].item"),
                 (src(k1, k2, a1), (), fx, "blocks: section tests needs at least one block"),
                 (src(k1, k2, t1), (), fx, "blocks: section appendix needs at least one block"),
                 (src({**k1, "refs": ["E1"]}, k2, t1, a1), (), fx, "blocks[2].refs: problem P1 is in a file a code"),
                 (src(k1, k2, t1, a1, **cols(["E1", "C1", "T1"], ["K1", "K2", "A1"])), (), fx,
                  "arrange.columns[1][0]: the columns, read left to right, follow the section order"),
                 (src(k1, k2, t1, a1, **cols(["E1", "C1", "E1", "K1", "K2", "T1", "A1"])), (), fx,
                  "arrange.columns[0][2]: a block of the report, listed once"),
                 (src(k1, k2, t1, a1, arrange={"columns": [["E1", "C1", "K1", "K2", "T1", "A1"]], "near": {"C1": "E1"}}),
                  (), fx, "arrange.columns[0][1]: a block of the report, listed once, not a near key"),
                 (src(k1, k2, t1, a1, **cols(["E1", "C1", "K1", "K2", "T1"])), (), fx,
                  "arrange.columns: every block is in a column or near one; missing: A1"),
                 (src(k1, k2, t1, a1, arrange={"columns": [["E1", "C1", "K1", "K2", "A1"]], "near": {"T1": "C1:2"}}),
                  (), fx, "arrange.near.T1: a block beside a block of its own section"),
                 (src(k1, k2, t1, a1, layout={"C1": {"x": 0, "y": 0}}), (), fx, "layout: not in report format 3"),
                 (src(k1, k2, t1, a1, arrange={"rows": [["E1"]]}), (), fx, "arrange.rows: not in report format 3"),
                 ({"blocks": [t1, k2, a1, ex("E1", "description", refs=["C1"]), c1, k1]}, (), fx,
                  "blocks[1].section: without arrange.columns the blocks, in their order, follow the section order"),
                 (src(k1, k2, a1, t1), (), fx, "blocks[5].section: without arrange.columns the blocks")]
        for s, fs, pair_, field in cases:
            with self.subTest(field=field):
                with self.assertRaises(report.Refused) as cm:
                    build(s, fs, pair_)
                self.assertIn(field, str(cm.exception))
        near = build(src(k1, ex("K3", "problems"), k2, t1, a1, arrange={
            "columns": [["E1", "C1"], ["K1", "K2", "T1", "A1"]], "near": {"K3": "K1"}}), (), fx)["en"]
        self.assertEqual(ids(near), ["Z1", "E1", "C1", "Z101", "Z2", "K1", "K3", "Z3", "K2", "Z4", "T1", "Z5", "A1"])
        self.assertEqual(near["arrange"], {"columns": [["Z1", "E1", "C1", "Z101"], ["Z2", "K1", "Z3", "K2", "Z4", "T1",
                                                                                   "Z5", "A1"]], "near": {"K3": "K1"}})

    def test_item_cards_and_headings_come_from_the_stage_jobs(self):
        """Problem and suggestion cards: the stage's text literal, the names from the stage jobs' runs; the headings
        say what each section holds and why a stage's section is not available."""
        cfg, rec, _ = self._inputs("sc2")
        fx = self._facts("P1", "S1", "S2")
        fx["review"]["problems"][0]["what"] = "<img src=x>[[C1|x]]"
        fx["suggestions"]["items"][0].update(corrected_by="architect.helper · agy/gemini-4-neon", correction="smaller")
        fx["suggestions"]["items"][1].update(verdict=None, reason=None, verdict_by=None)
        cd = lambda i, sec, item, refs=(): {"id": i, "kind": "comment", "section": sec, "item": item, "refs": list(refs),
                                            "text": {"en": "plain [[C1:2|here]]", "uk": "просто"}}
        src = self._src(cd("K1", "problems", "P1", ["C1:2"]), cd("K2", "suggestions", "S1"),
                        cd("K3", "suggestions", "S2"))
        docs = self._docs(cfg, rec, src, (), fx)
        en, uk = docs["en"], docs["uk"]
        k1 = self._b(en, "K1")
        self.assertEqual(k1, {"id": "K1", "kind": "comment", "refs": ["C1:2"], "author": "a1", "badge": "minor · agreed",
                              "label": "P1 · minor", "html":
                              "<p><b>P1</b> <code>calc.py:2-2</code> &lt;img src=x&gt;&#91;&#91;C1|x&#93;&#93;</p>"
                              "<p>why P1</p><p>plain [[C1:2|here]]</p><p><i>proposed by reviewer.main · "
                              "codex/gpt-6.2-sol · agreed by reviewer.second · agy/gemini-4-neon: plausible</i></p>"})
        self.assertEqual(en["authors"], {"reporter": {"name": "reporter"}, "a1": {"name": "reviewer.main · codex/gpt-6.2-sol"},
                                         "a2": {"name": "architect.main · codex/gpt-6.3-astra"}})
        self.assertIn("<p><i>запропонував reviewer.main · codex/gpt-6.2-sol · погодився reviewer.second · "
                      "agy/gemini-4-neon: plausible</i></p>", self._b(uk, "K1")["html"])
        k2, k3 = self._b(en, "K2"), self._b(en, "K3")
        self.assertEqual((k2["author"], k2["badge"], k2["label"], k3["badge"]),
                         ("a2", "small · disputed", "S1 · small", "small · not reviewed"))
        self.assertTrue(k2["html"].startswith("<p><b>S1</b> <code>tests</code> what S1</p><p>why S1</p>"))
        self.assertTrue(k2["html"].endswith(
            "<p><i>proposed by architect.main · codex/gpt-6.3-astra · corrected by architect.helper · agy/gemini-4-neon: "
            "smaller · disputed by reviewer.third · opencode/mai-code-2: not needed</i></p>"))
        self.assertTrue(k3["html"].endswith("<p><i>proposed by architect.main · codex/gpt-6.3-astra · not reviewed</i></p>"))
        z = {f"Z{k}" for k in range(1, 6)}  # the headings (Z101 is calc.py's inline diff)
        heads = lambda doc: {b["id"]: (b["title"], b["html"]) for b in doc["blocks"] if b["id"] in z}
        self.assertEqual(heads(en), {
            "Z1": ("PR description", "<p>What the PR changes and why, how it works, and the review tour.</p>"),
            "Z2": ("Potential problems", "<p>The PR review pair found 1 potential problem(s); each card names who "
                                         "proposed and who answered it.</p>"),
            "Z3": ("Suggestions", "<p>2 suggestion(s) of the architect pair, each answered by a reviewer.</p>"),
            "Z4": ("Tests", "<p>What covers which part, and what was run.</p>"),
            "Z5": ("Appendix", "<p>Settled findings and the process.</p>")})
        self.assertEqual([t for t, _ in heads(uk).values()], ["Опис PR", "Можливі проблеми", "Пропозиції", "Тести",
                                                              "Додаток"])
        self.assertTrue(all(set(b) == {"id", "kind", "title", "width", "html"} and b["kind"] == "explain"
                            for b in en["blocks"] if b["id"] in z))
        failed = {"review": {"available": False, "why": "reviewer.main failed <b>"},
                  "suggestions": {"available": False, "why": "the review is not available"}}
        not_verified = {"id": "E2", "kind": "explain", "section": "problems", "text": {"en": "a", "uk": "б"}}
        off = heads(self._docs(cfg, rec, self._src(not_verified), (), failed)["en"])  # an explain block is no problem
        self.assertEqual((off["Z2"][1], off["Z3"][1]), (
            "<p>The PR review is not available (reviewer.main failed &lt;b&gt;). No open problems.</p>",
            "<p>Suggestions are not available (the review is not available).</p>"))
        none = {"review": {"available": True, "problems": [], "notes": []}, "suggestions": {"available": True, "items": []}}
        off = heads(self._docs(cfg, rec, self._src(), (), none)["uk"])
        self.assertEqual((off["Z2"][1], off["Z3"][1]), (
            "<p>Пара рецензентів знайшла можливих проблем: 0; на кожній картці — хто запропонував і хто відповів. "
            "Відкритих проблем немає.</p>", "<p>Пропозицій немає.</p>"))

    def test_code_excerpts_come_only_from_regular_text_files_at_the_recorded_head(self):
        cfg, rec, g = self._inputs("in3")
        repo = Path(cfg["repo"])
        (repo / "big.py").write_text("".join(f"x{i} = {i}\n" for i in range(1, 1301)))
        (repo / "bin.dat").write_bytes(b"\x00\x01")
        (repo / "latin.txt").write_bytes(b"caf\xe9\n")
        (repo / "link").symlink_to("calc.py")
        g("add", "."); g("update-index", "--add", "--cacheinfo", f"160000,{rec['base']},mod")
        g("commit", "-qm", "more")
        rec["head"] = g("rev-parse", "HEAD")
        code = lambda path, lines, i=1: {"id": f"C{i}", "kind": "code", "path": path, "lines": lines}
        runs = [[a, a + 24] for a in range(1, 201, 25)]
        cases = [(code("../calc.py", [[1, 1]]), "blocks[0].path"), (code("/etc/passwd", [[1, 1]]), "blocks[0].path"),
                 (code("missing.py", [[1, 1]]), "regular UTF-8"), (code("link", [[1, 1]]), "regular UTF-8"),
                 (code("mod", [[1, 1]]), "regular UTF-8"), (code("bin.dat", [[1, 1]]), "regular UTF-8"),
                 (code("latin.txt", [[1, 1]]), "regular UTF-8"), (code("calc.py", [[1, 3]]), "past the end"),
                 (code("big.py", [[1, 201]]), "blocks[0].lines"), (code("big.py", [[5, 6], [1, 2]]), "blocks[0].lines"),
                 (code("big.py", [[1, 150], [151, 201]]), "at most 200 lines across"),
                 (code("big.py", [[i, i] for i in range(1, 10)]), "blocks[0].lines"),
                 (code("big.py", [[0, 1]]), "blocks[0].lines")]
        for block, field in cases:
            with self.subTest(path=block["path"], lines=block["lines"][:2]):
                with self.assertRaises(report.Refused) as cm:
                    self._docs(cfg, rec, {"blocks": [block]})
                self.assertIn(field, str(cm.exception))
        rest = {"id": "E1", "kind": "explain", "text": {"en": "a", "uk": "б"}, "not_shown": [  # no code block can show
            {"path": p, "why": "x"} for p in ("bin.dat", "calc.py", "latin.txt", "link", "mod")]}
        self._docs(cfg, rec, {"blocks": [code("big.py", runs, i) for i in range(1, 21)] + [rest]})  # 20 × 200 lines
        with self.assertRaises(report.Refused) as cm:
            self._docs(cfg, rec, {"blocks": [code("big.py", runs, i) for i in range(1, 22)] + [rest]})
        self.assertIn("blocks[20]: past the budget of 60 code blocks and 4000 code lines", str(cm.exception))
        self._docs(cfg, rec, {"blocks": [code("big.py", [[i, i]], i) for i in range(1, 61)] + [rest]})  # 60 code blocks
        with self.assertRaises(report.Refused) as cm:
            self._docs(cfg, rec, {"blocks": [code("big.py", [[i, i]], i) for i in range(1, 62)] + [rest]})
        self.assertIn("blocks[60]: past the budget", str(cm.exception))
        self.assertEqual(len(self._b(self._docs(cfg, rec, {"blocks": [code("big.py", runs), rest]})["en"], "C1")[
            "segments"]), 8)
        self.assertIsNone(report.check_revs(repo, rec["base"], rec["head"]))
        g("checkout", "-q", "--orphan", "other"); g("commit", "-qm", "unrelated")
        other = g("rev-parse", "HEAD")
        for base, head, why in [(rec["head"], rec["base"], "not an ancestor"), (other, rec["head"], "not an ancestor"),
                                ("0" * 40, rec["head"], "not a commit"), (rec["base"], "HEAD", "not a commit"),
                                (rec["base"], g("rev-parse", "HEAD^{tree}"), "not a commit")]:
            with self.subTest(why=why, base=base[:8]):
                self.assertIn(why, report.check_revs(repo, base, head))
        (repo / "sub").mkdir()  # inside the repository, but no .git of its own: git never reads the parent's
        self.assertIn("cannot be read safely", report.check_revs(repo / "sub", rec["base"], rec["head"]))
        g("config", "remote.origin.promisor", "true")
        self.assertIn("cannot be read safely", report.check_revs(repo, rec["base"], rec["head"]))

    def test_removed_lines_show_in_an_inline_diff_and_a_deleted_file_at_base(self):
        """A code block keeps its head lines; the lines base..head removed inside or at the edge of its ranges come in
        a server block right after it (Z101…): base and head numbers, -/+, the text escaped. A deleted file is a block
        numbered at base, every line removed; both count toward the budgets and the coverage."""
        cfg, rec, g = self._inputs("rm1")
        repo = Path(cfg["repo"])
        w = lambda name, *ls: (repo / name).write_text("".join(f"{x}\n" for x in ls))
        w("m.py", "l1", f'l2 "{repo}/data"', "l3", "l4", "l5 </pre><img src=x>[[C1|x]]", "l6", "l7", "l8", "l9", "l10")
        w("gone.py", "old1", "old2")
        w("big.py", *(f"b{i}" for i in range(1, 301)))
        (repo / "bin.dat").write_bytes(b"\x00\x01")
        (repo / "flip.py").write_bytes(b"\x00binary\n")  # binary at base, text at head: git shows no hunks
        (repo / "sub").mkdir()
        (repo / "sub" / "flop.py").write_bytes(b"\x00binary\n")  # the same, listed as a folder
        w("same.py", "s1")  # unchanged
        g("add", "."); g("commit", "-qm", "base")
        rec["base"] = g("rev-parse", "HEAD")
        # head: two lines removed at the start, line 5 changed, a line added after l7, the last line removed
        w("m.py", "l3", "l4", "L5", "l6", "l7", "new", "l8", "l9")
        w("new.py", "n1", "n2")
        w("flip.py", "x = 1")
        w("sub/flop.py", "y = 2")
        w("big.py", *(f"b{i}" for i in range(1, 301) if not 101 <= i <= 150))
        g("rm", "-q", "gone.py", "bin.dat"); g("add", "."); g("commit", "-qm", "head")
        rec["head"] = g("rev-parse", "HEAD")
        code = lambda i, path, *rs: {"id": f"C{i}", "kind": "code", "path": path, "lines": [list(r) for r in rs]}
        rest = {"id": "E9", "kind": "explain", "text": {"en": "a", "uk": "б"},
                "not_shown": [{"path": p, "why": "x"} for p in ("big.py", "bin.dat", "flip.py", "sub/")]}
        blocks = [code(1, "m.py", (1, 8)), code(2, "m.py", (1, 2), (3, 4)), code(3, "m.py", (6, 7)),
                  code(4, "gone.py", (1, 2)), code(5, "new.py", (1, 2)), code(6, "m.py", (8, 8)), rest]
        src = {"blocks": blocks, "arrange": {"columns": [["C1", "C2", "C3", "C4", "C5", "E9", "Y98", "Y99"]],
                                             "near": {"C6": "C3:6"}},
               "tours": [{"id": "t", "steps": [{"caption": {"en": "a", "uk": "б"}, "focus": [["C2", 1, 2], "C2:3", "C3"]},
                                               {"caption": {"en": "c", "uk": "в"}, "focus": ["C6"]}]}]}
        docs = self._docs(cfg, rec, src)  # Y98, Y99: the tests and appendix blocks of _v3
        en, uk = docs["en"], docs["uk"]
        self.assertEqual([b["id"] for b in en["blocks"]], ["Z1", "C1", "Z101", "C2", "Z102", "C3", "C6", "Z103", "C4",
                                                           "C5", "E9", "Z2", "Z3", "Z4", "Y98", "Z5", "Y99"])
        self.assertEqual(en["arrange"], {"columns": [["Z1", "C1", "Z101", "C2", "Z102", "C3", "C4", "C5", "E9", "Z2",
                                                      "Z3", "Z4", "Y98", "Z5", "Y99"]],
                                         "near": {"C6": "C3:6", "Z103": "C3:6"}})
        self.assertEqual([s["focus"] for s in uk["tours"][0]["steps"]],
                         [[["C2", 1, 2], "C2:3", "C3", "Z102"], ["C6", "Z103"]])  # C3 removes nothing: no diff
        c1 = self._b(en, "C1")  # the native block: head lines only, the added ones marked
        self.assertEqual((c1["stamp"], [(x["n"], x["text"], x["added"]) for x in c1["segments"][0]["lines"]]), (
            rec["head"][:12], [(1, "l3", False), (2, "l4", False), (3, "L5", True), (4, "l6", False), (5, "l7", False),
                               (6, "new", True), (7, "l8", False), (8, "l9", False)]))
        z1 = self._b(en, "Z101")
        self.assertEqual({k: v for k, v in z1.items() if k != "html"}, {
            "id": "Z101", "kind": "explain", "width": "wide", "title": "Diff of m.py",
            "meta": f"{rec['base'][:12]}..{rec['head'][:12]}"})
        self.assertEqual(self._b(uk, "Z101")["title"], "Зміни в m.py")
        self.assertEqual(z1["html"], "<pre>" + "\n".join([  # start of file, a changed line, an addition, end of file
            " 1    - l1", " 2    - l2 &quot;&lt;repo&gt;/data&quot;", " 3  1   l3", " 4  2   l4",
            " 5    - l5 &lt;/pre&gt;&lt;img src=x&gt;&#91;&#91;C1|x&#93;&#93;", "    3 + L5", " 6  4   l6", " 7  5   l7",
            "    6 + new", " 8  7   l8", " 9  8   l9", "10    - l10"]) + "</pre>")
        self.assertNotIn(str(repo), json.dumps(docs))
        self.assertEqual(self._b(en, "Z102")["html"], "<pre>" + "\n".join([  # the shared edge, shown once
            " 1    - l1", " 2    - l2 &quot;&lt;repo&gt;/data&quot;", " 3  1   l3", " 4  2   l4", "⋯",
            " 5    - l5 &lt;/pre&gt;&lt;img src=x&gt;&#91;&#91;C1|x&#93;&#93;", "    3 + L5", " 6  4   l6"]) + "</pre>")
        self.assertEqual(self._b(en, "Z103")["html"], "<pre> 9  8   l9\n10    - l10</pre>")  # C6, beside C3
        c4, c5 = self._b(en, "C4"), self._b(en, "C5")  # the deleted file at base; a new file: no diff
        self.assertEqual((c4["stamp"], c4["segments"]), (rec["base"][:12], [{"start": 1, "lines": [
            {"n": 1, "text": "- old1", "added": False}, {"n": 2, "text": "- old2", "added": False}]}]))
        self.assertEqual([x["added"] for x in c5["segments"][0]["lines"]], [True, True])
        cases = [(code(1, "bin.dat", (1, 1)), "blocks[0].path: is not a regular UTF-8 file"),
                 (code(1, "gone.py", (1, 3)), f"blocks[0].lines: past the end of the file (2 lines at {rec['base'][:12]})"),
                 (code(1, "big.py", (1, 151)), "blocks[0].lines: at most 200 lines across the block's ranges, removed"),
                 (code(1, "big.py", (90, 100), (101, 240)), "blocks[0].lines: at most 200"),  # 151 + 50 removed
                 (code(1, "flip.py", (1, 1)), f"blocks[0].path: its changes since {rec['base'][:12]} cannot be read")]
        listed = {**rest, "not_shown": [{"path": p, "why": "x"} for p in ("big.py", "bin.dat", "flip.py", "gone.py",
                                                                         "m.py", "new.py", "sub/")]}
        for block, field in cases:
            with self.subTest(field=field):
                with self.assertRaises(report.Refused) as cm:
                    self._docs(cfg, rec, {"blocks": [block, listed]})
                self.assertIn(field, str(cm.exception))
        real = report._git  # a failed or capped git diff: the changes are unknown, never shown as none
        with patch.object(report, "_git", lambda repo, args, cap=1 << 20: None if args[0] == "diff" else real(
                repo, args, cap)), self.assertRaises(report.Refused) as cm:
            self._docs(cfg, rec, {"blocks": [code(1, "m.py", (1, 8)), listed]})
        self.assertIn("blocks[0].path: its changes since", str(cm.exception))
        same = self._docs(cfg, rec, {"blocks": [code(1, "same.py", (1, 1)), listed]})["en"]  # unchanged: valid, no diff
        self.assertEqual(([x["added"] for x in self._b(same, "C1")["segments"][0]["lines"]],
                          [b["id"] for b in same["blocks"] if b["id"].startswith("Z1")]), ([False], ["Z1"]))
        # a finding in a listed file whose changes cannot be read refers to any code or text block; a readable diff
        # still needs a block of that file
        card = lambda refs: {"id": "K1", "kind": "comment", "finding": f"{self.RV}#F1", "refs": refs,
                             "text": {"en": "a", "uk": "б"}}
        cite = lambda loc, refs: self._docs(cfg, rec, {"blocks": [code(1, "same.py", (1, 1)), card(refs), listed]},
                                            [self._finding(text=f"sign `{loc}`")])
        for loc in ("flip.py:1", "sub/flop.py:1"):
            self.assertEqual(self._b(cite(loc, ["C1"])["en"], "K1")["refs"], ["C1"])
        for loc, refs in (("flip.py:1", []), ("flip.py:1", ["Y98"]), ("m.py:3", ["C1"])):  # Y98: an explain block
            with self.subTest(loc=loc, refs=refs), self.assertRaises(report.Refused) as cm:
                cite(loc, refs)
            self.assertIn(f"blocks[1].refs: finding {self.RV}#F1 names a location", str(cm.exception))
        # big.py removed 50 lines before head line 101: 150 head and 50 removed lines a block, 4000 in 20 blocks;
        # the six blocks above have 27 lines: 19 more fit (5 headings, 28 blocks, 22 diffs), 20 do not
        more = [code(i, "big.py", (51, 200)) for i in range(7, 27)]
        self.assertEqual(len(self._docs(cfg, rec, {"blocks": [*blocks[:6], *more[:19], rest]})["en"]["blocks"]), 55)
        with self.assertRaises(report.Refused) as cm:
            self._docs(cfg, rec, {"blocks": [*blocks[:6], *more, rest]})
        self.assertIn("blocks[25]: past the budget of 60 code blocks and 4000 code lines (removed lines included)",
                      str(cm.exception))

    def test_every_string_is_scrubbed_and_private_names_are_refused(self):
        cfg, rec, g = self._inputs("in4")
        repo, home = Path(cfg["repo"]), str(Path.home())
        (repo / "paths.py").write_text(f'ROOT = "{repo}/data"\n')
        g("add", "."); g("commit", "-qm", "paths")
        rec["head"] = g("rev-parse", "HEAD")
        f = self._finding(outcome="fixed", commits=[{"sha": "abc1234", "subject": f"fix {repo}/calc.py"}],
                          commits_exact=True)
        src = self._src({"id": "C2", "kind": "code", "path": "paths.py", "lines": [[1, 1]], "note": f"{config.HOME}/logs"},
                        {"id": "K1", "kind": "comment", "finding": f"{self.RV}#F1",
                         "text": {"en": "see the log", "uk": f"див. {home}/x"}})
        docs = self._docs(cfg, rec, src, [f])
        text = json.dumps(docs, ensure_ascii=False)
        for p in {str(repo), os.path.realpath(repo), str(config.HOME), home}:
            self.assertNotIn(p, text)
        c2, k1, uk1 = self._b(docs["en"], "C2"), self._b(docs["en"], "K1"), self._b(docs["uk"], "K1")
        self.assertEqual((c2["segments"][0]["lines"][0]["text"], c2["note"]), ('ROOT = "<repo>/data"', "<hub>/logs"))
        self.assertIn("fixed in abc1234 fix &lt;repo&gt;/calc.py", k1["html"])  # escaped inside html
        self.assertIn("<p>див. ~/x</p>", uk1["html"])
        self._project("secretproj", self.d)
        try:
            config.LOCAL_FILE.write_text(json.dumps({"work": {"github_orgs": ["acme-corp"],
                                                              "paths": [str(self.d / "clientwork"), str(self.d / "R&D")]}}))
            for word, field in [("SecretProj", "en.blocks[0].html"), ("acme-corp", "en.blocks[0].html"),
                                ("clientwork", "en.blocks[0].html"), (str(self.d / "clientwork"), "en.blocks[0].html"),
                                ("R&D", "en.blocks[0].html")]:
                with self.subTest(word=word):
                    src["blocks"][0]["text"]["en"] = f"about {word} today"
                    with self.assertRaises(report.Refused) as cm:
                        self._docs(cfg, rec, src, [f])
                    self.assertIn(field, str(cm.exception))
                    self.assertNotIn(word.lower(), str(cm.exception).lower())
            with self.assertRaises(report.Refused) as cm:
                self._docs(cfg, rec, {**src, "SecretProj": "hidden"}, [f])
            self.assertNotIn("SecretProj", str(cm.exception))
            src["blocks"][0]["text"]["en"] = "secretprojects and acme-corporate are other words"
            self.assertIn("secretprojects", self._b(self._docs(cfg, rec, src, [f])["en"], "E1")["html"])
            src["blocks"][0]["text"]["en"] = "about acme-corp today"
            config.LOCAL_FILE.write_text("{broken")  # the policy cannot be read now: nothing passes, retry once fixed
            with self.assertRaisesRegex(report.Refused, "local.json: cannot be read"):
                self._docs(cfg, rec, src, [f])
        finally:
            config.LOCAL_FILE.write_text("{}")
            (config.PROJECTS / "secretproj.json").unlink()

    def test_a_work_project_may_name_every_work_organisation_and_folder(self):
        """A work project (stored tag, inside a work folder, or else its one raw origin a GitHub URL of a work
        organisation) may name every work organisation and work folder of local.json; other registered projects stay
        refused, also when a name overlaps a work name, and so does every work name in a non-work project, under an
        unreadable local.json, or where only the shared (loose) remote match calls the repository work."""
        os.environ.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        own, lab = self.d / "clientwork", self.d / "labwork"
        own.mkdir()
        repo, base, head, g = self._repo("clientwork/app")
        (repo / "names.py").write_text('ORG = "acme-labs"  # labwork\n')  # code naming organisation B, another folder
        g("add", "."); g("commit", "-qm", "names")
        rec = {"branch": "feat/sum", "base": base, "head": g("rev-parse", "HEAD")}
        work = self._project("pv1", repo)  # no stored tag, no remote: work as it lies in a work folder
        recs, gits = {"pv1": rec}, {}
        for name, tags in (("pv2", ("work",)), ("pv3", ()), ("pv4", ())):
            r, b, h, gits[name] = self._repo(f"plain-{name}")
            recs[name] = {"branch": "feat/sum", "base": b, "head": h}
            self._project(name, r, tags)
        tagged, plain, remote = (projects.load_project(n) for n in ("pv2", "pv3", "pv4"))
        self._project("secretproj", self.d)
        for p in ("secretproj", "pv1", "pv2", "pv3", "pv4"):
            self.addCleanup((config.PROJECTS / f"{p}.json").unlink)
        self.addCleanup(config.LOCAL_FILE.write_text, "{}")
        config.LOCAL_FILE.write_text(json.dumps({"work": {"github_orgs": ["ACME-corp", "acme-labs"],
                                                          "paths": [str(own), str(lab)]}}))
        self.assertEqual([projects.project_tags(c) for c in (work, tagged, plain)], [["work"], ["work"], []])
        f = self._finding(outcome="fixed", text="`calc.py:2` acme-labs code, see labwork")
        named = lambda w: {"id": "K1", "kind": "comment", "finding": f"{self.RV}#F1", "refs": ["C1"],
                           "text": {"en": f"{w} and {lab}/notes, from acme-corp", "uk": f"{w} і clientwork"}}
        docs = self._docs(work, rec, self._src({"id": "C2", "kind": "code", "path": "names.py", "lines": [[1, 1]]},
                                               named("acme-labs")), [f])
        for lang in ("en", "uk"):  # code, ledger and the reporter's text in both languages
            text = json.dumps(docs[lang], ensure_ascii=False)
            for word in ("acme-labs", "labwork", "acme-corp" if lang == "en" else "clientwork"):
                self.assertIn(word, text)

        def names(cfg, word):  # True if cfg's report may name `word`
            src = self._src({"id": "T1", "kind": "text", "content": {"en": f"about {word}", "uk": f"про {word}"}},
                            *[{"id": "E2", "kind": "explain", "text": {"en": "a", "uk": "б"},  # pv1 also changed it
                               "not_shown": [{"path": "names.py", "why": "x"}]}] * (cfg is work))
            try:
                return bool(self._docs(cfg, recs[cfg["name"]], src, []))
            except report.Refused as e:
                self.assertNotIn(word.lower(), str(e).lower())
                self.assertRegex(str(e), "names another project, a work organisation or a work folder|local.json: cannot")
                return False
        words = ("acme-corp", "ACME-labs", "clientwork", "labwork", str(lab), f"{own}/x")
        for cfg in (work, tagged):
            for word in words:
                with self.subTest(project=cfg["name"], word=word):
                    self.assertTrue(names(cfg, word))
        for cfg, word in [*((plain, w) for w in words), (work, "SecretProj"), (tagged, "secretproj")]:
            with self.subTest(project=cfg["name"], refused=word):
                self.assertFalse(names(cfg, word))
        for overlap in ("acme-labs", "labwork"):  # a registered project named like a work name: refused all the same
            self._project(overlap, self.d / overlap)
            with self.subTest(overlap=overlap):
                self.assertFalse(names(work, overlap))
            (config.PROJECTS / f"{overlap}.json").unlink()
        g4 = gits["pv4"]  # untagged, outside every work folder: only a genuine GitHub origin of organisation A counts

        def origin(url, *more):
            for r in ("origin", "upstream"):
                with contextlib.suppress(subprocess.CalledProcessError):
                    g4("remote", "remove", r)
            if url:
                g4("remote", "add", "origin", url)
            for a in more:
                g4(*a)
        for url in ("git@github.com:acme-corp/app.git", "git@github.com:acme-corp/app",
                    "ssh://git@github.com:22/acme-corp/app.git", "ssh://git@github.com/Acme-Corp/app/",
                    "https://github.com/acme-corp/app", "https://x-token:secret@github.com/acme-corp/app.git/"):
            origin(url)
            for word in ("acme-labs", "labwork", f"{lab}/notes"):
                with self.subTest(url=url, word=word):
                    self.assertTrue(names(remote, word))
        for url, *more in [("https://code.example/github.com/acme-corp/app",),  # in another host's path
                           ("https://code.example/x?github.com/acme-corp/app",),
                           ("git@github.com.evil.example:acme-corp/x.git",), ("https://evilgithub.com/acme-corp/x",),
                           ("https://github.com.evil.example/acme-corp/x",),
                           ("https://evil.example?@github.com/acme-corp/x",),
                           ("https://evil.example#@github.com/acme-corp/x",),
                           ("https://evil.example\\@github.com/acme-corp/x",),
                           ("git@github.com:someone/app",
                            ["remote", "add", "upstream", "https://github.com/acme-corp/a"]),
                           ("https://code.example/x",
                            ["config", "remote.origin.pushurl", "git@github.com:acme-corp/x"]),
                           ("git@github.com:acme-corp/app", ["config", "--add", "remote.origin.url",
                                                             "git@github.com:acme-corp/x"]),  # two values: ambiguous
                           ("gh:acme-corp/x", ["config", "url.git@github.com:.insteadOf", "gh:"])]:  # raw URL only
            origin(url, *more)
            for word in ("acme-labs", "labwork"):
                with self.subTest(url=url, more=more, word=word):
                    self.assertFalse(names(remote, word))
        origin("https://code.example/github.com/acme-corp/app")
        self.assertEqual(projects.project_tags(remote), ["work"])  # the shared classification is unchanged
        origin("https://github.com/acme-corp/app")
        mirror = "url.https://code.example/github.com/acme-corp/.insteadOf"
        g4("config", mirror, "https://github.com/acme-corp/")
        self.assertEqual(projects.project_tags(remote), ["work"])
        self.assertFalse(names(remote, "acme-labs"))
        g4("config", "--unset", mirror)
        git_config = self.d / "global.gitconfig"
        g4("config", "--file", str(git_config), mirror, "https://github.com/acme-corp/")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(git_config)}):
            self.assertEqual(projects.project_tags(remote), ["work"])
            self.assertFalse(names(remote, "acme-labs"))
        g4("config", "--file", str(git_config), "--unset", mirror)
        g4("config", "--file", str(git_config), "remote.origin.url", "https://code.example/repo")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(git_config)}):
            self.assertFalse(names(remote, "acme-labs"))
        origin("git@github.com:acme-corp/app.git")
        self.assertTrue(names(remote, "acme-labs"))
        with patch.object(report, "project_tags", return_value=[]):  # never beyond the shared work classification
            self.assertFalse(names(remote, "acme-labs"))
        real = report._git
        for out in (None, b"git@github.com:acme-corp/app.git\r\n"):  # origin unreadable, or an odd value: fail closed
            fake = lambda repo, args, cap=1 << 20, out=out: out if args[0] == "config" else real(repo, args, cap)
            with self.subTest(git=out), patch.object(report, "_git", fake):
                self.assertFalse(names(remote, "acme-labs"))
        config.LOCAL_FILE.write_text("{broken")  # the policy cannot be read: nothing passes
        self.assertFalse(names(work, "acme-labs"))
        self.assertFalse(names(tagged, "about"))

    def test_finding_cards_follow_the_ledger(self):
        cfg, rec, g = self._inputs("in5")
        self._job_dir("in5", self.IMP, {"id": self.IMP, "project": "in5", "role": "implementer", "harness": "agy",
                                        "model": "gemini-4-neon-high"}, "done")
        other = "20261224-030000-reviewer-0003#F1"
        f1 = self._finding(text="`calc.py:2` subtracts <script>alert(1)</script>", outcome="fixed", by=self.IMP,
                           commits=[{"sha": "abc1234", "subject": "fix: sum"}], commits_exact=True)
        f2 = self._finding("F2", severity="minor", outcome="duplicate", same_as=other,
                           commits=[{"sha": "def5678", "subject": "x"}])
        f3 = self._finding("F3", severity="nit", text="`gone.py:1` unused")  # open: a card of its own
        card = lambda i, ref, refs=(), **kw: {"id": f"K{i}", "kind": "comment", "finding": f"{self.RV}#{ref}",
                                              "refs": list(refs), **{"text": {"en": "<img src=x onerror=alert(1)>",
                                                                              "uk": "так"}, **kw}}
        c3 = card(3, "F3", ["C1"])
        docs = self._docs(cfg, rec, self._src(card(1, "F1", ["C1:2"]), card(2, "F2", label='"quoted"'), c3),
                          [f1, f2, f3])
        k1, k2 = self._b(docs["en"], "K1"), self._b(docs["en"], "K2")
        self.assertEqual(k1, {"id": "K1", "kind": "comment", "refs": ["C1:2"], "author": "a1", "badge": "major · fixed",
                              "label": "F1 · major", "html":
                              "<p><b>F1</b> `calc.py:2` subtracts &lt;script&gt;alert(1)&lt;/script&gt;</p>"
                              "<p>&lt;img src=x onerror=alert(1)&gt;</p><p><i>ledger: fixed · fixed by implementer "
                              "agy/gemini-4-neon-high · fixed in abc1234 fix: sum</i></p>"})
        self.assertEqual(docs["en"]["authors"], {"reporter": {"name": "reporter"},
                                                 "a1": {"name": "reviewer · codex/gpt-6.2-sol"}})
        self.assertEqual((k2["badge"], k2["label"], k2["author"]), ("minor · duplicate", '"quoted"', "a1"))
        self.assertIn(f"<i>ledger: duplicate · duplicate of {other} · commits of the fixing job: def5678</i>", k2["html"])
        self.assertIn(f"<i>реєстр: duplicate · дублікат {other} · коміти виправлення: def5678</i>",
                      self._b(docs["uk"], "K2")["html"])
        with self.assertRaisesRegex(report.Refused, r"en\.blocks\[3\]\.html: must be valid Unicode"):
            self._docs(cfg, rec, self._src(card(1, "F1", ["C1"]), card(2, "F2")), [f1, {**f2, "same_as": "\ud800"}])
        f2["outcome"] = "accepted"
        self.assertIn(f"also raised as {other}", self._b(self._docs(cfg, rec, self._src(card(1, "F1", ["C1"]), card(2, "F2")),
                                                            [f1, f2])["en"], "K2")["html"])
        k3 = self._b(self._docs(cfg, rec, self._src(card(1, "F1", ["C1"]), card(2, "F2"), card(3, "F3", ["C1"])),
                        [f1, f2, f3])["en"], "K3")  # gone.py is not at head: any shown code or text block
        self.assertEqual(k3["badge"], "nit · open")
        t1 = {"id": "T1", "kind": "text", "content": "2 passed"}
        f3["text"] = "`gone.py:1` unused, `calc.py:9` too"  # every location counts; by path (calc.py has no line 9)
        self._docs(cfg, rec, self._src(card(1, "F1", ["C1"]), card(2, "F2"), t1, card(4, "F3", ["T1", "C1:2"])),
                   [f1, f2, f3])
        with self.assertRaisesRegex(report.Refused, r"blocks\[5\]\.refs: .*file 2 of its locations"):
            self._docs(cfg, rec, self._src(card(1, "F1", ["C1"]), card(2, "F2"), t1, card(4, "F3", ["T1"])),
                       [f1, f2, f3])  # gone.py falls back to a shown text block; calc.py needs its code block
        f3["text"] = "`gone.py:1` unused"
        cases = [((card(1, "F1", ["C1"]),), "missing: " + f"{self.RV}#F2, {self.RV}#F3"),
                 ((card(1, "F1", ["C1"]), card(2, "F2")), "missing: " + f"{self.RV}#F3"),  # open: needs its card
                 ((card(1, "F1", ["C1"]), card(2, "F2"), card(3, "F9")), "blocks[4].finding"),
                 ((card(1, "F1", ["C1"]), card(2, "F2"), card(3, "F1", ["C1"])), "more than one card"),
                 ((card(1, "F1", ["E1"]), card(2, "F2"), c3), "blocks[2].refs"),
                 ((card(1, "F1"), card(2, "F2"), c3), "blocks[2].refs"),
                 ((card(1, "F1", ["C1"]), card(2, "F2"), card(3, "F3")), "blocks[4].refs"),
                 ((card(1, "F1", ["C1"]), card(2, "F2"), card(3, "F3", ["E1"])), "blocks[4].refs"),
                 ((card(1, "F1", ["C1"], text={"en": "x"}), card(2, "F2"), c3), "blocks[2].text")]
        for more, field in cases:
            with self.subTest(field=field):
                with self.assertRaises(report.Refused) as cm:
                    self._docs(cfg, rec, self._src(*more), [f1, f2, f3])
                self.assertIn(field, str(cm.exception))
        (Path(cfg["repo"]) / "binary.dat").write_bytes(b"\x00\x01")
        g("add", "binary.dat"); g("commit", "-qm", "add binary fixture")
        rec["head"] = g("rev-parse", "HEAD")
        f3["text"] = "`binary.dat:1` exists at head but no code block can show it"  # as for an absent file:
        listed = lambda *ps: {"id": "E2", "kind": "explain", "text": {"en": "a", "uk": "б"},
                              "not_shown": [{"path": p, "why": "x"} for p in ps]}
        self._docs(cfg, rec, self._src(card(1, "F1", ["C1"]), card(2, "F2"), t1, card(4, "F3", ["T1"]),
                                       listed("binary.dat")),
                   [f1, f2, f3])  # a displayed code or text block, else the card could never pass
        with self.assertRaisesRegex(report.Refused, r"blocks\[5\]\.refs: .*file 1 of its locations"):
            self._docs(cfg, rec, self._src(card(1, "F1", ["C1"]), card(2, "F2"), t1, card(4, "F3", ["E1"])),
                       [f1, f2, f3])
        (Path(cfg["repo"]) / "__init__.py").write_text("")
        g("add", "__init__.py"); g("commit", "-qm", "empty file")
        rec["head"] = g("rev-parse", "HEAD")
        f3["text"] = "`__init__.py:1` was emptied by the fix"  # an empty file has no line to show: the same fallback
        self._docs(cfg, rec, self._src(card(1, "F1", ["C1"]), card(2, "F2"), t1, card(4, "F3", ["T1"]),
                                       listed("binary.dat", "__init__.py")), [f1, f2, f3])

    def test_a_long_branch_folds_duplicates_and_groups_minor_findings(self):
        cfg, rec, g = self._inputs("lb1")
        (Path(cfg["repo"]) / "extra.py").write_text("x = 1\n")  # at head, shown by no code block
        g("add", "extra.py"); g("commit", "-qm", "extra")
        rec["head"] = g("rev-parse", "HEAD")
        helpers.seed_long_branch(config.JOBS / "lb1", "lb1")
        fs = report.branch_findings("lb1", rec)
        self.assertEqual((len(fs), sum(f["outcome"] is not None for f in fs)), (103, 100))
        cards = helpers.canvas_cards([{"id": f"{f['job']}#{f['ref']}", **f} for f in fs])
        r1, r2 = (lambda n: f"{helpers.LONG_RV[0]}#F{n}"), (lambda n: f"{helpers.LONG_RV[1]}#F{n}")
        fixed, deferred = next(c for c in cards if c[0] == r2(16)), next(c for c in cards if c[0] == r2(23))
        self.assertEqual((len(cards), cards[0], cards[1], fixed, cards[-11:]),  # open and deferred: a card each
                         (72, [r1(1), *map(r2, (36, 37, 38, 39, 40, 1))], [r1(2), r2(2)],
                          [*map(r2, (16, 17, 18, 19, 20, 21, 22, 31, 32, 33))],
                          [[r2(23), r2(34)], [r2(24), r2(35)], *([r2(n)] for n in (*range(25, 31), 41, 42, 43))]))
        card = lambda i, ids: {"id": f"K{i}", "kind": "comment", "finding": ids if len(ids) > 1 else ids[0],
                               "refs": ["C1"], "text": {"en": "why", "uk": "чому"}}
        extra = {"id": "E2", "kind": "explain", "text": {"en": "Not shown", "uk": "Не показано"},
                 "not_shown": [{"path": "extra.py", "why": {"en": "a constant", "uk": "стала"}}]}
        src = lambda cs: self._src(*(card(i, ids) for i, ids in enumerate(cs)), extra)
        docs = self._docs(cfg, rec, src(cards), fs)
        en, uk = docs["en"]["blocks"], docs["uk"]["blocks"]
        self.assertEqual(len(en), 82)  # 75 of the source (more than the old 60), its tests block, 5 headings, a diff
        self.assertEqual((self._b(docs["en"], "E2")["html"], self._b(docs["uk"], "E2")["html"]), (
            "<p>Not shown</p><ul><li><code>extra.py</code> a constant</li></ul>",
            "<p>Не показано</p><ul><li><code>extra.py</code> стала</li></ul>"))
        k0, kf = self._b(docs["en"], "K0"), self._b(docs["en"], f"K{cards.index(fixed)}")
        self.assertEqual((k0["author"], k0["badge"], k0["label"]), ("a1", "major · fixed", "F1 · major +6"))
        self.assertEqual(docs["en"]["authors"]["a1"], {"name": "reviewer · codex/m"})
        self.assertEqual(k0["html"].split("</p>")[:3], [
            f"<p><b>{r1(1)}</b> major · reviewer · codex/m: `calc.py:2` finding F1 &lt;b&gt; <i>ledger: fixed</i>",
            f"<p>also raised: <b>{r2(36)}</b> nit · reviewer · codex/m: `calc.py:2` finding F36 &lt;b&gt; "
            f"<i>ledger: duplicate · attached to {r1(1)}</i>",
            f"<p>also raised: <b>{r2(37)}</b> nit · reviewer · codex/m: `calc.py:2` finding F37 &lt;b&gt; "
            f"<i>ledger: duplicate · duplicate of 20261224-000000-reviewer-ffff#F1 · attached to {r1(1)}</i>"])
        self.assertTrue(k0["html"].endswith(f"<i>ledger: duplicate · duplicate of {r1(1)}</i></p><p>why</p>"))
        self.assertIn(f"<p>також: <b>{r2(36)}</b> nit · reviewer · codex/m: `calc.py:2` finding F36 &lt;b&gt; "
                      f"<i>реєстр: duplicate · приєднано до {r1(1)}</i></p>", self._b(docs["uk"], "K0")["html"])
        self.assertEqual((kf["author"], kf["badge"], kf["label"]), ("reporter", "fixed · 10 findings", "10 findings"))
        self.assertIn(f"<p><b>{r2(17)}</b> minor · reviewer · codex/m: `calc.py:2` finding F17 &lt;b&gt; "
                      "<i>ledger: fixed</i></p>", kf["html"])
        self.assertIn(f"<p>also raised: <b>{r2(31)}</b> minor · reviewer · codex/m: `calc.py:2` finding F31 &lt;b&gt; "
                      f"<i>ledger: duplicate · duplicate of {r2(16)}</i></p><p>also raised", kf["html"])
        self.assertIn(f"<p>також: <b>{r2(31)}</b>", self._b(docs["uk"], f"K{cards.index(fixed)}")["html"])
        self.assertEqual(self._b(docs["en"], "K1")["label"], "F2 · blocker +1")
        self.assertEqual(set(re.findall(r"</?(\w+)", "".join(b.get("html", "") for b in en + uk))),
                         {"p", "b", "i", "code", "ul", "li", "pre"})  # code: the reporter's `x`; pre: calc.py's diff
        move = lambda k, to: [[*c, k] if c is to else [x for x in c if x != k] for c in cards]  # to None: off every card
        loose = [r2(n) for n in range(36, 41)]
        cases = [([[cards[0][-1], *cards[0][:-1]], *cards[1:]], "blocks[2].finding: a card with several findings starts"),
                 ([[r1(1), r2(1)], loose, *cards[1:]], "blocks[3].finding: a card with several findings starts"),
                 ([c + deferred if c is fixed else c for c in cards if c is not deferred], "open and deferred findings"),
                 ([c + [r2(41)] if c is fixed else c for c in cards if c != [r2(41)]], "open and deferred findings"),
                 ([[r2(41), *cards[0]], *cards[1:-3], *cards[-2:]], "blocks[2].finding: open and deferred findings"),
                 ([c for c in cards if c != [r2(42)]], f"missing: {r2(42)}"),
                 (move(r2(2), cards[2]), f"blocks[4].finding: {r2(2)} is a duplicate of {r1(2)}: list it"),
                 ([*move(r2(31), None), [r2(31)]], f"{r2(31)} is a duplicate of {r2(16)}"),
                 (move(r2(33), deferred), f"{r2(33)} is a duplicate of {r2(18)}"),
                 ([[*cards[0], r1(1)], *cards[1:]], "blocks[2].finding: one finding id, or a list of different ids"),
                 ([cards[0], [*cards[1], r1(1)], *cards[2:]], "a finding, problem or suggestion has more than one card"),
                 ([cards[0][:-2] + cards[0][-1:], *cards[1:]], f"missing: {r2(40)}"),
                 ([[r1(1), "nope#F1"], *cards[1:]], "blocks[2].finding: is not a finding"),
                 ([[r1(1), 7], *cards[1:]], "blocks[2].finding: one finding id")]
        for cs, field in cases:
            with self.subTest(field=field):
                with self.assertRaises(report.Refused) as cm:
                    self._docs(cfg, rec, src(cs), fs)
                self.assertIn(field, str(cm.exception))
        for grouped, badge in (([cards[0] + cards[1], *cards[2:]], "fixed · 9 findings"),  # fixed major and blocker
                               ([cards[0] + cards[2], cards[1], *cards[3:]], "9 findings")):  # fixed and accepted
            with self.subTest(badge=badge):
                k = self._b(self._docs(cfg, rec, src(grouped), fs)["en"], "K0")
                self.assertEqual((k["author"], k["badge"], k["label"]), ("reporter", badge, "9 findings"))
        fs2 = [{**f, "same_as": r2(41)} if f"{f['job']}#{f['ref']}" == r2(36) else f for f in fs]  # dup of open F41
        with self.assertRaisesRegex(report.Refused, f"{r2(36)} is a duplicate of {r2(41)}"):
            self._docs(cfg, rec, src(cards), fs2)  # left on the first card
        on_open = helpers.canvas_cards([{"id": f"{f['job']}#{f['ref']}", **f} for f in fs2])
        k = self._b(self._docs(cfg, rec, src(on_open), fs2)["en"], f"K{on_open.index([r2(41), r2(36)])}")
        self.assertEqual((k["badge"], k["label"]), ("minor · open", "F41 · minor +1"))  # on the open finding's card
        for k, i in ((r2(17), cards.index(fixed)), (r2(1), 0), (r2(37), 0)):  # every listed finding's files need refs
            fs2 = [{**f, "text": "`calc.py:2` and `extra.py:1`"} if f"{f['job']}#{f['ref']}" == k else f for f in fs]
            with self.subTest(second_file=k):
                with self.assertRaisesRegex(report.Refused, re.escape(f"blocks[{2 + i}].refs: finding {k} names a "
                                                                      "location (file 2 of its locations)")):
                    self._docs(cfg, rec, src(cards), fs2)

    def test_a_card_listing_several_findings_may_have_60_refs(self):
        """A primary and its linked duplicates must share one card and may name more files than the 20 refs of other
        blocks: such a card takes up to 60 refs (as many as code blocks), and every listed finding's file still needs
        its ref."""
        cfg, rec, g = self._inputs("rf1")
        for n in range(1, 22):
            (Path(cfg["repo"]) / f"f{n}.py").write_text(f"x{n} = {n}\n")
        g("add", "."); g("commit", "-qm", "files")
        rec["head"] = g("rev-parse", "HEAD")
        k = lambda n: f"{self.RV}#F{n}"
        fs = [self._finding("F1", text="`f1.py:1` wrong", outcome="fixed"),
              *(self._finding(f"F{n}", severity="minor", text=f"`f{n}.py:1` same", outcome="duplicate", same_as=k(1))
                for n in range(2, 22))]
        code = [{"id": f"C{n + 1}", "kind": "code", "path": f"f{n}.py", "lines": [[1, 1]]} for n in range(1, 22)]
        refs, fold = [f"C{n + 1}" for n in range(1, 22)], [k(n) for n in range(1, 22)]  # 21 files, one ref each
        card = lambda r, finding=None: {"id": "K1", "kind": "comment", "refs": r, "finding": finding or fold,
                                        "text": {"en": "why", "uk": "чому"}}
        src = lambda *b: self._src(*code, *b)
        self.assertEqual(self._b(self._docs(cfg, rec, src(card(refs)), fs)["en"], "K1")["refs"], refs)
        self._docs(cfg, rec, src(card(refs + ["C2:1"] * 39)), fs)  # 60
        e21 = {"id": "E2", "kind": "explain", "refs": refs, "text": {"en": "x", "uk": "x"}}
        for blocks, field in [((card(refs[:-1]),), f"blocks[23].refs: finding {k(21)} names a location"),
                              ((card(refs + ["C2:1"] * 40),), "blocks[23].refs: at most 60 refs"),
                              ((card(refs, k(1)),), "blocks[23].refs: at most 20 refs (60 on a card listing"),
                              ((card(refs, [k(1)]),), "blocks[23].refs: at most 20 refs"),  # a list of one id
                              ((card(refs), e21), "blocks[24].refs: at most 20 refs")]:
            with self.subTest(field=field):
                with self.assertRaises(report.Refused) as cm:
                    self._docs(cfg, rec, src(*blocks), fs)
                self.assertIn(field, str(cm.exception))

    def test_changed_files_are_exact_and_fail_closed(self):
        """base..head with exact paths (a tab or newline in a name, no renames), null counts for binary files and the
        shared test classification; failing git or a malformed or non-UTF-8 record gives None."""
        cfg, rec, g = self._inputs("cf1")
        repo = Path(cfg["repo"])
        for name, data in (("bin.dat", b"\x00\x01"), ("a\tb.py", b"x = 1\n"), ("new\nline.py", b"y = 2\nz = 3\n"),
                           ("src/a.py", b"a\n"), ("srcx/a.py", b"b\n"), ("tests/test_a.py", b"t\n")):
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_bytes(data)
        g("add", "."); g("commit", "-qm", "files")
        rec["head"] = g("rev-parse", "HEAD")
        files = report.changed_files(repo, rec["base"], rec["head"])
        self.assertEqual(files, [{"path": p, "added": a, "removed": r, "test": t} for p, a, r, t in (
            ("a\tb.py", 1, 0, False), ("bin.dat", None, None, False), ("calc.py", 1, 1, False),
            ("new\nline.py", 2, 0, False), ("src/a.py", 1, 0, False), ("srcx/a.py", 1, 0, False),
            ("tests/test_a.py", 1, 0, True))])
        self.assertIsNone(report.changed_files(repo, "0" * 40, rec["head"]))  # git fails
        for out in (b"1\t1\tcalc.py", b"x\t1\tcalc.py\0", b"1\t1\t\0", b"1\t1\t\xff.py\0", None):
            with self.subTest(out=out), patch.object(report, "_git", lambda *a, out=out, **kw: out):
                self.assertIsNone(report.changed_files(repo, rec["base"], rec["head"]))
        listed = lambda *ps: {"id": "E2", "kind": "explain", "text": {"en": "a", "uk": "б"},
                              "not_shown": [{"path": p, "why": "x"} for p in ps]}
        self._docs(cfg, rec, self._src(listed("a\tb.py", "bin.dat", "new\nline.py", "src/", "srcx/")))
        with self.assertRaises(report.Refused) as cm:  # src/ covers src/a.py, not srcx/a.py
            self._docs(cfg, rec, self._src(listed("a\tb.py", "bin.dat", "new\nline.py", "src/")))
        self.assertIn("blocks: changed files neither shown in a code block nor listed in not_shown: 1 (facts.json "
                      "files[5])", str(cm.exception))
        with patch.object(report, "changed_files", lambda *a: None), self.assertRaisesRegex(
                report.Refused, "blocks: cannot list the branch's changed files"):
            self._docs(cfg, rec, self._src(listed("src/")))

    def test_every_changed_non_test_file_is_shown_or_listed(self):
        """Deleted files and the old path of a rename are listed too; docs and conftest-like files count, test files
        are exempt; a file created and removed again within the branch needs no entry; entries must name changed
        files, one block lists them, and refusals give facts.json positions, never paths."""
        repo, _, _, g = self._repo("cv1")
        cfg = self._project("cv1", repo)
        g("checkout", "-q", "main")
        for name in ("gone.py", "old.py", "docs/x.md"):
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_text(f"# {name}\n")
        g("add", "."); g("commit", "-qm", "more files")
        base = g("rev-parse", "HEAD")
        g("checkout", "-qb", "feat/gone")
        g("rm", "-q", "gone.py")
        g("commit", "-qm", "delete")
        gone = {"branch": "feat/gone", "base": base, "head": g("rev-parse", "HEAD")}
        g("checkout", "-qb", "feat/cov")
        g("mv", "old.py", "new.py")
        (repo / "docs" / "x.md").write_text("# docs/x.md\nmore\n")
        for name in ("tests/test_x.py", "pkg/x_test.go", "web/x.spec.ts", "conftest.py", "tmp.py"):
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_text("x\n")
        g("add", "."); g("commit", "-qm", "rename and tests")
        g("rm", "-q", "tmp.py"); g("commit", "-qm", "drop tmp")  # created and removed between base and head
        rec = {"branch": "feat/cov", "base": base, "head": g("rev-parse", "HEAD")}
        self.assertEqual([(f["path"], f["test"]) for f in report.changed_files(repo, base, rec["head"])], [
            ("conftest.py", False), ("docs/x.md", False), ("gone.py", False), ("new.py", False), ("old.py", False),
            ("pkg/x_test.go", True), ("tests/test_x.py", True), ("web/x.spec.ts", True)])
        e1 = {"id": "E1", "kind": "explain", "text": {"en": "a", "uk": "б"}}
        new = {"id": "C1", "kind": "code", "path": "new.py", "lines": [[1, 1]]}
        listed = lambda *ps, i=2: {"id": f"E{i}", "kind": "explain", "text": {"en": "a", "uk": "б"},
                                   "not_shown": [{"path": p, "why": {"en": "why", "uk": "чому"}} for p in ps]}
        everything = ("conftest.py", "docs/x.md", "gone.py", "old.py")
        self._docs(cfg, rec, {"blocks": [e1, new, listed(*everything)]})
        self._docs(cfg, rec, {"blocks": [e1, new, listed("conftest.py", "docs/", "gone.py", "old.py")]})
        self._docs(cfg, gone, {"blocks": [e1, listed("gone.py")]})  # a branch that only deletes
        refused = [({"blocks": [e1]}, "blocks: changed files neither shown in a code block nor listed in not_shown: 1 "
                    "(facts.json files[0])", gone),
                   ({"blocks": [e1, listed(*everything)]}, "not_shown: 1 (facts.json files[3])", rec),  # new.py
                   ({"blocks": [e1, new, listed(*everything[:3])]}, "not_shown: 1 (facts.json files[4])", rec),
                   ({"blocks": [e1, new, listed("conftest.py", "docs/x.md", "old.py")]}, "(facts.json files[2])", rec),
                   ({"blocks": [e1, new, listed("conftest.py", "gone.py", "old.py")]}, "(facts.json files[1])", rec),
                   ({"blocks": [e1, new, listed(*everything[1:])]}, "(facts.json files[0])", rec),
                   ({"blocks": [e1]}, "not_shown: 5 (facts.json files[0], files[1], files[2], files[3], files[4])",
                    rec),
                   ({"blocks": [e1, listed()]}, "blocks[1].not_shown: 1 to 300 entries", rec),
                   ({"blocks": [e1, listed(*["gone.py"] * 301)]}, "blocks[1].not_shown: 1 to 300 entries", rec),
                   ({"blocks": [e1, {**listed("gone.py"), "not_shown": "gone.py"}]}, "blocks[1].not_shown: 1 to", rec),
                   ({"blocks": [e1, {**listed(), "not_shown": [{"path": "gone.py"}]}]}, "not_shown[0].why", rec),
                   ({"blocks": [e1, {**listed(), "not_shown": [{"path": "", "why": "x"}]}]}, "not_shown[0].path", rec),
                   ({"blocks": [e1, {**listed(), "not_shown": [{"path": "a", "why": "x", "x": 1}]}]},
                    "blocks[1].not_shown[0]: unexpected field", rec),
                   ({"blocks": [e1, {**listed(), "not_shown": [{"path": "a", "why": "x" * 301}]}]},
                    "blocks[1].not_shown[0].why: must be a text of 1 to 300", rec),
                   ({"blocks": [e1, listed("gone.py"), listed("old.py", i=3)]}, "one block at most lists not_shown",
                    rec),
                   *(({"blocks": [e1, new, listed(*everything, p)]}, "blocks[2].not_shown[4].path: matches no changed "
                      "file", rec) for p in ("doc/", "tmp.py", "/", "docs/x.md/", "new.py ", "NEW.PY"))]
        for src, field, r in refused:
            with self.subTest(field=field):
                with self.assertRaises(report.Refused) as cm:
                    self._docs(cfg, r, src)
                self.assertIn(field, str(cm.exception))
                self.assertNotRegex(str(cm.exception), r"gone\.py|old\.py|docs/|tmp\.py")

    # ------------------------------------------------------------ diagrams: a spec the server draws as SVG

    SVG_TAGS = {"svg", "rect", "text", "tspan", "path", "polygon"}
    SVG_ATTRS = {"width", "height", "viewBox", "font-family", "font-size", "fill", "fill-opacity", "x", "y", "rx",
                 "stroke", "stroke-opacity", "stroke-dasharray", "text-anchor", "d", "points"}
    HOSTILE = ("<script>x</script>", "</text><a href=x>", "[[C1|x]]", 'data-ref="E1"', "url(#a) onload=",
               "]]> & ' \"", "<img src=x>", "<foreignObject>")

    def _svg(self, html):
        """The parsed SVG of a block's html, checked structurally: listed elements and attributes only, attribute
        values plain numbers and words; and no raw text that could never be legitimate output."""
        root = ET.fromstring(html[html.index("<svg"):html.index("</svg>") + 6])
        for e in root.iter():
            self.assertIn(e.tag, self.SVG_TAGS)
            self.assertLessEqual(set(e.attrib), self.SVG_ATTRS, e.tag)
            for v in e.attrib.values():
                self.assertRegex(v, r"^[-0-9A-Za-z .,]*$")
        for raw in ("[[", 'data-ref="', "<img"):
            self.assertNotIn(raw, html)
        return root

    @staticmethod
    def _spec(n=3, d="LR", **over):
        return {"direction": d, "nodes": [{"id": f"n{i}", "label": f"node {i}"} for i in range(n)],
                "edges": [{"from": f"n{i}", "to": f"n{i + 1}"} for i in range(n - 1)], **over}

    def test_a_diagram_is_fixed_markup_with_hostile_labels_as_text(self):
        cfg, rec, _ = self._inputs("dg1")
        h = self.HOSTILE
        spec = {"direction": "TB", "nodes": [{"id": f"n{i}", "label": x, **({"group": h[i]} if i < 3 else {})}
                                             for i, x in enumerate(h)],
                "edges": [{"from": f"n{i}", "to": f"n{i + 1}", "label": h[-1 - i]} for i in range(len(h) - 1)]
                + [{"from": "n7", "to": "n0", "label": "<style>@import x"}, {"from": "n0", "to": "n5"}]}
        e2 = lambda d, **kw: {"id": "E2", "kind": "explain", "text": {"en": "Flow", "uk": "Потік"}, "diagram": d, **kw}
        docs = self._docs(cfg, rec, self._src(e2(spec)))
        for lang in ("en", "uk"):
            b = self._b(docs[lang], "E2")
            self.assertTrue(b["html"].startswith(f"<p>{'Flow' if lang == 'en' else 'Потік'}</p><svg width="))
            root = self._svg(b["html"])
            texts = [" ".join(s.text for s in e.iter("tspan")) or e.text for e in root.iter("text")]
            for x in (*h, "<style>@import x"):
                self.assertIn(x, texts)  # each label comes back unchanged, as text
            self.assertEqual(b["width"], max(560, int(root.get("width")) + 40))
        self.assertNotEqual(*(report._diagram({**spec, "nodes": [{**spec["nodes"][0], "label": {"en": "a", "uk": "б"}},
                                                                 *spec["nodes"][1:]]}, "d", lang)[0]
                              for lang in ("en", "uk")))
        two = lambda label: self._spec(nodes=[{"id": "a", "label": label}, {"id": "b", "label": "b"}],
                                       edges=[{"from": "a", "to": "b"}])
        b = self._docs(cfg, rec, self._src(e2(two({"en": f"reads {cfg['repo']}/calc.py", "uk": "читає"}))))
        self.assertIn("reads &lt;repo&gt;/calc.py", self._b(b["en"], "E2")["html"])  # scrubbed before it is wrapped
        self._project("secretproj", self.d)
        self.addCleanup((config.PROJECTS / "secretproj.json").unlink)
        with self.assertRaises(report.Refused) as cm:  # checked whole, before wrapping could split the name
            self._docs(cfg, rec, self._src(e2(two("aaaaaaaaaaaaaaaaa/SecretProj"))))  # lines …/Se, cretProj
        self.assertEqual(str(cm.exception), "blocks[2].diagram.nodes[0].label: names another project, a work "
                                            "organisation or a work folder")
        for name in ("svg", "path", "text", "tspan", "rect", "polygon", "fill", "none", "currentcolor"):  # SVG words
            self._project(name, self.d)
            self.addCleanup((config.PROJECTS / f"{name}.json").unlink)
        self._docs(cfg, rec, self._src(e2(two("b"))))  # the fixed markup names no project
        refused = [(e2(two("draw a path")), "blocks[2].diagram.nodes[0].label"),  # the text still does
                   ({**e2(two("b")), "text": {"en": "a literal <path> tag", "uk": "б"}}, "en.blocks[2].html"),
                   ({**e2(two("b")), "title": "a rect"}, "en.blocks[2].title")]
        for b, field in refused:
            with self.subTest(field=field), self.assertRaisesRegex(report.Refused, rf"^{re.escape(field)}: names"):
                self._docs(cfg, rec, self._src(b))
        n = lambda i, **kw: {"id": f"n{i}", "label": f"node {i}", **kw}
        long = {"direction": "LR", "nodes": [n(i, label="x" * 20 + " " + "y" * 19) for i in range(12)],
                "edges": [{"from": f"n{i}", "to": f"n{i + 1}"} for i in range(11)]}
        cases = [(self._spec(1), "diagram.nodes: 2 to 12"), (self._spec(13), "diagram.nodes: 2 to 12"),
                 (self._spec(edges=[]), "diagram.edges: 1 to 16"), ("a -> b", "blocks[2].diagram: must be an object"),
                 (self._spec(6, edges=[{"from": f"n{i}", "to": f"n{j}"} for i in range(6) for j in range(6)
                                       if i != j][:17]), "diagram.edges: 1 to 16"),
                 (self._spec(5, nodes=[n(i, group=f"g{i}") for i in range(5)]), "diagram.nodes: at most 4 groups"),
                 (self._spec(nodes=[n(0, label="x" * 41), n(1), n(2)]), "diagram.nodes[0].label: must be a text of 1 to 40"),
                 (self._spec(nodes=[n(0, group="g" * 33), n(1), n(2)]), "diagram.nodes[0].group: must be a text of 1 to 32"),
                 (self._spec(edges=[{"from": "n0", "to": "n1", "label": "e" * 25}]), "diagram.edges[0].label: must be"),
                 (self._spec(nodes=[n(0, id="N0"), n(1), n(2)]), "diagram.nodes[0].id"),
                 (self._spec(nodes=[n(0), n(0), n(2)]), "diagram.nodes[1].id"),
                 (self._spec(nodes=[n(0, x=1), n(1), n(2)]), "diagram.nodes[0]: unexpected field"),
                 (self._spec(nodes=[n(0, label="a\u202eb"), n(1), n(2)]), "diagram.nodes[0].label: no control, bidi"),
                 (self._spec(nodes=[n(0, label="a\u200bb"), n(1), n(2)]), "diagram.nodes[0].label: no control"),
                 (self._spec(edges=[{"from": "n0", "to": "n1", "label": "a\nb"}]), "diagram.edges[0].label: no control"),
                 (self._spec(edges=[{"from": "n0", "to": "n9"}]), "diagram.edges[0]: from and to name nodes"),
                 (self._spec(edges=[{"from": ["n0"], "to": "n1"}]), "diagram.edges[0]: from and to name nodes"),
                 (self._spec(edges=[{"from": "n0", "to": "n0"}]), "diagram.edges[0]: no edge from a node to itself"),
                 (self._spec(edges=[{"from": "n0", "to": "n1"}] * 2), "diagram.edges[1]: no edge from a node to itself"),
                 (self._spec(edges=[{"from": "n0", "to": "n1", "style": "x"}]), "diagram.edges[0]: unexpected field"),
                 (self._spec(d="RL"), "diagram.direction"), (self._spec(html="<b>"), "blocks[2].diagram: unexpected"),
                 (long, "blocks[2].diagram: needs a block")]
        for d, field in cases:
            with self.subTest(field=field):
                with self.assertRaises(report.Refused) as cm:
                    self._docs(cfg, rec, self._src(e2(d)))
                self.assertIn(field, str(cm.exception))
        self._docs(cfg, rec, self._src(e2({**long, "direction": "TB"})))  # the same diagram fits top to bottom
        wide = self._spec(5)
        need = report._diagram(wide, "d", "en")[1]
        self.assertGreater(need, 560)
        for width, ok in (("wide", need <= 900), (need, True), (need - 1, False), (2400, True)):
            with self.subTest(width=width):
                if ok:
                    self.assertEqual(self._b(self._docs(cfg, rec, self._src(e2(wide, width=width)))["en"], "E2")["width"],
                                     width)
                else:
                    with self.assertRaisesRegex(report.Refused, rf"blocks\[2\]\.width: the diagram needs at least {need}"):
                        self._docs(cfg, rec, self._src(e2(wide, width=width)))
        self.assertEqual(self._b(self._docs(cfg, rec, self._src(e2(self._spec(2))))["en"], "E2")["width"], 560)

    def test_the_skill_examples_pass_the_server_checks(self):
        cfg, rec, g = self._inputs("sk1")
        (Path(cfg["repo"]) / "docs").mkdir()
        (Path(cfg["repo"]) / "docs" / "calc.md").write_text("Sum.\n")
        g("add", "."); g("commit", "-qm", "docs")
        rec["head"] = g("rev-parse", "HEAD")
        text = (Path(__file__).resolve().parents[1] / "config" / "skills" / "canvas-report.md").read_text()
        diagram = json.loads(re.search(r"## Diagrams.*?```json\n(.*?)\n```", text, re.S)[1])
        for lang in ("en", "uk"):
            self._svg(report._diagram(diagram, "d", lang)[0])
        src = json.loads(re.search(r"## Example\n```json canvas-report\n(.*?)\n```", text, re.S)[1])
        docs = self._docs(cfg, rec, src, [{**self._finding(outcome="fixed"), "job": "20261224-101500-reviewer-ab12"}],
                          self._facts("P1", "S1"))
        self.assertEqual([b["id"] for b in docs["uk"]["blocks"]],
                         ["Z1", "E1", "E2", "C1", "Z101", "Z2", "K2", "Z3", "K3", "Z4", "T1", "Z5", "K1", "E4"])
        self.assertEqual(docs["uk"]["arrange"], {"columns": [["Z1", "E1", "E2", "C1", "Z101"], ["Z2", "K2", "Z3", "K3", "Z4", "T1"],
                                                             ["Z5", "K1", "E4"]]})
        self.assertEqual(docs["en"]["tours"][0]["id"], "review")

    def test_a_diagram_keeps_its_text_size_and_no_edge_or_label_crosses_a_node(self):
        """LR and TB, a chain, branching, a cycle, an edge skipping ranks, groups, crossing edges and long Ukrainian
        labels: text stays 13 and 11 px (the viewBox is the size), boxes hold their lines, everything lies inside the
        drawing, no edge segment or edge label overlaps a node box, and no two edge labels overlap."""
        uk = "Перевірка покриття змінених файлів гілки"
        n = lambda i, label=None, **kw: {"id": f"n{i}", "label": label or f"node {i}", **kw}
        e = lambda a, b, label=None: {"from": f"n{a}", "to": f"n{b}", **({"label": label} if label else {})}
        specs = {"chain": self._spec(4), "wide edge on tiny nodes": {"nodes": [n(0, "a"), n(1, "b")],
                 "edges": [e(0, 1, "W" * 24)]}, "branching": {"nodes": [n(i) for i in range(5)], "edges": [
                     e(0, 1, "yes"), e(0, 2, "no"), e(1, 3), e(2, 3, "merge"), e(3, 4)]},
                 "cycle": {"nodes": [n(i) for i in range(4)], "edges": [
                     e(0, 1, "send"), e(1, 2, "check"), e(2, 1, "retry once more"), e(2, 3), e(3, 0, "next round")]},
                 "skip": {"nodes": [n(i) for i in range(4)], "edges": [
                     e(0, 1), e(1, 2), e(2, 3), e(0, 3, "shortcut taken"), e(0, 2, "also")]},
                 "groups": {"nodes": [n(0, group="owner"), n(1, uk, group="owner"), n(2, group={"en": "server",
                            "uk": "сервер на цій машині"}), n(3, "Зібрати сторінку в пісочниці без мережі", group={"en": "server",
                            "uk": "сервер на цій машині"}), n(4)], "edges": [
                     e(0, 1, "пише facts.json"), e(1, 2), e(2, 3, "перевіряє"), e(3, 4), e(4, 1, "відповідь"),
                     e(0, 4, "інколи")]},
                 "crossing": {"nodes": [n(i, c) for i, c in enumerate("abcd")], "edges": [e(0, 3, "a to d"),
                                                                                       e(1, 2, "b to c")]},
                 "all pairs": {"nodes": [n(i) for i in range(4)], "edges": [
                     e(a, b, f"{a} to {b}, a long label") for a in (0, 1) for b in (2, 3)]},
                 "long return on two nodes": {"nodes": [n(0, "a"), n(1, "b", group="g")], "edges": [
                     e(0, 1), e(1, 0, "W" * 24)]},
                 "long forward and return labels": {"nodes": [n(0, "a"), n(1, "b")], "edges": [
                     e(0, 1, "W" * 24), e(1, 0, "retry")]}}

        def box(el):
            x, y = float(el.get("x")), float(el.get("y"))
            return x, y, x + float(el.get("width")), y + float(el.get("height"))

        def meets(a, b, m=0.5):
            return a[0] + m < b[2] and b[0] + m < a[2] and a[1] + m < b[3] and b[1] + m < a[3]

        def crosses(p, q, r):  # does segment p-q enter the box r (shrunk by 1)? Liang-Barsky
            t0, t1, dx, dy = 0.0, 1.0, q[0] - p[0], q[1] - p[1]
            for pk, qk in ((-dx, p[0] - r[0] - 1), (dx, r[2] - 1 - p[0]), (-dy, p[1] - r[1] - 1), (dy, r[3] - 1 - p[1])):
                if pk == 0 and qk < 0:
                    return False
                if pk:
                    t0, t1 = (max(t0, qk / pk), t1) if pk < 0 else (t0, min(t1, qk / pk))
            return t0 < t1
        for name, spec in specs.items():
            for d in ("LR", "TB"):
                for lang in ("en", "uk"):
                    with self.subTest(spec=name, direction=d, lang=lang):
                        svg, need = report._diagram({**spec, "direction": d}, "d", lang)
                        root = self._svg(svg)
                        W, H = int(root.get("width")), int(root.get("height"))
                        self.assertEqual((root.get("viewBox"), root.get("font-size"), need), (f"0 0 {W} {H}", "13", W + 40))
                        nodes = [box(r) for r in root.iter("rect") if r.get("rx") == "6"]
                        self.assertEqual(len(nodes), len(spec["nodes"]))
                        for i, a in enumerate(nodes):
                            self.assertTrue(0 <= a[0] and 0 <= a[1] and a[2] <= W and a[3] <= H, a)
                            self.assertFalse(any(meets(a, b) for b in nodes[i + 1:]))
                        labels = []
                        for t in root.iter("text"):
                            for s in t.iter("tspan"):  # a node's lines fit its box with room for wide glyphs
                                box_ = next(b for b in nodes if b[0] <= float(s.get("x")) <= b[2]
                                            and b[1] <= float(s.get("y")) <= b[3])
                                self.assertLessEqual(len(s.text) * report.CW, box_[2] - box_[0] - 16)
                            if t.get("font-size") == "11" and t.get("fill-opacity") is None:  # an edge label
                                w, x, y = len(t.text) * report.EW, float(t.get("x")), float(t.get("y"))
                                x0 = x - w / 2 if t.get("text-anchor") == "middle" else x
                                lab = (x0, y - 10, x0 + w, y + 2)
                                self.assertTrue(0 <= lab[0] and lab[2] <= W and 0 <= lab[1] and lab[3] <= H, t.text)
                                self.assertFalse(any(meets(lab, b) for b in nodes), t.text)
                                self.assertFalse([x for x, b in labels if meets(lab, b)], t.text)
                                labels.append((t.text, lab))
                        for p in root.iter("path"):
                            pts = [tuple(map(float, m)) for m in re.findall(r"([-\d.]+) ([-\d.]+)", p.get("d"))]
                            self.assertTrue(all(0 <= x <= W and 0 <= y <= H for x, y in pts))
                            for a, b in zip(pts, pts[1:], strict=False):
                                self.assertFalse(any(crosses(a, b, r) for r in nodes), (a, b))

    def test_branch_findings_reads_the_branch_jobs_and_the_ledger(self):
        cfg, rec, g = self._inputs("in6")
        orch, rv, other = "20261224-000000-orchestrator-0004", "20261224-000100-reviewer-0005", \
            "20261224-000200-reviewer-0006"
        common = {"project": "in6", "harness": "codex", "model": "m", "started": "2026-12-24T00:00:00"}
        self._job_dir("in6", orch, {"id": orch, "role": "orchestrator", **common}, "done")
        d = self._job_dir("in6", rv, {"id": rv, "role": "reviewer", "parent": orch, **common}, "done")
        (d / "result.md").write_text("Summary: x\n- [F1] major `calc.py:2` wrong sign\n- [F2] nit spacing\nSTATUS: done\n")
        d = self._job_dir("in6", other, {"id": other, "role": "reviewer", "branch": "feat/other", **common}, "done")
        (d / "result.md").write_text("Summary: x\n- [F1] major elsewhere\nSTATUS: done\n")
        (config.JOBS / "in6" / orch / "outcomes.jsonl").write_text(json.dumps(
            {"ref": f"{rv}#F1", "outcome": "fixed", "commits": [rec["head"][:7]]}) + "\n")
        self.assertEqual(report.branch_findings("in6", rec), [])  # a job of the task that ran elsewhere does not count
        jobs.save_job(config.JOBS / "in6" / rv, {**jobs.load_job(config.JOBS / "in6" / rv), "branch": "feat/sum"})
        fs = report.branch_findings("in6", rec)
        self.assertEqual([(f["job"], f["ref"], f["outcome"], f["commits_exact"]) for f in fs],
                         [(rv, "F1", "fixed", True), (rv, "F2", None, False)])
        self.assertEqual(fs[0]["commits"], [{"sha": rec["head"][:7], "subject": "fix: sum"}])
        jobs.save_job(config.JOBS / "in6" / other, {**jobs.load_job(config.JOBS / "in6" / other), "branch": "feat/sum"})
        self.assertEqual(len(report.branch_findings("in6", rec)), 3)

    # ------------------------------------------------------------ restricted builds and publication

    def _renderer(self, script=b"// renderer\n"):
        data, _ = self._pin(script)
        self.assertTrue(report.install_renderer(fetch=lambda url: data)[0])

    def _doubles(self, net=None, node=None):
        """Patch report.SANDBOX_EXEC and report.node_path with the test doubles (helpers.py): their state folder."""
        sbx, fake, st = helpers.write_doubles(self.d, net)
        for p in (patch.object(report, "SANDBOX_EXEC", str(sbx)), patch.object(report, "node_path", lambda: node or str(fake))):
            p.start()
            self.addCleanup(p.stop)
        return st

    @staticmethod
    def _calls(st, name="calls.jsonl"):
        f = st / name
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    # ------------------------------------------------------------ the review and suggestion pairs (pair.py)

    PAIR_RUNS = (("codex", "gpt-6.2-sol"), ("agy", "gemini-4-neon"), ("claude-code", "claude-opus-5-5"),
                 ("codex", "gpt-6.3-astra"), ("opencode", "mai-code-2"))

    @staticmethod
    def _pair_blocks():
        """A valid canvas-pair block per stage; the texts claim other models, which must never become a name."""
        return [{"problems": [{"path": "calc.py", "lines": [2, 2], "severity": "major", "what": "sign <b>[[C1|x]]</b>",
                               "why": "by claude-opus"},
                              {"path": "calc.py", "severity": "minor", "what": "name", "why": "unclear"}],
                 "notes": ["look at add"]},
                {"verdicts": [{"id": "P1", "verdict": "agree", "reason": "yes"},
                              {"id": "P2", "verdict": "dispute", "reason": "fine\nas is"}],
                 "problems": [{"path": "README.md", "severity": "nit", "what": "typo", "why": "reads badly"}],
                 "notes": ["docs too"]},
                {"suggestions": [{"area": "calc", "what": "type hints", "why": "clarity", "effort": "small"},
                                 {"area": "docs", "what": "examples", "why": "onboarding", "effort": "large"}]},
                {"corrections": [{"id": "S2", "effort": "medium", "note": "one example is enough"}],
                 "suggestions": [{"area": "tests", "what": "a property test", "why": "signs", "effort": "small"}]},
                {"verdicts": [{"id": i, "verdict": v, "reason": f"because {i}"} for i, v in
                              (("S1", "agree"), ("S2", "dispute"), ("S3", "agree"), ("P3", "dispute"))]}]

    def _pair(self, cfg, rec, rid, blocks=None, status=("done",) * 5, runs=PAIR_RUNS):
        """The five finished stage jobs of request rid (pair.pair_jobs), each with a run and a result; rec gets the
        pair list. blocks[k] is a dict, a raw result text, or None for a result without a block."""
        children = pair.pair_jobs(cfg["name"], rid, rec, cfg["repo"], "2026-12-24T00:00:00")
        rec["pair"] = [i for i, _ in children]
        for k, (i, job) in enumerate(children):
            self._end_stage(self._job_dir(cfg["name"], i, job), (blocks or self._pair_blocks())[k], status[k], runs[k])
        return [i for i, _ in children]

    @staticmethod
    def _end_stage(d, b, status="done", run=PAIR_RUNS[0]):
        """A stage job that ran on run (harness, model) and ended with status and the result of block b."""
        (h, m), started = run, "2026-12-24T00:00:00"
        jobs.save_job(d, {**jobs.load_job(d), "harness": h, "model": m, "turn": 1, "started": started, "runs": [
            {"turn": 1, "harness": h, "model": m, "effort": None, "status": "done", "started": started,
             "provider": usage.model_key(h, m)[1]}]})
        text = b if isinstance(b, str) or b is None else f"```json canvas-pair\n{json.dumps(b)}\n```"
        (d / "result.md").write_text(f"Summary: stage\n{text or ''}\nSTATUS: done\n")
        (d / "status").write_text(status)

    def _request(self, cfg, rec, rid):
        """A format-3 request as `agent report` writes it (stage jobs and reporter queued) → (stage dirs, reporter
        dir, record)."""
        kids = pair.pair_jobs(cfg["name"], rid, rec, cfg["repo"], "2026-12-24T00:00:00")
        rec = {**rec, "format": 3, "pair": [i for i, _ in kids]}
        (config.REPORTS / cfg["name"] / "requests").mkdir(parents=True, exist_ok=True)
        (config.REPORTS / cfg["name"] / "requests" / f"{rid}.json").write_text(json.dumps(rec))
        rd = self._job_dir(cfg["name"], rid, {"id": rid, "project": cfg["name"], "role": "reporter", "harness": "codex",
                                              "model": "m", "branch": rec["branch"], "repo": cfg["repo"]})
        (rd / "facts.json").write_text(json.dumps({"branch": rec["branch"], "findings": []}))
        dirs = [self._job_dir(cfg["name"], i, job) for i, job in kids]
        self.addCleanup(lambda: [(d / "status").write_text("cancelled") for d in [*dirs, rd]  # never left for schedule()
                                 if jobs.read(d / "status") in ("queued", "")])
        return dirs, rd, rec

    def test_the_gate_runs_the_stages_in_order_and_each_failure_alone(self):
        cfg, rec, _ = self._inputs("gt1")
        dirs, rd, rec = self._request(cfg, rec, "20261224-000000-reporter-0a01")
        gate = lambda d: pair.report_gate(d, jobs.load_job(d))
        blocks = self._pair_blocks()
        self.assertEqual([gate(d) for d in dirs + [rd]], ["go"] + ["wait"] * 5)
        self.assertEqual(json.loads((dirs[0] / "input.json").read_text()), {
            "stage": "review", "branch": "feat/sum", "base": rec["base"], "head": rec["head"]})
        self._end_stage(dirs[0], blocks[0])
        self.assertEqual((gate(dirs[1]), gate(dirs[2])), ("go", "wait"))
        self.assertEqual(json.loads((dirs[1] / "input.json").read_text())["answer"], ["P1", "P2"])
        for st in ("running", "interrupted", "queued"):  # a fallback or recovery of an earlier stage: later ones wait
            (dirs[1] / "status").write_text(st)
            self.assertEqual(gate(dirs[2]), "wait")
        self._end_stage(dirs[1], blocks[1], run=self.PAIR_RUNS[1])
        self.assertEqual(gate(dirs[2]), "go")
        self.assertEqual(json.loads((dirs[2] / "input.json").read_text())["review"], "checked")
        for k in (2, 3):
            self._end_stage(dirs[k], blocks[k], run=self.PAIR_RUNS[k])
            self.assertEqual(gate(dirs[k + 1]), "go")
        self.assertEqual(json.loads((dirs[4] / "input.json").read_text())["answer"], ["S1", "S2", "S3", "P3"])
        self.assertEqual(gate(rd), "wait")
        self._end_stage(dirs[4], blocks[4], run=self.PAIR_RUNS[4])
        self.assertEqual(gate(rd), "go")
        facts = json.loads((rd / "facts.json").read_text())
        self.assertEqual((facts["findings"], len(facts["review"]["problems"]), len(facts["suggestions"]["items"])),
                         ([], 3, 3))
        # failures stay in their section: no review → no recheck; bad suggestions → no helper; nothing left → no job 5
        dirs, rd, rec = self._request(cfg, rec, "20261224-000001-reporter-0a01")
        self._end_stage(dirs[0], blocks[0], "blocked")
        self.assertEqual(gate(dirs[1]), ("skip", "the review is not available (reviewer.main blocked)"))
        (dirs[1] / "status").write_text("cancelled")
        self.assertEqual(gate(dirs[2]), "go")
        self.assertEqual(json.loads((dirs[2] / "input.json").read_text())["review"], "not available")
        self._end_stage(dirs[2], None, run=self.PAIR_RUNS[2])
        self.assertEqual(gate(dirs[3])[0], "skip")
        self.assertIn("the suggestions are not available (architect.main: result: needs exactly one", gate(dirs[3])[1])
        (dirs[3] / "status").write_text("cancelled")
        self.assertEqual(gate(dirs[4]), ("skip", "nothing to answer: no suggestion and no problem added by the recheck"))
        (dirs[4] / "status").write_text("cancelled")
        self.assertEqual(gate(rd), "go")
        facts = json.loads((rd / "facts.json").read_text())
        self.assertEqual((facts["review"], facts["suggestions"]["available"]),
                         ({"available": False, "why": "reviewer.main blocked"}, False))
        dirs, rd, rec = self._request(cfg, rec, "20261224-000002-reporter-0a01")  # a cancelled request
        (rd / "status").write_text("cancelled")
        self.assertEqual(gate(dirs[0]), ("skip", "its report request was cancelled"))
        (rd / "status").write_text("queued")
        (dirs[0] / "status").unlink()  # a stage without a status counts as failed, a final status
        self.assertEqual(gate(dirs[1]), ("skip", "the review is not available (reviewer.main failed)"))
        forged = self._job_dir("gt1", "20261224-000003-reviewer-0a01", {
            **jobs.load_job(dirs[2]), "id": "20261224-000003-reviewer-0a01"})
        self.assertEqual(gate(forged), ("skip", "it is not a stage of a report request"))
        jobs.save_job(dirs[2], {**jobs.load_job(dirs[2]), "route": {"slot": "helper"}})  # does not match STEPS
        self.assertEqual(gate(dirs[2]), ("skip", "it is not a stage of a report request"))
        self.assertIsNone(pair.report_gate(dirs[3], {"role": "reviewer", "parent": "20261224-000000-orchestrator-0a01"}))

    def test_stage_jobs_get_a_fixed_prompt_run_in_the_checkout_and_never_become_findings(self):
        cfg, rec, _ = self._inputs("gt2")
        dirs, rd, rec = self._request(cfg, rec, "20261224-000000-reporter-0a02")
        job = jobs.load_job(dirs[3])  # the architect helper
        (config.CONFIG / "skills").mkdir(parents=True, exist_ok=True)
        shutil.copy(Path(__file__).resolve().parents[1] / "config" / "skills" / "canvas-pair.md", config.CONFIG / "skills")
        self.addCleanup((config.CONFIG / "skills" / "canvas-pair.md").unlink)
        prompt = server.build_prompt(job, dirs[3], Path(cfg["repo"]), ("{}", False))
        self.assertIn("# Skill\n---\nname: canvas-pair", prompt)
        self.assertIn("A read-only stage of a Canvas report request", prompt)
        self.assertIn("Report stage correct of feat/sum", prompt)
        self.assertNotIn("# Pair helper", prompt)
        self.assertNotIn((Path(__file__).resolve().parents[1] / "config" / "roles" / "architect.md").read_text()[:40],
                         prompt)
        self.assertEqual(server.workdir_for(job), Path(cfg["repo"]))  # no worktree: the recorded commits via git
        self.assertFalse((config.WORKTREES / "gt2").exists())
        (dirs[0] / "result.md").write_text("Summary: x\n- [F1] major `calc.py:2` sign\n[C1] major again\nSTATUS: done\n")
        jobs.save_job(dirs[0], {**jobs.load_job(dirs[0]), "started": "2026-12-24T00:00:00", "session": "s"})
        (dirs[0] / "status").write_text("done")
        self.assertEqual(report.branch_findings("gt2", rec), [])  # no card needed for a stage's stray [F1]
        self.assertNotIn(dirs[0].name, [d.name for d, _ in report.branch_jobs("gt2", rec)])
        with self.assertRaisesRegex(SystemExit, "a report stage runs once per report request"):
            cli.reply_locked(argparse.Namespace(id=dirs[0].name, message="again", inputs=[]), dirs[0])
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):  # 2: still running
            cli.cmd_wait(argparse.Namespace(ids=[rd.name], timeout=0, max_chars=100))
        self.assertIn(dirs[4].name, out.getvalue())  # a reporter's wait lists its stages

    def test_stages_and_reporters_get_their_input_in_the_prompt_and_no_path_outside_the_checkout(self):
        """agy's sandbox aborts a headless run on a read outside the work directory: a stage's input.json and a
        reporter's facts reach them in the prompt, and neither the job nor its prompt names a path of the hub."""
        cfg, rec, _ = self._inputs("in1")
        dirs, rd, rec = self._request(cfg, rec, "20261224-000000-reporter-0b01")
        hub, repo, given = str(config.HOME), Path(cfg["repo"]), {}
        self.assertEqual(pair.report_gate(dirs[0], jobs.load_job(dirs[0]), given), "go")  # input.json recorded too
        job = jobs.load_job(dirs[0])
        prompt = server.build_prompt(job, dirs[0], repo, given["inline"])
        self.assertEqual(self._inline(prompt), json.loads((dirs[0] / "input.json").read_text()))
        self.assertEqual(self._inline(prompt)["stage"], "review")
        self.assertEqual(job["inputs"], [])
        self.assertIn("- Inputs: in the `# Input` section below", prompt)
        self.assertNotIn("Read input.json", prompt)
        self.assertNotIn("were cut to fit", prompt)
        for text in (prompt, json.dumps(job)):  # no input, result or job folder path (the output contract too)
            self.assertNotIn(hub, text)
        with self.assertRaisesRegex(RuntimeError, "no input from the report gate"):  # never a file read back instead
            server.build_prompt(job, dirs[0], repo)
        tasks = config.LOGS / "in1" / "tasks"
        tasks.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, tasks.parent)
        (tasks / "a.md").write_text("# Brief\n")
        facts = {"branch": "feat/sum", "findings": [], "tasks": [{"name": "a.md", "text": "# Brief\n"}], "results": []}
        (rd / "facts.json").write_text(json.dumps(facts))
        for k, d in enumerate(dirs):
            self._end_stage(d, self._pair_blocks()[k], run=self.PAIR_RUNS[k])
        rj = {**jobs.load_job(rd), "inputs": [str(tasks / "a.md")], "task": "Canvas report of feat/sum"}
        self.assertEqual(pair.report_gate(rd, rj, given), "go")
        prompt = server.build_prompt(rj, rd, repo, given["inline"])
        self.assertEqual({k: v for k, v in self._inline(prompt).items() if k in facts}, facts)
        self.assertEqual([p["id"] for p in self._inline(prompt)["review"]["problems"]], ["P1", "P2", "P3"])
        self.assertEqual(self._inline(prompt), json.loads((rd / "facts.json").read_text()))  # recorded as given
        self.assertNotIn(hub, prompt)  # neither facts.json nor the task file it links
        self.assertEqual(jobs.job_task_files("in1", rj), ["a.md"])  # the task link stays, for the UI and agent usage
        self.assertNotIn("This turn is a", server.build_reply_prompt(  # a resumed stage keeps its canvas-pair task
            job, {"from": "agent-server", "message": "go on", "inputs": [], "scope": "full"}, 2))
        for scope in ("full", "verify"):  # an ordinary reviewer keeps its scope line
            self.assertIn("This turn is a", server.build_reply_prompt(
                {"id": "r", "role": "reviewer"}, {"from": "o", "message": "go on", "inputs": [], "scope": scope}, 2))

    @staticmethod
    def _inline(prompt):
        return json.loads(re.search(r"^```json input\n(.*?)^```$", prompt, re.M | re.S).group(1))

    def test_report_inputs_are_never_read_or_written_through_a_link(self):
        """The gate reads facts.json as a regular file of its own and refuses a link or a non-file at input.json or
        facts.json; it writes a fresh file, so a planted temporary link is never followed: a target stays as it was
        and never reaches a prompt; the prompt gets the gate's own JSON, never the file read back; nothing escapes
        schedule()."""
        cfg, rec, _ = self._inputs("ln1")
        dirs, rd, rec = self._request(cfg, rec, "20261224-000000-reporter-0b04")
        secret, other = self.d / "secret.json", self.d / "other.json"
        for f in (secret, other):
            f.write_text('{"private": "SECRET"}')
        refused = ("skip", "its input.json is a link or not a regular file; the server never writes through one")
        inp = dirs[0] / "input.json"
        for make in (lambda: inp.symlink_to(secret), inp.mkdir):  # a link or a folder left in place of the input
            make()
            with self.subTest(input="link" if inp.is_symlink() else "dir"):
                given = {}
                self.assertEqual((pair.report_gate(dirs[0], jobs.load_job(dirs[0]), given), given), (refused, {}))
                self.assertEqual((secret.read_text(), inp.is_symlink() or inp.is_dir()), ('{"private": "SECRET"}', True))
            inp.unlink() if inp.is_symlink() else inp.rmdir()
        (dirs[0] / f".input.json.{os.getpid()}.tmp").symlink_to(other)  # the old fixed temporary name, planted
        given = {}
        self.assertEqual(pair.report_gate(dirs[0], jobs.load_job(dirs[0]), given), "go")
        self.assertEqual(other.read_text(), '{"private": "SECRET"}')
        self.assertFalse(inp.is_symlink())
        self.assertEqual(json.loads(inp.read_text())["stage"], "review")
        self.assertEqual(json.loads(inp.read_text()), json.loads(given["inline"][0]))
        inp.unlink()
        inp.symlink_to(secret)  # swapped after the gate: the prompt does not read it back
        prompt = server.build_prompt(jobs.load_job(dirs[0]), dirs[0], Path(cfg["repo"]), given["inline"])
        self.assertNotIn("SECRET", prompt)
        inp.unlink()
        for k, d in enumerate(dirs):
            self._end_stage(d, self._pair_blocks()[k], run=self.PAIR_RUNS[k])
        facts = rd / "facts.json"
        hard = self.d / "hard.json"
        hard.write_text('{"branch": "feat/sum", "findings": [], "private": "SECRET"}')
        for make in (lambda: facts.symlink_to(secret), lambda: os.link(hard, facts), facts.mkdir):
            facts.unlink() if facts.is_symlink() or facts.is_file() else facts.rmdir() if facts.is_dir() else None
            make()
            with self.subTest(facts="link" if facts.is_symlink() else "dir" if facts.is_dir() else "hard link"):
                given = {}
                self.assertEqual(pair.report_gate(rd, jobs.load_job(rd), given), ("skip", "its facts.json is not the "
                                 "regular file `agent report` wrote; run `agent report` again"))
                self.assertEqual((given, secret.read_text(), json.loads(hard.read_text())["private"]),
                                 ({}, '{"private": "SECRET"}', "SECRET"))
        facts.rmdir()
        facts.symlink_to(secret)
        started = []
        with patch.object(server, "start_job", lambda *a: started.append(a)):  # the scheduler skips it, nothing raises
            server.schedule([], [None])
        self.assertEqual([a[0].name for a in started if a[0].parent.name == "ln1"], [])
        self.assertEqual(((rd / "status").read_text(), secret.read_text()), ("cancelled", '{"private": "SECRET"}'))
        self.assertIn("its facts.json is not the regular file", (rd / "result.md").read_text())

    def test_inline_input_fits_its_budget_cutting_history_first_and_keeping_ids(self):
        long = "é" * 30000  # two bytes a character: sizes are UTF-8 bytes
        facts = {"branch": "feat/sum", "files": [{"path": f"lib/m{i}.py", "added": 1, "removed": 0, "test": False}
                                                 for i in range(300)],
                 "findings": [{"id": f"20261224-000100-reviewer-0b05#F{i}", "severity": "minor", "text": f"finding {i}",
                               "outcome": "fixed", "same_as": "\ud800" if i == 0 else None} for i in range(1, 60)],
                 "tasks": [{"name": "a.md", "text": "brief " + long}],
                 "results": [{"job": f"20261224-0001{i:02d}-implementer-0b05", "role": "implementer",
                              "text": f"Summary: {i} " + long} for i in range(10)],
                 "review": {"available": True, "notes": [], "problems": [
                     {"id": f"P{i}", "path": "lib/x.py", "lines": [1, 2], "severity": "major", "what": "w" * 900,
                      "why": "y" * 900, "reason": "r" * 900} for i in range(1, 31)]}}
        text, cut = pair.fit(facts)
        size = len(text.encode())
        self.assertTrue(cut and size <= report.INLINE_MAX, size)
        got = json.loads(text)  # valid JSON; ids, paths, counts and the surrogate's escape whole
        self.assertEqual((got["files"], [f["id"] for f in got["findings"]], got["findings"][0]["same_as"]),
                         (facts["files"], [f["id"] for f in facts["findings"]], None))
        self.assertIn('"same_as": null', text)
        self.assertEqual([(p["id"], p["path"], p["what"]) for p in got["review"]["problems"]],
                         [(p["id"], p["path"], p["what"]) for p in facts["review"]["problems"]])  # history cut first
        self.assertTrue(all("bytes cut …]" in x["text"] for x in got["tasks"] + got["results"]))
        self.assertTrue(got["results"][3]["text"].startswith("Summary: 3 "))  # head and tail kept
        tight, cut = pair.fit(facts, 64 << 10)  # still too long: the other texts are cut too, ids never
        self.assertTrue(cut and len(tight.encode()) <= 64 << 10)
        self.assertEqual([p["id"] for p in json.loads(tight)["review"]["problems"]], [f"P{i}" for i in range(1, 31)])
        self.assertEqual(pair.fit(facts, 8 << 10), (None, True))  # the files alone do not fit
        self.assertEqual(pair.fit({"a": "\ud800 b"}), ('{\n "a": "\\ud800 b"\n}', False))  # small: whole, an escape
        stage = {"stage": "verdicts", "problems": [{"id": f"P{i}", "path": "x.py", "severity": "nit",
                                                    "what": "𝕏" * 1000, "why": "𝕏" * 1000, "reason": "𝕏" * 1000}
                                                   for i in range(1, 31)],
                 "suggestions": [{"id": f"S{i}", "area": "a", "what": "𝕏" * 1000, "why": "𝕏" * 1000, "effort": "small",
                                  "correction": "𝕏" * 1000} for i in range(1, 21)], "answer": ["S1", "P3"]}
        text, cut = pair.fit(stage)  # the largest stage input (four bytes a character) fits, every id kept
        self.assertTrue(cut and len(text.encode()) <= report.INLINE_MAX)
        self.assertEqual(([p["id"] for p in json.loads(text)["problems"]], json.loads(text)["answer"]),
                         ([f"P{i}" for i in range(1, 31)], ["S1", "P3"]))
        prompt = server.build_prompt({"id": "s", "project": "x", "role": "reviewer", "report_step": "verdicts",
                                      "inputs": [], "task": "t"}, self.d, self.d, (text, cut))
        self.assertIn("Some long texts were cut to fit the prompt", prompt)

    def test_a_cut_finding_keeps_the_locations_the_build_checks(self):
        """A finding whose only `path:line` sits in the middle that fit() cuts keeps that file in locations (the
        extraction build_docs checks refs with), whole through both passes: refs to those files pass the build."""
        cfg, rec, _ = self._inputs("lc1")
        side = "é" * 186  # 110 findings, two-byte characters around the location, and 300 changed paths
        found = [self._finding(f"F{i}", text=f"{side}`calc.py:2`{side}", note=None) for i in range(1, 111)]
        facts = {**rec, "files": [{"path": f"lib/agenthub/m{i:03}.py", "added": 1, "removed": 0, "test": False}
                                  for i in range(300)], "findings": [report.finding_fact(f) for f in found],
                 "tasks": [], "results": []}
        first, cut = pair.fit(facts, report.INLINE_MAX // 2)  # agent report
        second, cut2 = pair.fit({**json.loads(first), "review": {"problems": [{"id": "P1", "what": "w" * (200 << 10)}]}},
                                report.INLINE_MAX)  # the gate, with the stage results
        got = json.loads(second)["findings"]
        self.assertTrue(cut and cut2)
        self.assertEqual([("`calc.py:2`" in f["text"], f["locations"]) for f in got], [(False, ["calc.py"])] * 110)
        shows = {"calc.py": "C1"}  # the code block of each file in _src
        card = lambda refs: {"id": "K1", "kind": "comment", "finding": got[0]["id"], "refs": refs,
                             "text": {"en": "a", "uk": "б"}}
        self._docs(cfg, rec, self._src(card([shows[p] for p in got[0]["locations"]])), found[:1])
        with self.assertRaisesRegex(report.Refused, r"blocks\[2\]\.refs: .* \(file 1 of its locations\)"):
            self._docs(cfg, rec, self._src(card(["E1"])), found[:1])

    def test_the_largest_prompt_and_environment_stay_well_under_arg_max(self):
        """Every harness gets the prompt on its command line: with the real reporter role and skill and an input at
        INLINE_MAX, argv and this environment take less than half of ARG_MAX (1 MiB here)."""
        cfg, _, _ = self._inputs("am1")
        root = Path(__file__).resolve().parents[1] / "config"
        for sub, name in (("roles", "reporter.md"), ("skills", "canvas-report.md")):
            (config.CONFIG / sub).mkdir(parents=True, exist_ok=True)
            shutil.copy(root / sub / name, config.CONFIG / sub)
            self.addCleanup((config.CONFIG / sub / name).unlink)
        data = json.dumps({"x": "é" * ((report.INLINE_MAX - 20) // 2)}, ensure_ascii=False)
        self.assertLessEqual(len(data.encode()), report.INLINE_MAX)
        job = {"id": "20261224-000000-reporter-0b06", "project": "am1", "role": "reporter", "repo": cfg["repo"],
               "inputs": [], "task": "Canvas report of feat/sum", "model": "m", "effort": "high"}
        prompt = server.build_prompt(job, self.d, Path(cfg["repo"]), (data, True))
        env = sum(len(k) + len(v) + 2 + 8 for k, v in os.environ.items())  # with the pointer to each
        for h in ("codex", "agy", "opencode", "claude-code"):
            with self.subTest(harness=h):
                argv = server.harness_cmd({**job, "harness": h}, prompt, Path(cfg["repo"]), self.d)
                self.assertLess(sum(len(a.encode()) + 1 + 8 for a in argv) + env, os.sysconf("SC_ARG_MAX") // 2)

    def test_reporter_excerpts_are_bounded_scrubbed_and_never_follow_a_link(self):
        cfg, rec, _ = self._inputs("ex1")
        tasks = config.LOGS / "ex1" / "tasks"
        tasks.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, tasks.parent)
        (tasks / "a.md").write_text(f"brief {cfg['repo']}/calc.py\n")
        secret = self.d / "secret.txt"
        secret.write_text("SECRET")
        long = "H" * 3000 + "M" * 20000 + "T" * 3000
        common = {"project": "ex1", "harness": "codex", "model": "m", "branch": "feat/sum"}
        pairs = []
        for i, role, text in (("20261224-000100-implementer-0b02", "implementer", long),
                              ("20261224-000200-reviewer-0b02", "reviewer", "Summary: ok\nSTATUS: done\n"),
                              ("20261224-000300-reviewer-0b03", "reviewer", None),  # result.md links elsewhere
                              ("20261224-000400-explorer-0b02", "explorer", "")):  # no result.md at all
            d = self._job_dir("ex1", i, {"id": i, "role": role, **common}, "done")
            if text is None:
                (d / "result.md").symlink_to(secret)
            elif text:
                (d / "result.md").write_text(text)
            pairs.append((d, jobs.load_job(d)))
        with patch.object(report, "EXCERPTS_MAX", 4000):
            t, r = report.report_excerpts(pairs, [str(tasks / "a.md")], report.path_forms(cfg))
        self.assertEqual(t, [{"name": "a.md", "text": "brief <repo>/calc.py\n"}])  # short: whole, the path scrubbed
        self.assertEqual([(x["job"], x["role"]) for x in r], [(pairs[0][0].name, "implementer"),
                                                              (pairs[1][0].name, "reviewer")])
        self.assertEqual(r[1]["text"], "Summary: ok\nSTATUS: done\n")
        cut = r[0]["text"]
        self.assertTrue(cut.startswith("H" * 100) and cut.endswith("T" * 100) and "bytes cut" in cut, cut[:80])
        self.assertLessEqual(sum(len(x["text"]) for x in t + r), 4000)
        self.assertNotIn("SECRET", json.dumps(r))

    def test_cancelling_a_reporter_cancels_its_unfinished_stages_and_nothing_else(self):
        cfg, rec, _ = self._inputs("cn1")
        dirs, rd, rec = self._request(cfg, rec, "20261224-000000-reporter-0c01")
        for d, st in zip(dirs, ("done", "running", "blocked", "queued", "queued"), strict=True):
            (d / "status").write_text(st)
        jobs.save_job(dirs[2], {**jobs.load_job(dirs[2]), "not_started": True})  # held by the server, never started
        jobs.save_job(dirs[4], {**jobs.load_job(dirs[4]), "parent": "20261224-000000-reporter-ffff"})  # not its stage
        other = self._job_dir("cn1", "20261224-000000-implementer-0c01", {
            "id": "20261224-000000-implementer-0c01", "project": "cn1", "role": "implementer", "parent": rd.name})
        self.addCleanup(lambda: [(d / "status").write_text("cancelled") for d in (dirs[1], dirs[4], other)])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.cmd_cancel(argparse.Namespace(id=rd.name))
        self.assertEqual([(d / "status").read_text() for d in [rd, *dirs, other]],
                         ["cancelled", "done", "running", "cancelled", "cancelled", "queued", "queued"])
        self.assertEqual([(d / "cancel").exists() for d in dirs], [False, True, False, False, False])  # the server
        self.assertEqual(out.getvalue().splitlines(), [  # stops the running stage like any cancelled job
            "cancelled", f"stage recheck {dirs[1].name}: cancel requested; the server stops it within a few seconds",
            f"stage suggest {dirs[2].name}: cancelled", f"stage correct {dirs[3].name}: cancelled"])
        (dirs[0] / "status").write_text("blocked")  # a stage that ran and ended blocked: finished, its result stays
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.cmd_cancel(argparse.Namespace(id=rd.name))  # again: the reporter already cancelled
        self.assertEqual(((dirs[0] / "status").read_text(), out.getvalue().splitlines()[0]), ("blocked", "job already cancelled"))

    def test_stage_and_report_fences_accept_crlf_line_ends(self):
        cfg, rec, _ = self._inputs("cr1")
        rid = "20261224-000000-reporter-0c02"
        self._pair(cfg, rec, rid)
        f = config.JOBS / "cr1" / rec["pair"][0] / "result.md"  # read as bytes: the CRLF ends stay
        f.write_bytes(f.read_bytes().replace(b"\n", b"\r\n"))
        st = pair.stages("cr1", rid, rec, cfg)
        self.assertEqual((st[0]["why"], [p["id"] for p in st[0]["data"]["problems"]]), (None, ["P1", "P2"]))
        body = '{"title": "x"}'
        for kind in ("canvas-report", "canvas-pair"):
            for end in ("\n", "\r\n"):
                with self.subTest(kind=kind, end=repr(end)):
                    text = end.join(["Summary: x", f"```json {kind} ", body, "``` ", "STATUS: done", ""])
                    self.assertEqual(report.fenced(kind, text), [body + end])

    def test_stage_jobs_are_named_from_their_runs_and_their_results_merge(self):
        cfg, rec, _ = self._inputs("pr1")
        rid = "20261224-000000-reporter-0f01"
        ids = self._pair(cfg, rec, rid)
        self.assertEqual([i[:15] for i in ids], [rid[:15]] * 5)
        self.assertEqual([jobs.load_job(config.JOBS / "pr1" / i)["report_step"] for i in ids],
                         ["review", "recheck", "suggest", "correct", "verdicts"])
        facts = pair.pair_facts("pr1", rid, rec, cfg)
        names = ["reviewer.main · codex/gpt-6.2-sol", "reviewer.second · agy/gemini-4-neon",
                 "architect.main · claude-code/claude-opus-5.5", "architect.helper · codex/gpt-6.3-astra",
                 "reviewer.third · opencode/mai-code-2"]
        r = facts["review"]
        self.assertTrue(r["available"])
        self.assertEqual([(p["id"], p["proposed_by"], p["verdict"], p["verdict_by"]) for p in r["problems"]],
                         [("P1", names[0], "agree", names[1]), ("P2", names[0], "dispute", names[1]),
                          ("P3", names[1], "dispute", names[4])])
        self.assertEqual((r["problems"][0]["what"], r["problems"][1]["lines"], r["problems"][1]["reason"]),
                         ("sign <b>[[C1|x]]</b>", None, "fine\nas is"))  # escaped only where shown
        self.assertEqual(r["notes"], [{"text": "look at add", "by": names[0]}, {"text": "docs too", "by": names[1]}])
        s = facts["suggestions"]
        self.assertEqual([(x["id"], x["effort"], x["proposed_by"], x.get("corrected_by"), x["verdict"], x["verdict_by"])
                          for x in s["items"]],
                         [("S1", "small", names[2], None, "agree", names[4]),
                          ("S2", "medium", names[2], names[3], "dispute", names[4]),
                          ("S3", "small", names[3], None, "agree", names[4])])
        self.assertEqual(s["items"][1]["correction"], "one example is enough")
        st = pair.stages("pr1", rid, rec, cfg)
        inputs = [pair.stage_input(k, st, rec) for k in range(5)]
        self.assertEqual((inputs[1]["answer"], inputs[2]["review"], inputs[4]["answer"]),
                         (["P1", "P2"], "checked", ["S1", "S2", "S3", "P3"]))
        self.assertNotIn("codex", json.dumps(inputs))  # no model names reach the stage inputs
        self.assertEqual([x["id"] for x in inputs[3]["suggestions"]], ["S1", "S2"])

    def test_stage_results_are_checked_strictly_and_a_failure_stays_in_its_section(self):
        cfg, rec, _ = self._inputs("pr2")
        base = self._pair_blocks()
        swap = lambda k, b: [b if j == k else x for j, x in enumerate(base)]
        r2 = lambda vs: swap(1, {**base[1], "verdicts": vs})
        agree = lambda i: {"id": i, "verdict": "agree", "reason": "ok"}
        # (blocks, statuses, runs, review available, suggestions available, a word of the reason)
        cases = [("r2 misses P2", r2([agree("P1")]), None, None, False, False, "answers every listed id"),
                 ("r2 twice", r2([agree("P1"), agree("P1"), agree("P2")]), None, None, False, False, "exactly once"),
                 ("r2 unknown", r2([agree("P1"), agree("P2"), agree("P9")]), None, None, False, False, "exactly once"),
                 ("r2 lenient", r2([agree("P1"), {"id": "P2", "verdict": "maybe", "reason": "x"}]), None, None, False,
                  False, "agree or dispute"),
                 ("r2 empty reason", r2([agree("P1"), {**agree("P2"), "reason": " "}]), None, None, False, False,
                  "reason"),
                 ("r1 two blocks", swap(0, "```json canvas-pair\n{}\n```\n```json canvas-pair\n{}\n```"), None, None,
                  False, False, "exactly one"),
                 ("r1 not json", swap(0, "```json canvas-pair\n{x\n```"), None, None, False, False, "not JSON"),
                 ("r1 too deep", swap(0, "```json canvas-pair\n" + "[" * 131071 + "]" * 131071 + "\n```"), None, None,
                  False, False, "not JSON"),  # the deepest block under 256 KiB: RecursionError, this stage only
                 ("r1 no block", swap(0, None), None, None, False, False, "exactly one"),
                 ("r1 hidden", swap(0, {"problems": [{**base[0]["problems"][0], "why": "a\u202eb"}]}), None, None,
                  False, False, "hidden"),
                 ("r1 private", swap(0, {"problems": [{**base[0]["problems"][0], "why": "see pr1-other"}]}), None,
                  None, False, False, "names another project"),
                 ("r1 too many", swap(0, {"problems": [base[0]["problems"][1]] * 16}), None, None, False, False,
                  "at most 15"),
                 ("r1 failed", None, ("failed", "cancelled", "done", "done", "done"), None, False, True,
                  "reviewer.main failed"),
                 ("r2 same model", None, None, [self.PAIR_RUNS[0]] * 2 + list(self.PAIR_RUNS[2:]), False, False,
                  "model of reviewer.main"),
                 ("h same family", None, None, list(self.PAIR_RUNS[:3]) + [("claude-code", "claude-sonnet-5-5"),
                                                                           self.PAIR_RUNS[4]], True, False,
                  "family of architect.main"),
                 ("v same model", None, None, list(self.PAIR_RUNS[:4]) + [("agy", "gemini-4-neon")], True, False,
                  "model of reviewer.second"),
                 ("h unknown id", swap(3, {"corrections": [{"id": "S7", "note": "x"}]}), None, None, True, False,
                  "each names one"),
                 ("v fails", None, ("done",) * 4 + ("failed",), None, True, False, "reviewer.third failed"),
                 ("a fails", None, ("done", "done", "failed", "cancelled", "done"), None, True, False,
                  "architect.main failed")]
        projects.save_project({"name": "pr1-other", "repo": str(self.d), "tags": [], **config.PROJECT_DEFAULTS})
        for n, (name, blocks, status, runs, review, sugg, why) in enumerate(cases):
            with self.subTest(name):
                rid = f"20261224-0000{n:02d}-reporter-0f02"
                if name in ("a fails", "r1 failed"):  # job 5 then answers only P3, or only the suggestions
                    blocks = swap(4, {"verdicts": [agree(i) for i in (("P3",) if name == "a fails" else ("S1", "S2", "S3"))]})
                self._pair(cfg, rec, rid, blocks, status or ("done",) * 5, runs or self.PAIR_RUNS)
                facts = pair.pair_facts("pr2", rid, rec, cfg)
                self.assertEqual((facts["review"]["available"], facts["suggestions"]["available"]), (review, sugg))
                self.assertIn(why, facts["review"].get("why") or facts["suggestions"].get("why") or "")
                if name == "v fails":  # R2's addition shows, not reviewed, with no reviewer
                    self.assertEqual([(p["id"], p["verdict"], p["verdict_by"]) for p in facts["review"]["problems"]][2:],
                                     [("P3", None, None)])
                if name == "a fails":
                    self.assertEqual(facts["review"]["problems"][2]["verdict"], "agree")
                if name == "r1 failed":  # the suggestions still come, with no problem list
                    st = pair.stages("pr2", rid, rec, cfg)
                    self.assertEqual((pair.stage_input(2, st, rec)["review"], pair.stage_input(2, st, rec)["problems"]),
                                     ("not available", []))
        no_sugg = swap(2, {"suggestions": []})
        no_sugg[3] = {"corrections": [], "suggestions": []}
        no_sugg[4] = {"verdicts": [agree("P3")]}
        rid = "20261224-000096-reporter-0f02"  # no suggestion, but job 5 had P3 to answer and failed: "no suggestions",
        self._pair(cfg, rec, rid, no_sugg, ("done",) * 4 + ("failed",))  # not "suggestions unavailable"
        facts = pair.pair_facts("pr2", rid, rec, cfg)
        self.assertEqual((facts["suggestions"], [(p["id"], p["verdict"]) for p in facts["review"]["problems"]][2:]),
                         ({"available": True, "items": []}, [("P3", None)]))
        no_sugg[1] = {**base[1], "problems": []}
        rid = "20261224-000097-reporter-0f02"  # nothing for job 5 to answer: skipped, the (empty) suggestions stand
        self._pair(cfg, rec, rid, no_sugg, ("done",) * 4 + ("cancelled",))
        self.assertEqual(pair.pair_facts("pr2", rid, rec, cfg)["suggestions"], {"available": True, "items": []})
        rid = "20261224-000098-reporter-0f02"  # an unreadable result: that stage only, never the scheduler
        self._pair(cfg, rec, rid)
        raw, bad = (config.JOBS / "pr2" / rec["pair"][i] / "result.md" for i in (0, 2))
        kept = raw.read_bytes(), bad.read_bytes()

        def restore():  # runs even when an assertion fails: no malformed stage result outlives this check
            raw.write_bytes(kept[0])
            if bad.is_dir():
                bad.rmdir()
            bad.write_bytes(kept[1])
        self.addCleanup(restore)
        raw.write_bytes(b"Summary: \xff\n")
        bad.unlink(); bad.mkdir()
        facts = pair.pair_facts("pr2", rid, rec, cfg)
        self.assertEqual((facts["review"], facts["suggestions"]), (
            {"available": False, "why": "reviewer.main: result.md cannot be read as UTF-8 text"},
            {"available": False, "why": "architect.main: result.md cannot be read as UTF-8 text"}))
        rid = "20261224-000099-reporter-0f02"  # the review unchecked: the suggestions get its list, unverified
        self._pair(cfg, rec, rid, r2([agree("P1")]))
        st = pair.stages("pr2", rid, rec, cfg)
        self.assertEqual((pair.stage_input(2, st, rec)["review"], len(pair.stage_input(3, st, rec)["problems"])),
                         ("unverified", 2))
        self.assertEqual(pair.stage_input(4, st, rec)["answer"], ["S1", "S2", "S3"])
        with open(config.JOBS / "pr2" / rec["pair"][0] / "job.json", "r+") as f:  # a child that does not match
            job = json.load(f)
            f.seek(0); f.truncate(); json.dump({**job, "parent": "20261224-000000-reporter-ffff"}, f)
        self.assertEqual(pair.stages("pr2", rid, rec, cfg)[0]["status"], "failed")

    def _reporter(self, cfg, rec, rid, block):
        """A finished reporter job of rec's branch with its format-3 provenance record: (dir, job). Without stage jobs
        in rec["pair"] its stages count as failed: the review and the suggestions are not available."""
        req = config.REPORTS / cfg["name"] / "requests"
        req.mkdir(parents=True, exist_ok=True)
        pair_ids = rec.get("pair") or [f"{rid[:15]}-reviewer-ee0{k}" for k in range(5)]
        (req / f"{rid}.json").write_text(json.dumps({**rec, "created": "2026-12-24T00:00:00", "format": 3,
                                                     "pair": pair_ids}))
        job = {"id": rid, "project": cfg["name"], "role": "reporter", "branch": rec["branch"], "repo": cfg["repo"]}
        d = self._job_dir(cfg["name"], rid, job, "running")
        text = block if isinstance(block, str) else \
            f"```json canvas-report\n{json.dumps(self._v3(block), ensure_ascii=False)}\n```"
        (d / "result.md").write_text(f"Summary: report\n\n{text}\n\nSTATUS: done\n")
        return d, job

    def _publish(self, d, job):
        b = report.ReportBuild(d, job)
        b.run()
        return b.result

    def test_a_report_is_built_in_the_sandbox_and_published_once(self):
        self._renderer()
        st = self._doubles()
        cfg, rec, _ = self._inputs("pb1")
        rid = "20261224-000000-reporter-00a1"
        d, job = self._reporter(cfg, rec, rid, self._src())
        status, msg = self._publish(d, job)
        self.assertEqual(status, "done", msg)
        self.assertIn(f"/canvas/pb1/{rid}/en/index.html", msg)
        pub = config.REPORTS / "pb1" / rid
        self.assertEqual(sorted(str(p.relative_to(pub)) for p in pub.rglob("*") if p.is_file()),
                         ["en/index.html", "en/review.json", "meta.json", "uk/index.html", "uk/review.json"])
        meta = json.loads((pub / "meta.json").read_text())
        self.assertEqual({k: meta[k] for k in ("branch", "base", "head")}, {k: rec[k] for k in ("branch", "base", "head")})
        self.assertEqual(meta["renderer"]["tag"], "v0.0.1-test.1")
        self.assertIn(report.NET_DENY, meta["net"])
        self.assertEqual(meta["sha256"], {n: hashlib.sha256((pub / n).read_bytes()).hexdigest() for n in meta["sha256"]})
        self.assertEqual(json.loads((pub / "uk" / "review.json").read_text())["title"], "Виправлення суми")
        calls, renderer = self._calls(st), os.path.realpath(config.VENDOR / "v0.0.1-test.1" / report.RENDERER)
        self.assertEqual([c["argv"][5:] if c["argv"][4] == "-e" else c["argv"][4:] for c in calls],
                         [[report.PROBE, renderer, calls[0]["cwd"]],
                          [renderer, ".", "--check", "--lang", "en"], [renderer, ".", "--check", "--lang", "uk"],
                          [renderer, ".", "--lang", "en", "--out", "out/en"], [renderer, ".", "--lang", "uk", "--out", "out/uk"]])
        for c, lang in zip(calls, ["en", "en", "uk", "en", "uk"], strict=True):
            cwd = c["cwd"]
            self.assertEqual(Path(cwd).name, lang)
            self.assertEqual(c["argv"][:4], ["--permission", f"--allow-fs-read={renderer}", f"--allow-fs-read={cwd}",
                                             f"--allow-fs-write={cwd}"])
            for k in ("__CF_USER_TEXT_ENCODING", "LC_CTYPE"):  # added inside the Python double (macOS, PEP 538)
                c["env"].pop(k, None)
            self.assertEqual(c["env"], {"PATH": "/usr/bin:/bin", "HOME": cwd, "TMPDIR": cwd, "LANG": "C"})
        self.assertEqual(self._calls(st, "sbx.jsonl"), [["-p", report.NET_DENY]] * 5)
        self.assertEqual(list((config.REPORTS / ".staging").iterdir()), [])
        self.assertEqual(self._publish(d, job), ("done", f"already published: {report.report_url('pb1', rid)}"))
        self.assertEqual(len(self._calls(st)), 5)

    def test_a_failed_build_publishes_nothing_and_keeps_the_earlier_version(self):
        self._renderer()
        st = self._doubles()
        cfg, rec, _ = self._inputs("pb2")
        first = config.REPORTS / "pb2" / "20261224-000000-reporter-00b1"
        self.assertEqual(self._publish(*self._reporter(cfg, rec, first.name, self._src()))[0], "done")
        before = {p: p.read_bytes() for p in first.rglob("*") if p.is_file()}
        for i, (flag, want, calls) in enumerate([("check-fail", "renderer check (en) failed", 2),
                                                 ("probe-bad", "sandbox probe (no build without", 1),
                                                 ("old-node", "node lacks the stable --permission flag", 1),
                                                 ("leak", "a built page contains a local path", 5),
                                                 ("leak-url", "a built page contains a local path", 5),
                                                 ("flood", "[killed: timeout, output over 64 KiB", 2)]):
            with self.subTest(flag=flag):
                (st / flag).write_text("x")
                (st / "calls.jsonl").unlink()
                rid = f"20261224-00000{i}-reporter-00c{i}"
                status, msg = self._publish(*self._reporter(cfg, rec, rid, self._src()))
                (st / flag).unlink()
                self.assertEqual(status, "blocked")
                self.assertIn(want, msg)
                self.assertEqual(len(self._calls(st)), calls)  # a failed probe: no renderer process at all
                self.assertFalse((config.REPORTS / "pb2" / rid).exists())
                self.assertNotIn(str(config.HOME), msg)
                self.assertEqual({p: p.read_bytes() for p in first.rglob("*") if p.is_file()}, before)
                self.assertEqual(list((config.REPORTS / ".staging").iterdir()), [])
                if not flag.startswith("leak"):
                    log = config.REPORTS / "pb2" / "diagnostics" / f"{rid}.log"
                    self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
                    self.assertLess(log.stat().st_size, 70 << 10)
                    self.assertNotIn(str(config.HOME), log.read_text())
        (st / "check-fail").write_text("x")  # the renderer's own paths are scrubbed too
        msg = self._publish(*self._reporter(cfg, rec, "20261224-000009-reporter-00c9", self._src()))[1]
        self.assertIn("block C1 is broken in <stage>/en", msg)
        (st / "check-fail").unlink()
        with patch.object(report, "RUN_SECS", 1):
            (st / "sleep").write_text("30")
            status, msg = self._publish(*self._reporter(cfg, rec, "20261224-000010-reporter-00d0", self._src()))
            self.assertEqual(status, "blocked")
            self.assertIn("[killed", msg)

    def test_nothing_runs_without_a_matching_record_good_input_or_the_sandbox(self):
        self._renderer()
        st = self._doubles()
        cfg, rec, _ = self._inputs("pb3")
        cases = [("no record", "no provenance record"), ("other branch", "no provenance record"),
                 ("not a reporter", "no provenance record"), ("bad head", "no provenance record"),
                 ("bad input", "canvas-report refused: blocks[0].kind"), ("two blocks", "exactly one"),
                 ("no block", "exactly one"), ("not json", "canvas-report refused"), ("no node", "node is not"),
                 ("bad revs", "not an ancestor"), ("bad near", "canvas-report refused: arrange.near.C1: E9 is not in")]
        for i, (case, want) in enumerate(cases):
            with self.subTest(case=case):
                rid = f"20261224-0000{i:02}-reporter-00e{i:x}"
                block = {"bad input": {"blocks": [{"id": "E1", "kind": "html"}]}, "two blocks": "```json canvas-report\n"
                         "{}\n```\n```json canvas-report\n{}\n```", "no block": "no report",
                         "not json": "```json canvas-report\n{nope\n```",
                         "bad near": self._src(arrange={"columns": [["E1"]], "near": {"C1": "E9"}})}.get(case, self._src())
                r = {**rec, "head": "nope"} if case == "bad head" else \
                    {**rec, "base": rec["head"], "head": rec["base"]} if case == "bad revs" else rec
                d, job = self._reporter(cfg, r, rid, block)
                if case == "no record":
                    (config.REPORTS / "pb3" / "requests" / f"{rid}.json").unlink()
                job = {**job, "branch": "feat/x"} if case == "other branch" else \
                    {**job, "role": "explorer"} if case == "not a reporter" else job
                with patch.object(report, "node_path", lambda: None) if case == "no node" else contextlib.nullcontext():
                    status, msg = self._publish(d, job)
                self.assertEqual(status, "blocked")
                self.assertIn(want, msg)
                self.assertEqual(self._calls(st), [])
        with patch.object(report, "SANDBOX_EXEC", str(self.d / "missing-sandbox-exec")):
            status, msg = self._publish(*self._reporter(cfg, rec, "20261224-000100-reporter-00f1", self._src()))
        self.assertEqual(status, "blocked")
        self.assertIn("sandbox probe", msg)
        self.assertIn("cannot run", msg)

    def test_agent_report_needs_a_renderer_and_routing_and_takes_an_orchestrator_id(self):
        cfg, rec, _ = self._inputs("ar1")
        orch, imp = "20261224-000000-orchestrator-00b7", "20261224-000100-implementer-00b7"
        common = {"project": "ar1", "harness": "codex", "model": "m", "started": "2026-12-24T00:00:00"}
        self._job_dir("ar1", orch, {"id": orch, "role": "orchestrator", **common}, "done")
        self._job_dir("ar1", imp, {"id": imp, "role": "implementer", "parent": orch, "branch": "feat/sum", **common}, "done")
        rv = "20261224-000200-reviewer-00b7"
        self._job_dir("ar1", rv, {"id": rv, "role": "reviewer", "parent": orch, "branch": "feat/other", **common}, "done")
        a = argparse.Namespace(target=orch)
        self._pin()
        with self.assertRaises(SystemExit) as cm:
            cli.cmd_report(a)
        self.assertIn("renderer not installed", str(cm.exception))
        self._renderer()
        shared = (Path(__file__).resolve().parents[1] / "config" / "routing.json").read_text()
        local = json.loads(shared)
        del local["roles"]["reporter"]
        config.ROUTING_LOCAL_FILE.write_text(json.dumps(local))  # a machine's routing.local.json without the role
        self.addCleanup(config.ROUTING_LOCAL_FILE.unlink, missing_ok=True)
        with self.assertRaises(SystemExit) as cm:
            cli.cmd_report(a)
        self.assertIn("no candidates for reporter.main", str(cm.exception))
        config.ROUTING_LOCAL_FILE.write_text(shared)
        (config.JOBS / "ar1" / rv / "result.md").write_text("Summary: x\n- [F1] major elsewhere\nSTATUS: done\n")
        (config.JOBS / "ar1" / imp / "result.md").write_text("Summary: x\n- [C1] major wrong sign\n" + "z" * 20000 +
                                                             "\nSTATUS: done\n")  # long: fitted before it is written
        (config.JOBS / "ar1" / orch / "outcomes.jsonl").write_text(json.dumps(  # a lone surrogate in a ledger field
            {"ref": f"{imp}#C1", "outcome": "duplicate", "same_as": "\ud800"}) + "\n")
        for name, value, why in (("check_revs", "base is not an ancestor of head", "base is not an ancestor"),
                                 ("changed_files", None, "cannot list the changed files")):  # checked before any file
            with self.subTest(gate=name), patch.object(cli, name, lambda *x, v=value: v), \
                    self.assertRaisesRegex(SystemExit, f"cannot report: {why}"):
                cli.cmd_report(a)
            self.assertEqual((list((config.REPORTS / "ar1" / "requests").glob("*.json")),
                              sorted(p.name for p in (config.JOBS / "ar1").iterdir())), ([], sorted([orch, imp, rv])))
        with patch.object(cli, "INLINE_MAX", 512), self.assertRaisesRegex(  # facts that no prompt could carry
                SystemExit, "cannot report: the changed files and findings do not fit 0 KiB of a reporter's prompt"):
            cli.cmd_report(a)
        self.assertEqual((list((config.REPORTS / "ar1" / "requests").glob("*.json")),
                          sorted(p.name for p in (config.JOBS / "ar1").iterdir())), ([], sorted([orch, imp, rv])))
        with patch.object(cli, "INLINE_MAX", 16 << 10), contextlib.redirect_stdout(io.StringIO()) as out:
            cli.cmd_report(a)  # facts.json on disk is the fitted form: within half of that, for the gate's bounded read
        rid = out.getvalue().strip()
        req = json.loads((config.REPORTS / "ar1" / "requests" / f"{rid}.json").read_text())
        self.assertEqual(req, {**rec, "created": req["created"], "format": report.REPORT_FORMAT, "pair": req["pair"]})
        kids = [jobs.load_job(config.JOBS / "ar1" / i) for i in req["pair"]]  # the stages, queued with the reporter
        self.assertEqual([(k["role"], k["route"]["slot"], k["report_step"], k["parent"], k["branch"], k["harness"])
                          for k in kids], [(r, s, step, rid, "feat/sum", "auto") for step, r, s in pair.STEPS])
        self.assertEqual([(config.JOBS / "ar1" / i / "status").read_text() for i in req["pair"]], ["queued"] * 5)
        self.assertEqual([k["inputs"] for k in kids], [[]] * 5)  # their input.json reaches them in the prompt
        raw = report._read_regular(config.JOBS / "ar1" / rid / "facts.json", 4 << 20, config.HOME, single=True)
        self.assertLessEqual(len(raw), 8 << 10)
        facts = json.loads(raw.decode("utf-8"))
        self.assertEqual((facts["branch"], facts["head"], facts["format"]), ("feat/sum", rec["head"], 3))  # branch jobs
        self.assertEqual(facts["files"], [{"path": "calc.py", "added": 1, "removed": 1, "test": False}])
        self.assertEqual([(f["id"], f["text"], f["same_as"], f["locations"]) for f in facts["findings"]],
                         [(f"{imp}#C1", "wrong sign", "\ud800", [])])  # whole: the excerpts are cut first
        text = facts["results"][0]["text"]  # their text, not their path, cut to a head and a tail
        self.assertEqual(([{k: r[k] for k in ("job", "role")} for r in facts["results"]], text[:34], text[-14:]),
                         ([{"job": imp, "role": "implementer"}], "Summary: x\n- [C1] major wrong sign", "\nSTATUS: done\n"))
        self.assertRegex(text, r"\n\[… \d+ bytes cut …\]\n")
        self.assertEqual((jobs.load_job(config.JOBS / "ar1" / rid)["model"], jobs.load_job(config.JOBS / "ar1" / rid)[
            "inputs"]), ("reporter.main", []))
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.chdir(cfg["repo"]):
            cli.cmd_report(argparse.Namespace(target="feat/sum"))  # the same head, still queued: the same job
        self.assertEqual(out.getvalue().strip(), rid)
        root = jobs.load_job(config.JOBS / "ar1" / orch)
        jobs.save_job(config.JOBS / "ar1" / orch, {**root, "branch": "feat/sum"})
        child = jobs.load_job(config.JOBS / "ar1" / imp)
        jobs.save_job(config.JOBS / "ar1" / imp, {**child, "branch": "feat/other"})
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.cmd_report(a)  # the orchestrator's recorded branch takes precedence
        self.assertEqual(out.getvalue().strip(), rid)

    def test_stages_of_a_request_stopped_before_its_reporter_was_queued_never_run(self):
        """`agent report` queues the stages before their reporter, under the request lock: a stage whose reporter has
        no status waits while the lock is held and is skipped once it is free; a retry's stages run instead."""
        self._inputs("iq1")
        orch, imp = "20261224-000000-orchestrator-00c8", "20261224-000100-implementer-00c8"
        common = {"project": "iq1", "harness": "codex", "model": "m", "started": "2026-12-24T00:00:00"}
        self._job_dir("iq1", orch, {"id": orch, "role": "orchestrator", **common}, "done")
        self._job_dir("iq1", imp, {"id": imp, "role": "implementer", "parent": orch, "branch": "feat/sum", **common},
                      "done")
        self._pin()
        self._renderer()
        config.ROUTING_LOCAL_FILE.write_text((Path(__file__).resolve().parents[1] / "config" / "routing.json").read_text())
        self.addCleanup(config.ROUTING_LOCAL_FILE.unlink, missing_ok=True)
        self.addCleanup(lambda: [(d / "status").write_text("cancelled") for d in (config.JOBS / "iq1").iterdir()
                                 if jobs.read(d / "status") == "queued"])  # never left for schedule()
        real = cli.write_atomic

        def stop(f, text):  # stopped after the stages were queued, before the reporter
            if f.name == "status" and "-reporter-" in f.parent.name:
                raise RuntimeError("stopped")
            real(f, text)

        with patch.object(cli, "write_atomic", stop), self.assertRaisesRegex(RuntimeError, "stopped"):
            cli.cmd_report(argparse.Namespace(target=orch))
        (old,) = [f.stem for f in (config.REPORTS / "iq1" / "requests").glob("*.json")]
        kids = [config.JOBS / "iq1" / i for i in report.report_record("iq1", old)["pair"]]
        self.assertEqual([jobs.read(d / "status") for d in kids] + [jobs.read(config.JOBS / "iq1" / old / "status", None)],
                         ["queued"] * 5 + [None])
        gate = lambda d: pair.report_gate(d, jobs.load_job(d))
        with cli.request_lock("iq1"):  # `agent report` still queueing: the stage waits
            self.assertEqual([gate(d) for d in kids], ["wait"] * 5)
        self.assertEqual(gate(kids[0]), ("skip", "its report request stopped before it was queued; run `agent report` "
                                                 "again"))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.cmd_report(argparse.Namespace(target=orch))  # the retry: a request of its own
        new = out.getvalue().strip()
        self.assertNotEqual(new, old)
        self.assertEqual(gate(config.JOBS / "iq1" / report.report_record("iq1", new)["pair"][0]), "go")
        started = []
        with patch.object(server, "start_job", lambda d, job, cfg, given=None: started.append(d.name)):
            server.schedule([], [None])
        self.assertEqual(([d.name for d in kids if d.name in started], [jobs.read(d / "status") for d in kids]),
                         ([], ["cancelled"] * 5))  # no token spent on the stopped request
        self.assertIn("stopped before it was queued", (kids[0] / "result.md").read_text())

    def test_task_paths_stay_in_the_projects_tasks_folder(self):
        tasks, other = config.LOGS / "tp1" / "tasks", config.LOGS / "tp2" / "tasks"
        for t in (tasks, other):  # a folder and links named *.md would trouble the other suites' task lists
            self.addCleanup(shutil.rmtree, t.parent, ignore_errors=True)
        for t in (tasks, other, self.d / "logs" / "tp1" / "tasks", tasks / "sub.md"):
            t.mkdir(parents=True)
        for f in (tasks / "a.md", other / "b.md", self.d / "logs" / "tp1" / "tasks" / "a.md", tasks / "real.txt",
                  tasks / "odd.md\n"):
            f.write_text("# t\n")
        (tasks / "link.md").symlink_to(tasks / "a.md")
        (tasks / "out.md").symlink_to(other / "b.md")
        alias = self.d / "logs" / "tp1" / "tasks" / "a.md"
        canon = str(tasks / "a.md")
        with patch.dict(os.environ, {"HOME": str(config.HOME.parent)}):
            for p, want in [("tasks/a.md", canon), (canon, canon), (os.path.realpath(canon), canon),
                            ("~/hub/logs/tp1/tasks/a.md", canon), ("tasks/missing.md", None),
                            (str(other / "b.md"), None), ("tasks/b.md", None),  # another project's task
                            (str(alias), None),  # the same suffix elsewhere
                            (f"{tasks}/../tasks/a.md", None), ("tasks/../tasks/a.md", None), ("tasks/x/a.md", None),
                            ("tasks/link.md", None), (str(tasks / "out.md"), None), ("tasks/sub.md", None),
                            ("tasks/real.txt", None), ("a.md", None), ("logs/tp1/tasks/a.md", None), (None, None),
                            ("~nobody-here/a.md", None), (f"{tasks}/a\x00.md", None), ("tasks/a\x00.md", None),
                            ("tasks/odd.md\n", None)]:
                with self.subTest(p=p):
                    self.assertEqual(jobs.project_task_file("tp1", p), want)
        alias.unlink()
        alias.symlink_to(canon)
        self.assertIsNone(jobs.project_task_file("tp1", str(alias)))
        self.assertEqual(jobs.task_refs("Brief: `tasks/a.md`. Also (/x/tasks/b.md), '~/t/c.md', \"tasks/d.md\"! "
                                        "[tasks/e.md]; tasks/f.md/notes.txt tasks/g.mdx mytasks/h.md see tasks/i.md:"),
                         ["tasks/a.md", "/x/tasks/b.md", "~/t/c.md", "tasks/d.md", "tasks/e.md", "tasks/i.md"])
        self.assertEqual(jobs.task_refs(None), [])

    def test_a_redirected_project_or_tasks_folder_holds_no_task_files(self):
        """A link below the logs root (the project's folder, or its tasks folder) leading to another project's tasks:
        no form names a task file, so neither inference nor a reporter's inputs or facts follow it; a linked hub
        does."""
        cfg, rec, _ = self._inputs("rd1")
        other, proj = config.LOGS / "rd9" / "tasks", config.LOGS / "rd2"
        other.mkdir(parents=True)
        (other / "x.md").write_text("# other project's brief\n")
        (config.LOGS / "rd1").mkdir(parents=True, exist_ok=True)
        (config.LOGS / "rd1" / "tasks").symlink_to(other, target_is_directory=True)
        proj.symlink_to(other.parent, target_is_directory=True)  # the project's folder itself
        for f in (lambda: shutil.rmtree(config.LOGS / "rd1"), proj.unlink, lambda: shutil.rmtree(other.parent)):
            self.addCleanup(f)
        for p in ("rd1", "rd2"):
            for form in ("tasks/x.md", str(config.LOGS / p / "tasks" / "x.md"), str(other / "x.md")):
                with self.subTest(project=p, form=form):
                    self.assertIsNone(jobs.project_task_file(p, form))
        self.assertEqual(jobs.project_task_file("rd9", "tasks/x.md"), str(other / "x.md"))  # its own project: valid
        alias = self.d / "linked-hub"
        alias.symlink_to(config.HOME, target_is_directory=True)
        linked = str(alias / "logs" / "rd9" / "tasks" / "x.md")
        with patch.object(jobs, "LOGS", alias / "logs"):  # a hub reached through a link keeps its task files
            for form in ("tasks/x.md", linked, str(other / "x.md")):
                with self.subTest(alias=form):
                    self.assertEqual(jobs.project_task_file("rd9", form), linked)
            self.assertIsNone(jobs.project_task_file("rd1", "tasks/x.md"))
        orch = "20261224-000000-orchestrator-0d01"
        self._job_dir("rd1", orch, {"id": orch, "project": "rd1", "role": "orchestrator", "branch": "feat/sum",
                                    "harness": "codex", "model": "m", "started": "2026-12-24T00:00:00",
                                    "inputs": ["tasks/x.md", str(config.LOGS / "rd1" / "tasks" / "x.md")]}, "done")
        self.assertEqual(report.report_tasks("rd1", report.branch_jobs("rd1", rec)), [])
        self._renderer()
        config.ROUTING_LOCAL_FILE.write_text((Path(__file__).resolve().parents[1] / "config" / "routing.json").read_text())
        self.addCleanup(config.ROUTING_LOCAL_FILE.unlink, missing_ok=True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.cmd_report(argparse.Namespace(target=orch))
        d = config.JOBS / "rd1" / out.getvalue().strip()
        self.assertEqual(jobs.load_job(d)["inputs"], [])
        self.assertEqual(json.loads((d / "facts.json").read_text())["tasks"], [])

    def test_orchestrators_and_reporters_belong_to_checked_task_files_only(self):
        """A missing, folder or symlink entry of the tasks folder before valid task files is no membership of an
        orchestrator or reporter (/api/jobs, agent usage, the task's pipeline and size budget); valid order kept."""
        tasks = config.LOGS / "vm1" / "tasks"
        tasks.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, tasks.parent)
        (tasks / "b.md").write_text("# B\nSize: about 120 lines\n")
        (tasks / "a.md").write_text("# A\nSize: about 900 lines\n")
        (tasks / "dir.md").mkdir()
        (tasks / "link.md").symlink_to(tasks / "a.md")
        bad = [str(tasks / n) for n in ("missing.md", "dir.md", "link.md")]
        o, rp, imp = ("20261224-000000-orchestrator-0e01", "20261224-000300-reporter-0e01",
                      "20261224-000100-implementer-0e01")
        common = {"project": "vm1", "harness": "codex", "model": "m", "created": "2026-12-24T00:00:00"}
        for i, job in [(o, {"role": "orchestrator", "pipeline": ["implement"], "inputs": [*bad, str(tasks / "b.md"),
                                                                                         str(tasks / "a.md")]}),
                       (rp, {"role": "reporter", "inputs": [str(self.d / "facts.json"), *bad, str(tasks / "a.md")]}),
                       (imp, {"role": "implementer", "parent": o, "inputs": bad})]:  # other roles: by folder, as before
            self._job_dir("vm1", i, {"id": i, **common, **job}, "done")
        view = {j["id"]: (j["task_file"], j["task_files"]) for j in web.all_jobs() if j["project"] == "vm1"}
        self.assertEqual(view, {o: ("b.md", ["b.md", "a.md"]), rp: ("a.md", ["a.md"]),
                                imp: ("missing.md", ["missing.md", "dir.md", "link.md"])})
        member = lambda t: sorted(x.name for x, _ in usage.task_jobs("vm1", task=t))
        self.assertEqual((member("b.md"), member("a.md")), ([o, imp], [o, imp, rp]))
        self.assertEqual(member("missing.md"), [imp])  # the implementer's own legacy entry, not its orchestrator's
        self.assertEqual([web.task_pipeline("vm1", t, "")["pipeline"] for t in ("b.md", "missing.md")],
                         [["implement"], None])
        self.assertEqual(server.task_size_budget("vm1", o), 120)

    def test_persisted_bare_task_inputs_count_like_canonical_ones(self):
        """`tasks/<name>` kept in job.json (a hand edit survives turns) is the same membership as the canonical path:
        /api/jobs, agent usage, the task's pipeline and size budget. A task scan checks only inputs of its file name."""
        tasks = config.LOGS / "vm2" / "tasks"
        tasks.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, tasks.parent)
        (tasks / "b.md").write_text("# B\nSize: about 80 lines\n")
        (tasks / "a.md").write_text("# A\n")
        o, rp, ex = ("20261224-000000-orchestrator-0f01", "20261224-000300-reporter-0f01",
                     "20261224-000100-explorer-0f01")
        common = {"project": "vm2", "harness": "codex", "model": "m", "created": "2026-12-24T00:00:00"}
        for i, job in [(o, {"role": "orchestrator", "track": "light", "inputs": ["tasks/missing.md", "tasks/b.md",
                                                                               str(tasks / "a.md")]}),
                       (rp, {"role": "reporter", "inputs": [str(self.d / "facts.json"), "tasks/a.md"]}),
                       (ex, {"role": "explorer", "inputs": ["tasks/missing.md", "tasks/a.md", "tasks/x/a.md"]})]:
            self._job_dir("vm2", i, {"id": i, **common, **job}, "done")
        view = {j["id"]: (j["task_file"], j["task_files"]) for j in web.all_jobs() if j["project"] == "vm2"}
        self.assertEqual(view, {o: ("b.md", ["b.md", "a.md"]), rp: ("a.md", ["a.md"]), ex: ("a.md", ["a.md"])})
        with patch.object(jobs, "project_task_file", wraps=jobs.project_task_file) as check:
            groups = {t: sorted(x.name for x, _ in ps) for t, ps in usage.task_groups("vm2").items()}
        self.assertEqual(groups, {"a.md": [o, ex, rp], "b.md": [o]})
        self.assertEqual(check.call_count, 5)  # a.md: o, rp, ex twice (also tasks/x/a.md); b.md: o; nothing else
        self.assertEqual(usage.task_jobs("vm2"), [])
        self.assertEqual(web.task_pipeline("vm2", "b.md", "")["preset"], "light")
        self.assertEqual(server.task_size_budget("vm2", o), 80)

    def test_saves_keep_the_inputs_on_disk(self):
        d = self.d / "job"
        d.mkdir()
        jobs.save_job(d, {"id": "j", "inputs": ["/a.md"], "turn": 1})  # a new job: written as given
        stale = jobs.load_job(d)
        (d / "job.json").write_text(json.dumps({**stale, "inputs": ["/a.md", "/edited.md"]}))  # a hand edit
        for turn in (2, 3):  # the server's in-memory copy is stale, save after save
            stale["turn"] = turn
            jobs.save_job(d, stale)
            self.assertEqual(jobs.load_job(d), {"id": "j", "inputs": ["/a.md", "/edited.md"], "turn": turn})
        (d / "job.json").write_text(json.dumps({**stale, "inputs": "not a list"}))
        jobs.save_job(d, {**stale, "inputs": ["/a.md"]})  # unusable inputs on disk: the caller's are written
        self.assertEqual(jobs.load_job(d)["inputs"], ["/a.md"])

    def test_reporters_get_the_task_files_of_the_branch_orchestrators(self):
        cfg, rec, _ = self._inputs("rt1")
        tasks = config.LOGS / "rt1" / "tasks"
        tasks.mkdir(parents=True)
        for n in ("a.md", "b.md", "c.md", "d.md"):
            (tasks / n).write_text("# t\n")
        (config.LOGS / "rt9" / "tasks").mkdir(parents=True)
        (config.LOGS / "rt9" / "tasks" / "x.md").write_text("# t\n")
        o1, o2, o3, imp, rv = ("20261224-000000-orchestrator-0a01", "20261224-000001-orchestrator-0a02",
                               "20261224-000002-orchestrator-0a03", "20261224-000100-implementer-0a01",
                               "20261224-000200-reviewer-0a01")
        common = {"project": "rt1", "harness": "codex", "model": "m", "started": "2026-12-24T00:00:00"}
        t = lambda n: str(tasks / n)
        self._job_dir("rt1", o1, {"id": o1, "role": "orchestrator", "branch": "feat/other", "inputs": [
            t("b.md"), str(self.d / "brief.md"), t("missing.md"), t("a.md"), t("b.md")], **common}, "done")
        self._job_dir("rt1", o2, {"id": o2, "role": "orchestrator", "branch": "feat/other", "inputs": [t("c.md")],
                                  **common}, "done")  # neither on the branch nor a parent of a branch job
        self._job_dir("rt1", o3, {"id": o3, "role": "orchestrator", "branch": "feat/sum", "inputs": [
            "tasks/d.md", str(config.LOGS / "rt9" / "tasks" / "x.md")], **common}, "done")
        self._job_dir("rt1", imp, {"id": imp, "role": "implementer", "parent": o1, "branch": "feat/sum", **common}, "done")
        self._job_dir("rt1", rv, {"id": rv, "role": "reviewer", "parent": "20261224-000000-orchestrator-ffff",
                                  "branch": "feat/sum", **common}, "done")  # a forged parent: no such job here
        pairs = report.branch_jobs("rt1", rec)
        self.assertEqual(report.report_tasks("rt1", pairs), [t("b.md"), t("a.md"), t("d.md")])
        self.assertEqual(report.report_tasks("rt1", pairs, o1), [t("b.md"), t("a.md")])
        self.assertEqual(report.report_tasks("rt1", pairs, imp), [])  # not an orchestrator
        self._renderer()
        config.ROUTING_LOCAL_FILE.write_text((Path(__file__).resolve().parents[1] / "config" / "routing.json").read_text())
        self.addCleanup(config.ROUTING_LOCAL_FILE.unlink, missing_ok=True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.cmd_report(argparse.Namespace(target=o3))
        d = config.JOBS / "rt1" / out.getvalue().strip()
        job = jobs.load_job(d)
        self.assertEqual((job["inputs"], job["parent"]), ([t("d.md")], None))  # the task link, no facts.json path
        self.assertEqual((jobs.job_summary(d, job)["task_file"], jobs.job_summary(d, job)["task_files"]), ("d.md", ["d.md"]))
        self.assertTrue(job["task"].startswith("Canvas report of feat/sum at "))
        self.assertEqual(json.loads((d / "facts.json").read_text())["tasks"], [{"name": "d.md", "text": "# t\n"}])

    def test_concurrent_agent_reports_queue_one_job_and_rejected_or_incomplete_requests_retry(self):
        """Every `agent report` of a project holds the request lock from the duplicate check to `queued`: two processes
        started while it is held both wait, then print the same job. A rejected reporter and a request that stopped
        before `queued` are requested anew; without the lock nothing is queued."""
        cfg, *_ = self._inputs("ar2")
        self._renderer()
        config.ROUTING_LOCAL_FILE.write_text((Path(__file__).resolve().parents[1] / "config" / "routing.json").read_text())
        self.addCleanup(config.ROUTING_LOCAL_FILE.unlink, missing_ok=True)
        reqs = config.REPORTS / "ar2" / "requests"
        reqs.mkdir(parents=True)
        probe = """\
import fcntl
import runpy
import sys

flock = fcntl.flock

def report_contention(fd, operation):
    try:
        flock(fd, operation | fcntl.LOCK_NB)
    except BlockingIOError:
        print("waits", flush=True)
        flock(fd, operation)

fcntl.flock = report_contention
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        agent, procs = Path(__file__).resolve().parents[1] / "bin" / "agent", []
        env = {k: v for k, v in os.environ.items() if k != "AGENT_JOB_ID"}
        try:
            with open(reqs / ".lock", "a") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                for _ in range(2):
                    procs.append(subprocess.Popen([sys.executable, "-c", probe, str(agent), "report", "feat/sum"],
                                                  cwd=cfg["repo"], env=env, stdout=subprocess.PIPE,
                                                  stderr=subprocess.PIPE, text=True))
                for p in procs:  # both reached the lock before their duplicate check
                    self.assertTrue(select.select([p.stdout], [], [], 15)[0], "agent report did not wait for the lock")
                    self.assertEqual(p.stdout.readline().strip(), "waits")
                self.assertEqual(list(reqs.glob("*.json")), [])
            outs = [p.communicate(timeout=30) for p in procs]
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                p.communicate()
        self.assertEqual([p.returncode for p in procs], [0, 0], outs)
        rid = outs[0][0].strip()
        self.assertEqual((outs[1][0].strip(), [f.stem for f in reqs.glob("*.json")]), (rid, [rid]))

        def again():
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.chdir(cfg["repo"]):
                cli.cmd_report(argparse.Namespace(target="feat/sum"))
            return out.getvalue().strip()

        (config.JOBS / "ar2" / rid / "status").write_text("rejected")
        rejected, retried = rid, again()
        self.assertNotIn(retried, ("", rejected))
        (config.JOBS / "ar2" / retried / "status").unlink()  # stopped after its record, before `queued`
        incomplete, rid = retried, again()
        self.assertNotIn(rid, ("", rejected, incomplete))
        self.assertEqual((again(), len(list(reqs.glob("*.json")))), (rid, 3))
        status = config.JOBS / "ar2" / rid / "status"
        status.write_text("")  # the server can truncate an existing status file while updating it
        self.assertEqual((again(), len(list(reqs.glob("*.json")))), (rid, 3))
        status.write_text("timeout")  # timed out with a saved session: `agent report` queues a replacement
        jobs.save_job(status.parent, {**jobs.load_job(status.parent), "session": "s"})
        new, reply = again(), argparse.Namespace(id=rid, message="again", inputs=[])
        with self.assertRaisesRegex(SystemExit, f"{new} holds this head"):
            cli.cmd_reply(reply)  # the superseded request is not resumed: one version per head
        (config.JOBS / "ar2" / new / "status").write_text("failed")
        with contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_reply(reply)  # the replacement failed: the original may build again
        self.assertEqual(status.read_text(), "queued")
        status.write_text("failed")
        (reqs / ".lock").unlink()
        (reqs / ".lock").mkdir()  # the lock cannot be opened
        with self.assertRaises(SystemExit) as cm:
            again()
        self.assertIn("the request lock failed", str(cm.exception))
        self.assertEqual(len(list(reqs.glob("*.json"))), 4)
        (reqs / ".lock").rmdir()
        outside = self.d / "outside-requests"
        outside.mkdir()
        saved = reqs.rename(reqs.with_name("saved-requests"))
        reqs.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(SystemExit, "reached through a symlink"):
            again()
        self.assertEqual(list(outside.iterdir()), [])
        reqs.unlink()
        saved.rename(reqs)
        (reqs / ".lock").symlink_to(outside / "lock")
        with self.assertRaisesRegex(SystemExit, "request lock failed"):
            again()
        self.assertEqual(list(outside.iterdir()), [])

    def test_a_head_gets_one_version_per_report_format(self):
        """A version published before formats (no format in its record: format 1) does not hold the head for format
        3: `agent report` queues one more, which then holds it for requests and replies like any; retries keep the
        per-format rule, requests of an older format are neither continued nor built, and both versions stay
        published and listed."""
        self._renderer()
        self._doubles()
        cfg, rec, _ = self._inputs("fm1")
        config.ROUTING_LOCAL_FILE.write_text((Path(__file__).resolve().parents[1] / "config" / "routing.json").read_text())
        self.addCleanup(config.ROUTING_LOCAL_FILE.unlink, missing_ok=True)
        old = "20261224-000000-reporter-0f01"
        self.assertEqual(self._publish(*self._reporter(cfg, rec, old, self._src()))[0], "done")
        req = config.REPORTS / "fm1" / "requests" / f"{old}.json"
        req.write_text(json.dumps({**rec, "created": "2026-12-24T00:00:00"}))  # published before formats: format 1
        self.assertEqual(report.report_record("fm1", old)["format"], 1)
        old_pub = config.REPORTS / "fm1" / old
        old_files = {p: p.read_bytes() for p in old_pub.rglob("*") if p.is_file()}

        def again():
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.chdir(cfg["repo"]):
                cli.cmd_report(argparse.Namespace(target="feat/sum"))
            return out.getvalue().strip()
        rid = again()
        self.assertTrue(report.RID.fullmatch(rid), rid)  # queued, not "already published"
        self.assertEqual((report.report_record("fm1", rid)["format"], cli.head_owner("fm1", "feat/sum", rec["head"]),
                          cli.head_owner("fm1", "feat/sum", rec["head"], fmt=1)), (3, rid, old))
        self.assertEqual(again(), rid)  # held by the format-3 request
        legacy_retry = "20261224-000001-reporter-0f01"
        legacy_dir, legacy_job = self._reporter(cfg, rec, legacy_retry, self._src())
        (config.REPORTS / "fm1" / "requests" / f"{legacy_retry}.json").write_text(json.dumps({**rec, "format": 2}))
        jobs.save_job(legacy_dir, {**legacy_job, "session": "legacy"})
        (legacy_dir / "status").write_text("failed")
        with self.assertRaisesRegex(SystemExit, "requested for report format 2; run `agent report` again"):
            cli.cmd_reply(argparse.Namespace(id=legacy_retry, message="again", inputs=[]))
        self.assertEqual(self._publish(legacy_dir, legacy_job), (
            "blocked", "requested for report format 2; run `agent report` again"))
        self.assertEqual(pair.report_gate(legacy_dir, legacy_job), (
            "skip", "requested for report format 2; run `agent report` again"))
        d = config.JOBS / "fm1" / rid
        facts = json.loads((d / "facts.json").read_text())
        self.assertEqual((facts["format"], facts["files"]),
                         (3, [{"path": "calc.py", "added": 1, "removed": 1, "test": False}]))
        jobs.save_job(d, {**jobs.load_job(d), "session": "s"})
        (d / "status").write_text("failed")
        rid2 = again()  # a failed request does not hold the head
        self.assertNotIn(rid2, ("", rid, old))
        with self.assertRaisesRegex(SystemExit, f"{rid2} holds this head"):
            cli.cmd_reply(argparse.Namespace(id=rid, message="again", inputs=[]))
        (config.JOBS / "fm1" / rid2 / "status").write_text("cancelled")
        with contextlib.redirect_stdout(io.StringIO()):  # the format-1 version does not hold format 2's head
            cli.cmd_reply(argparse.Namespace(id=rid, message="again", inputs=[]))
        (d / "result.md").write_text(f"Summary: r\n```json canvas-report\n{json.dumps(self._v3(self._src()))}\n```\n"
                                     "STATUS: done\n")
        self.assertEqual(self._publish(d, jobs.load_job(d))[0], "done")
        self.assertEqual(again(), f"already published for {rec['head'][:12]}: {report.report_url('fm1', rid)}")
        self.assertEqual([v["id"] for v in report.report_versions("fm1", "feat/sum")["versions"]], [rid, old])
        self.assertEqual({p: p.read_bytes() for p in old_pub.rglob("*") if p.is_file()}, old_files)
        ids = [f"20261224-000000-reviewer-000{k}" for k in range(5)]
        for bad in ({"format": "2"}, {"format": 0}, {"format": 4}, {"format": True}, {"format": 2.0}, {"format": None},
                    {"format": 3}, {"format": 3, "pair": ids[:4]}, {"format": 3, "pair": ids[:4] + ids[:1]},
                    {"format": 3, "pair": ids[:4] + ["../x"]}):  # format 3 needs five distinct stage ids
            with self.subTest(record=bad):
                req.write_text(json.dumps({**rec, **bad}))
                self.assertIsNone(report.report_record("fm1", old))
        req.write_text(json.dumps({**rec, "format": 3, "pair": ids}))
        self.assertEqual(report.report_record("fm1", old)["pair"], ids)
        req.write_text(json.dumps({**rec, "format": 2}))
        self.assertEqual(report.report_record("fm1", old)["format"], 2)

    def test_a_cancel_kills_the_build_and_publishes_nothing(self):
        self._renderer()
        st = self._doubles()
        cfg, rec, _ = self._inputs("pb4")
        (st / "sleep").write_text("30")
        b = report.ReportBuild(*self._reporter(cfg, rec, "20261224-000000-reporter-00a4", self._src()))
        b.start()
        for _ in range(100):
            if len(self._calls(st)) == 2:  # in the (sleeping) check
                break
            time.sleep(0.05)
        t0 = time.monotonic()
        b.cancel()
        b.join(10)
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(b.result, ("cancelled", "build cancelled"))
        self.assertFalse((config.REPORTS / "pb4" / "20261224-000000-reporter-00a4").exists())
        self.assertEqual(list((config.REPORTS / ".staging").iterdir()), [])

    def test_a_cancel_after_node_exits_still_prevents_publication(self):
        self._renderer()
        self._doubles()
        cfg, rec, _ = self._inputs("pbcancel")
        rid = "20261224-000001-reporter-00a4"
        d, job = self._reporter(cfg, rec, rid, self._src())
        leaks = report.page_leaks

        def cancel_after_build(text, forms):
            (d / "cancel").touch()
            return leaks(text, forms)

        with patch.object(report, "page_leaks", cancel_after_build):
            self.assertEqual(self._publish(d, job)[0], "cancelled")
        self.assertFalse((config.REPORTS / cfg["name"] / rid).exists())

    # ------------------------------------------------------------ the Canvas route and /api guard

    @staticmethod
    def _get(path, *headers):
        """(status, [(header, value)] as sent, body) of one GET through the UI handler on port 8765."""
        raw = (f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n" + "".join(h + "\r\n" for h in headers)
               + "Connection: close\r\n\r\n").encode()
        out = io.BytesIO()

        class Sock:
            def makefile(self, mode, *a, **kw):
                return io.BytesIO(raw) if "r" in mode else out

            def sendall(self, data):
                out.write(data)

        web.make_ui_handler(8765)(Sock(), ("127.0.0.1", 0), None)
        head, _, body = out.getvalue().partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").splitlines()
        return int(lines[0].split()[1]), [tuple(x.strip() for x in l.split(":", 1)) for l in lines[1:]], body

    def test_the_canvas_route_serves_only_published_pages_with_the_sandbox_headers(self):
        self._renderer()
        self._doubles()
        cfg, rec, _ = self._inputs("cv1")
        rid = "20261224-000000-reporter-00c1"
        self.assertEqual(self._publish(*self._reporter(cfg, rec, rid, self._src()))[0], "done")
        pub = config.REPORTS / "cv1" / rid
        csp = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; "
               "font-src data:; media-src data: blob:; connect-src 'none'; frame-src 'none'; worker-src 'none'; "
               "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'; sandbox allow-scripts")
        for lang in ("en", "uk"):
            code, headers, body = self._get(f"/canvas/cv1/{rid}/{lang}/index.html", "Origin: https://elsewhere.example")
            self.assertEqual((code, body), (200, (pub / lang / "index.html").read_bytes()))
            want = {"Content-Type": "text/html; charset=utf-8", "Content-Length": str(len(body)),
                    "Content-Security-Policy": csp, "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}
            self.assertEqual([(k, v) for k, v in headers if k in want], list(want.items()))  # each exactly once
        other = config.REPORTS / "cv1" / "20261224-000001-reporter-00c2"
        other.symlink_to(pub)  # a symlinked version with a matching record
        (config.REPORTS / "cv1" / "requests" / f"{other.name}.json").write_text(json.dumps(rec))
        forged = config.JOBS / "cv1" / "20261224-000002-reporter-00c3"
        shutil.copytree(pub, forged)
        for path in [f"/canvas/cv1/{rid}/de/index.html", f"/canvas/cv1/{rid}/en/model.json",
                     f"/canvas/cv1/{rid}/en/index.html/x", f"/canvas/cv1/{rid}/meta.json", f"/canvas/CV1/{rid}/en/index.html",
                     "/canvas/cv1/%2e%2e/en/index.html", f"/canvas/cv1/../{rid}/en/index.html", "/canvas/../etc/passwd",
                     f"/canvas/cv1/{other.name}/en/index.html", f"/canvas/cv1/{forged.name}/en/index.html",
                     f"/canvas/cv1/{forged.name}/../{rid}/en/index.html", "/canvas/cv1/requests/x/index.html"]:
            with self.subTest(path=path):
                self.assertEqual(self._get(path)[0], 404)
        reports = lambda q, *h: (lambda r: (r[0], json.loads(r[2]) if r[0] == 200 else None))(self._get(f"/api/reports?{q}", *h))
        self.assertEqual(reports("project=cv1&branch=feat/sum"), (200, {"renderer": True, "versions": [
            {"id": rid, "branch": "feat/sum", "head": rec["head"], "built": json.loads((pub / "meta.json").read_text())["built"]}]}))
        for q in ("project=cv1&branch=main", "project=../cv1&branch=feat/sum", "project=cv1&branch=-x", "project=cv1"):
            self.assertEqual(reports(q), (200, {"renderer": True, "versions": []}))
        request = config.REPORTS / "cv1" / "requests" / f"{rid}.json"
        request.write_text(json.dumps({**rec, "base": "0" * 40}))
        self.assertEqual(self._get(f"/canvas/cv1/{rid}/en/index.html")[0], 404)
        self.assertEqual(reports("project=cv1&branch=feat/sum")[1]["versions"], [])
        request.unlink()
        self.assertEqual(self._get(f"/canvas/cv1/{rid}/en/index.html")[0], 404)
        self.assertEqual(reports("project=cv1&branch=feat/sum")[1]["versions"], [])
        # every /api/ path refuses another origin or cross-site fetch metadata; no such headers (local clients) is fine
        for headers, code in [((), 200), (("Origin: http://127.0.0.1:8765", "Sec-Fetch-Site: same-origin"), 200),
                              (("Origin: http://localhost:8765",), 200), (("Sec-Fetch-Site: none",), 200),
                              (("Origin: http://evil.example",), 403), (("Origin: null",), 403),
                              (("Origin: http://127.0.0.1:9999",), 403), (("Sec-Fetch-Site: cross-site",), 403),
                              (("Sec-Fetch-Site: same-site",), 403)]:
            with self.subTest(headers=headers):
                self.assertEqual(reports("project=cv1&branch=feat/sum", *headers)[0], code)
        for path in ("/api/jobs", "/api/stream?project=cv1&id=x"):
            self.assertEqual(self._get(path, "Origin: http://evil.example")[0], 403, path)
        self.assertEqual(self._get("/", "Origin: http://evil.example", "Sec-Fetch-Site: cross-site")[0], 200)

    # ------------------------------------------------------------ the real node and renderer

    def _node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        return node

    def test_real_node_denies_reads_outside_and_processes_under_the_grants(self):
        node, box = self._node(), self.d / "box"
        box.mkdir()
        js = ("const r=[];for(const f of [()=>require('fs').readFileSync('/etc/hosts'),"
              "()=>require('child_process').spawnSync('/usr/bin/true')]){try{f();r.push('allowed')}"
              "catch(e){r.push(e.code)}}require('fs').writeFileSync('ok','1');console.log(r.join(' '))")
        out = subprocess.run([node, "--permission", f"--allow-fs-read={box}", f"--allow-fs-write={box}", "-e", js],
                             cwd=box, capture_output=True, text=True, timeout=60)
        self.assertEqual((out.returncode, out.stdout.strip()), (0, "ERR_ACCESS_DENIED ERR_ACCESS_DENIED"), out.stderr)
        self.assertEqual((box / "ok").read_text(), "1")
        self._renderer(b"process.exit(3)\n")  # the real probe under the real node: grants spelled right, no network
        cfg, rec, _ = self._inputs("pb5")
        for net, want in (("deny", "done"), ("allow", "network allowed")):
            with self.subTest(net=net):
                self._doubles(net, node)
                rid = f"20261224-00000{len(net)}-reporter-00a5"
                status, msg = self._publish(*self._reporter(cfg, rec, rid, self._src()))
                self.assertEqual(status, "blocked")
                if net == "deny":  # the probe passed; this renderer exits 3
                    self.assertIn("renderer check (en) failed; nothing published:\n== renderer check (en) (exit 3)", msg)
                else:
                    self.assertEqual(status, "blocked")
                    self.assertIn(want, msg)

    def test_the_real_renderer_publishes_a_pr_review_with_a_diagram_and_escapes_hostile_text(self):
        """A bilingual PR review as the skill lays it out — description, diagram, code, risks, tests, the finding card,
        the process last, and a review tour — with hostile text in every field and diagram label."""
        node = self._node()
        self._install_real()
        self._doubles("deny", node)
        repo, base, _, git = self._repo("checkout [pb6]")
        cfg = self._project("pb6", repo)
        x = "<x-hostile>"
        git("checkout", "-q", "main")  # a file the branch deletes, with hostile text
        (repo / "gone.txt").write_text(f"{x} [[C1|gone]] </pre>\n")
        git("add", "gone.txt"); git("commit", "-qm", "a file to delete")
        base = git("rev-parse", "HEAD")
        git("checkout", "-q", "feat/sum"); git("rebase", "-q", "main"); git("rm", "-q", "gone.txt")
        omitted_path = "[[C1|literal]].txt"
        (repo / omitted_path).write_text("omitted\n")
        git("add", "--", omitted_path)
        git("commit", "-qm", "add an omitted file")
        rec = {"branch": "feat/sum", "base": base, "head": git("rev-parse", "HEAD")}
        rv = "20261224-000000-reviewer-00a6"
        d = self._job_dir("pb6", rv, {"id": rv, "project": "pb6", "role": "reviewer", "branch": "feat/sum", "harness": "codex",
                                      "model": "m", "started": "2026-12-24T00:00:00"}, "done")
        (d / "result.md").write_text(f"Summary: x\n- [F1] major {x} `calc.py:2`\nSTATUS: done\n")
        both = {"en": f"{x} en.", "uk": f"{x} uk."}
        owner = {"en": "owner", "uk": "власник"}
        labels = {"cli": {"en": f"agent report {x}", "uk": "agent report (власник)"}, "facts": "facts.json",
                  "build": {"en": "build_docs [[C1|x]]", "uk": "перевірки сервера [[C1|x]]"},
                  "page": {"en": 'page data-ref="E1"', "uk": "сторінка в пісочниці"}}
        diagram = {"direction": "LR", "nodes": [{"id": k, "label": v, **({"group": owner} if k in ("cli", "facts") else {})}
                                                for k, v in labels.items()],
                   "edges": [{"from": "cli", "to": "facts", "label": x}, {"from": "facts", "to": "build"},
                             {"from": "build", "to": "page", "label": {"en": "renders", "uk": "будує"}},
                             {"from": "page", "to": "build", "label": "<foreignObject>"}]}
        title = lambda en, uk: {"en": f"{en} {x}", "uk": uk}
        rid = "20261224-000000-reporter-00a6"
        self._pair(cfg, rec, rid)  # P1, P2 in calc.py (P1's text tries a renderer link), P3 in README.md, S1–S3
        item = lambda k, i, sec, refs=(): {"id": k, "kind": "comment", "section": sec, "item": i, "text": both,
                                           "refs": list(refs)}
        src = {"title": x, "blocks": [
            {"id": "E1", "kind": "explain", "section": "description", "title": x, "meta": x, "text": both, "refs": ["C1"]},
            {"id": "E2", "kind": "explain", "section": "description", "title": title("How it fits", "Як це пов'язано"),
             "text": both, "diagram": diagram},
            {"id": "C1", "kind": "code", "section": "description", "path": "calc.py", "lines": [[1, 2]], "title": x,
             "note": x},
            {"id": "C2", "kind": "code", "section": "description", "path": "gone.txt", "lines": [[1, 1]]},
            {"id": "E3", "kind": "explain", "section": "problems", "title": title("Not verified", "Не перевірено"),
             "text": both, "refs": ["C1:2"]},
            {"id": "K1", "kind": "comment", "section": "problems", "finding": f"{rv}#F1", "label": x, "text": both,
             "refs": ["C1:2"]},
            item("K2", "P1", "problems", ["C1:2"]), item("K3", "P2", "problems", ["C1"]), item("K4", "P3", "problems"),
            item("K5", "S1", "suggestions"), item("K6", "S2", "suggestions"), item("K7", "S3", "suggestions"),
            {"id": "T1", "kind": "text", "section": "tests", "title": x, "content": x, "note": x},
            {"id": "E4", "kind": "explain", "section": "appendix", "title": title("Process", "Процес"), "text": both,
             "not_shown": [{"path": omitted_path, "why": f'{x} data-ref="E1" {repo}'}]}],
            "tours": [{"id": "review", "title": x, "steps": [{"title": x, "note": x, "caption": both, "focus": [b]}
                                                             for b in ("E1", "E2", "C1", "K2", "T1")]}],
            "arrange": {"columns": [["E1", "E2", "C1", "C2"], ["E3", "K1", "K2", "K3", "K4"], ["K5", "K6", "K7", "T1"],
                                    ["E4"]]}}
        status, msg = self._publish(*self._reporter(cfg, rec, rid, src))
        self.assertEqual(status, "done", msg)
        for lang in ("en", "uk"):
            doc = json.loads((config.REPORTS / "pb6" / rid / lang / "review.json").read_text())
            self.assertEqual([b["id"] for b in doc["blocks"]], ["Z1", "E1", "E2", "C1", "Z101", "C2", "Z2", "E3", "K1",
                                                               "K2", "K3", "K4", "Z3", "K5", "K6", "K7", "Z4", "T1",
                                                               "Z5", "E4"])
            self.assertEqual([s["focus"] for s in doc["tours"][0]["steps"]],
                             [["E1"], ["E2"], ["C1", "Z101"], ["K2"], ["T1"]])
            z1, c2 = self._b(doc, "Z101"), self._b(doc, "C2")  # calc.py's old line 2; the deleted file at base
            self.assertEqual((z1["title"], z1["html"]), ({"en": "Diff of calc.py", "uk": "Зміни в calc.py"}[lang],
                                                         "<pre>1 1   def add(a, b):\n2   -     return a - b\n"
                                                         "  2 +     return a + b</pre>"))
            self.assertEqual((c2["stamp"], c2["segments"]), (base[:12], [{"start": 1, "lines": [
                {"n": 1, "text": f"- {x} [[C1|gone]] </pre>", "added": False}]}]))
            svg = self._svg(self._b(doc, "E2")["html"])
            texts = [" ".join(s.text for s in e.iter("tspan")) or e.text for e in svg.iter("text")]  # a node's lines
            self.assertLessEqual({report._text(v, "", lang) for v in labels.values()} | {x, "<foreignObject>"},
                                 set(texts))
            k2 = self._b(doc, "K2")  # the stage's text is literal; the names come from the stage jobs' runs
            self.assertIn("sign &lt;b&gt;&#91;&#91;C1|x&#93;&#93;&lt;/b&gt;", k2["html"])
            self.assertNotIn("[[", k2["html"])
            self.assertEqual((doc["authors"][k2["author"]]["name"], k2["badge"]),
                             ("reviewer.main · codex/gpt-6.2-sol", "major · agreed"))
            appendix = self._b(doc, "E4")["html"]
            for raw in ("[[", 'data-ref="', x):
                self.assertNotIn(raw, appendix)
            item = ET.fromstring(f"<root>{appendix}</root>").find("ul/li")
            self.assertEqual(item.find("code").text, omitted_path)
            self.assertEqual(item.find("code").tail, f' {x} data-ref="E1" <repo>')
            page = (config.REPORTS / "pb6" / rid / lang / "index.html").read_text()
            self.assertNotIn("<x-hostile", page)
            self.assertTrue("\\u003cx-hostile" in page or "&lt;x-hostile" in page)
            self.assertRegex(page, r"(\\u003c|<)svg width=")
            self.assertIn("&#91;&#91;C1|literal&#93;&#93;.txt", page)
            self.assertFalse(report.page_leaks(page, report.path_forms(cfg)))
            r = subprocess.run([node, "-e", self.LAYOUT, str(config.REPORTS / "pb6" / rid / lang / "index.html")],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            pos, auto = json.loads(r.stdout)  # the page's own layout, as the reader's browser runs it
            cols = doc["arrange"]["columns"]
            self.assertEqual(set(pos), {b for c in cols for b in c})
            for c in cols:  # each column read top to bottom, in this order; the columns left to right
                self.assertEqual((len({pos[b]["x"] for b in c}), sorted(c, key=lambda b: pos[b]["y"])), (1, c))
            self.assertEqual(sorted(cols, key=lambda c: pos[c[0]]["x"]), cols)
            self.assertLess(auto["E4"]["y"], auto["C1"]["y"])  # without arrange: every explain block above the code

    # The page's frontend with its autoLayout exposed, run on the page's DATA with stand-in block sizes (a browser
    # measures them); prints the positions with the page's arrange, then without it.
    LAYOUT = r"""
const page = require("fs").readFileSync(process.argv[1], "utf8");
const at = page.indexOf("const DATA = ") + 13, js = page.indexOf('"use strict";\n(() => {');
const DATA = JSON.parse(page.slice(at, page.indexOf(";\n</script>", at)));
try { new Function(page.slice(js, page.indexOf("</script>", js)).replace("(() => {",
  "(() => { globalThis.layout = autoLayout;"))(); } catch (e) { /* the page's start needs a document */ }
const ids = DATA.blocks.map((b) => b.id);
const input = {blocks: DATA.blocks, targets: [], groups: DATA.groups || {}, live: new Set(ids),
  metrics: Object.fromEntries(ids.map((id, i) => [id, {w: 480 + 60 * (i % 10), h: 360 - 30 * (i % 10)}]))};
console.log(JSON.stringify([globalThis.layout({...input, arrange: DATA.arrange}), globalThis.layout(input)]));
"""

    def test_host_sandbox_exec_denies_the_network(self):
        """Host selftest of the owner's decision: the real sandbox-exec profile and the real probe. Inside an agent
        sandbox, sandbox_apply is not permitted for nested profiles: skipped there, verified on the host."""
        node = self._node()
        if not Path(report.SANDBOX_EXEC).exists():
            self.skipTest("no sandbox-exec (not macOS)")
        r = subprocess.run([report.SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode and "sandbox_apply" in r.stderr:
            self.skipTest("sandbox_apply is not permitted here (nested sandbox): run bin/selftest on the host")
        box, ren = Path(os.path.realpath(self.d)) / "box", Path(os.path.realpath(self.d)) / "r.mjs"
        box.mkdir()  # disjoint grants, as in production (vendor/<tag>/canvas-build.mjs and .staging/<tmp>/<lang>)
        ren.write_text("")
        b = report.ReportBuild(self.d, {})
        code, out = report.run_node([node, "--permission", f"--allow-fs-read={ren}", f"--allow-fs-read={box}",
                                     f"--allow-fs-write={box}", "-e", report.PROBE, str(ren), str(box)], box, b)
        self.assertEqual((code, out.strip()), (0, "probe-ok"))


if __name__ == "__main__":
    unittest.main()
