"""Regressions for durable delivery, cancellation and the delegation profile."""

import contextlib
from concurrent.futures import ThreadPoolExecutor
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from assisted import processes, sandbox, storage
from tests import test_application


class Reliability(unittest.TestCase):
    def setUp(self):
        self.fixture = test_application.Application()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.base = self.fixture.base
        self.project = self.fixture.project
        self.root = str(self.project)

    def binary(self, script):
        self.fixture.binary.write_text("#!/usr/bin/python3\n" + script)

    def config(self, entries):
        with (self.base / "config.toml").open("a") as config:
            config.write(entries)

    def wait_for(self, predicate, seconds=5):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if predicate():
                return
            time.sleep(0.02)
        self.fail("Condition did not become true within the test deadline")

    def ready(self, peer, session="session", **args):
        return peer.call("get_ready_findings", project=self.root, session=session, **args)["findings"]

    def impact(self, peer, **args):
        return peer.call("get_impact", project=self.root, **args)

    def test_output_survives_sqlite_write_timeouts_and_reconnect(self):
        self.binary("""
from pathlib import Path
import sys
import time
sys.stdin.read()
Path("child_started").touch()
while not Path("release").exists():
    time.sleep(0.02)
print("completed under the lock")
Path("child_done").touch()
""")
        with self.fixture.peer() as peer:
            task = self.fixture.submit(peer, "read and publish")
            self.wait_for((self.project / "child_started").exists)
            with contextlib.closing(sqlite3.connect(self.base / "ledger.sqlite", isolation_level=None)) as blocker:
                blocker.execute("BEGIN IMMEDIATE")
                pid, = blocker.execute("SELECT pid FROM assistant_tasks WHERE id=?", (task,)).fetchone()
                (self.project / "release").touch()
                self.wait_for((self.project / "child_done").exists)
                pending = self.base / "pending-results" / (task + ".json")
                self.wait_for(pending.is_file)
                self.wait_for(lambda: processes.inspect(pid) is None, seconds=13)
                self.assertTrue(pending.is_file())
                self.assertEqual(json.loads(pending.read_text())["output"], "completed under the lock\n")
                blocker.commit()
        with self.fixture.peer() as resumed:
            result = self.impact(resumed)["tasks"][0]
            self.assertEqual(result["status"], "completed")
            self.assertEqual(self.fixture.result(resumed, task)["output"], "completed under the lock\n")
            self.assertFalse(pending.exists())
            reply = resumed.call("record_verdict", project=self.root, finding_id=task,
                                 decision="useful", reason="Output recovered")
            self.assertEqual(reply["decision"], "useful")

    def test_cancel_waits_for_graceful_exit_and_escalates(self):
        self.binary("""
import signal
import sys
import time
from pathlib import Path

mode = sys.stdin.read()
def cleanup(*_):
    time.sleep(0.65)
    Path("shutdown_complete").touch()
    sys.exit(0)

signal.signal(signal.SIGTERM, cleanup if mode == "graceful" else signal.SIG_IGN)
Path(mode + "_pid").write_text(str(__import__("os").getpid()))
time.sleep(30)
""")
        self.config('access_mode = "trusted"\n')
        for mode in ("graceful", "ignore"):
            with self.subTest(mode=mode), self.fixture.peer() as peer, self.fixture.peer() as other:
                task = self.fixture.submit(peer, mode)
                marker = self.project / (mode + "_pid")
                self.wait_for(lambda: marker.exists() and marker.stat().st_size)
                pid = int(marker.read_text())
                with ThreadPoolExecutor(max_workers=1) as pool:
                    cancellation = pool.submit(peer.call, "cancel_task", project=self.root, task_id=task)
                    self.wait_for(lambda: other.call("task_status", project=self.root, task_id=task)["tasks"][0]
                                  ["status"] == "cancelling")
                    self.assertIsNotNone(processes.inspect(pid))
                    self.assertEqual(cancellation.result()["status"], "cancelled")
                self.assertIsNone(processes.inspect(pid))
                result = self.fixture.result(peer, task)
                self.assertEqual(result["reason"], "cancelled_by_caller")
                if mode == "graceful":
                    self.assertTrue((self.project / "shutdown_complete").is_file())
                else:
                    self.assertEqual(result["exit_code"], -9)

    def test_legacy_child_receives_one_graceful_shutdown_signal(self):
        child = """
import signal
import sys
import time
from pathlib import Path

def cleanup(*_):
    time.sleep(0.65)
    Path("legacy_stopped").touch()
    sys.exit(0)

signal.signal(signal.SIGTERM, cleanup)
Path("legacy_started").touch()
time.sleep(12)
"""
        parent = "import subprocess, sys; subprocess.call([sys.executable, '-c', sys.argv[1]])"
        with subprocess.Popen([sys.executable, "-c", parent, child], cwd=self.project,
                              start_new_session=True) as legacy, self.fixture.peer() as peer:
            self.wait_for((self.project / "legacy_started").exists)
            instance = processes.inspect(legacy.pid)
            task = "0123456789abcdef0123456789abcdef"
            with contextlib.closing(storage.connect(self.base)) as db:
                db.execute("""INSERT INTO assistant_tasks
                              (id, project, session, category, prompt, status, created, pid, process_start)
                              VALUES (?,?,'old','verification','legacy work','running',?,?,?)""",
                           (task, self.root, time.time(), legacy.pid, instance.start))
            reply = peer.call("cancel_task", project=self.root, task_id=task)
            self.assertEqual(reply["status"], "cancelled")
            self.assertTrue((self.project / "legacy_stopped").is_file())

    def test_recorded_cancellation_survives_missing_mcp_signal(self):
        self.config('access_mode = "trusted"\n')
        with self.fixture.peer() as peer:
            task = self.fixture.submit(peer, "wait")
            self.fixture.result(peer, task, target="running")
            with contextlib.closing(sqlite3.connect(self.base / "ledger.sqlite", isolation_level=None)) as db:
                db.execute("UPDATE assistant_task_options SET cancel_requested=? WHERE task=?", (time.time(), task))
        with self.fixture.peer() as resumed:
            self.assertEqual(self.fixture.result(resumed, task)["status"], "cancelled")

    def test_foreign_pid_namespace_is_observed_without_marking_exit_or_signaling(self):
        self.config('access_mode = "trusted"\n')
        with self.fixture.peer() as peer:
            task = self.fixture.submit(peer, "wait")
            self.fixture.result(peer, task, target="running")
            with contextlib.closing(storage.connect(self.base)) as db:
                db.execute("UPDATE assistant_process_context SET identity_scope='another namespace' WHERE task=?",
                           (task,))
                db.execute("UPDATE assistant_tasks SET process_start='a different process' WHERE id=?", (task,))
            self.assertEqual(self.impact(peer)["tasks"][0]["status"], "running")
            self.assertEqual(self.fixture.result(peer, task, target="running")["status"], "running")
            reply = peer.call("cancel_task", project=self.root, task_id=task)
            self.assertEqual(reply["status"], "cancelled")
            self.assertEqual(self.fixture.result(peer, task)["reason"], "cancelled_by_caller")

    def test_concurrent_idempotent_submission_and_acknowledged_delivery(self):
        with self.fixture.peer() as first, self.fixture.peer() as second:
            params = dict(project=self.root, session="origin", category="review", task="independent check",
                          idempotency_key="request-1", independent=False, review_minutes=8, saved_minutes=22)
            with ThreadPoolExecutor(max_workers=2) as pool:
                requests = [pool.submit(client.call, "submit_task", **params) for client in (first, second)]
                original, retried = [request.result() for request in requests]
            task = original["id"]
            self.assertEqual(retried["id"], task)
            conflict = second.call("submit_task", **(params | {"task": "different request"}))
            self.assertEqual(conflict["reason"], "idempotency_conflict")
            self.assertEqual(self.fixture.result(first, task)["status"], "completed")
            self.assertEqual(len(self.impact(first)["tasks"]), 1)
            self.assertEqual(self.ready(second, "other", reliable=True), [])
            self.assertEqual([row["id"] for row in self.ready(second, "other")], [task])
            self.assertEqual([row["id"] for row in self.ready(first, "origin", reliable=True)], [task])
        with self.fixture.peer() as resumed:
            self.assertEqual([row["id"] for row in self.ready(resumed, "replacement", reliable=True,
                                                            source_session="origin")], [task])
            resumed.call("get_finding_details", project=self.root, finding_id=task)
            self.assertEqual(self.ready(resumed, "replacement", reliable=True, source_session="origin",
                                        ack_ids=[task]), [])
            self.assertEqual(self.ready(resumed, "origin", reliable=True), [])
            resumed.call("record_verdict", project=self.root, finding_id=task, decision="useful", reason="Verified",
                         verified_severity="major")
            row = self.impact(resumed)["tasks"][0]
            self.assertEqual((row["independent"], row["review_minutes"], row["saved_minutes"],
                              row["verified_severity"]), (False, 8, 22, "major"))

    def test_credentials_stay_out_of_journal_and_unrelated_environment(self):
        self.fixture.env["APPLICATION_API_KEY"] = "sample-secret-credential"
        self.fixture.env["ALLOWED_TOKEN"] = "project-specific-credential"
        self.config('pass_env = ["ALLOWED_TOKEN"]\n')
        self.binary("""
import json
import os
import sys

assert "APPLICATION_API_KEY" not in os.environ
assert os.environ["ALLOWED_TOKEN"] == "project-specific-credential"
assert os.environ["WORKSPACE_FIXTURE"] == "inherited"
text = sys.stdin.read()
assert "sample-secret-credential" in text
print(json.dumps({"type": "result", "result": text, "is_error": False,
                  "modelUsage": {"fixture-reported-model": {}}}))
print(os.environ["ANTHROPIC_AUTH_TOKEN"], file=sys.stderr)
""")
        with self.fixture.peer() as peer:
            task = self.fixture.submit(peer, "show sample-secret-credential")
            result = self.fixture.result(peer, task)
            self.assertEqual((result["output"], result["error"]), ("show [redacted]", "[redacted]\n"))
            self.assertEqual(result["requested_model"], "fixture-model")
            self.assertEqual(result["reported_models"], ["fixture-reported-model"])
            status = peer.call("get_assisted_status", project=self.root)
            self.assertEqual(status["readiness_scope"], "local")
            self.assertEqual(status["last_execution"]["reported_models"], result["reported_models"])
            peer.call("record_verdict", project=self.root, finding_id=task, decision="useful",
                      reason="fixture-token handled")
        with contextlib.closing(sqlite3.connect(self.base / "ledger.sqlite")) as db:
            row = db.execute("SELECT prompt, output, error FROM assistant_tasks").fetchone()
            self.assertEqual(row, ("show [redacted]", "show [redacted]", "[redacted]\n"))
            self.assertEqual(db.execute("SELECT evidence FROM assistant_verdicts").fetchone()[0], "[redacted] handled")

    def test_workspace_access_allows_tools_and_masks_credentials(self):
        bubblewrap = shutil.which("bwrap")
        if not bubblewrap or not sandbox.usable(bubblewrap):
            self.skipTest("This host does not support workspace isolation")
        self.config('access_mode = "workspace"\n' + f'writable_paths = [{json.dumps(str(self.fixture.second))}]\n')
        private = self.fixture.home / ".ssh"
        private.mkdir()
        (private / "test_key").write_text("mock private key")
        self.binary("""
import errno
from pathlib import Path
import sys
import tempfile
sys.stdin.read()
home = Path.home()
assert not (home / ".ssh/test_key").exists()
assert not (home / "state/coding-plan.key").exists()
Path("workspace-marker").write_text("ok")
(home / "project two/tool-cache").write_text("allowed")
with tempfile.NamedTemporaryFile() as temporary:
    temporary.write(b"working temp")
try:
    (home / "outside-workspace").write_text("this write must fail")
    raise AssertionError("outside-workspace was writable")
except OSError as error:
    assert error.errno in (errno.EROFS, errno.EACCES, errno.EPERM)
print("worktree, configured path and tmp okay")
""")
        with self.fixture.peer() as peer:
            result = self.fixture.result(peer, self.fixture.submit(peer, "workspace probe"))
            self.assertEqual(result["status"], "completed", result)
            self.assertTrue((self.project / "workspace-marker").exists())
            self.assertTrue((self.fixture.second / "tool-cache").exists())
            self.assertFalse((self.fixture.home / "outside-workspace").exists())

    def test_workspace_fallback_is_visible_and_can_be_disabled(self):
        with patch.object(sandbox.shutil, "which", return_value=None):
            mode, binary, warning = sandbox.access({"access_mode": "auto"})
            self.assertEqual((mode, binary), ("trusted", None))
            self.assertIn("bubblewrap", warning)
            with self.assertRaises(storage.Unavailable) as failure:
                sandbox.access({"access_mode": "workspace"})
            self.assertEqual(failure.exception.reason, "workspace_unavailable")

    def test_wide_limits_can_be_configured_and_impact_is_paged(self):
        self.config("max_active_tasks = 1\nmax_stream_bytes = 256\ntask_timeout_seconds = 2\n")
        with self.fixture.peer() as peer:
            slow = self.fixture.submit(peer, "wait")
            refused = peer.call("submit_task", project=self.root, session="session", category="review", task="second")
            self.assertEqual(refused["reason"], "task_capacity")
            self.assertEqual(self.fixture.result(peer, slow)["reason"], "task_timeout")
            large = self.fixture.result(peer, self.fixture.submit(peer, "large"))
            self.assertEqual(large["output"], "x" * 256)
            self.assertTrue(large["output_truncated"])
            first = self.impact(peer, limit=1)
            second = self.impact(peer, limit=1, offset=first["next_offset"])
            self.assertEqual([page["tasks"][0]["id"] for page in (first, second)], [slow, large["id"]])
            self.assertIsNone(second["next_offset"])

    def test_routing_uses_failures_as_well_as_reviews(self):
        with self.fixture.peer() as peer:
            for number in range(3):
                task = self.fixture.submit(peer, f"ok {number}", category="verification")
                self.assertEqual(self.fixture.result(peer, task)["status"], "completed")
                peer.call("record_verdict", project=self.root, finding_id=task, decision="useful", reason="Confirmed")
            self.assertEqual(self.impact(peer)["project_routing"][0]["recommendation"], "prefer_when_relevant")
            for _ in range(3):
                task = self.fixture.submit(peer, "failure", category="verification")
                self.assertEqual(self.fixture.result(peer, task)["status"], "failed")
            routing = self.impact(peer)["project_routing"][0]
            self.assertEqual((routing["useful"], routing["failed"], routing["recommendation"]),
                             (3, 3, "delegate_selectively"))

    def test_deadline_applies_while_a_descendant_keeps_writing_output(self):
        self.config('access_mode = "trusted"\ntask_timeout_seconds = 1\nmax_stream_bytes = 256\n')
        self.binary(r"""
import subprocess
import sys

sys.stdin.read()
child = "import time; end=time.monotonic()+5\nwhile time.monotonic()<end:\n print('x'*4096,flush=True)"
subprocess.Popen([sys.executable, "-c", child])
""")
        with self.fixture.peer() as peer:
            result = self.fixture.result(peer, self.fixture.submit(peer, "writing descendant"))
            self.assertEqual((result["status"], result["reason"]), ("failed", "task_timeout"))

    def test_additive_migration_preserves_old_writers_and_rows(self):
        ledger = self.base / "ledger.sqlite"
        with contextlib.closing(sqlite3.connect(ledger, isolation_level=None)) as old:
            old.executescript("PRAGMA user_version=6; CREATE TABLE old_jobs(value TEXT); INSERT INTO old_jobs VALUES ('keep');")
            old.executescript(storage.SCHEMA)
            with ThreadPoolExecutor(max_workers=2) as pool:
                def connect():
                    with contextlib.closing(storage.connect(self.base)) as db:
                        return db.execute("PRAGMA user_version").fetchone()[0]
                self.assertEqual([future.result() for future in (pool.submit(connect), pool.submit(connect))], [6, 6])
            task = "0123456789abcdef0123456789abcdef"
            old.execute("""INSERT INTO assistant_tasks(id,project,session,category,prompt,status,created,ended,output)
                           VALUES(?,?,'legacy','review','existing','completed',1,2,'old result')""", (task, self.root))
            old.execute("INSERT INTO assistant_verdicts VALUES (?, 'useful', 'older writer', NULL, NULL, 3)", (task,))
            with self.fixture.peer() as peer:
                self.assertEqual(self.fixture.result(peer, task)["output"], "old result")
                self.assertEqual(self.impact(peer)["tasks"][0]["decision"], "useful")
            self.assertEqual(old.execute("SELECT value FROM old_jobs").fetchone()[0], "keep")

    def test_process_probe_distinguishes_denied_access_from_dead_pid(self):
        self.assertIsNone(processes.inspect(2**40))
        with patch.object(processes.Path, "read_text", side_effect=PermissionError("restricted proc")):
            with self.assertRaisesRegex(storage.Unavailable, "restricted proc"):
                processes.inspect(os.getpid())


if __name__ == "__main__":
    unittest.main()
