"""In-process tests of single functions, against a throw-away AGENT_HUB (set before agenthub is imported)."""
import argparse
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TMP = Path(tempfile.mkdtemp(prefix="agent-hub-units-")).resolve()
os.environ["AGENT_HUB"] = str(TMP / "hub")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from agenthub import cli, config, jobs, live, pipeline, projects, quota, routing, server, stats, usage, web  # noqa: E402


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

    def test_family_flags_parse_to_families_and_reject_contradictions(self):
        self.assertEqual(routing.parse_families(["claude", "implementer=gpt,architect=gemini"], ["gemini"]),
                         {"prefer": {"*": ["anthropic"], "implementer": ["openai"], "architect": ["google"]},
                          "avoid": {"*": ["google"]}})
        self.assertEqual(routing.parse_families(None, None), {})
        for prefer, avoid, why in ((["llama"], None, "unknown model family"), (["coder=claude"], None, "unknown role"),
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
        routing.down_marks, routing.quota_low = dict, (lambda c: None)  # other tests leave marks and quota behind
        try:
            return routing.pick_route(job, {"name": "u", "repo": str(TMP)}, list(running))
        finally:
            routing.routing, routing.sibling_models, routing.down_marks, routing.quota_low = old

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


if __name__ == "__main__":
    unittest.main()
