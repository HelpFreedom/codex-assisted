"""Public-entrypoint tests with a local executable standing in for Claude Code."""

import contextlib
import errno
import json
import os
from pathlib import Path
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from assisted import provider

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "codex-assisted"


class Peer:
    def __init__(self, argv, env, cwd):
        self.proc = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        self.buffer = b""
        self.sequence = 0

    def __enter__(self):
        self.request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                    "clientInfo": {"name": "test", "version": "1"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self

    def __exit__(self, *_):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc.stdout.close()

    def send(self, obj):
        self.proc.stdin.write(json.dumps(obj).encode() + b"\n")

    def request(self, method, params):
        self.sequence += 1
        self.send({"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            while b"\n" not in self.buffer:
                if not select.select([self.proc.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                    raise RuntimeError(f"MCP timed out on {method}")
                data = os.read(self.proc.stdout.fileno(), 65536)
                if not data:
                    raise RuntimeError(f"MCP closed on {method}")
                self.buffer += data
            line, self.buffer = self.buffer.split(b"\n", 1)
            message = json.loads(line)
            if message.get("id") == self.sequence:
                if "error" in message:
                    raise RuntimeError(message["error"])
                return message["result"]
        raise RuntimeError(f"MCP timed out on {method}")

    def call(self, name, **kwargs):
        response = self.request("tools/call", {"name": name, "arguments": kwargs})
        if response.get("isError"):
            raise RuntimeError(response)
        return response["structuredContent"]


class Application(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.base = self.home / "state"
        self.base.mkdir(mode=0o700)
        self.project = self.home / "project one"
        self.project.mkdir()
        self.second = self.home / "project two"
        self.second.mkdir()
        self.binary = self.home / "claude"
        self.binary.write_text("""#!/usr/bin/python3
import json, os, sys, time
from pathlib import Path
prompt = sys.stdin.read()
assert os.environ["ANTHROPIC_BASE_URL"] == "https://api.z.ai/api/anthropic"
assert os.environ["ANTHROPIC_AUTH_TOKEN"] == "fixture-token"
assert "ANTHROPIC_API_KEY" not in os.environ
assert os.environ["WORKSPACE_FIXTURE"] == "inherited"
assert os.environ["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "native-profile-haiku"
assert "ANTHROPIC_DEFAULT_OPUS_MODEL" not in os.environ
assert sys.argv[1:8] == ["--print", "--model", "fixture-model", "--permission-mode", "bypassPermissions", "--no-session-persistence", "--settings"]
assert sys.argv[9:] == ["--output-format", "json"]
assert json.loads(sys.argv[8]) == {"env": {"ANTHROPIC_BASE_URL": "https://api.z.ai/api/anthropic"}, "sandbox": {"enabled": False}}
if prompt.startswith("wait"):
    print("started", flush=True)
    time.sleep(60)
if prompt.startswith("failure"):
    print("provider refused HTTP 401", file=sys.stderr)
    print("partial text")
    sys.exit(23)
if prompt.startswith("write"):
    time.sleep(0.2)
    Path("delegated.txt").write_text("written in project")
if prompt.startswith("large"):
    print("x" * 70000)
else:
    print("# Arbitrary output")
    print("work directory:", os.getcwd())
    print(prompt, end="")
""")
        self.binary.chmod(0o700)
        secret = self.base / "coding-plan.key"
        secret.write_text("fixture-token")
        secret.chmod(0o600)
        (self.base / "config.toml").write_text(
            f"model = 'fixture-model'\nclaude_binary = {json.dumps(str(self.binary))}\n"
            'provider = "mock"\nreserve_percent = 100\nqueue_depth = 1\nworker_timeout = 1\n')
        self.env = dict(os.environ, ASSISTED_HOME=str(self.base), HOME=str(self.home),
                        CODEX_HOME=str(self.home / ".codex"), WORKSPACE_FIXTURE="inherited",
                        ANTHROPIC_API_KEY="other-fixture-token",
                        ANTHROPIC_DEFAULT_HAIKU_MODEL="native-profile-haiku")
        self.env.pop("CODEX_THREAD_ID", None)
        self.env.pop("ANTHROPIC_DEFAULT_OPUS_MODEL", None)

    def peer(self, cwd=None, argv=None):
        return Peer(argv or [sys.executable, str(ENTRY), "mcp"], self.env, cwd or self.project)

    def submit(self, peer, task, project=None, category="investigation"):
        root = str(project or self.project)
        reply = peer.call("submit_task", project=root, session="session", category=category, task=task)
        self.assertEqual(reply["status"], "queued", reply)
        return reply["id"]

    def result(self, peer, task, project=None, *, target=None):
        until = time.monotonic() + 10
        while time.monotonic() < until:
            reply = peer.call("task_status", project=str(project or self.project), task_id=task)["tasks"][0]
            if reply["status"] == target or target is None and reply["status"] not in ("queued", "running"):
                return reply
            time.sleep(0.025)
        self.fail(f"Task did not reach {target or 'a terminal state'}: {reply}")

    def test_plain_text_project_write_and_delivery_after_disconnect(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        (self.project / "dirty file").write_text("untracked")
        with self.peer() as first:
            tools = first.request("tools/list", {})["tools"]
            self.assertEqual(len(tools), 8)
            status = first.call("get_assisted_status", project=str(self.project))
            self.assertEqual(status["status"], "ready")
            self.assertEqual(set(status["network"]), {"ipv4", "ipv6"})
            self.assertIn("advice", status["instructions"])
            task = self.submit(first, "write through Claude\nKeep free-form text")
        with self.peer(cwd=self.second) as second:
            result = self.result(second, task)
            self.assertEqual(result["status"], "completed", result)
            self.assertEqual((self.project / "delegated.txt").read_text(), "written in project")
            self.assertIn("Keep free-form text", result["output"])
            self.assertIn(str(self.project), result["output"])
            inbox = second.call("get_ready_findings", project=str(self.project), session="later")["findings"]
            self.assertEqual([row["id"] for row in inbox], [task])
            self.assertEqual(second.call("get_ready_findings", project=str(self.project), session="later")["findings"], [])
            self.assertEqual(second.call("get_finding_details", project=str(self.project), finding_id=task), result)
            self.assertEqual(second.call("task_status", project=str(self.second), task_id=task)["reason"], "unknown_task")

    def test_errors_cancellation_and_large_output(self):
        with self.peer() as peer:
            bad = self.submit(peer, "failure")
            good = self.submit(peer, "large", project=self.second)
            stopped = self.submit(peer, "wait")
            result = self.result(peer, bad)
            self.assertEqual((result["status"], result["reason"], result["exit_code"], result["error"]),
                             ("failed", "claude_exit", 23, "provider refused HTTP 401\n"))
            self.assertEqual(result["output"], "partial text\n")
            self.assertEqual(len(self.result(peer, good, self.second)["output"]), 70001)
            self.result(peer, stopped, target="running")
            self.assertEqual(peer.call("cancel_task", project=str(self.project), task_id=stopped)["status"], "cancelled")
            self.assertEqual(self.result(peer, stopped)["status"], "cancelled")

    def test_key_unavailable_has_exact_reason(self):
        (self.base / "coding-plan.key").unlink()
        with self.peer() as peer:
            status = peer.call("get_assisted_status", project=str(self.project))
            self.assertEqual(status["reason"], "key_unavailable")
            self.assertIn("No such file", status["error"])
            result = self.result(peer, self.submit(peer, "review"))
            self.assertEqual(result["reason"], "key_unavailable")
            self.assertIn("coding-plan.key", result["error"])

    def test_socket_permission_failure_has_its_os_error(self):
        with patch.object(provider.socket, "socket", side_effect=PermissionError(errno.EPERM, "Operation not permitted")):
            outcome = provider.network_status()
        self.assertEqual(outcome["ipv4"], {"status": "socket_failed", "errno": errno.EPERM,
                                           "error": "[Errno 1] Operation not permitted"})
        self.assertEqual(outcome["ipv6"], outcome["ipv4"])

    def test_feedback_updates_rules_and_old_history_is_retained(self):
        path = self.base / "ledger.sqlite"
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as old:
            old.executescript("PRAGMA user_version=6; CREATE TABLE jobs(id TEXT); INSERT INTO jobs VALUES ('preexisting');")
        with self.peer() as peer:
            tasks = [self.submit(peer, f"review evidence {i}", category="review") for i in range(3)]
            args = {"project": str(self.project), "decision": "useful", "reason": "Confirmed using the project tests"}
            for task in tasks:
                self.assertEqual(self.result(peer, task)["status"], "completed")
                reply = peer.call("record_verdict", finding_id=task, **args)
            self.assertEqual(len(reply["guidance_changes"]), 2)
            repeated = peer.call("record_verdict", finding_id=tasks[2], **args)
            self.assertEqual(repeated["guidance_changes"], [])
            status = peer.call("get_assisted_status", project=str(self.second))
            self.assertEqual(status["global_routing"][0]["recommendation"], "prefer_when_relevant")
            self.assertEqual(status["project"]["routing"], [])
            self.assertIn('Use Z.ai when the task fits these categories: ["review"].', status["instructions"])
            for task in tasks[:2]:
                peer.call("record_verdict", finding_id=task, **(args | {"decision": "not_useful"}))
            status = peer.call("get_assisted_status", project=str(self.project))
            self.assertEqual(status["project"]["routing"][0]["recommendation"], "delegate_selectively")
            self.assertIn('Delegate these categories when there is a specific reason to expect value: ["review"].',
                          status["instructions"])
            results = peer.call("get_impact", project=str(self.project))
            self.assertEqual(len(results["guidance_history"]), 4)
            self.assertEqual(results["tasks"][0]["evidence"], args["reason"])
        with contextlib.closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT id FROM jobs").fetchone()[0], "preexisting")
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)

    def test_global_installer_preserves_managed_user_tool_preferences(self):
        prefix = self.home / "installation"
        command = [sys.executable, str(ROOT / "install.py"), "--python", sys.executable,
                   "--prefix", str(prefix), "--connect-codex"]
        subprocess.run(command, env=self.env, check=True, capture_output=True)
        conf = self.home / ".codex/config.toml"
        agents = conf.with_name("AGENTS.md")
        old = conf.read_text()
        prefix_before = "# Personal preference\n"
        extra = '\n[mcp_servers.codex-assisted.tools.submit_task]\napproval_mode = "approve"\n'
        old = prefix_before + old.replace("# codex-assisted managed end", extra + "# codex-assisted managed end")
        conf.write_text(old)
        legacy = ("При ревью кода или сложной отладке один раз вызови get_assisted_status для корня проекта, если доступен MCP codex-assisted. "
                  "При file_scope=automatic выбери нужные исходники текущего проекта. Если независимая проверка сэкономит время, "
                  "поставь её через submit_task, продолжай основную работу и вызови get_ready_findings перед отчётом.")
        agents.write_text("# Personal instructions\n\n<!-- codex-assisted managed begin -->\n" +
                          legacy + "\n<!-- codex-assisted managed end -->\n")
        state = prefix / "state"
        for name in ("config.toml", "coding-plan.key"):
            shutil.copy2(self.base / name, state / name)
        subprocess.run(command, env=self.env, check=True, capture_output=True)
        self.assertEqual(conf.read_text(), old)
        self.assertIn("обновляемые рекомендации", agents.read_text())
        self.assertTrue(agents.read_text().startswith("# Personal instructions"))
        launcher = prefix / "bin/codex-assisted"
        if shutil.which("codex"):
            configured = subprocess.check_output(["codex", "mcp", "get", "codex-assisted", "--json"],
                                                 cwd=self.second, env=self.env)
            self.assertEqual(json.loads(configured)["transport"]["command"], str(launcher))
            app = self.peer(cwd=self.second, argv=["codex", "app-server", "--listen", "stdio://"])
            try:
                app.request("initialize", {"clientInfo": {"name": "discover", "version": "1"},
                                           "capabilities": {"experimentalApi": True}})
                app.send({"jsonrpc": "2.0", "method": "initialized"})
                servers = app.request("mcpServerStatus/list", {})["data"]
                helper = next(server for server in servers if server["name"] == "codex-assisted")
                tools = helper["tools"]
                self.assertEqual(len(tools), 8)
                self.assertIn("task", tools["submit_task"]["inputSchema"]["properties"])
            finally:
                app.__exit__()
        with self.peer(cwd=self.second, argv=[str(launcher), "mcp"]) as peer:
            task = self.submit(peer, "work from global launcher", project=self.second)
            self.assertEqual(self.result(peer, task, self.second)["status"], "completed")
        subprocess.run(command + ["--uninstall"], env=self.env, check=True, capture_output=True)
        self.assertEqual(conf.read_text(), prefix_before)
        self.assertEqual(agents.read_text(), "# Personal instructions\n")
        self.assertTrue((state / "ledger.sqlite").exists())
        self.assertTrue((state / "coding-plan.key").exists())


if __name__ == "__main__":
    unittest.main()
