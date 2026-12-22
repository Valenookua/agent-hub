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

from agenthub import live, pipeline, routing, server, stats, usage  # noqa: E402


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
