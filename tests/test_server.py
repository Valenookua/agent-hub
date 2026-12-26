"""Offline tests of bin/agent with fake harnesses. Free and fast: python3 -m unittest discover ~/agent-hub/tests"""
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import unittest
import zipfile
from pathlib import Path

import memory_challenge as mc
from helpers import AGENT, LONG_RV, Hub, seed_long_branch, write_doubles

HARNESSES = ["codex", "agy", "opencode"]


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.h = Hub()
        self.h.register()

    def tearDown(self):
        self.h.close()

    # ------------------------------------------------------------ results and sessions

    def test_each_harness_done_with_result_and_session(self):
        self.h.start()
        ids = {hn: self.h.delegate(harness=hn) for hn in HARNESSES}
        self.assertEqual(self.h.wait(*ids.values()).returncode, 0)
        for hn, i in ids.items():
            with self.subTest(hn):
                self.assertEqual(self.h.status(i), "done")
                self.assertIn(f"fake {hn} result", self.h.result(i))
                self.assertTrue(self.h.job(i)["session"], "session id not captured")
                self.assertEqual(self.h.job(i)["turn"], 1)
        self.assertEqual((self.h.job_dir(ids["opencode"]) / "cost").read_text(), "0.0012")

    def test_reply_continues_the_same_session_memory_challenge(self):
        self.h.start()
        ch = {hn: mc.make() for hn in HARNESSES}
        ids = {hn: self.h.delegate(harness=hn, task=mc.turn1_task(ch[hn])) for hn in HARNESSES}
        self.assertEqual(self.h.wait(*ids.values()).returncode, 0)
        first = {hn: self.h.job(i)["session"] for hn, i in ids.items()}
        for hn, i in ids.items():
            self.h.agent("reply", i, mc.turn2_message(ch[hn]))
        self.assertEqual(self.h.wait(*ids.values()).returncode, 0)
        for hn, i in ids.items():
            with self.subTest(hn):
                job = self.h.job(i)
                self.assertEqual(job["turn"], 2)
                self.assertEqual(job["session"], first[hn], "session changed between turns")
                ok, why = mc.check(ch[hn], self.h.result(i))
                self.assertTrue(ok, why)
                hist = self.h.job_dir(i) / "history"
                for f in ("turn-1-result.md", "turn-2-request.md", "turn-2-result.md"):
                    self.assertTrue((hist / f).exists(), f)
        # resume flags per harness
        last = {hn: self.h.calls(hn)[-1]["argv"] for hn in HARNESSES}
        self.assertEqual(last["codex"][:2], ["exec", "resume"])
        self.assertIn(first["codex"], last["codex"])
        self.assertTrue(any(a.startswith("sandbox_mode=") for a in last["codex"]))
        self.assertEqual(last["agy"][last["agy"].index("--conversation") + 1], first["agy"])
        self.assertEqual(last["opencode"][last["opencode"].index("--session") + 1], first["opencode"])
        self.assertEqual((self.h.job_dir(ids["opencode"]) / "cost").read_text(), "0.0024")

    def test_claude_code_roles_sandbox_and_resume(self):
        local = json.loads((self.h.hub / "local.json").read_text())
        cfg_dir = self.h.tmp / "claude-config"
        (self.h.hub / "local.json").write_text(json.dumps({**local, "claude_config_dir": str(cfg_dir)}))
        self.h.start()
        ch = mc.make()
        rev = self.h.delegate("reviewer", "claude-code", "claude-opus-5-5", mc.turn1_task(ch))
        imp = self.h.delegate("implementer", "claude-code", "claude-sonnet-5-5", "do it", "--branch", "feat/x")
        r = self.h.agent("delegate", "orchestrator", "--repo", self.h.repo, "--harness", "claude-code", "--model", "m",
                         "--task", "t", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("approved only for", r.stderr)
        self.assertEqual(self.h.wait(rev, imp).returncode, 0)
        calls = {c["argv"][c["argv"].index("--model") + 1]: c for c in self.h.calls("claude")}
        ro, rw = calls["claude-opus-5-5"]["argv"], calls["claude-sonnet-5-5"]["argv"]
        self.assertEqual(ro[ro.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("Edit", ro[ro.index("--disallowedTools"):])
        self.assertEqual(rw[rw.index("--permission-mode") + 1], "acceptEdits")
        self.assertTrue(json.loads(rw[rw.index("--settings") + 1])["sandbox"]["enabled"])
        self.assertIn("--add-dir", rw)
        self.assertEqual(calls["claude-opus-5-5"]["claude_config_dir"], str(cfg_dir))
        first = self.h.job(rev)["session"]
        self.assertTrue(first)
        self.h.agent("reply", rev, mc.turn2_message(ch))
        self.assertEqual(self.h.wait(rev).returncode, 0)
        ok, why = mc.check(ch, self.h.result(rev))
        self.assertTrue(ok, why)
        last = self.h.calls("claude")[-1]["argv"]
        self.assertEqual(last[last.index("--resume") + 1], first)
        self.assertEqual((self.h.job_dir(rev) / "cost").read_text(), "0.0064")

    # ------------------------------------------------------------ visibility

    def test_wait_shows_orchestrator_progress_and_child_jobs(self):
        self.h.start()
        orch = self.h.delegate("orchestrator")
        self.h.wait(orch)
        child = self.h.agent("delegate", "explorer", "--repo", self.h.repo, "--harness", "agy", "--model", "m",
                             "--task", "map audio", env={"AGENT_JOB_ID": orch}).stdout.strip()
        self.h.wait(child)
        (self.h.job_dir(orch) / "progress.md").write_text("10:00 spec — approved\n10:05 explore — 1 brief\n")
        out = self.h.wait(orch).stdout
        self.assertIn("progress:", out)
        self.assertIn("10:05 explore — 1 brief", out)
        self.assertIn(child, out.split("jobs:")[1])
        self.assertIn("explorer", out.split("jobs:")[1])
        self.assertTrue(self.h.job(child)["started"] and self.h.job(child)["finished"])
        prompt = (self.h.job_dir(orch) / "prompt.md").read_text()
        self.assertIn("progress.md", prompt)
        self.assertIn("### Acceptance criteria", prompt)

    def test_web_ui_is_read_only_local_and_validates_ids(self):
        import socket
        import urllib.error
        import urllib.request
        with socket.socket() as sk:
            sk.bind(("127.0.0.1", 0)); port = sk.getsockname()[1]
        self.h.env["AGENT_UI_PORT"] = str(port)
        self.h.start()
        i = self.h.delegate()
        self.h.wait(i)
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/api/jobs", timeout=1); break
            except OSError:
                time.sleep(0.1)
        get = lambda path, **h: urllib.request.urlopen(urllib.request.Request(base + path, headers=h), timeout=5)
        self.assertIn(b"agent-hub", get("/").read())
        jobs = json.loads(get("/api/jobs").read())
        self.assertIn(i, [j["id"] for j in jobs["jobs"]])
        det = json.loads(get(f"/api/job?project=repo&id={i}").read())
        self.assertIn("fake codex result", det["result"])
        self.assertTrue(det["activity"])
        for bad in ("/api/job?project=..&id=" + i, "/api/job?project=repo&id=../../x"):
            with self.subTest(bad), self.assertRaises(urllib.error.HTTPError) as e:
                get(bad)
            self.assertEqual(e.exception.code, 404)
        tdir = self.h.hub / "logs" / "repo" / "tasks"; tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "2026-12-19-x.md").write_text("# Do X\nStatus: in-progress\n")
        orch = self.h.delegate("orchestrator", "codex", "m", "t", "--inputs", str(tdir / "2026-12-19-x.md"))
        self.h.wait(orch)
        jobs = json.loads(get("/api/jobs").read())
        self.assertIn({"project": "repo", "file": "2026-12-19-x.md", "title": "Do X", "status": "in-progress"},
                      [{k: t[k] for k in ("project", "file", "title", "status")} for t in jobs["tasks"]])
        self.assertEqual(next(j for j in jobs["jobs"] if j["id"] == orch)["task_file"], "2026-12-19-x.md")
        self.assertIn("Do X", json.loads(get("/api/task?project=repo&name=2026-12-19-x.md").read())["text"])
        for bad in ("/api/task?project=repo&name=../../x.md", "/api/task?project=..&name=2026-12-19-x.md"):
            with self.subTest(bad), self.assertRaises(urllib.error.HTTPError) as e:
                get(bad)
            self.assertEqual(e.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as e:
            get("/api/jobs", Host="evil.example")
        self.assertEqual(e.exception.code, 403)

    def test_web_ui_preview_serves_branch_ui_and_cli_prints_url(self):
        import hashlib
        import socket
        import urllib.error
        import urllib.request

        ui_repo = self.h.make_repo("ui-repo")
        g = lambda *a: subprocess.run(["git", "-C", str(ui_repo), *a], check=True, capture_output=True, text=True,
                                      env=self.h.git_env)
        (ui_repo / "bin").mkdir()
        (ui_repo / "bin" / "ui.html").write_text("<!DOCTYPE html><html><body>LIVE_BASE</body></html>")
        g("add", ".")
        g("commit", "-qm", "base ui")
        g("checkout", "-qb", "feat/ui-preview-test")
        (ui_repo / "bin" / "ui.html").write_text(
            "<!DOCTYPE html><html><body>BRANCH_PREVIEW_MARKER<script>fetch('/api/jobs')</script></body></html>"
        )
        g("add", ".")
        g("commit", "-qm", "branch ui change")
        branch_sha = g("rev-parse", "HEAD").stdout.strip()
        g("tag", "v1", branch_sha)
        g("update-ref", "refs/remotes/origin/remote-only", branch_sha)
        g("checkout", "-q", "-")

        with socket.socket() as sk:
            sk.bind(("127.0.0.1", 0)); port = sk.getsockname()[1]
        self.h.env["AGENT_UI_PORT"] = str(port)
        self.h.env["AGENT_UI_REPO"] = str(ui_repo)
        self.h.env["AGY_BIN"] = str(self.h.tmp / "no-agy")  # keep background quota refresh out of hub snapshot
        self.h.start()
        i = self.h.delegate()
        self.h.wait(i)
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/api/jobs", timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)

        def snap(root):
            return {
                str(p.relative_to(root)): ("l", str(p.readlink())) if p.is_symlink()
                else ("d", 0) if p.is_dir() else ("f", hashlib.sha256(p.read_bytes()).hexdigest())
                for p in sorted(Path(root).rglob("*"))
            }

        repo_before, hub_before, refs_before = snap(ui_repo), snap(self.h.hub), g("for-each-ref").stdout
        get = lambda path, **h: urllib.request.urlopen(urllib.request.Request(base + path, headers=h), timeout=5)

        with get("/") as resp:
            live_html = resp.read().decode()
        self.assertIn("agent-hub", live_html)
        self.assertNotIn("BRANCH_PREVIEW_MARKER", live_html)
        self.assertNotIn("preview-banner", live_html)

        want_csp = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                    "img-src 'self' data:; connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'")
        with get("/preview/feat/ui-preview-test/") as resp:
            self.assertEqual(resp.headers.get("Content-Security-Policy"), want_csp)
            self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
            pv_html = resp.read().decode()
        self.assertIn("BRANCH_PREVIEW_MARKER", pv_html)
        self.assertIn(f"preview feat/ui-preview-test@{branch_sha[:7]}", pv_html)
        self.assertIn("fetch('/api/jobs')", pv_html)
        with get("/api/jobs") as resp:
            self.assertIn(i, [j["id"] for j in json.loads(resp.read())["jobs"]])

        r_ok = self.h.agent("ui", "--port", port, "--preview", "feat/ui-preview-test", "--no-open")
        self.assertEqual(r_ok.stdout.strip(), f"{base}/preview/feat/ui-preview-test/")
        self.assertNotEqual(self.h.agent("ui", "--port", port, "--preview", "nope", "--no-open", check=False).returncode, 0)
        self.assertNotEqual(self.h.agent("ui", "--port", port, "--preview=../x", "--no-open", check=False).returncode, 0)

        for bad in ("/preview/..", "/preview/-x/", "/preview/refs/tags/v1/", "/preview/v1/",
                    "/preview/origin/remote-only/", "/preview/HEAD/", "/preview/no-such-branch/",
                    "/preview/FEAT/UI-PREVIEW-TEST/", "/preview/feat/ui-preview-test;not-a-branch"):
            with self.subTest(bad=bad), self.assertRaises(urllib.error.HTTPError) as e:
                get(bad)
            self.assertEqual(e.exception.headers.get("Content-Security-Policy"), want_csp)
            self.assertEqual(e.exception.headers.get("X-Content-Type-Options"), "nosniff")
            e.exception.close()
            self.assertEqual(e.exception.code, 404)

        with self.assertRaises(urllib.error.HTTPError) as e:
            get("/preview/feat/ui-preview-test/", Host="evil.example")
        self.assertEqual(e.exception.headers.get("Content-Security-Policy"), want_csp)
        self.assertEqual(e.exception.headers.get("X-Content-Type-Options"), "nosniff")
        e.exception.close()
        self.assertEqual(e.exception.code, 403)

        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(base + "/preview/feat/ui-preview-test/", method="HEAD"),
                                   timeout=5)
        self.assertEqual(e.exception.headers.get("Content-Security-Policy"), want_csp)
        self.assertEqual(e.exception.headers.get("X-Content-Type-Options"), "nosniff")
        e.exception.close()
        self.assertEqual(e.exception.code, 501)

        self.assertEqual(snap(ui_repo), repo_before)
        self.assertEqual(snap(self.h.hub), hub_before)
        self.assertEqual(g("for-each-ref").stdout, refs_before)
        kids = subprocess.run(["pgrep", "-P", str(self.h.server.pid)], capture_output=True, text=True)
        self.assertEqual(kids.stdout.strip(), "")

    def test_reply_is_refused_while_running_or_without_session(self):
        self.h.start()
        slow = self.h.delegate(task="SLOWME")
        self.assertTrue(self.h.wait_status(slow, "running"))
        self.assertNotEqual(self.h.agent("reply", slow, "hi", check=False).returncode, 0)
        self.h.agent("cancel", slow)
        failed = self.h.delegate(task="NOSESSION")
        self.h.wait(failed)
        r = self.h.agent("reply", failed, "hi", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no saved agent session", r.stderr)

    def test_logs_carry_summary_problem_and_facts(self):
        self.h.start()
        ok = self.h.delegate(harness="agy")
        bad = self.h.delegate(harness="opencode", task="AUTHERR")
        self.h.wait(ok, bad)
        self.assertEqual(self.h.status(bad), "failed")
        self.assertIn("not licensed to use Copilot", self.h.result(bad))
        glog = (self.h.hub / "logs" / "repo" / "global_log.md").read_text()
        self.assertIn("explorer: fake agy mapped 3 files [done", glog)
        self.assertIn("PROBLEM: opencode error: Provider request failed with HTTP 403", glog)
        daily = next((self.h.hub / "logs" / "repo").glob("*/explorer-agy-m.md")).read_text()
        self.assertIn("Summary: fake agy mapped 3 files", daily)
        self.assertIn("Notes: agy/m;", daily)
        self.assertIn("Summary:", (self.h.job_dir(ok) / "prompt.md").read_text())

    def test_tail_prints_readable_output_until_the_job_ends(self):
        self.h.start()
        i = self.h.delegate(harness="claude-code", role="reviewer")
        self.h.wait(i)
        out = self.h.agent("tail", i, "--no-color").stdout
        self.assertIn("# session", out)
        self.assertIn("» Summary: fake claude mapped 3 files", out)
        self.assertIn("── job done ──", out)

    def test_agy_streams_live_and_saves_its_session_early(self):
        self.h.env["FAKE_SLOW"] = "3"
        self.h.start()
        i = self.h.delegate(harness="agy", task="SLOWME")
        self.assertTrue(self.h.wait_status(i, "running"))
        for _ in range(20):
            if self.h.job(i).get("session"):
                break
            time.sleep(0.3)
        self.assertTrue(self.h.job(i).get("session"), "agy session not saved while running")
        self.assertIn("stream-json", self.h.job(i)["output_mode"])
        self.h.wait(i)
        self.assertEqual(self.h.status(i), "done")
        self.assertIn("fake agy mapped 3 files", self.h.result(i))
        out = self.h.agent("tail", i, "--no-color").stdout
        self.assertIn("$ ls", out)
        self.assertIn("calc.py", out)
        self.assertIn("» Summary: fake agy mapped 3 files", out)  # deltas merged into one message
        self.assertIn("# result: SUCCESS", out)

    def test_live_stream_sends_events_and_ends(self):
        import socket
        import urllib.request
        with socket.socket() as sk:
            sk.bind(("127.0.0.1", 0)); port = sk.getsockname()[1]
        self.h.env["AGENT_UI_PORT"] = str(port); self.h.env["FAKE_SLOW"] = "2"
        self.h.start()
        i = self.h.delegate(task="SLOWME")
        self.assertTrue(self.h.wait_status(i, "running"))
        for _ in range(50):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/jobs", timeout=1); break
            except OSError:
                time.sleep(0.1)
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stream?project=repo&id={i}", timeout=30).read().decode()
        self.assertIn('"k": "info", "t": "session', body)
        self.assertIn('"k": "msg"', body)
        self.assertIn("event: end", body)
        self.assertIn('"t": "done"', body)

    # ------------------------------------------------------------ recovery after stop, crash, reboot

    def crash_and_restart(self):
        self.h.server.kill(); self.h.server.wait()
        (self.h.hub / "state" / "run" / "server.pid").unlink(missing_ok=True)
        self.h.start()

    def stop_and_restart(self):
        self.h.server.terminate(); self.h.server.wait()
        self.h.start()

    def server_log(self):
        return (self.h.hub / "state" / "run" / "server.log").read_text()

    def test_stop_interrupts_then_resumes_in_the_same_session(self):
        self.h.env["FAKE_SLOW"] = "3"
        self.h.start()
        i = self.h.delegate(task="SLOWME")
        self.assertTrue(self.h.wait_status(i, "running"))
        for _ in range(20):  # the session id is saved while the job runs
            if self.h.job(i).get("session"):
                break
            time.sleep(0.3)
        sid = self.h.job(i)["session"]
        self.assertTrue(sid)
        self.h.server.terminate(); self.h.server.wait()
        self.assertEqual(self.h.status(i), "interrupted")
        self.h.start()
        self.h.wait(i)
        job = self.h.job(i)
        self.assertEqual((self.h.status(i), job["turn"], job["session"], job["recoveries"]), ("done", 2, sid, 1))
        req = (self.h.job_dir(i) / "history" / "turn-2-request.md").read_text()
        self.assertIn("agent server restarted", req)
        last = self.h.calls("codex")[-1]["argv"]
        self.assertEqual(last[:2], ["exec", "resume"])
        self.assertIn(sid, last)

    def test_crash_adopts_the_running_harness(self):
        self.h.env["FAKE_SLOW"] = "4"
        self.h.start()
        i = self.h.delegate(task="SLOWME")
        self.assertTrue(self.h.wait_status(i, "running"))
        self.crash_and_restart()
        self.h.wait(i)
        self.assertEqual((self.h.status(i), self.h.job(i)["turn"]), ("done", 1))
        self.assertIn(f"adopted {i}", self.server_log())
        self.assertEqual(len(self.h.calls("codex")), 1, "the harness must not be started again")

    def test_process_start_time_ignores_the_locale(self):
        import os
        import sys

        from helpers import HUB_SRC
        sys.path.insert(0, str(HUB_SRC / "lib"))
        from agenthub import server as mod
        old = {k: os.environ.get(k) for k in ("LANG", "LC_ALL")}
        try:
            os.environ.update(LANG="uk_UA.UTF-8", LC_ALL="uk_UA.UTF-8"); a = mod.proc_start(os.getpid())
            os.environ.update(LANG="C", LC_ALL="C"); b = mod.proc_start(os.getpid())
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.assertTrue(a)
        self.assertEqual(a, b)

    def test_crash_after_the_harness_finished_collects_its_result(self):
        self.h.env["FAKE_SLOW"] = "1"
        self.h.start()
        i = self.h.delegate(task="SLOWME")
        self.assertTrue(self.h.wait_status(i, "running"))
        self.h.server.kill(); self.h.server.wait()
        time.sleep(2.5)  # the harness finishes while no server runs
        (self.h.hub / "state" / "run" / "server.pid").unlink(missing_ok=True)
        self.h.start()
        self.h.wait(i)
        self.assertEqual((self.h.status(i), self.h.job(i)["turn"]), ("done", 1))
        self.assertIn("fake codex result", self.h.result(i))
        self.assertIn(f"collected {i}", self.server_log())

    def test_interrupted_job_without_session_reruns_once_with_a_note(self):
        self.h.env["FAKE_SLOW"] = "3"
        self.h.start()
        i = self.h.delegate(task="LATESESSION")
        self.assertTrue(self.h.wait_status(i, "running"))
        self.stop_and_restart()
        self.h.wait(i)
        job = self.h.job(i)
        self.assertEqual((self.h.status(i), job["turn"], job.get("restarted")), ("done", 1, True))
        self.assertIn("# Restart", (self.h.job_dir(i) / "prompt.md").read_text())
        self.assertEqual(len(self.h.calls("codex")), 2)

    def test_recoveries_are_limited(self):
        self.h.env["FAKE_SLOW"] = "30"
        self.h.start()
        i = self.h.delegate(task="LATESESSION")
        for _ in range(3):
            self.assertTrue(self.h.wait_status(i, "running"))
            self.stop_and_restart()
        self.h.wait(i)
        self.assertEqual(self.h.status(i), "failed")
        self.assertIn("interrupted 3 times", self.h.result(i))

    def test_resumed_orchestrator_is_told_about_its_children(self):
        self.h.env["FAKE_SLOW"] = "3"
        self.h.start()
        orch = self.h.delegate("orchestrator", "codex", "m", "SLOWME")
        self.assertTrue(self.h.wait_status(orch, "running"))
        child = self.h.agent("delegate", "explorer", "--repo", self.h.repo, "--harness", "agy", "--model", "m",
                             "--task", "map", env={"AGENT_JOB_ID": orch}).stdout.strip()
        self.h.wait(child)
        for _ in range(20):
            if self.h.job(orch).get("session"):
                break
            time.sleep(0.3)
        self.stop_and_restart()
        self.h.wait(orch)
        req = (self.h.job_dir(orch) / "history" / "turn-2-request.md").read_text()
        self.assertIn(child, req)
        self.assertIn("finished (done)", req)
        self.assertEqual(self.h.status(orch), "done")

    def test_drain_finishes_running_jobs_and_starts_nothing_new(self):
        self.h.env["FAKE_SLOW"] = "3"
        cfg = self.h.hub / "config" / "projects" / "repo.json"
        c = json.loads(cfg.read_text()); c["parallel"] = 1; cfg.write_text(json.dumps(c))
        self.h.start()
        a = self.h.delegate(task="SLOWME a")
        self.assertTrue(self.h.wait_status(a, "running"))
        b = self.h.delegate(task="b")
        r = self.h.agent("server", "stop", "--drain", "--timeout", "30")
        self.assertIn("drained and stopped", r.stdout)
        self.h.server.wait(timeout=10)
        self.assertEqual((self.h.status(a), self.h.status(b)), ("done", "queued"))
        self.h.start()
        self.h.wait(b)
        self.assertEqual(self.h.status(b), "done")

    # ------------------------------------------------------------ statuses

    def test_statuses(self):
        self.h.start()
        cases = {
            ("codex", "BLOCKME"): "blocked", ("agy", "BLOCKME"): "blocked", ("opencode", "BLOCKME"): "blocked",
            ("codex", "FAILME"): "failed", ("agy", "FAILME"): "failed", ("opencode", "FAILME"): "failed",
            ("agy", "EMPTYME"): "failed", ("codex", "EMPTYME"): "failed", ("opencode", "EMPTYME"): "failed",
        }
        ids = {k: self.h.delegate(harness=k[0], task=k[1]) for k in cases}
        self.h.wait(*ids.values())
        for k, want in cases.items():
            with self.subTest(k):
                self.assertEqual(self.h.status(ids[k]), want)
        self.assertIn("denied: Bash", self.h.result(ids[("agy", "EMPTYME")]))

    def test_read_only_role_that_changes_the_repo_fails(self):
        self.h.start()
        i = self.h.delegate(role="reviewer", harness="agy", task="WRITEME")
        self.h.wait(i)
        self.assertEqual(self.h.status(i), "failed")
        self.assertIn("read-only role changed", self.h.result(i))

    def test_read_only_role_that_edits_an_already_modified_file_fails(self):
        with open(self.h.repo / "calc.py", "a") as f:
            f.write("# the user's own unsaved work\n")
        self.h.start()
        i = self.h.delegate(role="reviewer", harness="agy", task="EDITCALC")
        self.h.wait(i)
        self.assertEqual(self.h.status(i), "failed")
        self.assertIn("read-only role changed", self.h.result(i))

    def test_a_broken_job_record_does_not_stop_the_queue(self):
        bad = self.h.delegate(task="a")
        (self.h.job_dir(bad) / "job.json").write_text("{")
        good = self.h.delegate(task="b")
        self.h.start()
        self.h.wait(good)
        self.assertEqual(self.h.status(good), "done")
        self.assertEqual(self.h.status(bad), "rejected")
        self.assertIsNone(self.h.server.poll())

    def test_a_job_waiting_for_a_slot_stays_unrouted(self):
        self.h.agent("project", "set", "repo", "--parallel", "1")
        self.h.env["FAKE_SLOW"] = "5"
        self.h.start()
        busy = self.h.delegate(task="SLOWME")
        self.h.wait_status(busy, "running")
        waiting = self.h.route("explorer", "x")
        time.sleep(1.5)  # several scheduling passes while the slot is taken
        self.assertEqual(self.h.status(waiting), "queued")
        self.assertEqual(self.h.job(waiting)["harness"], "auto")
        self.assertNotIn("bound", self.h.job(waiting)["route"])
        self.h.wait(busy, waiting)
        self.assertEqual(self.h.status(waiting), "done")

    def test_orchestrators_run_only_on_codex(self):
        for h in ("agy", "opencode"):
            r = self.h.agent("delegate", "orchestrator", "--repo", self.h.repo, "--harness", h, "--model", "m",
                             "--task", "t", check=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(f"{h} cannot run an orchestrator", r.stderr)

    def test_project_add_keeps_the_settings_it_is_given(self):
        repo = self.h.make_repo("s")
        self.h.agent("project", "add", repo, "--signing", "later", "--design-approval", "user",
                     "--local-services", "on", "--parallel", "3")
        cfg = json.loads((self.h.hub / "config" / "projects" / "s.json").read_text())
        self.assertEqual((cfg["signing"], cfg["design_approval"], cfg["local_services"], cfg["parallel"]),
                         ("later", "user", True, 3))

    def test_quota_probe_uses_the_configured_claude_folder(self):
        local = json.loads((self.h.hub / "local.json").read_text())
        (self.h.hub / "local.json").write_text(json.dumps({**local, "claude_config_dir": str(self.h.tmp / "cc")}))
        self.h.agent("quota", "--probe", check=False)
        self.assertEqual(self.h.calls("claude")[-1]["claude_config_dir"], str(self.h.tmp / "cc"))

    def test_policy_lists_must_be_lists(self):
        (self.h.hub / "local.json").write_text(json.dumps({"work": {"forbidden_harnesses": "claude-code"}}))
        r = self.h.agent("project", "list")  # read-only: works, with the reason the file is unusable
        self.assertIn("work.forbidden_harnesses must be a list of strings", r.stderr)
        self.assertIn("work.forbidden_harnesses must be a list of strings", self._refused(self.h.repo, "codex") or "")

    def test_a_job_stops_when_its_worktree_is_removed(self):
        self.h.start()
        i = self.h.delegate("reviewer", "codex", "m", "SLOWME", "--branch", "feat/gone")
        self.assertTrue(self.h.wait_status(i, "running"))
        end = time.time() + 10
        while not self.h.job(i).get("session") and time.time() < end:  # agent reply below needs the session
            time.sleep(0.1)
        wt = self.h.hub / "state" / "worktrees" / "repo" / "feat-gone"
        shutil.rmtree(wt); subprocess.run(["git", "-C", str(self.h.repo), "worktree", "prune"], env=self.h.git_env)
        self.assertTrue(self.h.wait_status(i, "failed", timeout=10))
        self.assertIn(f"its work directory {wt} was removed while the job ran", self.h.result(i))
        self.h.agent("reply", i, "go on")
        self.h.wait(i)
        self.assertEqual(self.h.status(i), "failed")
        self.assertIn(f"Server could not start the job: its worktree {wt} no longer exists", self.h.result(i))
        self.assertFalse(wt.exists())

    def test_cancel_running_job(self):
        self.h.start()
        i = self.h.delegate(task="SLOWME")
        self.assertTrue(self.h.wait_status(i, "running"))
        self.h.agent("cancel", i)
        self.assertTrue(self.h.wait_status(i, "cancelled"))

    # ------------------------------------------------------------ permissions per role

    def test_codex_sandbox_per_role(self):
        self.h.start()
        exp = self.h.delegate(role="explorer")
        orch = self.h.delegate(role="orchestrator")
        impl = self.h.delegate("implementer", "codex", "m", "implement", "--branch", "feat/x")
        self.h.wait(exp, orch, impl)
        by_role = {}
        for c in self.h.calls("codex"):
            for role in ("explorer", "orchestrator", "implementer"):
                if f"You are the **{role}**" in c["argv"][-1]:
                    by_role[role] = c
        self.assertEqual(by_role["explorer"]["argv"][by_role["explorer"]["argv"].index("-s") + 1], "read-only")
        o = by_role["orchestrator"]["argv"]
        self.assertEqual(o[o.index("-s") + 1], "workspace-write")
        self.assertIn(str(self.h.hub / "state" / "jobs"), o)
        self.assertIn(str(self.h.hub / "logs"), o)
        im = by_role["implementer"]
        wt = self.h.hub / "state" / "worktrees" / "repo" / "feat-x"
        self.assertTrue(wt.exists(), "worktree not created")
        self.assertEqual(im["cwd"], str(wt))
        self.assertIn(str(self.h.repo / ".git"), im["argv"])  # commits land in the main repo's .git

    # ------------------------------------------------------------ projects and safety

    def test_unregistered_repo_is_refused(self):
        other = self.h.make_repo("other")
        r = self.h.agent("delegate", "explorer", "--repo", other, "--harness", "codex", "--model", "m",
                         "--task", "t", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not a registered project", r.stderr)

    def test_work_repo_is_registered_but_claude_code_is_refused(self):
        for remote in ("git@github.com:example-corp/x.git", "https://github.com/example-labs/y.git"):
            with self.subTest(remote):
                name = remote.split("/")[-1].replace(".git", "")
                repo = self.h.make_repo(name, remote=remote)
                r = self.h.agent("project", "add", repo)
                self.assertIn("work repo", r.stdout)
                r = self.h.agent("delegate", "explorer", "--repo", repo, "--harness", "claude-code", "--model", "m",
                                 "--task", "t", check=False)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("claude-code may not work in work repositories", r.stderr)
                r = self.h.agent("delegate", "explorer", "--repo", repo, "--harness", "codex", "--model", "m",
                                 "--task", "t")
                self.assertTrue(r.stdout.strip())

    def test_forbidden_harnesses_for_work_repos_come_from_local_json(self):
        """Not only Claude: whoever runs the hub lists what may not run in their work repositories."""
        (self.h.hub / "local.json").write_text(json.dumps(
            {"work": {"github_orgs": ["example-corp"], "paths": [], "forbidden_harnesses": ["agy"]}}))
        repo = self.h.make_repo("z", remote="git@github.com:example-corp/z.git")
        self.h.agent("project", "add", repo)
        d = lambda h: self.h.agent("delegate", "explorer", "--repo", repo, "--harness", h, "--model", "m",
                                   "--task", "t", check=False)
        r = d("agy")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("agy may not work in work repositories", r.stderr)
        self.assertEqual(d("claude-code").returncode, 0)  # not forbidden on this machine
        r = self.h.agent("delegate", "explorer", "--repo", self.h.repo, "--harness", "agy", "--model", "m",
                         "--task", "t", check=False)
        self.assertEqual(r.returncode, 0)  # personal repositories are not affected

    # ------------------------------------------------------------ project tags and tag policies

    def _settings(self, name):
        return json.loads((self.h.hub / "config" / "projects" / f"{name}.json").read_text())

    def _refused(self, repo, harness):
        r = self.h.agent("delegate", "explorer", "--repo", repo, "--harness", harness, "--model", "m", "--task", "t",
                         check=False)
        return r.stderr.strip() if r.returncode else None

    def test_tags_are_set_added_removed_and_listed(self):
        self.h.agent("project", "set", "repo", "--tags", "Client-A, personal")
        self.assertEqual(self._settings("repo")["tags"], ["client-a", "personal"])
        self.h.agent("project", "set", "repo", "--add-tag", "game", "--add-tag", "x,y")
        self.h.agent("project", "set", "repo", "--remove-tag", "personal,x")
        self.assertEqual(self._settings("repo")["tags"], ["client-a", "game", "y"])
        other = self.h.make_repo("other")
        self.h.register(other, "--tags", "solo")
        listed = self.h.agent("project", "list").stdout
        self.assertIn("tags=client-a,game,y", listed)
        self.assertIn("tags=solo", listed)
        only = self.h.agent("project", "list", "--tag", "game", "--tag", "nothing").stdout
        self.assertEqual([l.split()[0] for l in only.splitlines()], ["repo"])  # any of the given tags
        self.assertEqual(self.h.agent("project", "list", "--tag", "nothing").stdout, "")
        r = self.h.agent("project", "set", "repo", "--add-tag", "bad tag", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("invalid tag", r.stderr)
        self.assertNotEqual(self.h.agent("project", "set", "repo", "--tag", "x", check=False).returncode, 0)
        self.h.agent("project", "set", "repo", "--tags", "")
        self.assertEqual(self._settings("repo")["tags"], [])
        self.assertIn("tags=none", self.h.agent("project", "list").stdout)

    def test_a_work_repository_always_keeps_the_work_tag(self):
        repo = self.h.make_repo("w", remote="git@github.com:example-corp/w.git")
        self.assertIn("work repo; tags work; no claude-code", self.h.agent("project", "add", repo).stdout)
        self.assertEqual(self._settings("w")["tags"], ["work"])
        for args in (["--remove-tag", "work"], ["--tags", "client"], ["--tags", ""]):
            with self.subTest(args):
                r = self.h.agent("project", "set", "w", *args, check=False)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("the tag work cannot be removed", r.stderr)
        self.assertEqual(self._settings("w")["tags"], ["work"])
        self.h.agent("project", "set", "w", "--add-tag", "client")
        self.assertEqual(self._settings("w")["tags"], ["client", "work"])
        # a settings file that lost the tag (edited by hand, or local.json named the repo later) still refuses
        cfg = self._settings("w")
        (self.h.hub / "config" / "projects" / "w.json").write_text(json.dumps({**cfg, "tags": ["client"]}))
        self.assertIn("claude-code may not work in work repositories", self._refused(repo, "claude-code"))
        self.assertIn("tags=client,work", self.h.agent("project", "list", "--tag", "work").stdout)
        self.h.agent("project", "set", "w", "--add-tag", "z")  # any later set writes it back
        self.assertEqual(self._settings("w")["tags"], ["client", "work", "z"])

    def test_removing_a_policy_tag_lifts_only_that_tags_policy(self):
        (self.h.hub / "local.json").write_text(json.dumps(
            {"work": {"github_orgs": ["example-corp"], "paths": [], "forbidden_harnesses": ["agy"]},
             "tag_policies": {"_doc": "comment", "work": {"forbidden_harnesses": ["claude-code"]},
                              "client": {"_doc": "c", "forbidden_harnesses": ["opencode", "claude-code"]}}}))
        self.h.agent("project", "set", "repo", "--tags", "work,client")
        self.assertEqual({h: bool(self._refused(self.h.repo, h)) for h in ("codex", "agy", "opencode", "claude-code")},
                         {"codex": False, "agy": True, "opencode": True, "claude-code": True})  # bans add up
        self.assertIn("projects tagged client", self._refused(self.h.repo, "opencode"))
        self.h.agent("project", "set", "repo", "--remove-tag", "client")
        self.assertEqual({h: bool(self._refused(self.h.repo, h)) for h in ("agy", "opencode", "claude-code")},
                         {"agy": True, "opencode": False, "claude-code": True})  # work's bans stay
        self.h.agent("project", "set", "repo", "--remove-tag", "work")  # not a work repository by local.json
        self.assertEqual({h: bool(self._refused(self.h.repo, h)) for h in ("agy", "opencode", "claude-code")},
                         {"agy": False, "opencode": False, "claude-code": False})
        work = self.h.make_repo("wk", remote="git@github.com:example-corp/wk.git")
        self.h.agent("project", "add", work, "--tags", "client")
        self.assertEqual(self._settings("wk")["tags"], ["client", "work"])
        self.h.agent("project", "set", "wk", "--remove-tag", "client")
        self.assertEqual({h: bool(self._refused(work, h)) for h in ("agy", "opencode", "claude-code")},
                         {"agy": True, "opencode": False, "claude-code": True})

    def test_tag_policies_refuse_as_the_work_flag_did(self):
        """Today's local.json (forbidden_harnesses under work, no tag_policies) and the three kinds of registered
        project: personal, work by its remote, work by the old flag only. Same refusals as before tags."""
        projects = self.h.hub / "config" / "projects"
        by_remote = self.h.make_repo("byremote", remote="https://github.com/example-labs/byremote.git")
        by_flag = self.h.make_repo("byflag")
        for name, repo in (("byremote", by_remote), ("byflag", by_flag)):  # settings files from before tags
            (projects / f"{name}.json").write_text(json.dumps(
                {"name": name, "repo": str(repo), "work": True, "parallel": 2, "orchestrators": 1,
                 "timeout_min": 60, "paused": False, "git_email": "a@b.example"}))
        old = json.loads((projects / "repo.json").read_text())
        (projects / "repo.json").write_text(json.dumps({**{k: v for k, v in old.items() if k != "tags"},
                                                        "work": False}))
        for repo, work in ((self.h.repo, False), (by_remote, True), (by_flag, True)):
            for harness in ("codex", "agy", "opencode", "claude-code"):
                with self.subTest(repo=repo.name, harness=harness):
                    why = self._refused(repo, harness)
                    if work and harness == "claude-code":
                        self.assertIn("claude-code may not work in work repositories", why or "")
                    else:
                        self.assertIsNone(why)
        listed = self.h.agent("project", "list").stdout
        self.assertIn("byflag  tags=work", listed)
        self.assertRegex(listed, r"repo  tags=none")
        # the old flag on a repository local.json does not name can be dropped, which lifts the ban
        self.h.agent("project", "set", "byflag", "--remove-tag", "work")
        self.assertNotIn("work", self._settings("byflag"))
        self.assertEqual(self._settings("byflag")["tags"], [])
        self.assertIsNone(self._refused(by_flag, "claude-code"))
        # any save writes the old flag as the tag
        self.h.agent("project", "pause", "byremote")
        self.assertEqual((self._settings("byremote")["tags"], "work" in self._settings("byremote")), (["work"], False))

    def test_tag_policies_must_be_understood(self):
        for bad, msg in (({"tag_policies": {"work": {"forbiden_harnesses": ["claude-code"]}}}, "unknown policy"),
                         ({"tag_policies": {"work": {"forbidden_harnesses": "claude-code"}}}, "must be a list of strings"),
                         ({"tag_policies": {"Work": {}}}, "is not a tag"),
                         ({"tag_policies": {"work\n": {"forbidden_harnesses": ["agy"]}}}, "is not a tag"),
                         ({"tag_policies": ["work"]}, "tag_policies must be an object")):
            with self.subTest(msg):
                (self.h.hub / "local.json").write_text(json.dumps(bad))
                self.assertIn(msg, self.h.agent("project", "list").stderr)  # a warning: reading still works
                why = self._refused(self.h.repo, "codex") or ""  # starting does not, for any harness
                self.assertIn("local.json missing/unreadable", why)
                self.assertIn(msg, why)
        (self.h.hub / "local.json").write_text(json.dumps({"tag_policies": {"work": {"forbidden_harnesses": ["agy"]}}}))
        cfg = self._settings("repo")  # a hand-edited string is read as comma-separated tags
        (self.h.hub / "config" / "projects" / "repo.json").write_text(json.dumps({**cfg, "tags": "work"}))
        self.assertIn("agy may not work in work repositories", self._refused(self.h.repo, "agy") or "")
        self.assertIsNone(self._refused(self.h.repo, "codex"))

    def test_claude_keeps_its_default_config_dir_when_none_is_set(self):
        self.h.start()
        self.h.wait(self.h.delegate("reviewer", "claude-code", "claude-opus-5-5", "t"))
        self.assertIsNone(self.h.calls("claude")[-1]["claude_config_dir"])

    def test_unreadable_local_json_stops_instead_of_dropping_the_policy(self):
        (self.h.hub / "local.json").write_text("{not json")
        r = self.h.agent("delegate", "explorer", "--repo", self.h.repo, "--harness", "codex", "--model", "m",
                         "--task", "t", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("local.json", r.stderr)

    UNUSABLE = "local.json missing/unreadable: work repositories cannot be recognised"

    def _breakers(self):
        local = self.h.hub / "local.json"
        return [("missing", local.unlink), ("unreadable", lambda: local.write_text("{not json"))]

    def test_without_a_usable_local_json_nothing_starts_but_reading_works(self):
        """Missing or unreadable local.json: work repositories cannot be recognised, so nothing that starts work or
        classifies a project runs, in work and personal repositories alike; reading and stopping go on."""
        local = self.h.hub / "local.json"
        good = local.read_text()
        work = self.h.make_repo("w", remote="git@github.com:example-corp/w.git")
        self.h.register(work)
        i = self.h.delegate()
        new = self.h.make_repo("new")
        for state, breaks in self._breakers():
            with self.subTest(state):
                breaks()
                for repo in (self.h.repo, work):
                    for harness in ("codex", "agy", "opencode", "claude-code"):
                        self.assertIn(self.UNUSABLE, self._refused(repo, harness) or "")
                    r = self.h.agent("delegate", "explorer", "--repo", repo, "--task", "t", check=False)  # routed
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn(self.UNUSABLE, r.stderr)
                for args in (["reply", i, "more"], ["project", "add", new], ["project", "set", "repo", "--add-tag", "x"],
                             ["project", "set", "w", "--remove-tag", "work"], ["project", "set", "repo", "--tags", ""]):
                    r = self.h.agent(*args, check=False)
                    self.assertNotEqual(r.returncode, 0, args)
                    self.assertIn(f"refused: {self.UNUSABLE}", r.stderr)
                for args in (["status"], ["jobs"], ["project", "list"], ["routing"], ["stats"], ["usage", i],
                             ["project", "set", "repo", "--parallel", "3"], ["project", "pause", "repo"],
                             ["project", "resume", "repo"]):
                    r = self.h.agent(*args, check=False)
                    self.assertEqual(r.returncode, 0, (args, r.stderr))
                    self.assertIn(f"warning: {self.UNUSABLE}", r.stderr)
                self.assertEqual((self._settings("w")["tags"], self._settings("repo")["tags"]), (["work"], []))
                self.assertFalse((self.h.hub / "config" / "projects" / "new.json").exists())
                local.unlink(missing_ok=True)
                local.write_text(good)
        self.assertEqual(self.h.agent("wait", i, "--timeout", "1", check=False).returncode, 2)  # still queued
        self.h.agent("cancel", i)
        self.assertEqual(self.h.status(i), "cancelled")

    def test_a_job_queued_before_a_policy_change_is_refused_at_start(self):
        """A forced job is blocked with the reason, never moved to another harness; a routed job not picked yet takes
        the next candidate; a reply is refused while the policy forbids the job and runs it once allowed."""
        self.h.start()
        self.h.agent("project", "pause", "repo")
        forced = self.h.delegate("explorer", "claude-code", "claude-sonnet-5-5", "look")
        routed = self.h.route("explorer")  # claude-code is its first candidate
        local = self.h.hub / "local.json"
        local.write_text(json.dumps({**json.loads(local.read_text()),
                                     "tag_policies": {"client": {"forbidden_harnesses": ["claude-code"]}}}))
        self.h.agent("project", "set", "repo", "--add-tag", "client")
        self.h.agent("project", "resume", "repo")
        why = "claude-code may not work in projects tagged client"
        self.assertTrue(self.h.wait_status(forced, "blocked"))
        self.assertIn(f"STATUS: blocked — {why}", self.h.result(forced))
        self.assertEqual((self.h.job(forced)["harness"], self.h.job(forced)["not_started"]), ("claude-code", True))
        self.assertEqual(self.h.wait(routed).returncode, 0)
        self.assertEqual((self.h.status(routed), self.h.job(routed)["harness"]), ("done", "agy"))
        self.assertEqual(self.h.calls("claude"), [])
        r = self.h.agent("reply", forced, "go on", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(f"refused: {why}", r.stderr)
        self.h.agent("project", "set", "repo", "--remove-tag", "client")
        self.h.agent("reply", forced, "allowed now")
        self.assertEqual(self.h.wait(forced).returncode, 0)
        self.assertEqual((self.h.status(forced), len(self.h.calls("claude"))), ("done", 1))

    def test_jobs_are_blocked_while_local_json_is_unusable(self):
        """Queued jobs reaching a start while local.json is gone are blocked (not_started) and start on reply once it
        is back. A server started without it blocks every start until it is restarted: its other settings are
        missing."""
        local = self.h.hub / "local.json"
        good = local.read_text()
        self.h.start()
        self.h.agent("project", "pause", "repo")
        ids = [self.h.delegate(), self.h.route("explorer")]
        calls = len(self.h.calls())
        local.unlink()
        self.h.agent("project", "resume", "repo")  # works, with a warning
        for j in ids:
            self.assertTrue(self.h.wait_status(j, "blocked"), (j, self.h.status(j)))
            self.assertIn(f"STATUS: blocked — {self.UNUSABLE}", self.h.result(j))
            self.assertTrue(self.h.job(j)["not_started"])
        self.assertEqual(len(self.h.calls()), calls)  # no harness ran
        local.write_text(good)
        for j in ids:
            self.h.agent("reply", j, "the file is back")
        self.assertEqual(self.h.wait(*ids).returncode, 0)
        self.assertEqual([self.h.status(j) for j in ids], ["done", "done"])
        self.h.stop()
        local.unlink()
        self.h.start()
        local.write_text(good)
        i = self.h.delegate()
        self.assertTrue(self.h.wait_status(i, "blocked"))
        self.assertIn("agent server reload", self.h.result(i))
        self.h.stop()
        self.h.start()
        self.h.agent("reply", i, "restarted")
        self.assertEqual(self.h.wait(i).returncode, 0)
        self.assertEqual(self.h.status(i), "done")

    def test_work_remote_with_a_port_is_a_work_repo(self):
        repo = self.h.make_repo("p", remote="ssh://git@github.com:22/example-corp/p.git")
        self.assertIn("work repo", self.h.agent("project", "add", repo).stdout)
        r = self.h.agent("delegate", "explorer", "--repo", repo, "--harness", "claude-code", "--model", "m",
                         "--task", "t", check=False)
        self.assertIn("claude-code may not work in work repositories", r.stderr)

    def test_branches_with_the_same_slug_get_their_own_worktrees(self):
        self.h.register()
        self.h.start()
        a = self.h.delegate("explorer", "codex", "m", "t", "--branch", "feat/a-b")
        self.h.wait(a)
        b = self.h.delegate("explorer", "codex", "m", "t", "--branch", "feat/a/b")
        self.h.wait(b)
        wa, wb = Path(self.h.job(a)["workdir"]), Path(self.h.job(b)["workdir"])
        self.assertNotEqual(wa, wb)
        head = lambda w: subprocess.run(["git", "-C", str(w), "symbolic-ref", "--short", "HEAD"], capture_output=True,
                                        text=True, env=self.h.git_env).stdout.strip()
        self.assertEqual((head(wa), head(wb)), ("feat/a-b", "feat/a/b"))
        # The second branch's disambiguated path still exists after the plain slug is removed.
        subprocess.run(["git", "-C", str(self.h.repo), "worktree", "remove", str(wa)], check=True, env=self.h.git_env)
        self.h.agent("reply", b, "continue in the same worktree")
        self.assertEqual(self.h.wait(b).returncode, 0)
        self.assertEqual((self.h.status(b), Path(self.h.job(b)["workdir"]), head(wb)), ("done", wb, "feat/a/b"))
        self.assertFalse(wa.exists())
        subprocess.run(["git", "-C", str(self.h.repo), "worktree", "remove", str(wb)], check=True, env=self.h.git_env)
        replacement = self.h.delegate("explorer", "codex", "m", "t", "--branch", "feat/a/b")
        self.assertEqual(self.h.wait(replacement).returncode, 0)
        self.assertEqual(head(wa), "feat/a/b")
        self.h.agent("reply", b, "the same worktree is gone")
        self.h.wait(b)
        self.assertEqual(self.h.status(b), "failed")
        self.assertIn(f"its worktree {wb} no longer exists", self.h.result(b))
        # without --branch a job records the checkout at its first start and keeps it: a reply after the checkout
        # changed stays on the first branch (one branch per job)
        c = self.h.delegate("explorer", "codex", "m", "t")
        self.h.wait(c)
        first = head(self.h.repo)
        subprocess.run(["git", "-C", str(self.h.repo), "checkout", "-qb", "feat/later"], check=True, env=self.h.git_env)
        self.h.agent("reply", c, "more")
        self.h.wait(c)
        self.assertEqual((self.h.job(c)["turn"], self.h.job(c)["checkout_branch"], head(self.h.repo)), (2, first, "feat/later"))
        self.assertTrue(first)
        # A pre-recording job still has its earlier run but no saved checkout. Its reply must not invent one.
        legacy = self.h.job(c)
        legacy.pop("checkout_branch")
        (self.h.job_dir(c) / "job.json").write_text(json.dumps(legacy))
        self.h.agent("reply", c, "continue the legacy job")
        self.h.wait(c)
        self.assertEqual(self.h.job(c)["turn"], 3)
        self.assertNotIn("checkout_branch", self.h.job(c))

    def test_missing_harness_cli_fails_the_job_not_the_server(self):
        self.h.register()
        self.h.env["CLAUDE_BIN"] = str(self.h.tmp / "no-such-claude")
        self.h.start()
        i = self.h.delegate("explorer", "claude-code", "m", "t")
        self.h.wait(i)
        self.assertEqual(self.h.status(i), "failed")
        self.assertIn("cannot run", self.h.result(i))
        self.assertIsNone(self.h.server.poll())  # still serving
        j = self.h.delegate("explorer", "codex", "m", "t")
        self.h.wait(j)
        self.assertEqual(self.h.status(j), "done")

    def test_a_second_server_refuses_to_start(self):
        self.h.start()
        r = subprocess.run([sys.executable, str(AGENT), "server", "run"], env=self.h.env, capture_output=True,
                           text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("another server is running", r.stderr)
        self.assertIsNone(self.h.server.poll())

    def test_agent_commits_use_the_project_identity_not_the_global_profile(self):
        import subprocess
        g = lambda *x: subprocess.run(["git", "-C", str(self.h.repo), *x], check=True, capture_output=True, text=True,
                                      env=self.h.git_env).stdout.strip()
        # the repo's own config says somebody else (as after a GitKraken profile switch)
        g("config", "user.email", "work@company.example"); g("config", "user.name", "Work Profile")
        self.h.start()
        imp = self.h.delegate("implementer", "codex", "m", "COMMITME", "--branch", "feat/id")
        self.h.wait(imp)
        self.assertEqual(self.h.status(imp), "done", self.h.result(imp))
        self.assertEqual(g("log", "-1", "--format=%an <%ae> / %cn <%ce>", "feat/id"),
                         "Project Agent <agent@project.example> / Project Agent <agent@project.example>")
        # no address in the project: implementers are held, read-only roles run
        cfg = self.h.hub / "config" / "projects" / "repo.json"
        c = json.loads(cfg.read_text()); c.pop("git_email"); cfg.write_text(json.dumps(c))
        imp2 = self.h.delegate("implementer", "codex", "m", "COMMITME", "--branch", "feat/id2")
        exp = self.h.delegate("explorer")
        self.h.wait(imp2, exp)
        self.assertEqual((self.h.status(imp2), self.h.status(exp)), ("blocked", "done"))
        self.assertIn("has no git_email", self.h.result(imp2))
        self.assertIn("PROBLEM: git identity", (self.h.hub / "logs" / "repo" / "global_log.md").read_text())

    def test_required_signing_blocks_unless_allowed(self):
        import subprocess
        subprocess.run(["git", "-C", str(self.h.repo), "config", "commit.gpgSign", "true"], check=True, env=self.h.git_env)
        self.h.start()
        imp = self.h.delegate("implementer", "codex", "m", "do it", "--branch", "feat/y")
        self.h.wait(imp)
        self.assertEqual(self.h.status(imp), "blocked")
        self.assertIn("gpgSign", self.h.result(imp))
        self.assertIn("--signing later", self.h.result(imp))
        self.h.agent("project", "set", "repo", "--signing", "agent")
        imp2 = self.h.delegate("implementer", "codex", "m", "do it", "--branch", "feat/z")
        self.h.wait(imp2)
        self.assertEqual(self.h.status(imp2), "done")

    def test_a_reply_held_back_by_the_server_is_delivered_later(self):
        import subprocess
        cfg = lambda *x: subprocess.run(["git", "-C", str(self.h.repo), "config", *x], check=True, env=self.h.git_env)
        self.h.start()
        imp = self.h.delegate("implementer", "codex", "m", "do it", "--branch", "feat/q")
        self.h.wait(imp)
        cfg("commit.gpgSign", "true")
        self.h.agent("reply", imp, "FIRST-MSG")
        self.h.wait(imp)
        self.assertEqual(self.h.status(imp), "blocked")  # held before the turn ran
        self.assertTrue((self.h.job_dir(imp) / "pending_reply.json").exists())
        cfg("--unset", "commit.gpgSign")
        self.h.agent("reply", imp, "SECOND-MSG")
        self.h.wait(imp)
        self.assertEqual(self.h.status(imp), "done")
        prompt = self.h.calls("codex")[-1]["argv"][-1]
        self.assertIn("FIRST-MSG", prompt)
        self.assertIn("SECOND-MSG", prompt)
        self.assertEqual(len(list((self.h.job_dir(imp) / "history").glob("turn-*-request.md"))), 1)

    def test_a_second_reply_before_the_first_ran_is_refused(self):
        imp = self.h.delegate("explorer", "codex", "m", "x")
        self.h.start(); self.h.wait(imp); self.h.stop()
        self.h.agent("reply", imp, "one")
        r = self.h.agent("reply", imp, "two", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("job is queued", r.stderr)

    def test_status_comes_from_the_last_status_line(self):
        self.h.start()
        i = self.h.delegate(task="QUOTEBLOCK")
        self.h.wait(i)
        self.assertEqual(self.h.status(i), "done")

    def test_an_old_signing_approval_survives_other_settings(self):
        p = self.h.hub / "config" / "projects" / "repo.json"
        cfg = json.loads(p.read_text())
        cfg.pop("signing", None)
        p.write_text(json.dumps({**cfg, "allow_signing": True}))
        self.h.agent("project", "set", "repo", "--parallel", "3")
        cfg = json.loads(p.read_text())
        self.assertEqual((cfg.get("signing"), "allow_signing" in cfg), ("agent", False))

    def test_broken_git_config_blocks_writing_jobs(self):
        (self.h.tmp / "gitconfig").write_text("[gpg]\n\tformat = \n")  # what a GitKraken profile switch left
        self.h.start()
        imp = self.h.delegate("implementer", "codex", "m", "do it", "--branch", "feat/x")
        self.h.wait(imp)
        self.assertEqual(self.h.status(imp), "blocked")
        self.assertIn("every commit would fail", self.h.result(imp))
        self.assertIn("gpg.format", self.h.result(imp))

    def test_read_only_check_ignores_changes_by_a_concurrent_writer(self):
        self.h.env["FAKE_SLOW"] = "3"
        self.h.start()
        rev = self.h.delegate("reviewer", "codex", "m", "SLOWME")  # read-only, in the repo itself
        self.assertTrue(self.h.wait_status(rev, "running"))
        imp = self.h.delegate("implementer", "agy", "m", "WRITEME")  # writes in the same directory
        self.h.wait(rev, imp)
        self.assertEqual((self.h.status(imp), self.h.status(rev)), ("done", "done"))
        self.assertNotIn("read-only role changed", self.h.result(rev))

    def test_tracker_role_only_for_work_projects_and_the_project_owner(self):
        r = self.h.agent("delegate", "tracker", "--repo", self.h.repo, "--harness", "codex", "--model", "m",
                         "--task", "pull ABC-1", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("work projects only", r.stderr)
        work = self.h.make_repo("w", remote="git@github.com:example-labs/w.git")
        self.h.agent("project", "add", work)
        self.h.start()
        ok = self.h.agent("delegate", "tracker", "--repo", work, "--harness", "codex", "--model", "m",
                          "--task", "pull ABC-1").stdout.strip()
        self.h.wait(ok)
        self.assertEqual(self.h.status(ok), "done")
        self.assertIn("# Skill", (self.h.job_dir(ok) / "prompt.md").read_text())
        self.assertIn("Atlassian MCP", (self.h.job_dir(ok) / "prompt.md").read_text())
        r = self.h.agent("delegate", "tracker", "--repo", work, "--harness", "codex", "--model", "m",
                         "--task", "pull ABC-1", check=False, env={"AGENT_JOB_ID": ok})
        self.assertIn("project-owner only", r.stderr)
        r = self.h.agent("delegate", "tracker", "--repo", work, "--harness", "claude-code", "--model", "m",
                         "--task", "pull ABC-1", check=False)
        self.assertIn("work repositories", r.stderr)

    def test_job_held_before_start_resumes_with_reply(self):
        (self.h.tmp / "gitconfig").write_text("[gpg]\n\tformat = \n")
        self.h.start()
        imp = self.h.delegate("implementer", "codex", "m", "do it", "--branch", "feat/x")
        self.h.wait(imp)
        self.assertEqual((self.h.status(imp), self.h.job(imp)["turn"]), ("blocked", 0))
        (self.h.tmp / "gitconfig").write_text("")  # the user fixed the profile
        self.h.agent("reply", imp, "Git config repaired, go on.")
        self.h.wait(imp)
        job = self.h.job(imp)
        self.assertEqual((self.h.status(imp), job["turn"], job["not_started"]), ("done", 1, False))
        prompt = (self.h.job_dir(imp) / "prompt.md").read_text()
        self.assertIn("# Task", prompt.replace("## Task", "# Task"))
        self.assertIn("Git config repaired, go on.", prompt)
        argv = [c["argv"] for c in self.h.calls("codex")][-1]
        self.assertNotIn("resume", argv[:2])

    def ssh_signing_repo(self, repo):
        import subprocess
        key = self.h.tmp / "signkey"
        if not key.exists():
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        for k, v in (("gpg.format", "ssh"), ("user.signingkey", str(key)), ("commit.gpgSign", "true")):
            subprocess.run(["git", "-C", str(repo), "config", k, v], check=True, env=self.h.git_env)

    def test_signing_later_lets_agents_commit_unsigned(self):
        import subprocess
        self.ssh_signing_repo(self.h.repo)
        subprocess.run(["git", "-C", str(self.h.repo), "config", "gpg.ssh.program", "/usr/bin/false"], check=True,
                       env=self.h.git_env)  # any attempt to sign fails
        self.h.agent("project", "set", "repo", "--signing", "later")
        self.h.start()
        imp = self.h.delegate("implementer", "codex", "m", "COMMITME", "--branch", "feat/x")
        self.h.wait(imp)
        self.assertEqual(self.h.status(imp), "done", self.h.result(imp))
        self.assertIn("commit exit 0", self.h.result(imp))
        self.assertIn("# Commit signing", (self.h.job_dir(imp) / "prompt.md").read_text())
        call = [c for c in self.h.calls("codex") if "COMMITME" in " ".join(c["argv"])][-1]
        self.assertEqual(call["git_config_count"], "3")
        body = subprocess.run(["git", "-C", str(self.h.repo), "cat-file", "commit", "feat/x"], capture_output=True,
                              text=True, env=self.h.git_env).stdout
        self.assertNotIn("gpgsig", body)
        orch = self.h.delegate("orchestrator")
        self.h.wait(orch)
        self.assertIn("agent resign repo --branch", (self.h.job_dir(orch) / "prompt.md").read_text())

    def test_resign_signs_unpushed_commits_and_refuses_pushed_ones(self):
        import subprocess
        g = lambda *a, cwd=self.h.repo: subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True,
                                                       text=True, env=self.h.git_env).stdout.strip()
        base = g("rev-parse", "--abbrev-ref", "HEAD")
        g("checkout", "-qb", "feat/s")
        for n in (1, 2):
            (self.h.repo / f"f{n}.txt").write_text(str(n)); g("add", "."); g("commit", "-qm", f"feat: {n}")
        g("checkout", "-q", base)
        self.ssh_signing_repo(self.h.repo)
        r = self.h.agent("resign", "repo", "--branch", "feat/s", "--onto", base, "--yes")
        self.assertIn("re-signed feat/s", r.stdout)
        for rev in ("feat/s", "feat/s~1"):
            self.assertIn("gpgsig", g("cat-file", "commit", rev))
        self.assertEqual(g("rev-list", "--count", f"{base}..feat/s"), "2")
        remote = self.h.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, env=self.h.git_env)
        g("remote", "add", "origin", str(remote)); g("push", "-q", "origin", "feat/s")
        r = self.h.agent("resign", "repo", "--branch", "feat/s", "--onto", base, "--yes", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("already on a remote", r.stderr)

    def test_resign_linearizes_merges_and_refuses_unsafe_histories(self):
        import subprocess
        repo = self.h.repo
        g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True,
                                      env=self.h.git_env).stdout.strip()
        base = g("rev-parse", "--abbrev-ref", "HEAD")
        put = lambda f, text, msg: ((repo / f).write_text(text), g("add", "."), g("commit", "-qm", msg))
        put("shared.txt", "orig\n", "chore: shared")

        def branch(b, mine, theirs, how="clean"):  # b: a commit, main: a commit, main merged into b, b: one more
            g("checkout", "-qb", b, base); put(*mine, "feat: one")
            g("checkout", "-q", base); put(*theirs, "chore: main moves")
            g("checkout", "-q", b)
            if how == "conflict":
                subprocess.run(["git", "-C", str(repo), "merge", "-q", base], capture_output=True, env=self.h.git_env)
                (repo / "shared.txt").write_text("resolved\n"); g("add", "."); g("commit", "-qm", "merge main")
            else:
                g("merge", "-q", "--no-ff", "--no-commit", base)
                if how == "evil":
                    (repo / "evil.txt").write_text("extra\n"); g("add", ".")
                g("commit", "-qm", "merge main")
            put(f"{b.replace('/', '-')}-2.txt", "2\n", "feat: two")
            g("checkout", "-q", base)
            return g("rev-parse", b)

        a = branch("feat/a", ("a.txt", "a\n"), ("ma.txt", "m\n"))
        bc = branch("feat/b", ("shared.txt", "branch\n"), ("shared.txt", "main\n"), "conflict")
        c = branch("feat/c", ("c.txt", "c\n"), ("mc.txt", "m\n"), "evil")
        g("checkout", "-qb", "feat/d", base); put("d.txt", "d\n", "feat: d")
        g("checkout", "-qb", "feat/e", base); put("e.txt", "e\n", "feat: e"); g("checkout", "-q", "feat/a")
        e = g("rev-parse", "feat/e")
        self.ssh_signing_repo(repo)
        g("config", "rebase.rebaseMerges", "true")  # --no-rebase-merges overrides it
        resign = lambda b: self.h.agent("resign", "repo", "--branch", b, "--onto", base, "--yes", check=False)
        no_leftovers = lambda: (self.assertEqual(g("worktree", "list", "--porcelain").count("worktree "), 1),
                                self.assertEqual(list((self.h.hub / "state" / "run").glob("resign-*")), []))
        r = resign("feat/a")  # checked out in the user's repo
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("1 merge commit(s): linearized", r.stdout)
        self.assertEqual(g("rev-list", "--merges", f"{base}..feat/a"), "")
        self.assertEqual(g("rev-list", "--count", f"{base}..feat/a"), "2")
        for rev in ("feat/a", "feat/a~1"):
            self.assertIn("gpgsig", g("cat-file", "commit", rev))
        self.assertEqual(g("rev-parse", "feat/a^{tree}"), g("rev-parse", f"{a}^{{tree}}"))
        self.assertEqual((g("status", "--porcelain"), g("rev-parse", "HEAD")), ("", g("rev-parse", "feat/a")))
        no_leftovers()
        for b, old, why in (("feat/b", bc, "failed (see git above); nothing changed"),
                            ("feat/c", c, "would change the branch's files")):
            r = resign(b)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(why, r.stderr)
            self.assertEqual(g("rev-parse", b), old)
            no_leftovers()
        self.assertIn("without merge commits", resign("feat/b").stderr)
        hook = Path(g("rev-parse", "--path-format=absolute", "--git-common-dir")) / "hooks" / "post-rewrite"  # moves the branch mid-resign
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ngit update-ref refs/heads/feat/d {a}\n"); hook.chmod(0o755)
        r = resign("feat/d")
        hook.unlink()
        self.assertIn("refused: feat/d moved meanwhile; nothing changed", r.stderr)
        self.assertEqual(g("rev-parse", "feat/d"), a)
        no_leftovers()
        hook.write_text(f"#!/bin/sh\ngit update-ref refs/remotes/origin/feat/e {e}\n"); hook.chmod(0o755)  # pushed meanwhile
        r = resign("feat/e")
        hook.unlink()
        self.assertIn("refused: commits of feat/e are already on a remote", r.stderr)
        self.assertEqual(g("rev-parse", "feat/e"), e)
        no_leftovers()

    def test_commit_messages_are_checked_for_body_and_attribution(self):
        self.h.start()
        ids = {k: self.h.delegate("implementer", "codex", "m", k, "--branch", f"feat/{k.lower()}")
               for k in ("COMMITME-BODY", "COMMITME-ATTR", "COMMITME")}
        self.h.wait(*ids.values())
        self.assertNotIn("SERVER:", self.h.result(ids["COMMITME-BODY"]))
        self.assertIn("attribution lines", self.h.result(ids["COMMITME-ATTR"]))
        self.assertIn("without a description body", self.h.result(ids["COMMITME"]))
        self.assertTrue(all(self.h.status(i) == "done" for i in ids.values()))
        imp = self.h.delegate("implementer", "claude-code", "sonnet", "x", "--branch", "feat/c")
        self.h.wait(imp)
        argv = [c["argv"] for c in self.h.calls("claude")][-1]
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual((settings["includeCoAuthoredBy"], settings["attribution"]), (False, {"commit": "", "pr": ""}))

    def test_routing_picks_by_priority_and_falls_back_on_quota(self):
        self.h.start()
        e1 = self.h.route("explorer")
        self.h.wait(e1)
        j = self.h.job(e1)
        self.assertEqual((j["harness"], j["model"], self.h.status(e1)), ("claude-code", "claude-sonnet-5-5", "done"))
        self.h.harness_down("claude")
        e2 = self.h.route("explorer")
        self.h.wait(e2)
        j = self.h.job(e2)
        self.assertEqual((j["harness"], j["model"], self.h.status(e2)), ("agy", "gemini-4-hydrogen-high", "done"))
        self.assertIn("SERVER: routed after harness failures", self.h.result(e2))
        self.assertIn("quota", self.h.result(e2))
        self.assertTrue(list((self.h.job_dir(e2) / "history").glob("fallback1-*")))
        shown = self.h.agent("routing").stdout
        self.assertIn("claude-code", shown.split("Down now:")[1])
        n = len(self.h.calls("claude"))
        e3 = self.h.route("explorer")  # claude-code is marked down: straight to agy, no claude call
        self.h.wait(e3)
        self.assertEqual((self.h.job(e3)["harness"], len(self.h.calls("claude"))), ("agy", n))
        self.assertIn("cleared 1", self.h.agent("routing", "clear", "claude-code").stdout)
        r = self.h.agent("delegate", "explorer", "--repo", self.h.repo, "--harness", "agy", "--task", "x", check=False)
        self.assertIn("both --harness and --model", r.stderr)
        r = self.h.agent("delegate", "explorer", "--repo", self.h.repo, "--slot", "helper", "--task", "x", check=False)
        self.assertIn("no slot helper", r.stderr)

    def test_quota_from_runs_and_agy(self):
        self.h.start()
        a = self.h.delegate("explorer", "claude-code", "sonnet", "x")
        b = self.h.delegate("explorer", "codex", "m", "x")
        self.h.wait(a, b)
        q = json.loads(self.h.agent("quota", "--json").stdout)
        self.assertEqual((q["claude-code"]["windows"]["5h"]["used"], q["claude-code"]["windows"]["7d"]["used"]), (5.0, 11.0))
        self.assertEqual((q["codex"]["windows"]["7d"]["used"], "5h" in q["codex"]["windows"]), (3.0, False))
        self.assertEqual((q["agy"]["windows"]["7d"]["used"], q["agy"]["windows"]["5h"]["used"]), (8.0, 0.0))
        self.assertIn("| claude-code | 5%", self.h.agent("quota").stdout)

    def test_routing_skips_a_harness_with_little_quota_left(self):
        run = self.h.hub / "state" / "run"
        run.mkdir(parents=True, exist_ok=True)
        far = "2099-01-01T00:00:00+00:00"
        (run / "quota.json").write_text(json.dumps({"claude-code": {"as_of": "2026-12-19T10:00:00", "source": "test",
            "windows": {"5h": {"used": 95.0, "resets": far, "status": "allowed"}}}}))
        self.h.start()
        e1 = self.h.route("explorer")
        self.h.wait(e1)
        self.assertEqual((self.h.job(e1)["harness"], self.h.calls("claude")), ("agy", []))
        # a window whose reset time has passed counts as fresh again
        (run / "quota.json").write_text(json.dumps({"claude-code": {"as_of": "2026-12-19T10:00:00", "source": "test",
            "windows": {"5h": {"used": 95.0, "resets": "2020-01-01T00:00:00+00:00", "status": "allowed"}}}}))
        e2 = self.h.route("explorer")
        self.h.wait(e2)
        self.assertEqual(self.h.job(e2)["harness"], "claude-code")

    # ------------------------------------------------------------ machine-local routing.local.json

    def test_routing_output_is_unchanged_without_a_local_file(self):
        """models.md holds `agent routing --markdown` byte for byte (install.sh writes it); the plain table keeps the
        base format, written out here independently of the code that prints it; a local file only adds its header."""
        import re

        from helpers import HUB_SRC
        block = re.search(r"<!-- routing:begin -->\n(.*?)<!-- routing:end -->",
                          (HUB_SRC / "config" / "models.md").read_text(), re.S).group(1)
        r = json.loads((HUB_SRC / "config" / "routing.json").read_text())
        plain = "".join(f"{role + '.' + slot:<20} " + "  →  ".join(
            f"{c['harness']}/{c['model']}" + (f"/{c['effort']}" if c.get("effort") else "") for c in cs) + "\n"
            for role, slots in r["roles"].items() for slot, cs in slots.items())
        out = self.h.agent("routing")
        self.assertEqual((out.stdout, out.stderr), (plain, ""))
        self.assertEqual(self.h.agent("routing", "--markdown").stdout, block)
        local = self.h.hub / "routing.local.json"
        local.write_text(json.dumps(r))  # an exact copy: the header line, no warnings
        self.assertEqual(self.h.agent("routing").stdout,
                         f"Routing: {local} (machine-local; replaces {self.h.hub / 'config' / 'routing.json'})\n{plain}")
        r["roles"]["explorer"]["main"].reverse()
        local.write_text(json.dumps(r))
        self.assertEqual(self.h.agent("routing", "--markdown").stdout, block)  # models.md never shows the local file

    def test_a_local_routing_is_followed_within_the_server_rules(self):
        """routing.local.json replaces routing.json; work-repository bans and quota still apply to its candidates."""
        work = self.h.make_repo("w", remote="git@github.com:example-labs/w.git")
        self.h.register(work)
        local = self.h.hub / "routing.local.json"
        r = json.loads((self.h.hub / "config" / "routing.json").read_text())
        luna, sonnet = {"harness": "codex", "model": "gpt-6-luna"}, {"harness": "claude-code", "model": "claude-sonnet-5-5"}
        r["roles"]["explorer"]["main"] = [luna, sonnet]
        del r["roles"]["tracker"], r["constraints"]["reviewer.third"]
        local.write_text(json.dumps(r))
        shown = self.h.agent("routing").stdout
        self.assertTrue(shown.startswith(f"Routing: {local} (machine-local;"), shown)
        self.assertIn("  warning: no role tracker: routed tracker jobs cannot start\n", shown)
        self.assertIn("  warning: no constraints entry reviewer.third\n", shown)
        self.assertIn("explorer.main        codex/gpt-6-luna  →  claude-code/claude-sonnet-5-5\n", shown)
        self.h.start()
        e1 = self.h.route("explorer")  # the default lists Sonnet first
        self.h.wait(e1)
        self.assertEqual((self.h.job(e1)["harness"], self.h.status(e1)), ("codex", "done"))
        r["roles"]["explorer"]["main"] = [sonnet, luna]
        local.write_text(json.dumps(r))
        e2 = self.h.route("explorer", repo=work)  # claude-code first in the local file, but never in a work repository
        self.h.wait(e2)
        self.assertEqual((self.h.job(e2)["harness"], self.h.status(e2), self.h.calls("claude")), ("codex", "done", []))
        run = self.h.hub / "state" / "run"
        (run / "quota.json").write_text(json.dumps({"claude-code": {"as_of": "2026-12-19T10:00:00", "source": "test",
            "windows": {"5h": {"used": 95.0, "resets": "2099-01-01T00:00:00+00:00", "status": "allowed"}}}}))
        e3 = self.h.route("explorer")  # personal repository, but Claude's quota is nearly used up
        self.h.wait(e3)
        self.assertEqual((self.h.job(e3)["harness"], self.h.calls("claude")), ("codex", []))
        (run / "quota.json").unlink()
        e4 = self.h.route("explorer")
        self.h.wait(e4)
        self.assertEqual(self.h.job(e4)["harness"], "claude-code")

    def test_a_broken_local_routing_never_stops_the_server(self):
        local = self.h.hub / "routing.local.json"
        default_table = self.h.agent("routing").stdout
        overflow = json.dumps({"roles": {"explorer": {"main": []}}, "quota_min_remaining_pct": 10**400})
        for broken, why in (("{", "Expecting property name"),
                            (json.dumps({"roles": {"explorer": {"main": [{"harness": "codex"}]}}}),
                             "roles.explorer.main[0]: model must be a non-empty string"),
                            (overflow, "quota_min_remaining_pct must be a number from 0 to 100")):
            local.write_text(broken)
            out = self.h.agent("routing", check=False)
            self.assertEqual((out.returncode, out.stdout), (1, default_table))
            self.assertIn(f"routing: {local} is not usable: {why}", out.stderr)
        local.write_text(overflow)
        self.h.start()
        e1 = self.h.route("explorer")
        self.h.wait(e1)
        self.assertEqual((self.h.job(e1)["harness"], self.h.status(e1)), ("claude-code", "done"))  # the default
        log = lambda: (self.h.hub / "state" / "run" / "server.log").read_text()
        self.assertEqual(log().count(f"routing: {local} is not usable"), 1)
        r = json.loads((self.h.hub / "config" / "routing.json").read_text())
        r["roles"]["explorer"]["main"] = [{"harness": "agy", "model": "gemini-4-hydrogen-high"}]
        local.write_text(json.dumps(r))  # fixed: followed from the next job on, no restart
        e2 = self.h.route("explorer")
        self.h.wait(e2)
        self.assertEqual((self.h.job(e2)["harness"], self.h.status(e2)), ("agy", "done"))
        self.assertIn(f"routing: using {local}", log())

    def test_two_providers_of_one_harness_are_marked_down_and_quota_checked_apart(self):
        local = self.h.hub / "routing.local.json"
        order = lambda *ps: local.write_text(json.dumps({"roles": {"explorer": {"main": [
            {"harness": "opencode", "provider": p, "model": "mai-code-2", "effort": "high"} for p in ps]}}}))
        runs = lambda p: sum(c["argv"][c["argv"].index("-m") + 1] == f"{p}/mai-code-2#high" for c in self.h.calls("opencode"))
        order("p1", "p2")
        self.h.harness_down("provider-p1")
        self.h.start()
        e1 = self.h.route("explorer")
        self.h.wait(e1)
        self.assertEqual((self.h.status(e1), self.h.job(e1)["provider"], runs("p1"), runs("p2")), ("done", "p2", 1, 1))
        self.assertIn("opencode/p1/mai-code-2/high → quota", self.h.result(e1))
        shown = self.h.agent("routing").stdout
        self.assertRegex(shown, r"explorer\.main +opencode/p1/mai-code-2/high \[down: quota until \d\d:\d\d\]  →  "
                                r"opencode/p2/mai-code-2/high\n")
        self.assertRegex(shown.split("Down now:")[1], r"^\n  opencode@p1 +quota ")
        e2 = self.h.route("explorer")  # p1 is down, p2 is not: no p1 call
        self.h.wait(e2)
        self.assertEqual((self.h.job(e2)["provider"], runs("p1"), runs("p2")), ("p2", 1, 2))
        self.assertIn("cleared 1", self.h.agent("routing", "clear", "opencode@p1").stdout)
        self.h.harness_down("provider-p1", down=False)
        quota = self.h.hub / "state" / "run" / "quota.json"
        for low, other in (("p1", "p2"), ("p2", "p1")):  # the provider out of quota first, both ways round
            order(low, other)
            quota.write_text(json.dumps({f"opencode@{low}": {"as_of": "2026-12-23T10:00:00", "source": "test", "windows": {
                "5h": {"used": 100.0, "resets": "2099-01-01T00:00:00+00:00", "status": "rejected"}}}}))
            before = runs(low), runs(other)
            e = self.h.route("explorer")
            self.h.wait(e)
            self.assertEqual((self.h.status(e), self.h.job(e)["provider"], runs(low), runs(other)),
                             ("done", other, before[0], before[1] + 1))

    def test_a_bare_opencode_pick_keeps_its_default_provider_after_the_default_changes(self):
        (self.h.hub / "routing.local.json").write_text(json.dumps({"roles": {"explorer": {"main": [
            {"harness": "opencode", "model": "mai-code-2"}]}}}))
        self.h.start()
        e1 = self.h.route("explorer")
        self.h.wait(e1)
        self.assertEqual((self.h.status(e1), self.h.job(e1)["provider"]), ("done", "github-copilot"))
        self.h.stop()
        lj = self.h.hub / "local.json"
        lj.write_text(json.dumps({**json.loads(lj.read_text()), "opencode": {"default_provider": "p2"}}))
        self.h.start()
        self.h.agent("reply", e1, "again")
        self.h.wait(e1)
        self.assertEqual(self.h.status(e1), "done")
        self.assertEqual([c["argv"][c["argv"].index("-m") + 1] for c in self.h.calls("opencode")],
                         ["github-copilot/mai-code-2"] * 2)
        self.assertEqual([r["provider"] for r in self.h.job(e1)["runs"]], ["github-copilot"] * 2)

    def test_an_unreachable_local_model_server_falls_back_at_once(self):
        (self.h.hub / "routing.local.json").write_text(json.dumps({"roles": {"explorer": {"main": [
            {"harness": "opencode", "provider": "local", "model": "qwen3-coder:30b"}, {"harness": "codex", "model": "gpt-6-luna"}]}}}))
        self.h.harness_down("provider-local")  # the fake reports ECONNREFUSED, then keeps running for 30 s
        self.h.start()
        t0 = time.time()
        e1 = self.h.route("explorer")
        self.assertEqual(self.h.wait(e1, timeout=15).returncode, 0)
        self.assertLess(time.time() - t0, 15)
        self.assertEqual((self.h.status(e1), self.h.job(e1)["harness"]), ("done", "codex"))
        why = "local model server unreachable (cannot connect)"  # fixed: never the error's text
        self.assertIn(f"opencode/local/qwen3-coder:30b → model: {why}", self.h.result(e1))
        early = (self.h.job_dir(e1) / "history" / "fallback1-result.md").read_text()
        self.assertIn(f"SERVER: stopped early: {why}", early)
        down = self.h.hub / "state" / "run" / "harness_down.json"
        marks = json.loads(down.read_text())
        self.assertEqual((marks["opencode@local/qwen3-coder:30b"]["kind"], marks["opencode@local/qwen3-coder:30b"]["reason"]),
                         ("model", why))
        shown = self.h.agent("routing").stdout
        self.assertRegex(shown.split("Down now:")[1], r"\n  opencode@local/qwen3-coder:30b +model ")
        self.assertIn("| opencode — local | 1 |", self.h.agent("usage", e1).stdout)
        for where, text in (("marks", down.read_text()), ("routing", shown), ("server log", self.server_log()),
                            ("result", self.h.result(e1)), ("stopped run", early), ("wait", self.h.wait(e1).stdout),
                            ("job", (self.h.job_dir(e1) / "job.json").read_text())):
            self.assertNotIn("SENTINEL", text, where)

    def test_a_local_run_that_lost_its_server_after_work_is_not_retried_fresh(self):
        (self.h.hub / "routing.local.json").write_text(json.dumps({"roles": {"explorer": {"main": [
            {"harness": "opencode", "provider": "local", "model": "qwen3-coder:30b"}, {"harness": "codex", "model": "gpt-6-luna"}]}}}))
        self.h.start()
        e1 = self.h.route("explorer", "LOSTCONN")  # a tool call, then the connection error, then exit 1
        self.h.wait(e1)
        self.assertEqual((self.h.status(e1), self.h.job(e1)["harness"], self.h.job(e1)["route"].get("fallbacks") or []),
                         ("failed", "opencode", []))
        self.assertEqual(self.h.calls("codex"), [])
        self.assertFalse((self.h.hub / "state" / "run" / "harness_down.json").exists())

    def test_a_slow_local_model_run_is_never_stopped_early(self):
        self.h.env["FAKE_SLOW"] = "3"
        (self.h.hub / "routing.local.json").write_text(json.dumps({"roles": {"explorer": {"main": [
            {"harness": "opencode", "provider": "local", "model": "qwen3-coder:30b"}]}}}))
        self.h.start()
        e1 = self.h.route("explorer", "LATESESSION")  # prints nothing for 3 s, then answers
        self.h.wait(e1)
        self.assertEqual((self.h.status(e1), self.h.job(e1)["provider"]), ("done", "local"))
        self.assertEqual([c["argv"][c["argv"].index("-m") + 1] for c in self.h.calls("opencode")], ["local/qwen3-coder:30b"])
        self.assertFalse((self.h.hub / "state" / "run" / "harness_down.json").exists())
        self.assertEqual((self.h.job_dir(e1) / "cost").read_text(), "0.0000")  # the fake reports $0.0012

    def test_researcher_pair(self):
        work = self.h.make_repo("w", remote="git@github.com:example-labs/w.git")
        self.h.register(work)
        self.h.start()
        pairs = []
        for repo in (self.h.repo, work):  # personal: Opus + Carbon; work repo (no Claude): Astra + Carbon
            m = self.h.route("researcher", "x", "--branch", "docs/r", repo=repo)
            self.h.wait(m)
            hp = self.h.route("researcher", "x", "--branch", "docs/r", "--slot", "helper", repo=repo)
            self.h.wait(hp)
            pairs.append(tuple(self.h.job(i)["model"] for i in (m, hp)))
            self.assertEqual([self.h.status(i) for i in (m, hp)], ["done", "done"])
        self.assertEqual(pairs, [("claude-opus-5-5", "gemini-4-carbon-high"), ("gpt-6.3-astra", "gemini-4-carbon-high")])
        self.assertIn("research", (self.h.job_dir(m) / "prompt.md").read_text())

    def test_routing_respects_work_repos_and_review_family(self):
        work = self.h.make_repo("w", remote="git@github.com:example-labs/w.git")
        self.h.register(work)
        self.h.start()
        imp = self.h.route("implementer", "x", "--branch", "feat/w", repo=work)
        self.h.wait(imp)
        helper = self.h.route("implementer", "x", "--branch", "feat/w", "--slot", "helper", repo=work)
        self.h.wait(helper)  # Opus first, but Claude never runs in a work repo → Sol
        self.assertEqual([(self.h.job(i)["harness"], self.h.job(i)["model"]) for i in (imp, helper)],
                         [("agy", "gemini-4-neon-high"), ("codex", "gpt-6.2-sol")])
        self.assertFalse(self.h.calls("claude"))
        ex = self.h.route("explorer", "x", repo=work)  # Sonnet first, refused here → agy
        self.h.wait(ex)
        self.assertEqual(self.h.job(ex)["harness"], "agy")
        # implementer on a Gemini model: the second reviewer must not be Gemini (Hydrogen) → next candidate
        imp2 = self.h.delegate("implementer", "agy", "gemini-4-neon-high", "x", "--branch", "feat/r")
        self.h.wait(imp2)
        rv = self.h.route("reviewer", "x", "--branch", "feat/r", "--slot", "second")
        self.h.wait(rv)
        self.assertEqual(self.h.job(rv)["model"], "claude-opus-5-5")
        # nothing usable at all → blocked with the reasons, no harness started
        self.h.harness_down("codex"); self.h.harness_down("agy"); self.h.harness_down("opencode")
        tr = self.h.route("tracker", "pull X-1", repo=work)
        self.h.wait(tr, timeout=60)
        self.assertEqual(self.h.status(tr), "blocked")
        self.assertIn("no usable candidate", self.h.result(tr))
        self.assertEqual(len(self.h.job(tr)["route"]["fallbacks"]), 3)  # codex quota → agy quota → opencode licence

    def test_a_forced_model_fills_the_slot_it_names(self):
        work = self.h.make_repo("w", remote="git@github.com:example-labs/w.git")
        self.h.register(work)
        self.h.env["CLAUDE_BIN"] = str(self.h.tmp / "no-such-claude")  # a forced job whose harness cannot start
        self.h.start()
        imp = self.h.delegate("implementer", "agy", "gemini-4-neon-high", "x", "--branch", "feat/s")
        self.h.wait(imp)
        rv = lambda h, m, slot, repo=self.h.repo: self.h.agent(
            "delegate", "reviewer", "--repo", repo, "--branch", "feat/s", "--slot", slot, "--harness", h, "--model", m,
            "--task", "x", check=False)
        main = rv("codex", "gpt-6.2-sol", "main").stdout.strip()
        jobs_dir = self.h.hub / "state" / "jobs" / "repo"
        n = len(list(jobs_dir.iterdir()))
        for h, m, why in (("opencode", "gpt-6.2-sol", "same model as reviewer.main"),
                          ("agy", "gemini-4-hydrogen-xhigh", "same model family as implementer.main")):
            self.assertIn(f"refused: {h}/{m} breaks a routing rule of reviewer.second ({why})", rv(h, m, "second").stderr)
        self.assertEqual(len(list(jobs_dir.iterdir())), n)  # refused before any job exists
        self.assertIn("claude-code may not work in work repositories",
                      rv("claude-code", "claude-opus-5-5", "second", work).stderr)  # the same ban as without --slot
        self.assertIn("no slot helper for reviewer", rv("codex", "gpt-6.2-sol", "helper").stderr)
        second = rv("opencode", "mai-code-2", "second").stdout.strip()
        self.h.wait(main, second)
        self.assertEqual([self.h.status(i) for i in (main, second)], ["done", "done"])
        self.assertEqual((self.h.job(second)["harness"], self.h.job(second)["route"]), ("opencode", {"slot": "second", "forced": True}))
        third = self.h.route("reviewer", "x", "--branch", "feat/s", "--slot", "third")
        self.h.wait(third)  # MAI is listed first for third, but the forced second holds it
        self.assertEqual(self.h.job(third)["model"], "kimi-k3.1-pro")
        rows = json.loads(self.h.agent("stats", "--json").stdout)
        self.assertTrue(any(x["role"] == "reviewer.second" and "mai-code-2" in x["model"] for x in rows))
        usage = json.loads(self.h.agent("usage", second, "--json").stdout)["by_role"]
        self.assertEqual([x["role"] for x in usage], ["reviewer.second"])  # agent usage, its block and the UI agree
        gone = rv("claude-code", "claude-opus-5-5", "second").stdout.strip()
        self.h.wait(gone)  # failed before it ran: it holds no model, so third may take Opus
        self.assertIn("cannot run", self.h.result(gone))
        late = rv("claude-code", "claude-opus-5-5", "third")
        self.assertEqual((late.returncode, late.stderr), (0, ""))
        self.h.wait(late.stdout.strip())
        redo = self.h.delegate("implementer", "claude-code", "claude-opus-5-5", "x", "--branch", "feat/s", "--slot", "main")
        self.h.wait(redo)  # a newer forced writer that never ran: the Gemini writer's family still counts
        self.assertIn("cannot run", self.h.result(redo))
        self.assertIn("same model family as implementer.main", rv("agy", "gemini-4-hydrogen-xhigh", "second").stderr)
        self.h.harness_down("opencode")  # forced: no fallback to the slot's next candidate
        fourth = rv("opencode", "kimi-k3.1-pro", "third").stdout.strip()
        self.h.wait(fourth)
        self.assertEqual((self.h.status(fourth), self.h.job(fourth)["harness"]), ("failed", "opencode"))

    def test_family_preference_is_inherited_honoured_within_the_rules_and_shown(self):
        import subprocess
        import sys

        from helpers import HUB_SRC
        rf = self.h.hub / "config" / "routing.json"
        r = json.loads(rf.read_text())
        r["projects"] = {"repo": {"implementer": {"main": [{"harness": "agy", "model": "gemini-4-neon-high"},
                                                           {"harness": "claude-code", "model": "claude-opus-5-5"},
                                                           {"harness": "codex", "model": "gpt-6.2-sol"}]}}}
        rf.write_text(json.dumps(r))
        tasks = self.h.hub / "logs" / "repo" / "tasks"
        tasks.mkdir(parents=True)
        tf = tasks / "2026-12-22-f.md"; tf.write_text("# f\n")
        bad = self.h.agent("delegate", "orchestrator", "--repo", self.h.repo, "--prefer", "claude", "--avoid", "claude",
                           "--task", "x", check=False)
        self.assertIn("both preferred and avoided", bad.stderr)
        self.h.start()
        o = self.h.delegate("orchestrator", "codex", "m", "deliver", "--prefer", "claude", "--avoid", "gemini",
                            "--inputs", tf)
        self.h.wait(o)
        self.assertIn("Families: prefer anthropic, avoid google — orchestrator " + o, tf.read_text())
        self.assertIn("# Family preference\n`prefer anthropic, avoid google`", (self.h.job_dir(o) / "prompt.md").read_text())
        env = {"AGENT_JOB_ID": o}  # children name no flags: they inherit the task's setting
        imp = self.h.route("implementer", "x", "--branch", "feat/p", env=env)
        self.h.wait(imp)
        self.assertEqual((self.h.job(imp)["model"], self.h.job(imp)["route"]["by_preference"]), ("claude-opus-5-5", True))
        # reviewer.second: Opus is excluded by the family rule, Hydrogen is avoided → Sol; the result says why
        rv = self.h.route("reviewer", "x", "--branch", "feat/p", "--slot", "second", env=env)
        self.h.wait(rv)
        self.assertEqual(self.h.job(rv)["model"], "gpt-6.2-sol")
        self.assertIn("SERVER: family preference prefer anthropic not honoured for reviewer.second: "
                      "claude-code/claude-opus-5-5/high (same model family as implementer.main)", self.h.result(rv))
        own = self.h.route("explorer", "x", "--prefer", "explorer=gpt", env=env)  # its own kind replaces the task's
        self.h.wait(own)
        self.assertEqual((self.h.job(own)["model"], self.h.job(own)["families"]["avoid"]),
                         ("gpt-6-luna", {"*": ["google"]}))
        out = self.h.wait(o, rv).stdout
        self.assertIn("families: prefer anthropic, avoid google", out)
        self.assertIn(f"{imp} [by preference]", out.split("jobs:")[1])
        self.assertIn(f"{rv} [by preference]", out.split("jobs:")[1])  # Sol over Hydrogen: picked by the avoid
        self.assertIn("not honoured: prefer anthropic not honoured for reviewer.second", out)
        rows = {(x["role"], x["model"]): x for x in json.loads(self.h.agent("stats", "--json").stdout)}
        self.assertEqual(rows[("implementer", "claude-code/claude-opus-5.5")]["by_preference"], 1)  # canonical id
        self.assertIn("| By preference |", self.h.agent("stats").stdout)
        code = (f"import sys,json; sys.path.insert(0,{str(HUB_SRC / 'lib')!r}); from agenthub import web; "
                f"print(json.dumps(web.job_detail('repo', {rv!r})))")
        ui = json.loads(subprocess.run([sys.executable, "-c", code], env=self.h.env, capture_output=True, text=True).stdout)
        self.assertEqual((ui["families"], ui["by_preference"]), ("prefer anthropic, avoid google", True))
        self.assertIn("same model family as implementer.main", ui["preference_note"])
        # Claude out of quota: the fallback keeps the task's setting — Sol, not the avoided Neon listed before it
        self.h.harness_down("claude")
        imp2 = self.h.route("implementer", "x", "--branch", "feat/q", env=env)
        self.h.wait(imp2)
        self.assertEqual((self.h.job(imp2)["model"], self.h.job(imp2)["route"]["by_preference"]), ("gpt-6.2-sol", True))
        self.assertIn("SERVER: routed after harness failures", self.h.result(imp2))
        self.assertIn("prefer anthropic not honoured for implementer.main: claude-code/claude-opus-5-5 (tried)",
                      self.h.result(imp2))
        rows = {(x["role"], x["model"]): x for x in json.loads(self.h.agent("stats", "--json").stdout)}
        self.assertEqual((rows[("implementer", "claude-code/claude-opus-5.5")]["by_preference"],
                          rows[("implementer", "codex/gpt-6.2-sol")]["by_preference"]), (2, 1))  # the failed try counts

    def test_orchestrator_pipeline_reaches_the_prompt(self):
        self.h.start()
        o = self.h.delegate("orchestrator", "codex", "m", "deliver", "--track", "light")
        o2 = self.h.delegate("orchestrator", "codex", "m", "deliver")
        o3 = self.h.delegate("orchestrator", "codex", "m", "deliver", "--pipeline", "explore:2>design:pair > implement > conform > review:triple > fix:3")
        self.h.wait(o, o2, o3)
        p1, p2, p3 = ((self.h.job_dir(i) / "prompt.md").read_text() for i in (o, o2, o3))
        self.assertIn("`implement:single > review:pair > fix:1` — forced by the project-owner", p1)
        self.assertIn("compose one for this task from the blocks", p2)
        self.assertIn("`explore:2 > design:pair > implement:pair > conform > review:triple > fix:3` — forced", p3)
        self.assertIn("## Pipelines", p1)
        self.assertIn(f" check {o}`: it prints the pipeline-rule problems", p1)
        self.assertEqual((self.h.job(o3)["pipeline"], self.h.job(o3)["track"], self.h.job(o)["track"]),
                         ("explore:2 > design:pair > implement:pair > conform > review:triple > fix:3", None, "light"))
        for bad, why in (("implement > fix:1", "followed by a review"), ("review > fix:5", "allowed"),
                         ("explore:2 > deploy", "unknown block"), ("research:pair", "followed by a review"),
                         ("conform > implement > review", "conform goes after an implement block"),
                         ("implement > review > conform", "before its review")):
            r = self.h.agent("delegate", "orchestrator", "--repo", self.h.repo, "--harness", "codex", "--model", "m",
                             "--pipeline", bad, "--task", "x", check=False)
            self.assertIn(why, r.stderr, bad)
        r = self.h.agent("delegate", "explorer", "--repo", self.h.repo, "--track", "light", "--task", "x", check=False)
        self.assertIn("are for orchestrator jobs", r.stderr)

    def test_server_flags_unreviewed_work(self):
        self.h.env["FAKE_SLOW"] = "6"  # the orchestrator outlives its children
        self.h.start()
        o = self.h.delegate("orchestrator", "codex", "m", "SLOWME deliver")
        env = dict(self.h.env, AGENT_JOB_ID=o)
        imp = self.h.agent("delegate", "implementer", "--repo", self.h.repo, "--branch", "feat/a", "--harness", "agy",
                           "--model", "gemini-4-neon-high", "--task", "x", env=env).stdout.strip()
        rs = self.h.agent("delegate", "researcher", "--repo", self.h.repo, "--branch", "docs/b", "--harness", "agy",
                          "--model", "gemini-4-carbon-high", "--task", "x", env=env).stdout.strip()
        self.h.wait(imp, rs)
        rv = self.h.agent("delegate", "reviewer", "--repo", self.h.repo, "--branch", "docs/b", "--harness", "agy",
                          "--model", "gemini-4-hydrogen-xhigh", "--task", "x", env=env).stdout.strip()
        one = self.h.agent("delegate", "implementer", "--repo", self.h.repo, "--branch", "feat/c", "--harness", "agy",
                           "--model", "gemini-4-neon-high", "--task", "x", env=env).stdout.strip()
        self.h.wait(one)
        solo = self.h.agent("delegate", "reviewer", "--repo", self.h.repo, "--branch", "feat/c", "--harness", "codex",
                            "--model", "gpt-6.2-sol", "--task", "x", env=env).stdout.strip()  # one foreign reviewer
        self.h.wait(solo)
        bad = self.h.agent("delegate", "reviewer", "--repo", self.h.repo, "--branch", "feat/a", "--harness", "codex",
                           "--model", "m", "--task", "FAILME", env=env).stdout.strip()  # a failed review does not count
        self.h.wait(rv, bad)
        self.h.wait(o, timeout=90)
        res = self.h.result(o)
        self.assertEqual(self.h.status(bad), "failed")
        self.assertIn(f"implementer {one} on feat/c was reviewed by 1 model(s) of another family", res)
        self.assertIn(f"SERVER: pipeline rule: implementer {imp} on feat/a has no successful review after its last turn",
                      res)
        self.assertIn(f"researcher {rs} on docs/b was reviewed by 0 model(s) of another family than its own (google); "
                      "at least 2 are required", res)

    def test_runs_record_scope_and_heads(self):
        """Review evidence per run: scope (turn 1 full, a reply verifies unless --full) and a head (a writer's after its
        turn, a reviewer's when it started)."""
        self.h.start()
        o = self.h.delegate("orchestrator", "codex", "m", "deliver")
        self.h.wait(o)
        env = dict(self.h.env, AGENT_JOB_ID=o)
        run = lambda role, h, m, task: self.h.agent("delegate", role, "--repo", self.h.repo, "--branch", "feat/ev",
                                                    "--harness", h, "--model", m, "--task", task, env=env).stdout.strip()
        imp = run("implementer", "agy", "gemini-4-neon-high", "COMMITME-BODY")
        self.h.wait(imp)
        rv = run("reviewer", "codex", "gpt-6.2-sol", "x")
        self.h.wait(rv)
        for args in (("verify the fix of F1",), ("review it all again", "--full")):
            self.h.agent("reply", rv, *args, env=env)
            self.h.wait(rv)
        self.h.agent("reply", imp, "BIGCOMMIT fix F1", env=env)
        self.h.wait(imp)
        self.h.agent("reply", imp, "from the owner itself")
        self.h.wait(imp)
        w, r = self.h.job(imp), self.h.job(rv)
        self.assertEqual([(x["turn"], x["scope"]) for x in r["runs"]], [(1, "full"), (2, "verify"), (3, "full")])
        self.assertFalse(any("owner" in x for x in w["runs"] + r["runs"]))  # m1: no owner flag is recorded any more
        self.assertIn("unrecognized arguments: --owner", self.h.agent("reply", imp, "x", "--owner", check=False).stderr)
        self.assertEqual(len({x["head"] for x in w["runs"]}), 2)  # two turns committed
        self.assertEqual(w["runs"][-1]["head"], w["head_after"])
        self.assertEqual({x["head"] for x in r["runs"]}, {w["runs"][0]["head"]})  # every review saw turn 1's head
        hist = self.h.job_dir(rv) / "history"
        self.assertIn("This turn is a verification turn", (hist / "turn-2-request.md").read_text())
        self.assertIn("This turn is a full re-review", (hist / "turn-3-request.md").read_text())

    def test_a_reviewer_verifies_only_after_a_full_review_ended_done(self):
        """M1 (external review): a reviewer's first turn that ended blocked or failed is no full review, so a reply
        without --full is a full review again, in its prompt and its recorded scope; once one ended done, a reply
        verifies."""
        self.h.start()
        o = self.h.delegate("orchestrator", "codex", "m", "deliver")
        self.h.wait(o)
        env = dict(self.h.env, AGENT_JOB_ID=o)
        run = lambda role, h, m, task: self.h.agent("delegate", role, "--repo", self.h.repo, "--branch", "feat/m1",
                                                    "--harness", h, "--model", m, "--task", task, env=env).stdout.strip()
        imp = run("implementer", "agy", "gemini-4-neon-high", "COMMITME-BODY")
        self.h.wait(imp)
        for task, first in (("BLOCKME", "blocked"), ("FAILME", "failed")):
            rv = run("reviewer", "codex", "gpt-6.2-sol", task)
            self.h.wait(rv)
            self.assertEqual(self.h.status(rv), first)
            for msg in ("go on", "verify the fix of F1"):
                self.h.agent("reply", rv, msg, env=env)
                self.h.wait(rv)
            self.assertEqual([(x["turn"], x["status"], x["scope"]) for x in self.h.job(rv)["runs"]],
                             [(1, first, "full"), (2, "done", "full"), (3, "done", "verify")], task)
            hist = self.h.job_dir(rv) / "history"
            self.assertIn("This turn is a full re-review", (hist / "turn-2-request.md").read_text())
            self.assertIn("This turn is a verification turn", (hist / "turn-3-request.md").read_text())

    def test_large_change_needs_three_reviewers(self):
        self.h.register()
        self.h.env["FAKE_SLOW"] = "8"  # the orchestrators outlive their children
        self.h.start()
        results = {}
        for n, slots in ((2, ("main", "second")), (3, ("main", "second", "third"))):
            o = self.h.delegate("orchestrator", "codex", "m", "SLOWME deliver")
            env = dict(self.h.env, AGENT_JOB_ID=o)
            br = f"feat/big{n}"
            imp = self.h.agent("delegate", "implementer", "--repo", self.h.repo, "--branch", br, "--harness", "codex",
                               "--model", "gpt-6.2-sol", "--task", "BIGCOMMIT", env=env).stdout.strip()
            self.h.wait(imp)
            rv = [self.h.agent("delegate", "reviewer", "--repo", self.h.repo, "--branch", br, "--slot", s,
                               "--task", "x", env=env).stdout.strip() for s in slots]
            self.h.wait(*rv)
            self.h.wait(o, timeout=90)
            results[n] = (self.h.result(o), {self.h.job(i)["model"] for i in rv})
        self.assertIn("is a large change (16 files", results[2][0])
        self.assertNotIn("is a large change", results[3][0])
        self.assertEqual(len(results[3][1]), 3)  # three different models

    def test_task_usage_per_provider_and_role(self):
        tasks = self.h.hub / "logs" / "repo" / "tasks"
        tasks.mkdir(parents=True)
        tf = tasks / "2026-12-19-x.md"; tf.write_text("# x\n")
        self.h.start()
        o = self.h.delegate("orchestrator", "codex", "m", "deliver", "--inputs", tf)
        self.h.wait(o)
        env = {"AGENT_JOB_ID": o}
        ids = [self.h.agent("delegate", r, "--repo", self.h.repo, "--harness", h, "--model", m, "--task", "x",
                            env=env).stdout.strip()
               for r, h, m in (("explorer", "agy", "gemini-4-hydrogen-high"), ("reviewer", "claude-code", "claude-opus-5-5"),
                               ("reviewer", "opencode", "mai-code-2"))]
        self.h.wait(*ids)
        self.h.agent("reply", o, "go on"); self.h.wait(o)
        runs = self.h.job(o)["runs"]
        self.assertEqual([r["turn"] for r in runs], [1, 2])
        self.assertEqual((runs[0]["input"], runs[0]["cached"], runs[0]["output"]), (100, 1000, 5))
        s = json.loads(self.h.agent("usage", o, "--json").stdout)
        by = {p["harness"]: p for p in s["by_provider"]}
        self.assertEqual(set(by), {"codex", "agy", "claude-code", "opencode"})
        self.assertEqual((by["codex"]["runs"], by["agy"]["cached"], by["opencode"]["output"]), (2, 50000, 50))
        self.assertEqual((by["claude-code"]["input"], by["opencode"]["cost_usd"]), (1000, 0.0012))
        self.assertEqual({(r["role"], r["runs"]) for r in s["by_role"]},
                         {("orchestrator", 2), ("explorer", 1), ("reviewer", 1)} | {("reviewer", 1)})
        same = json.loads(self.h.agent("usage", tf.name, "--json").stdout)
        self.assertEqual(same["runs"], s["runs"])
        self.assertIn("SERVER: usage of this task", self.h.result(o))
        self.assertIn("| opencode — GitHub Copilot (metered) | 1 |", self.h.result(o))

    def test_ui_data_commits_findings_and_status_line(self):
        import subprocess
        import sys

        from helpers import HUB_SRC
        self.h.start()
        o = self.h.delegate("orchestrator", "codex", "m", "deliver")
        self.h.wait(o)
        env = {"AGENT_JOB_ID": o}
        dl = lambda *x: self.h.agent("delegate", *x, "--repo", self.h.repo, env=env).stdout.strip()
        imp = dl("implementer", "--harness", "agy", "--model", "gemini-4-neon-high", "--branch", "feat/c", "--task", "COMMITME-BODY")
        self.h.wait(imp)
        rv = dl("reviewer", "--harness", "codex", "--model", "gpt-6.2-sol", "--branch", "feat/c", "--task", "FINDINGS")
        self.h.wait(rv)
        head = subprocess.run(["git", "-C", str(self.h.repo), "rev-parse", "--short", "feat/c"], capture_output=True,
                              text=True).stdout.strip()
        (self.h.job_dir(o) / "outcomes.jsonl").write_text("".join(json.dumps(x) + "\n" for x in (
            {"ref": f"{rv}#F2", "outcome": "rejected", "note": "fine"},
            {"ref": f"{rv}#F1", "outcome": "fixed", "by": imp, "commits": [head, "--output=/tmp/x"]},  # named commit
            {"ref": f"{rv}#C1", "outcome": "fixed", "by": imp})))  # only the fixer job: its commits
        b = self.h.delegate("explorer", "codex", "m", "BLOCKME")
        self.h.wait(b)
        code = (f"import sys,json; sys.path.insert(0,{str(HUB_SRC / 'lib')!r}); from agenthub import web, stats, usage, jobs, config; "
                f"p='repo'; print(json.dumps({{'c': web.job_detail(p, {imp!r})['commits'], "
                f"'f': stats.task_findings(p, usage.task_jobs(p, root={o!r})), "
                f"'s': jobs.job_summary(config.JOBS / p / {b!r})['status_line'], 'br': jobs.job_summary(config.JOBS / p / {b!r})['branch']}}))")
        out = json.loads(subprocess.run([sys.executable, "-c", code], env=self.h.env, capture_output=True, text=True).stdout)
        self.assertIn("feat: fake commit", out["c"])
        self.assertIn("committed.txt", out["c"])
        f = {x["ref"]: x for x in out["f"]}
        self.assertEqual((f["F1"]["severity"], f["F1"]["text"], f["F1"]["outcome"]), ("major", "`calc.py:2` — wrong sum", "fixed"))
        self.assertEqual((f["F1"]["commits"], f["F1"]["commits_exact"]), ([{"sha": head, "subject": "feat: fake commit"}], True))
        self.assertEqual(([c["subject"] for c in f["C1"]["commits"]], f["C1"]["commits_exact"]), (["feat: fake commit"], False))
        self.assertEqual(f["F3"]["commits"], [])
        self.assertEqual((f["F2"]["outcome"], f["F2"]["note"], f["F3"]["severity"], f["C1"]["role"]), ("rejected", "fine", "nit", "reviewer"))
        self.assertEqual(out["s"], "STATUS: blocked — fake question")
        cur = subprocess.run(["git", "-C", str(self.h.repo), "symbolic-ref", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(out["br"], cur)  # no --branch: the checked-out branch is shown

    def test_role_stats_from_numbered_findings_and_outcomes(self):
        self.h.start()
        o = self.h.delegate("orchestrator", "codex", "m", "deliver")
        self.h.wait(o)
        env = {"AGENT_JOB_ID": o}
        dl = lambda *x: self.h.agent("delegate", *x, "--repo", self.h.repo, env=env).stdout.strip()
        imp = dl("implementer", "--harness", "agy", "--model", "gemini-4-neon-high", "--branch", "feat/s", "--task", "x")
        self.h.wait(imp)
        r1 = dl("reviewer", "--harness", "codex", "--model", "gpt-6.2-sol", "--branch", "feat/s", "--task", "FINDINGS")
        r2 = dl("reviewer", "--harness", "agy", "--model", "gemini-4-hydrogen-xhigh", "--branch", "feat/s", "--task", "FINDINGS")
        self.h.wait(r1, r2)
        led = self.h.job_dir(o) / "outcomes.jsonl"
        led.write_text("\n".join(json.dumps(x) for x in [
            {"ref": f"{r1}#F1", "outcome": "fixed", "by": imp},
            {"ref": f"{r1}#F2", "outcome": "rejected", "note": "naming is fine"},
            {"ref": f"{r1}#F3", "outcome": "deferred"},
            {"ref": f"{r2}#F1", "outcome": "duplicate", "same_as": f"{r1}#F1"},
        ]) + "\n")
        rows = {(r["role"], r["model"]): r for r in json.loads(self.h.agent("stats", "--json").stdout)}
        sol = rows[("reviewer", "codex/gpt-6.2-sol")]
        self.assertEqual((sol["raised"], sol["valid"], sol["rejected"], sol["unresolved"]),
                         ({"blocker": 0, "major": 2, "minor": 1, "nit": 1}, 2, 1, 1))
        hyd = rows[("reviewer", "agy/gemini-4-hydrogen")]  # canonical model: the effort suffix is not a model
        self.assertEqual((hyd["valid"], hyd["confirmed"], hyd["unresolved"]), (1, 1, 3))
        self.assertEqual(hyd["ids"], ["gemini-4-hydrogen-xhigh"])
        neon = rows[("implementer", "agy/gemini-4-neon")]
        self.assertEqual((neon["against"]["major"], neon["against_valid"]), (3, 2))
        text = self.h.agent("stats").stdout
        self.assertIn("| reviewer | codex/gpt-6.2-sol | 0/2/1/1 | 2 | 1 | 67% |", text)
        self.assertIn("outcomes.jsonl", (self.h.job_dir(o) / "prompt.md").read_text())

    def test_local_services_open_loopback_for_codex(self):
        self.h.agent("project", "set", "repo", "--local-services", "on")
        self.assertIn("local-services=on", self.h.agent("project", "list").stdout)
        self.h.start()
        j = self.h.delegate("implementer", "codex", "m", "do it")
        self.h.wait(j)
        d = self.h.job_dir(j)
        self.assertIn("sandbox_workspace_write.network_access=true", json.dumps(self.h.calls("codex")))
        self.assertIn("# Local services", (d / "prompt.md").read_text())

    def test_reply_works_where_ps_is_forbidden(self):
        """Orchestrators run `agent reply` inside a harness sandbox that refuses ps; it used to crash there."""
        import os
        import sys
        self.h.start()
        j = self.h.delegate("implementer", "codex", "m", "do it", "--branch", "feat/r")
        self.h.wait(j)
        jail = self.h.tmp / "jail"
        jail.mkdir()
        (jail / "ps").write_text("#!/bin/sh\n")  # not executable: running it raises PermissionError
        for tool in ("git", "sh", "env"):
            src = next((Path(x) / tool for x in os.environ["PATH"].split(":") if (Path(x) / tool).exists()), None)
            if src:
                (jail / tool).symlink_to(src)
        r = self.h.agent("reply", j, "fix the findings", env={"PATH": str(jail)})
        self.assertIn("queued for turn 2", r.stdout)
        self.h.wait(j)
        self.assertEqual((self.h.job(j)["turn"], self.h.status(j)), (2, "done"))
        from helpers import HUB_SRC
        code = (f"import sys,json; sys.path.insert(0,{str(HUB_SRC / 'lib')!r}); from agenthub import jobs, config; "
                f"print(json.dumps(jobs.job_summary(config.JOBS / 'repo' / {j!r})['turns']))")
        turns = json.loads(subprocess.run([sys.executable, "-c", code], env=self.h.env, capture_output=True, text=True).stdout)
        self.assertEqual([(x["n"], x["status"]) for x in turns], [(1, "done"), (2, "done")])  # the UI draws one node per turn
        self.assertLessEqual(turns[0]["start"], turns[1]["start"])
        runs = self.h.job(j)["runs"]  # each turn shows its own tokens, not the whole job's
        self.assertEqual([x["tokens"] for x in turns],
                         [sum(sum(r.get(k) or 0 for k in ("input", "cached", "output")) for r in runs if r["turn"] == n)
                          for n in (1, 2)])

    def test_task_status_survives_appended_status_lines(self):
        import sys

        from helpers import HUB_SRC
        sys.path.insert(0, str(HUB_SRC / "lib"))
        from agenthub.web import task_status
        self.assertEqual(task_status("# T\nStatus: in-progress\n\nStatus: escalated\n\nStatus: in-progress\n"), "in-progress")
        self.assertEqual(task_status("# T\nStatus: in-progress\n\nStatus: escalated\n"), "escalated")
        self.assertEqual(task_status("# T\nStatus: done\n\nStatus: in-progress\n"), "done")
        self.assertIsNone(task_status("# T\n"))
        reopened = "# T\nStatus: in-progress\n## Brief\n### Round 1 accepted (project-owner)\n"  # then reopened by a reply
        for tail, want in [("### Round 2 — accepted (project-owner, 2026-12-24)\n", "done"),
                           ("## Acceptance (project-owner, 2026-12-24)\n- Accepted at 10:00\n", "done"),
                           ("## Acceptance (project-owner)\n\n- **Accepted** at 10:00\n", "done"),
                           ("### Round 2 — rejected (project-owner + user)\n", "rejected"),
                           ("Status: reopened\n", "reopened")]:
            self.assertEqual(task_status(reopened + tail), want, tail)
        fresh = "# T\nStatus: in-progress\n"
        for tail in ("## Acceptance (project-owner)\n## Notes\naccepted later\n",  # an empty template
                     "## Acceptance (project-owner)\nApproved design — Option A\n",
                     "### Round 2 — not accepted (project-owner)\n", "## Report\nNot accepted: x (project-owner)\n"):
            self.assertEqual(task_status(fresh + tail), "in-progress", tail)

    def test_ui_shows_the_pipeline_of_a_task(self):
        import subprocess
        import sys

        from helpers import HUB_SRC
        tasks = self.h.hub / "logs" / "repo" / "tasks"; tasks.mkdir(parents=True)
        (tasks / "2026-12-19-a.md").write_text("# A\nTrack: light\n## Report\n")
        (tasks / "2026-12-19-b.md").write_text("# B\n")
        (tasks / "2026-12-19-c.md").write_text("# C\n")
        (tasks / "2026-12-19-d.md").write_text("# D\n## Brief\nx\n### Pipeline\nPipeline: `research:single > review:single` — a"
                                               " short calculation\nPipeline: research:pair > review:pair > fix:1 — numbers disagree\n")
        (tasks / "2026-12-19-e.md").write_text("# E\n### Pipeline\nPipeline: explore:1 > foo:2\n### Track\nlight\n")
        (tasks / "2026-12-19-f.md").write_text("# F\n### Pipeline\nPipeline: explore:1 > foo:2\nPipeline: light\n")
        self.h.start()
        o = self.h.delegate("orchestrator", "codex", "m", "deliver", "--track", "heavy", "--inputs", tasks / "2026-12-19-c.md")
        self.h.wait(o)
        code = (f"import sys,json; sys.path.insert(0,{str(HUB_SRC / 'lib')!r}); from agenthub import web; "
                "print(json.dumps({t['file']: [t['preset'], t['how'], t['changed'], t.get('raw')] for t in web.all_tasks()}))")
        out = json.loads(subprocess.run([sys.executable, "-c", code], env=self.h.env, capture_output=True, text=True).stdout)
        self.assertEqual(out, {"2026-12-19-a.md": ["light", "forced in the brief", False, None],
                               "2026-12-19-b.md": [None, "not chosen yet", False, None],
                               "2026-12-19-c.md": ["heavy", "forced by project-owner", False, None],
                               "2026-12-19-d.md": ["research", "chosen by the orchestrator", True, None],
                               "2026-12-19-e.md": [None, "unknown block 'foo'", False, "explore:1 > foo:2"],
                               "2026-12-19-f.md": ["light", "chosen by the orchestrator", False, None]})

    def test_orchestrator_has_its_own_timeout(self):
        import sys

        from helpers import HUB_SRC
        sys.path.insert(0, str(HUB_SRC / "lib"))
        from agenthub.projects import job_timeout
        cfg = {"timeout_min": 120}
        self.assertEqual((job_timeout(cfg, {"role": "orchestrator"}), job_timeout(cfg, {"role": "implementer"})), (21600, 7200))
        self.assertEqual(job_timeout({**cfg, "orchestrator_timeout_min": 200}, {"role": "orchestrator"}), 12000)
        self.h.agent("project", "set", "repo", "--timeout", "1", "--orchestrator-timeout", "5")
        self.assertIn("timeout=1m orchestrator-timeout=5m", self.h.agent("project", "list").stdout)

    def test_design_approval_reaches_the_orchestrator(self):
        self.h.agent("project", "set", "repo", "--design-approval", "owner")
        self.assertIn("design-approval=owner", self.h.agent("project", "list").stdout)
        self.h.start()
        o1 = self.h.delegate("orchestrator", "codex", "m", "deliver")
        o2 = self.h.delegate("orchestrator", "codex", "m", "deliver", "--design-approval", "user")
        self.h.wait(o1, o2)
        self.assertIn("if it has one, else `owner` (project default)", (self.h.job_dir(o1) / "prompt.md").read_text())
        self.assertIn("`user` (set for this job)", (self.h.job_dir(o2) / "prompt.md").read_text())
        r = self.h.agent("delegate", "explorer", "--repo", self.h.repo, "--design-approval", "user", "--task", "x", check=False)
        self.assertIn("are for orchestrator jobs", r.stderr)

    def test_project_add_is_idempotent(self):
        r = self.h.agent("project", "add", self.h.repo)
        self.assertIn("already registered", r.stdout)

    def test_forged_job_is_rejected(self):
        i = self.h.delegate()
        p = self.h.job_dir(i) / "job.json"
        job = json.loads(p.read_text())
        job["repo"] = "/tmp/somewhere-else"
        p.write_text(json.dumps(job))
        self.h.start()
        self.h.wait(i)
        self.assertEqual(self.h.status(i), "rejected")
        self.assertEqual(self.h.calls(), [], "a rejected job must not start a harness")

    def test_pause_and_resume(self):
        self.h.agent("project", "pause", "repo")
        self.h.start()
        i = self.h.delegate()
        time.sleep(1)
        self.assertEqual(self.h.status(i), "queued")
        self.h.agent("project", "resume", "repo")
        self.assertEqual(self.h.wait(i).returncode, 0)
        self.assertEqual(self.h.status(i), "done")

    def test_project_parallel_limit(self):
        self.h.agent("project", "remove", "repo")
        self.h.register(None, "--parallel", "1")
        self.h.start()
        jobs = [self.h.delegate(task="SLOWME a"), self.h.delegate(task="SLOWME b")]
        end = time.time() + 15
        while time.time() < end and "running" not in [self.h.status(j) for j in jobs]:
            time.sleep(0.1)
        time.sleep(1)
        st = {j: self.h.status(j) for j in jobs}
        self.assertEqual(sorted(st.values()), ["queued", "running"], st)
        first = next(j for j, v in st.items() if v == "running")
        second = next(j for j in jobs if j != first)
        self.h.agent("cancel", first)
        self.assertTrue(self.h.wait_status(second, "running"))
        self.h.agent("cancel", second)

    def test_logs_are_written(self):
        self.h.start()
        i = self.h.delegate()
        self.h.wait(i)
        log = (self.h.hub / "logs" / "repo" / "global_log.md").read_text()
        self.assertIn(i, log)
        self.assertTrue(list((self.h.hub / "logs" / "repo").glob("*/explorer-codex-m.md")))

    # ------------------------------------------------------------ Canvas reports

    def _report_setup(self, real=False):
        """A branch feat/sum, an installed renderer and a server whose sandbox-exec and node are the test doubles
        (helpers.write_doubles); `real`: the real pinned renderer and node, network denial by the preload."""
        g = lambda *a: subprocess.run(["git", "-C", str(self.h.repo), *a], check=True, capture_output=True, text=True,
                                      env=self.h.git_env).stdout.strip()
        g("checkout", "-qb", "feat/sum")
        (self.h.repo / "calc.py").write_text("def add(a, b):\n    return b + a\n")
        g("commit", "-qam", "fix: sum")
        g("checkout", "-q", "-")
        pin = json.loads((self.h.hub / "config" / "canvas.json").read_text())
        vendor = self.h.hub / "vendor" / "context-canvas" / pin["tag"]
        vendor.mkdir(parents=True)
        if real:
            with zipfile.ZipFile(os.environ["AGENT_CANVAS_ZIP"]) as z:
                (vendor / "canvas-build.mjs").write_bytes(z.read("canvas-build.mjs"))
        else:
            (vendor / "canvas-build.mjs").write_bytes(b"// renderer\n")
            (self.h.hub / "config" / "canvas.json").write_text(json.dumps(
                {**pin, "renderer_sha256": hashlib.sha256(b"// renderer\n").hexdigest()}))
        sbx, node, st = write_doubles(self.h.tmp, "deny" if real else None)
        node = shutil.which("node") if real else node
        self.pre = f"import agenthub.report as r; r.SANDBOX_EXEC = {str(sbx)!r}; r.node_path = lambda: {str(node)!r}"
        self.h.start(pre=self.pre)
        return g, st

    def _report(self):
        return self.h.agent("report", "feat/sum", cwd=self.h.repo).stdout.strip()

    def test_agent_report_publishes_once_per_head_and_a_broken_block_keeps_the_version(self):
        g, st = self._report_setup()
        rid = self._report()
        self.assertTrue(self.h.wait_status(rid, "done", 30), self.h.result(rid))
        job, reports = self.h.job(rid), self.h.hub / "state" / "reports" / "repo"
        self.assertEqual((job["role"], job["branch"], job["route"]["slot"], [Path(i).name for i in job["inputs"]]),
                         ("reporter", "feat/sum", "main", ["facts.json"]))
        self.assertIn("published the Canvas report of feat/sum: http://127.0.0.1:", self.h.result(rid))
        pub = reports / rid
        self.assertEqual(sorted(str(p.relative_to(pub)) for p in pub.rglob("*") if p.is_file()),
                         ["en/index.html", "en/review.json", "meta.json", "uk/index.html", "uk/review.json"])
        self.assertNotIn("<script>alert(1)", (pub / "en" / "index.html").read_text())
        self.assertEqual(json.loads((reports / "requests" / f"{rid}.json").read_text())["head"], g("rev-parse", "feat/sum"))
        self.assertIn("already published for", self._report())
        g("checkout", "-q", "feat/sum")
        (self.h.repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        g("commit", "-qam", "fix: order")
        g("checkout", "-q", "-")
        before = {p: p.read_bytes() for p in pub.rglob("*") if p.is_file()}
        (self.h.fake_state / "report-bad").write_text("x")
        rid2 = self._report()
        self.assertTrue(self.h.wait_status(rid2, "blocked", 30), self.h.result(rid2))
        self.assertIn("canvas-report refused: blocks[1].path", self.h.result(rid2))
        self.assertRegex(self.h.result(rid2), r"\nSTATUS: blocked — canvas-report refused")
        self.assertFalse((reports / rid2).exists())
        self.assertEqual({p: p.read_bytes() for p in pub.rglob("*") if p.is_file()}, before)
        self.assertEqual(self._report(), rid2)  # the blocked one is fixed with agent reply, under the same id
        (self.h.fake_state / "report-bad").unlink()
        self.h.agent("reply", rid2, "REPORTAGAIN with a path of the repository")
        self.assertTrue(self.h.wait_status(rid2, "done", 30), self.h.result(rid2))
        self.assertTrue((reports / rid2 / "uk" / "index.html").exists())
        r = self.h.agent("reply", rid2, "again", check=False)
        self.assertIn("already published (versions are immutable)", r.stderr)
        r = self.h.agent("report", "feat/sum", cwd=self.h.repo, env={"AGENT_JOB_ID": rid}, check=False)
        self.assertIn("project-owner", r.stderr)
        self.assertIn("give an orchestrator id", self.h.agent("report", rid, check=False).stderr)
        self.assertIn("no local branch", self.h.agent("report", "feat/none", cwd=self.h.repo, check=False).stderr)

    def _stages(self, rid):
        rec = json.loads((self.h.hub / "state" / "reports" / "repo" / "requests" / f"{rid}.json").read_text())
        return rec["pair"]

    def test_report_stages_run_in_order_before_the_reporter_as_its_children(self):
        self._report_setup()
        rid = self._report()
        self.assertTrue(self.h.wait_status(rid, "done", 90), self.h.result(rid))
        ids = self._stages(rid)
        kids = [self.h.job(i) for i in ids]
        self.assertEqual([(k["role"], k["route"]["slot"], k["parent"], self.h.status(k["id"])) for k in kids], [
            ("reviewer", "main", rid, "done"), ("reviewer", "second", rid, "done"), ("architect", "main", rid, "done"),
            ("architect", "helper", rid, "done"), ("reviewer", "third", rid, "done")])
        # helper and job 5 of other families than the architect, job 5 apart from the recheck and the helper
        self.assertEqual([f"{k['harness']}/{k['model']}" for k in kids], [
            "codex/gpt-6.2-sol", "agy/gemini-4-neon-xhigh", "claude-code/claude-opus-5-5", "codex/gpt-6.3-astra",
            "opencode/mai-code-2"])
        runs = [(k["started"], k["finished"]) for k in kids] + [(self.h.job(rid)["started"], None)]
        for (_, end), (start, _) in zip(runs, runs[1:], strict=False):  # each starts after the one before it ended
            self.assertLessEqual(end, start)
        self.assertEqual({k["workdir"] for k in kids}, {str(self.h.repo)})  # the checkout, no worktree
        facts = json.loads((self.h.job_dir(rid) / "facts.json").read_text())
        self.assertEqual([(p["id"], p["proposed_by"], p["verdict"], p["verdict_by"]) for p in facts["review"]["problems"]],
                         [("P1", "reviewer.main · codex/gpt-6.2-sol", "dispute", "reviewer.second · agy/gemini-4-neon"),
                          ("P2", "reviewer.second · agy/gemini-4-neon", "agree",
                           "reviewer.third · opencode/mai-code-2")])
        self.assertEqual([(s["id"], s.get("corrected_by"), s["verdict"]) for s in facts["suggestions"]["items"]],
                         [("S1", "architect.helper · codex/gpt-6.3-astra", "dispute"), ("S2", None, "agree")])
        doc = json.loads((self.h.hub / "state" / "reports" / "repo" / rid / "en" / "review.json").read_text())
        items = {b["label"].split(" · ")[0]: b for b in doc["blocks"] if b.get("label", "")[:1] in ("P", "S")}
        self.assertEqual({k: (doc["authors"][b["author"]]["name"], b["badge"]) for k, b in items.items()}, {
            "P1": ("reviewer.main · codex/gpt-6.2-sol", "major · disputed"),
            "P2": ("reviewer.second · agy/gemini-4-neon", "nit · agreed"),
            "S1": ("architect.main · claude-code/claude-opus-5.5", "medium · disputed"),
            "S2": ("architect.helper · codex/gpt-6.3-astra", "small · agreed")})
        self.assertIn("<script>", json.dumps(facts))  # the stages' hostile text reaches the cards' html escaped only
        self.assertNotIn("<script>", "".join(b.get("html", "") for b in doc["blocks"]))
        self.assertNotIn("[[", "".join(b["html"] for b in items.values()))
        self.assertEqual([b["id"] for b in doc["blocks"] if b["id"][0] == "Z"],  # Z101: calc.py's inline diff
                         ["Z1", "Z101", "Z2", "Z3", "Z4", "Z5"])
        usage = self.h.agent("usage", rid).stdout  # the request's cost includes its stages
        for model in ("gpt-6.2-sol", "gemini-4-neon", "claude-opus-5.5", "gpt-6.3-astra", "mai-code-2"):
            self.assertIn(model, usage)
        self.assertIn(ids[4], self.h.wait(rid).stdout)
        self.h.agent("reply", rid, "REPORTAGAIN once more", check=False)  # published: refused, no stage runs again
        self.assertEqual([self.h.job(i)["turn"] for i in ids], [1] * 5)
        r = self.h.agent("reply", ids[0], "again", check=False)
        self.assertIn("a report stage runs once per report request", r.stderr)

    def test_a_failed_report_stage_leaves_a_published_report_and_a_cancel_skips_the_queued_stages(self):
        self.h.env["FAKE_SLOW"] = "3"
        g, _ = self._report_setup()
        self.h.fake_state.mkdir(parents=True, exist_ok=True)
        (self.h.fake_state / "stage-review").write_text("block")
        rid = self._report()
        self.assertTrue(self.h.wait_status(rid, "done", 90), self.h.result(rid))
        ids = self._stages(rid)
        self.assertEqual([self.h.status(i) for i in ids], ["blocked", "cancelled", "done", "done", "done"])
        self.assertIn("not started — the review is not available (reviewer.main blocked)", self.h.result(ids[1]))
        facts = json.loads((self.h.job_dir(rid) / "facts.json").read_text())
        self.assertEqual((facts["review"], facts["suggestions"]["available"]),
                         ({"available": False, "why": "reviewer.main blocked"}, True))
        self.assertIn("published the Canvas report", self.h.result(rid))
        g("checkout", "-q", "feat/sum")
        (self.h.repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        g("commit", "-qam", "fix: order")
        g("checkout", "-q", "-")
        (self.h.fake_state / "stage-review").write_text("slow")
        rid2 = self._report()
        ids = self._stages(rid2)
        self.assertTrue(self.h.wait_status(ids[0], "running", 30))
        self.h.agent("cancel", rid2)
        self.assertTrue(self.h.wait_status(ids[4], "cancelled", 30), self.h.status(ids[4]))
        self.assertTrue(self.h.wait_status(ids[0], "done", 30))  # the running stage finishes, the queued are skipped
        self.assertEqual([self.h.status(i) for i in ids], ["done", "cancelled", "cancelled", "cancelled", "cancelled"])
        self.assertIn("its report request was cancelled", self.h.result(ids[2]))
        self.assertEqual(self.h.status(rid2), "cancelled")

    def test_a_report_build_runs_beside_other_jobs_survives_a_restart_and_cancels(self):
        g, st = self._report_setup()
        (st / "sleep").write_text("3")
        rid = self._report()
        calls = lambda: sum("harness" not in json.loads(x) for x in (st / "calls.jsonl").read_text().splitlines()) \
            if (st / "calls.jsonl").exists() else 0  # node's calls (the fake harnesses log there too)
        end = time.time() + 60
        while calls() < 2 and time.time() < end:  # the probe ran, the check sleeps: the build is under way
            time.sleep(0.1)
        other = self.h.delegate()
        self.assertTrue(self.h.wait_status(other, "done", 15))
        self.assertEqual(self.h.status(rid), "running")
        self.h.stop()  # the build is cancelled; status stays running; the next server builds again
        self.assertEqual(self.h.status(rid), "running")
        (st / "sleep").unlink()
        self.h.start(pre=self.pre)
        self.assertTrue(self.h.wait_status(rid, "done", 30), self.h.result(rid))
        self.assertEqual(self.h.job(rid)["turn"], 1)  # the agent turn did not run again
        self.assertEqual(list((self.h.hub / "state" / "reports" / ".staging").iterdir()), [])
        g("checkout", "-q", "feat/sum")
        (self.h.repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        g("commit", "-qam", "fix: order")
        g("checkout", "-q", "-")
        (st / "sleep").write_text("30")
        n, rid2 = calls(), self._report()
        while calls() < n + 2 and time.time() < end + 30:
            time.sleep(0.1)
        self.h.agent("cancel", rid2)
        self.assertTrue(self.h.wait_status(rid2, "cancelled", 15), self.h.status(rid2))
        self.assertFalse((self.h.hub / "state" / "reports" / "repo" / rid2).exists())

    def test_a_reload_waits_for_the_cancelled_build_so_no_node_outlives_the_server(self):
        """`agent server reload` while a build has started node but not yet recorded it (held open here by a slow
        Timer, test only): the server joins the build, which then kills node, before it exits."""
        _, st = self._report_setup()
        self.h.stop()
        mark = self.h.tmp / "window"
        hold = ("; import threading as T, types, time, pathlib; n = [0]; r.threading = types.SimpleNamespace(Timer="
                f"lambda *a: (n.append(1), len(n) == 3 and (pathlib.Path({str(mark)!r}).touch(), time.sleep(3)), "
                "T.Timer(*a))[-1])")  # the second node run (the check, after the probe)
        (st / "sleep").write_text("30")
        self.h.start(pre=self.pre + hold)
        self._report()
        calls = lambda: [json.loads(l) for l in (st / "calls.jsonl").read_text().splitlines()] \
            if (st / "calls.jsonl").exists() else []
        end = time.time() + 30
        while not (mark.exists() and len(calls()) >= 2) and time.time() < end:
            time.sleep(0.05)
        pid = calls()[-1]["pid"]
        try:
            self.h.server.send_signal(signal.SIGHUP)
            self.assertEqual(self.h.server.wait(timeout=30), 3)
            self.h.server = None
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            try:
                os.killpg(pid, signal.SIGKILL)  # a node that outlived the server
            except OSError:
                pass

    def test_orchestrators_get_the_task_file_their_task_names(self):
        tdir, other = self.h.hub / "logs" / "repo" / "tasks", self.h.hub / "logs" / "elsewhere" / "tasks"
        for t, n in ((tdir, "2026-12-24-x.md"), (tdir, "2026-12-24-z.md"), (other, "2026-12-24-y.md")):
            t.mkdir(parents=True, exist_ok=True)
            (t / n).write_text("# T\n")
        orch = lambda task, *extra: self.h.agent("delegate", "orchestrator", "--repo", self.h.repo, "--harness", "codex",
                                                 "--model", "m", "--task", task, *extra)
        calc = str(self.h.repo / "calc.py")  # an unrelated explicit input does not stop the inference
        r = orch("Deliver `tasks/2026-12-24-x.md`.", "--inputs", calc, "--prefer", "claude")
        o = r.stdout.strip()
        self.assertEqual(self.h.job(o)["inputs"], [str(tdir / "2026-12-24-x.md"), calc])
        self.assertNotIn("no task file", r.stderr)
        (tdir / "dir.md").mkdir()
        for bad in ("missing.md", "dir.md"):  # an invalid entry in the tasks folder: the named task comes first
            with self.subTest(bad=bad):
                r = orch("Deliver tasks/2026-12-24-x.md", "--inputs", str(tdir / bad))
                self.assertEqual(self.h.job(r.stdout.strip())["inputs"], [str(tdir / "2026-12-24-x.md"), str(tdir / bad)])
        z = tdir / "2026-12-24-z.md"
        (tdir / "link.md").symlink_to(z)
        for bad in (tdir / "link.md", tdir / ".." / "tasks" / z.name):
            with self.subTest(bad=bad):
                r = orch("Deliver tasks/2026-12-24-x.md", "--prefer", "claude", "--inputs", bad)
                self.assertEqual(z.read_text(), "# T\n")
                self.assertEqual(self.h.job(r.stdout.strip())["inputs"], [str(tdir / "2026-12-24-x.md"), str(bad)])
        self.assertIn(f"Families: prefer anthropic — orchestrator {o}", (tdir / "2026-12-24-x.md").read_text())
        r = orch("Deliver tasks/2026-12-24-z.md", "--inputs", str(tdir / "2026-12-24-x.md"))  # given: kept as given
        self.assertEqual(self.h.job(r.stdout.strip())["inputs"], [str(tdir / "2026-12-24-x.md")])
        alias = self.h.tmp / "linked-hub"
        alias.symlink_to(self.h.hub, target_is_directory=True)
        self.h.env["AGENT_HUB"] = str(alias)
        try:
            r = orch("Deliver tasks/2026-12-24-x.md", "--inputs", z)
            self.assertEqual(self.h.job(r.stdout.strip())["inputs"], [str(alias / z.relative_to(self.h.hub))])
        finally:
            self.h.env["AGENT_HUB"] = str(self.h.hub)
        for task in (f"Deliver {other / '2026-12-24-y.md'}", "Deliver tasks/2026-12-24-y.md", "Deliver it"):
            with self.subTest(task=task):
                r = orch(task)
                self.assertIn("warning: no task file of repo in --inputs or named in --task", r.stderr)
                self.assertEqual(self.h.job(r.stdout.strip())["inputs"], [])
        r = self.h.agent("delegate", "explorer", "--repo", self.h.repo, "--harness", "codex", "--model", "m",
                         "--task", "Map tasks/2026-12-24-x.md")  # other roles: unchanged
        self.assertEqual(self.h.job(r.stdout.strip())["inputs"], [])
        self.assertNotIn("no task file", r.stderr)

    def test_task_inference_and_family_notes_do_not_follow_a_redirected_folder(self):
        logs = self.h.hub / "logs"
        other = logs / "elsewhere" / "tasks"
        other.mkdir(parents=True)
        brief = other / "2026-12-24-y.md"
        brief.write_text("# T\n")
        orch = lambda task, *extra: self.h.agent("delegate", "orchestrator", "--repo", self.h.repo, "--harness",
                                                 "codex", "--model", "m", "--task", task, "--prefer", "claude", *extra)
        (logs / "repo").mkdir(parents=True, exist_ok=True)
        for case in ("tasks folder", "project folder"):
            if case == "tasks folder":
                (logs / "repo" / "tasks").symlink_to(other, target_is_directory=True)
            else:
                (logs / "repo").rename(logs / "repo-old")
                (logs / "repo").symlink_to(other.parent, target_is_directory=True)
            with self.subTest(case=case):
                r = orch("Deliver tasks/2026-12-24-y.md")
                self.assertIn("warning: no task file of repo", r.stderr)
                self.assertEqual(self.h.job(r.stdout.strip())["inputs"], [])
                r = orch("Deliver it", "--inputs", logs / "repo" / "tasks" / brief.name)  # the user's attachment: kept
                self.assertEqual(self.h.job(r.stdout.strip())["inputs"], [str(brief)])
                self.assertIn("warning: no task file of repo", r.stderr)
        self.assertEqual(brief.read_text(), "# T\n")  # no family note through the link

    def test_orchestrator_inputs_take_the_project_task_shorthand(self):
        tdir = self.h.hub / "logs" / "repo" / "tasks"
        tdir.mkdir(parents=True)
        for n in ("2026-12-24-x.md", "2026-12-24-z.md"):
            (tdir / n).write_text("# T\n")
        run = lambda role, task, *inputs: self.h.agent("delegate", role, "--repo", self.h.repo, "--harness", "codex",
                                                       "--model", "m", "--task", task, "--inputs", *inputs,
                                                       cwd=self.h.repo)
        r = run("orchestrator", "Deliver it", "tasks/2026-12-24-x.md")  # no such file here: the project's task
        self.assertEqual(self.h.job(r.stdout.strip())["inputs"], [str(tdir / "2026-12-24-x.md")])
        self.assertNotIn("no task file", r.stderr)
        r = run("orchestrator", "Deliver it", "tasks/missing.md")  # no task either: the path, as before
        self.assertEqual(self.h.job(r.stdout.strip())["inputs"], [str(self.h.repo / "tasks" / "missing.md")])
        self.assertIn("warning: no task file of repo", r.stderr)
        local = self.h.repo / "tasks" / "2026-12-24-x.md"
        local.parent.mkdir()
        local.write_text("# a file of the repository\n")
        r = run("orchestrator", "Deliver tasks/2026-12-24-z.md", "tasks/2026-12-24-x.md")  # it exists here: attached
        self.assertEqual(self.h.job(r.stdout.strip())["inputs"], [str(tdir / "2026-12-24-z.md"), str(local)])
        local.unlink()
        local.symlink_to(tdir / local.name)
        r = run("orchestrator", "Deliver tasks/2026-12-24-z.md", "tasks/2026-12-24-x.md")
        self.assertEqual(self.h.job(r.stdout.strip())["inputs"], [str(tdir / "2026-12-24-z.md"), str(local)])
        r = run("explorer", "Map it", "tasks/2026-12-24-z.md")  # other roles: the path, as before
        self.assertEqual(self.h.job(r.stdout.strip())["inputs"], [str(self.h.repo / "tasks" / "2026-12-24-z.md")])

    def test_family_notes_go_to_checked_task_files_only(self):
        tdir = self.h.hub / "logs" / "repo" / "tasks"
        tdir.mkdir(parents=True)
        for n in ("2026-12-24-b.md", "2026-12-24-a.md"):
            (tdir / n).write_text("# T\n")
        (tdir / "dir.md").mkdir()
        given = [tdir / "missing.md", tdir / "dir.md", tdir / "2026-12-24-b.md", tdir / "2026-12-24-a.md"]
        r = self.h.agent("delegate", "orchestrator", "--repo", self.h.repo, "--harness", "codex", "--model", "m",
                         "--task", "Deliver it", "--prefer", "claude", "--inputs", *given)
        o = r.stdout.strip()
        self.assertEqual(self.h.job(o)["inputs"], [str(p) for p in given])  # attachments as given, in order
        self.assertFalse((tdir / "missing.md").exists())  # a family note creates no task file
        self.assertNotIn("could not note the family preference", r.stderr)
        for n in ("2026-12-24-b.md", "2026-12-24-a.md"):
            self.assertEqual((tdir / n).read_text().count(f"Families: prefer anthropic — orchestrator {o}"), 1)

    def test_inputs_edited_during_a_turn_survive_it_and_a_reply(self):
        self.h.env["FAKE_SLOW"] = "2"
        self.h.start()
        i = self.h.delegate("explorer", "codex", "m", "SLOWME look")
        self.assertTrue(self.h.wait_status(i, "running"))
        f, tmp = self.h.job_dir(i) / "job.json", self.h.tmp / "job.json"
        tmp.write_text(json.dumps({**json.loads(f.read_text()), "inputs": ["/hand/edited.md"]}))
        os.replace(tmp, f)  # a hand edit while the turn runs
        self.h.wait(i)
        self.assertEqual((self.h.status(i), self.h.job(i)["inputs"]), ("done", ["/hand/edited.md"]))
        note = self.h.tmp / "note.md"
        note.write_text("x")
        self.h.agent("reply", i, "go on", "--inputs", note)
        self.h.wait(i)
        self.assertEqual((self.h.status(i), self.h.job(i)["turn"], self.h.job(i)["inputs"]), ("done", 2, ["/hand/edited.md"]))
        self.assertIn(f"- {note}", (self.h.job_dir(i) / "history" / "turn-2-request.md").read_text())
        self.assertNotIn(str(note), (self.h.job_dir(i) / "prompt.md").read_text())

    def test_reporters_show_in_the_tasks_of_the_branch_orchestrators(self):
        import socket
        import urllib.request
        with socket.socket() as sk:
            sk.bind(("127.0.0.1", 0)); port = sk.getsockname()[1]
        self.h.env["AGENT_UI_PORT"] = str(port)
        g, _ = self._report_setup()
        tdir, jdir = self.h.hub / "logs" / "repo" / "tasks", self.h.hub / "state" / "jobs"
        tdir.mkdir(parents=True)
        (self.h.hub / "logs" / "else" / "tasks").mkdir(parents=True)
        for f in (tdir / "a.md", tdir / "b.md", tdir / "c.md", self.h.hub / "logs" / "else" / "tasks" / "e.md"):
            f.write_text("# T\n")
        o1, o2, imp, rv, forged = ("20261224-000000-orchestrator-0b01", "20261224-000001-orchestrator-0b02",
                                   "20261224-000100-implementer-0b01", "20261224-000200-reviewer-0b01",
                                   "20261224-000000-orchestrator-0b09")
        common = {"repo": str(self.h.repo), "harness": "codex", "model": "m", "started": "2026-12-24T00:00:00"}
        for p, i, job in [("repo", o1, {"role": "orchestrator", "branch": "feat/sum", "inputs": [
                              str(tdir / "a.md"), str(tdir / "b.md")]}),
                          ("repo", o2, {"role": "orchestrator", "branch": "feat/other", "inputs": [str(tdir / "c.md")]}),
                          ("repo", imp, {"role": "implementer", "parent": o1, "branch": "feat/sum"}),
                          ("repo", rv, {"role": "reviewer", "parent": forged, "branch": "feat/sum"}),
                          ("else", forged, {"role": "orchestrator", "branch": "feat/sum", "inputs": [
                              str(self.h.hub / "logs" / "else" / "tasks" / "e.md")]})]:  # another project's job
            (jdir / p / i).mkdir(parents=True)
            (jdir / p / i / "job.json").write_text(json.dumps({"id": i, "project": p, **common, **job}))
            (jdir / p / i / "status").write_text("done")
        rid = self._report()  # the branch form
        self.assertTrue(self.h.wait_status(rid, "done", 30), self.h.result(rid))
        g("checkout", "-q", "feat/sum")
        (self.h.repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        g("commit", "-qam", "fix: order")
        g("checkout", "-q", "-")
        rid2 = self.h.agent("report", o1).stdout.strip()  # the orchestrator form, for the new head
        self.assertTrue(self.h.wait_status(rid2, "done", 30), self.h.result(rid2))
        for _ in range(50):
            try:
                api = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/jobs", timeout=1).read())
                break
            except OSError:
                time.sleep(0.1)
        by = {j["id"]: j for j in api["jobs"]}
        for r in (rid, rid2):
            with self.subTest(reporter=r):
                self.assertEqual((by[r]["task_file"], by[r]["task_files"], by[r]["parent"]), ("a.md", ["a.md", "b.md"], None))
                self.assertEqual([Path(x).name for x in self.h.job(r)["inputs"]], ["facts.json", "a.md", "b.md"])

    def _long_report(self, real=False):
        """A branch with 100 settled findings (helpers.seed_long_branch) reported and published within the limits:
        duplicates folded and minor findings grouped by the reporter (the fake's canvas_cards), hostile text escaped."""
        self._report_setup(real)
        seed_long_branch(self.h.hub / "state" / "jobs" / "repo", "repo")
        rid = self._report()
        self.assertTrue(self.h.wait_status(rid, "done", 120), self.h.result(rid))
        facts = json.loads((self.h.job_dir(rid) / "facts.json").read_text())
        self.assertEqual((len(facts["findings"]), sum(f["outcome"] is not None for f in facts["findings"])), (103, 100))
        r1, r2 = LONG_RV
        for lang in ("en", "uk"):
            doc = json.loads((self.h.hub / "state" / "reports" / "repo" / rid / lang / "review.json").read_text())
            self.assertGreater(len(doc["blocks"]), 60)
            cards = "".join(b["html"] for b in doc["blocks"] if b["kind"] == "comment")
            for k in (f"{r1}#F1", f"{r2}#F1", f"{r2}#F36", f"{r2}#F16", f"{r2}#F17", f"{r2}#F31", f"{r2}#F35"):
                self.assertIn(f"<b>{k}</b>", cards)  # folded, attached and grouped findings each have a line
            page = (self.h.hub / "state" / "reports" / "repo" / rid / lang / "index.html").read_text()
            self.assertNotIn("<script>alert(1)", page)
            self.assertIn("\\u003cscript>alert(1)", page)

    def _work_report(self, real=False):
        """A work project (origin in work organisation A) whose code and ledger name organisation B and a separate
        configured work folder: published in both languages."""
        local = json.loads((self.h.hub / "local.json").read_text())
        local["work"]["paths"] = [str(self.h.tmp / "labwork")]
        (self.h.hub / "local.json").write_text(json.dumps(local))
        subprocess.run(["git", "-C", str(self.h.repo), "remote", "add", "origin",
                        "git@github.com:example-corp/repo.git"], check=True, env=self.h.git_env)  # organisation A
        g, _ = self._report_setup(real)
        g("checkout", "-q", "feat/sum")
        (self.h.repo / "calc.py").write_text("def add(a, b):  # example-labs, labwork\n    return b + a\n")
        g("commit", "-qam", "fix: name the lab")
        g("checkout", "-q", "-")
        jobs, orch, rv = self.h.hub / "state" / "jobs" / "repo", "20261224-000000-orchestrator-0c01", \
            "20261224-000100-reviewer-0c01"
        common = {"project": "repo", "harness": "codex", "model": "m", "branch": "feat/sum",
                  "started": "2026-12-24T00:00:00"}
        for i, role in ((orch, "orchestrator"), (rv, "reviewer")):
            (jobs / i).mkdir(parents=True)
            (jobs / i / "job.json").write_text(json.dumps({"id": i, "role": role, "parent": None if i == orch else orch,
                                                           **common}))
            (jobs / i / "status").write_text("done")
        (jobs / rv / "result.md").write_text("Summary: x\n- [F1] major `calc.py:1` example-labs order, labwork\n"
                                             "STATUS: done\n")  # the ledger names organisation B and the folder
        (jobs / orch / "outcomes.jsonl").write_text(json.dumps({"ref": f"{rv}#F1", "outcome": "fixed"}) + "\n")
        rid = self._report()
        self.assertTrue(self.h.wait_status(rid, "done", 120), self.h.result(rid))
        for lang in ("en", "uk"):
            doc = json.loads((self.h.hub / "state" / "reports" / "repo" / rid / lang / "review.json").read_text())
            code = "".join(x["text"] for b in doc["blocks"] if b["kind"] == "code"
                           for s in b["segments"] for x in s["lines"])
            cards = "".join(b["html"] for b in doc["blocks"] if b["kind"] == "comment")
            for word in ("example-labs", "labwork"):
                self.assertIn(word, code)
                self.assertIn(word, cards)

    def test_a_work_project_report_names_all_work_organisations_and_folders(self):
        self._work_report()

    def test_a_work_project_report_with_the_real_renderer(self):
        if not os.environ.get("AGENT_CANVAS_ZIP"):
            self.skipTest("needs AGENT_CANVAS_ZIP (the real renderer ZIP)")
        self.assertTrue(shutil.which("node"), "AGENT_CANVAS_ZIP is set, but node is not on PATH")
        self._work_report(real=True)

    def test_agent_report_of_a_long_branch(self):
        self._long_report()

    def test_agent_report_with_the_real_renderer(self):
        if not os.environ.get("AGENT_CANVAS_ZIP"):
            self.skipTest("needs AGENT_CANVAS_ZIP (the real renderer ZIP)")
        self.assertTrue(shutil.which("node"), "AGENT_CANVAS_ZIP is set, but node is not on PATH")
        self._long_report(real=True)


if __name__ == "__main__":
    unittest.main()
