"""Local installation, MCP server and operator inspection."""

import argparse
from contextlib import closing
import getpass
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

from . import gateway, journal, privacy, provider, sandbox, tasks
from .storage import Unavailable, connect, settings, state_path


def parser():
    root = argparse.ArgumentParser(prog="codex-assisted", description="Помощник Z.ai для Codex")
    root.add_argument("--json", action="store_true", help="компактный вывод")
    cmds = root.add_subparsers(dest="command", required=True)
    for name in ("mcp", "init", "doctor", "set-plan-key", "status"):
        cmds.add_parser(name)
    impact = cmds.add_parser("impact", help="поручения, оценка пользы и изменения рекомендаций")
    impact.add_argument("--project")
    impact.add_argument("--limit", type=int, default=250)
    impact.add_argument("--offset", type=int, default=0)
    run = cmds.add_parser("_run", help=argparse.SUPPRESS)
    run.add_argument("task_id")
    run.add_argument("--stdin", action="store_true")
    return root


def write_key(base):
    if not sys.stdin.isatty():
        raise Unavailable("interactive_terminal_required", "Use an interactive terminal to enter the Z.ai plan key")
    key = getpass.getpass("Ключ Z.ai Coding Plan: ").strip()
    if not key or any(char.isspace() or ord(char) < 32 for char in key):
        raise Unavailable("invalid_key", "Expected a nonempty token without whitespace")
    with tempfile.NamedTemporaryFile(dir=base, delete=False) as file:
        tmp = Path(file.name)
        file.write(key.encode())
    try:
        tmp.replace(base / "coding-plan.key")
    finally:
        tmp.unlink(missing_ok=True)
    return {"stored": True}


def main():
    options = parser().parse_args()
    os.umask(0o077)
    try:
        base = state_path()
        if options.command == "mcp":
            gateway.serve()
            return 0
        if options.command == "_run":
            prompt = sys.stdin.buffer.read().decode("utf-8") if options.stdin else None
            tasks.execute(base, options.task_id, prompt)
            return 0
        if options.command == "set-plan-key":
            result = write_key(base)
        else:
            with closing(connect(base)) as db:
                if options.command == "impact":
                    project = str(Path(options.project).resolve()) if options.project else ""
                    tasks.refresh(base, db, project)
                    result = journal.impact(db, project, privacy.redactor(base, read_key=provider.read_key),
                                            options.limit, options.offset)
                elif options.command == "init":
                    result = {"state": str(base)}
                else:
                    result = {"state": str(base), "provider": "zai", "network": provider.network_status()}
                    try:
                        config = settings(base)
                        command, model, _ = provider.plan(base, config)
                        mode, _, warning = sandbox.access(config)
                        tasks.refresh(base, db)
                        result.update(status="ready", claude_binary=command, model=model, readiness_scope="local",
                                      access_mode=mode, access_warning=warning,
                                      last_execution=journal.last_execution(db, ""))
                    except Unavailable as exc:
                        result.update(status="unavailable", reason=exc.reason, error=exc.detail)
        print(json.dumps(result, ensure_ascii=False, indent=None if options.json else 2))
        return 0
    except (Unavailable, OSError, ValueError, sqlite3.Error) as exc:
        reason = exc.reason if isinstance(exc, Unavailable) else type(exc).__name__
        print(json.dumps({"status": "unavailable", "reason": reason, "error": str(exc)}, ensure_ascii=False),
              file=sys.stderr)
        return 2
