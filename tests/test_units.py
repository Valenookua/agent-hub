"""In-process tests of single functions, against a throw-away AGENT_HUB (set before agenthub is imported)."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="agent-hub-units-")).resolve()
os.environ["AGENT_HUB"] = str(TMP / "hub")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from agenthub import config, jobs, live, pipeline, projects, quota, routing, server, stats, usage  # noqa: E402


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

    def test_allowed_quota_telemetry_is_not_a_quota_error(self):
        (self.d / "stdout.log").write_text(json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "five_hour", "utilization": 0.2}}) + "\n")
        (self.d / "result.md").write_text("SERVER: claude-code error: no output\n")
        self.assertIsNone(routing.harness_failure(self.d, "claude-code error: no output"))
        (self.d / "run.log").write_text("Error: usage limit reached\n")
        self.assertEqual(routing.harness_failure(self.d, None)[0], "quota")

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
        server.start_job = lambda d, job, cfg: started.append(job["id"])
        try:
            server.schedule([{"job": {"id": "o", "project": "dr", "role": "orchestrator", "harness": "codex"}}],
                            [None], drain=True)
        finally:
            server.start_job = old
        self.assertEqual(started, ["child"])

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


if __name__ == "__main__":
    unittest.main()
