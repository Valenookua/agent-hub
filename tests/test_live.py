"""Live tests against the real harnesses with their cheapest models. Opt-in, because they spend quota/credits:

    AGENT_HUB_LIVE=1 python3 -m unittest test_live      (from ~/agent-hub/tests)

Each harness gets the memory challenge: turn 1 stores a random code table and password, turn 2 (via
`agent reply`) sends only the ciphertext. Passing proves the session was resumed with its context.
Runs in a throw-away hub, not in ~/agent-hub/state.
"""
import os, unittest

import memory_challenge as mc
from helpers import Hub

LIVE = os.environ.get("AGENT_HUB_LIVE") == "1"
CHEAPEST = {
    "agy": ("gemini-4-hydrogen-low", None),
    "codex": ("gpt-6-luna", "low"),
    "opencode": ("mai-code-2-flash", "low"),  # metered Copilot credits, ~$0.001 per run
    "claude-code": ("claude-haiku-5-5", "low"),  # approved for reviewer, not explorer
}
ROLE = {"claude-code": "reviewer"}
ONLY = [h for h in os.environ.get("AGENT_HUB_LIVE_ONLY", "").split(",") if h]


@unittest.skipUnless(LIVE, "set AGENT_HUB_LIVE=1 to run live harness tests")
class LiveTest(unittest.TestCase):
    def setUp(self):
        self.h = Hub(fakes=False, tick=1)
        self.h.register()
        self.h.start()

    def tearDown(self):
        self.h.close()

    def test_reply_keeps_context_on_every_harness(self):
        ch, ids = {}, {}
        for hn, (model, effort) in CHEAPEST.items():
            if ONLY and hn not in ONLY:
                continue
            ch[hn] = mc.make()
            extra = ["--effort", effort] if effort else []
            ids[hn] = self.h.delegate(ROLE.get(hn, "explorer"), hn, model, mc.turn1_task(ch[hn]), *extra)
        self.h.wait(*ids.values(), timeout=400)
        for hn, i in ids.items():
            with self.subTest(harness=hn, turn=1):
                self.assertEqual(self.h.status(i), "done", self.h.result(i))
                self.assertTrue(self.h.job(i)["session"], "no session id")
        for hn, i in ids.items():
            if self.h.status(i) == "done":
                self.h.agent("reply", i, mc.turn2_message(ch[hn]))
        self.h.wait(*ids.values(), timeout=400)
        for hn, i in ids.items():
            with self.subTest(harness=hn, turn=2):
                self.assertEqual(self.h.job(i)["turn"], 2)
                ok, why = mc.check(ch[hn], self.h.result(i))
                print(f"\n  {hn}: {why}")
                self.assertTrue(ok, f"{hn}: {why}\n{self.h.result(i)}")


    def test_signing_later_reaches_the_harness_shell(self):
        """In a repo where any signing attempt fails, implementers still commit (unsigned) under signing: later."""
        import subprocess
        g = lambda *x: subprocess.run(["git", "-C", str(self.h.repo), *x], check=True, capture_output=True,
                                      text=True, env=self.h.git_env).stdout.strip()
        for k, v in (("commit.gpgSign", "true"), ("gpg.format", "ssh"), ("user.signingkey", "/nonexistent"),
                     ("gpg.ssh.program", "/usr/bin/false")):
            g("config", k, v)
        self.h.agent("project", "set", "repo", "--signing", "later")
        ids = {}
        for hn, (model, effort) in CHEAPEST.items():
            if ONLY and hn not in ONLY:
                continue
            extra = ["--effort", effort] if effort else []
            ids[hn] = self.h.delegate("implementer", hn, model,
                                      f"Create the file {hn}.txt containing ok, then run exactly: git add {hn}.txt && "
                                      f"git commit -m 'test: {hn}'. Report the commit hash. No other changes.",
                                      "--branch", f"test/{hn}", *extra)
        self.h.wait(*ids.values(), timeout=400)
        for hn, i in ids.items():
            with self.subTest(harness=hn):
                body = g("cat-file", "commit", f"test/{hn}")  # the commit counts, not how the agent reported it
                self.assertIn(f"test: {hn}", body)
                self.assertNotIn("gpgsig", body)


if __name__ == "__main__":
    unittest.main()
