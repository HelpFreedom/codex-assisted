"""The stdio MCP integrates delegation, delivery and feedback with Codex."""

import asyncio
from contextlib import closing
import os
import socket
import sqlite3
from typing import Any

from . import journal, privacy, provider, sandbox, tasks
from .storage import Unavailable, connect, project_root, settings, state_path

INSTRUCTIONS = (
    "Use Z.ai when a concrete task has a good chance of saving time, improving confidence, or providing independent evidence. "
    "Examples include targeted debugging, reading unfamiliar code, implementing a separate change, test design and verification. "
    "Keep immediate decisions, trivial lookups and overlapping edits in the main Codex session. "
    "Read get_assisted_status at the start of a delegation session. Its project and global routing are automatically "
    "updated from reviewed results. Treat them as advice for choosing work. "
    "Use submit_task with the current project, a stable session, a specific category and clear task instructions. "
    "Give each logical request an idempotency_key and reuse it on retry. "
    "Give the context, expected outcome and relevant paths; include any task-specific instructions about edits or commands. "
    "Continue your work while Z.ai runs. Fetch terminal results with task_status, or get_ready_findings and get_finding_details. "
    "For an inbox that can be retried, use reliable=true and acknowledge IDs with ack_ids after reading them. "
    "Verify the answer. If the task failed, report its reason, exit code and actual error text from stdout or stderr. "
    "Record useful or not_useful with concrete evidence after reviewing a completed response. "
    "Record measured review time and estimated time saved when available."
)
SUGGESTED_CATEGORIES = ["debugging", "documentation", "implementation", "investigation", "performance",
                        "refactoring", "review", "tests", "verification"]
LEGACY_CATEGORIES = ["coverage", "duplicates", "edge_cases", "exceptions", "invariants", "log_analysis",
                     "regression_tests", "regressions", "static_analysis", "unused_code", "bounded_review",
                     "compatibility"]


def serve():
    from mcp.server.mcpserver import MCPServer
    server = MCPServer("codex-assisted", instructions=INSTRUCTIONS)

    def call(fn, *args):
        try:
            base = state_path()
            with closing(connect(base)) as db:
                return fn(base, db, *args)
        except Unavailable as exc:
            return {"status": "unavailable", "reason": exc.reason, "error": exc.detail}
        except (OSError, ValueError, sqlite3.Error) as exc:
            return {"status": "unavailable", "reason": type(exc).__name__, "error": str(exc)}

    @server.tool(structured_output=True)
    def get_assisted_status(project: str = "") -> dict[str, Any]:
        """Check Z.ai availability and the latest learned advice about delegation."""
        def inspect(base, db):
            root = project_root(project) if project else ""
            tasks.refresh(base, db, root)
            recommendations = journal.routing(db, root)
            global_recommendations = journal.routing(db, "")
            categories = sorted(set(SUGGESTED_CATEGORIES + LEGACY_CATEGORIES +
                                    [row["category"] for row in global_recommendations]))
            hints = journal.advice(recommendations, global_recommendations)
            instructions = INSTRUCTIONS + (" " + hints if hints else "")
            result = {"provider": "zai", "instructions": instructions, "global_routing": global_recommendations,
                      "network": provider.network_status(),
                      "project": {"path": root, "routing": recommendations, "categories": categories,
                                  "file_scope": "automatic", "allowed_files": []}}
            try:
                config = settings(base)
                _, model, _ = provider.plan(base, config)
                mode, _, warning = sandbox.access(config)
                result.update(status="ready", model=model, readiness_scope="local",
                              access_mode=mode, access_warning=warning, last_execution=journal.last_execution(db, root),
                              limits={name: config[name] for name in ("max_active_tasks", "task_timeout_seconds",
                                                                      "max_prompt_bytes", "max_stream_bytes")})
            except Unavailable as exc:
                result.update(status="unavailable", reason=exc.reason, error=exc.detail)
            return result

        return call(inspect)

    @server.tool(structured_output=True)
    def submit_task(project: str, session: str, category: str, task: str = "", description: str = "",
                    acceptance: str = "", files: list[str] | None = None, independent: bool = True,
                    review_minutes: int | None = None, saved_minutes: int | None = None,
                    evaluate_only: bool = False, idempotency_key: str | None = None) -> dict[str, Any]:
        """Delegate a task to Z.ai in the project directory. Optional legacy fields are context."""
        def submit(base, db):
            root = project_root(project)
            if evaluate_only:
                config = settings(base)
                _, model, _ = provider.plan(base, config)
                sandbox.access(config)
                return {"status": "ready", "model": model}
            prompt = task.strip() or description.strip()
            if not prompt:
                raise Unavailable("task_required", "Provide the task instructions")
            if acceptance:
                prompt += "\n\nExpected outcome:\n" + acceptance
            if files:
                prompt += "\n\nRelevant paths:\n" + "\n".join(files)
            tasks.refresh(base, db)
            return tasks.submit(base, db, root, session, category.strip().casefold() or "general", prompt,
                                request_key=idempotency_key, independent=independent,
                                review_minutes=review_minutes, saved_minutes=saved_minutes)

        return call(submit)

    @server.tool(structured_output=True)
    def task_status(project: str, task_id: str) -> dict[str, Any]:
        """Read the task state, complete plain-text answer and exact execution error."""
        return call(lambda base, db: {"tasks": [tasks.get(base, db, project_root(project), task_id)]})

    @server.tool(structured_output=True)
    def get_ready_findings(project: str, session: str, reliable: bool = False, ack_ids: list[str] | None = None,
                           source_session: str | None = None, limit: int = 250) -> dict[str, Any]:
        """List terminal tasks. With reliable=true, results remain until acknowledged with ack_ids."""
        return call(lambda base, db: {"findings": tasks.ready(base, db, project_root(project), session,
                                                               reliable=reliable, ack_ids=ack_ids,
                                                               source_session=source_session, limit=limit)})

    @server.tool(structured_output=True)
    def get_finding_details(project: str, finding_id: str) -> dict[str, Any]:
        """Read the full output and stderr of a result using its task id."""
        return call(lambda base, db: tasks.get(base, db, project_root(project), finding_id))

    @server.tool(structured_output=True)
    def cancel_task(project: str, task_id: str) -> dict[str, Any]:
        """Stop an explicitly selected running Z.ai task."""
        return call(lambda base, db: tasks.cancel(base, db, project_root(project), task_id))

    @server.tool(structured_output=True)
    def record_verdict(project: str, finding_id: str, decision: str, reason: str,
                       review_seconds: int | None = None, estimated_saved_seconds: int | None = None,
                       verified_severity: str | None = None) -> dict[str, Any]:
        """Record observed usefulness and update routing advice for future Codex sessions."""
        def record(base, db):
            root = project_root(project)
            tasks.current(base, db, root, finding_id)
            redact = privacy.redactor(base, read_key=provider.read_key)
            return journal.record(db, root, finding_id, decision, redact(reason), review_seconds,
                                  estimated_saved_seconds, redact(verified_severity))

        return call(record)

    @server.tool(structured_output=True)
    def get_impact(project: str = "", limit: int = 250, offset: int = 0) -> dict[str, Any]:
        """Read one page of tasks and guidance history, with complete aggregate statistics."""
        def inspect(base, db):
            root = project_root(project) if project else ""
            tasks.refresh(base, db, root)
            return journal.impact(db, root, privacy.redactor(base, read_key=provider.read_key), limit, offset)

        return call(inspect)

    # The SDK uses reader threads. Some managed Linux shells deny writing to its socketpair.
    try:
        left, right = socket.socketpair()
        with left, right:
            left.send(b"x")
    except OSError:
        with asyncio.Runner(loop_factory=PipeWakeupLoop) as runner:
            runner.run(server.run_stdio_async())
    else:
        server.run()


class PipeWakeupLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        super().__init__()
        self.wake_read, self.wake_write = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        self.add_reader(self.wake_read, os.read, self.wake_read, 65536)

    def call_soon_threadsafe(self, callback, *args, context=None):
        handle = super().call_soon_threadsafe(callback, *args, context=context)
        try:
            os.write(self.wake_write, b"x")
        except BlockingIOError:
            pass
        return handle

    def close(self):
        if not self.is_closed():
            self.remove_reader(self.wake_read)
            os.close(self.wake_read)
            os.close(self.wake_write)
        super().close()
