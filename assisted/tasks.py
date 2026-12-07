"""Durable local execution, recoverable results and delivery over MCP."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread
import time
import uuid

from . import privacy, processes, provider
from .storage import Unavailable, connect, private_directory, settings, transaction

ACTIVE = ("queued", "running")
SELECT_TASK = """
    SELECT t.*, o.supervised, o.cancel_requested, o.reported_models, o.output_truncated, o.error_truncated,
           p.identity_scope
    FROM assistant_tasks t
    LEFT JOIN assistant_task_options o ON o.task=t.id
    LEFT JOIN assistant_process_context p ON p.task=t.id
"""


def submit(base, db, project, session, category, prompt, *, request_key=None, independent=True,
           review_minutes=None, saved_minutes=None):
    config = settings(base)
    encoded = prompt.encode("utf-8")
    if len(encoded) > config["max_prompt_bytes"]:
        raise Unavailable("prompt_too_large", f"Prompt exceeds {config['max_prompt_bytes']} UTF-8 bytes")
    if request_key is not None and (not request_key.strip() or len(request_key) > 256):
        raise Unavailable("invalid_idempotency_key", "Use a nonempty idempotency key of at most 256 characters")
    if any(value is not None and (type(value) is not int or not 0 <= value <= 2**63 - 1)
           for value in (review_minutes, saved_minutes)):
        raise Unavailable("invalid_duration", "Planned durations must be nonnegative integers")

    fingerprint = None
    if request_key is not None:
        contents = json.dumps([category, prompt, independent, review_minutes, saved_minutes], ensure_ascii=False)
        fingerprint = hashlib.sha256(contents.encode("utf-8")).hexdigest()
    redact = privacy.redactor(base, read_key=provider.read_key)
    scope = processes.identity_scope()
    processes.inspect(os.getpid())
    task = uuid.uuid4().hex
    command = [sys.executable, "-E", "-s", str(Path(sys.argv[0]).resolve()), "_run", task, "--stdin"]
    visible_prompt = redact(prompt)
    child = None
    try:
        with tempfile.TemporaryFile() as input_file:
            input_file.write(encoded)
            input_file.seek(0)
            with transaction(db):
                if request_key is not None:
                    previous = db.execute("""
                        SELECT o.fingerprint, t.id, t.status, o.cancel_requested
                        FROM assistant_task_options o JOIN assistant_tasks t ON t.id=o.task
                        WHERE o.project=? AND o.session=? AND o.request_key=?
                    """, (project, session, request_key)).fetchone()
                    if previous:
                        if previous["fingerprint"] != fingerprint:
                            raise Unavailable("idempotency_conflict", "The key already identifies a different request")
                        return {"id": previous["id"], "status": public_status(previous)}
                active, = db.execute("SELECT count(*) FROM assistant_tasks WHERE status IN ('queued', 'running')").fetchone()
                if active >= config["max_active_tasks"]:
                    raise Unavailable("task_capacity", f"Up to {config['max_active_tasks']} tasks may run in this profile")
                db.execute("""INSERT INTO assistant_tasks(id, project, session, category, prompt, status, created)
                              VALUES (?, ?, ?, ?, ?, 'queued', ?)""",
                           (task, project, session, category, visible_prompt, time.time()))
                db.execute("""
                    INSERT INTO assistant_task_options
                        (task, project, session, request_key, fingerprint, independent, review_minutes, saved_minutes)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (task, project, session, request_key, fingerprint, independent, review_minutes, saved_minutes))
                set_identity_scope(db, task, scope)
                try:
                    child = subprocess.Popen(command, env=os.environ | {"ASSISTED_HOME": str(base)}, stdin=input_file,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                except OSError as exc:
                    error = redact(str(exc))
                    finish(db, task, "failed", reason="worker_start_failed", error=error)
                    return {"id": task, "status": "failed", "reason": "worker_start_failed", "error": error}
                try:
                    process = processes.inspect(child.pid)
                except Unavailable:
                    process = None
                db.execute("UPDATE assistant_tasks SET pid=?, process_start=? WHERE id=?",
                           (child.pid, process.start if process else None, task))
    finally:
        if child is not None:
            Thread(target=child.wait, daemon=True).start()
    return {"id": task, "status": "queued"}


def finish(db, task, status, *, ended=None, model=None, code=None, reason=None, output=None, error=None,
           restore_interrupted=False):
    sql = """UPDATE assistant_tasks SET status=?, ended=?, model=?, exit_code=?, reason=?, output=?, error=?
             WHERE id=? AND (status IN ('queued', 'running') OR (? AND reason='worker_interrupted'))"""
    return db.execute(sql, (status, ended if ended is not None else time.time(), model, code, reason, output, error,
                           task, restore_interrupted)).rowcount


def spool_path(base, task):
    identifier = uuid.UUID(task).hex
    return base / "pending-results" / (identifier + ".json")


def save_result(base, task, result):
    path = spool_path(base, task)
    private_directory(path.parent)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(result, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def publish(base, db, task):
    path = spool_path(base, task)
    try:
        with path.open(encoding="utf-8") as file:
            result = json.load(file)
    except FileNotFoundError:
        return False
    models = result.pop("reported_models", [])
    output_truncated = result.pop("output_truncated", False)
    error_truncated = result.pop("error_truncated", False)
    with transaction(db):
        updated = finish(db, task, **result, restore_interrupted=True)
        if updated:
            db.execute("""UPDATE assistant_task_options SET reported_models=?, output_truncated=?, error_truncated=?
                          WHERE task=?""", (json.dumps(models), output_truncated, error_truncated, task))
    try:
        path.unlink(missing_ok=True)
    except OSError:
        # SQLite already contains the result, so spool cleanup can wait.
        pass
    return True


def ensure_options(db, row):
    db.execute("""INSERT OR IGNORE INTO assistant_task_options(task, project, session)
                  VALUES (?, ?, ?)""", (row["id"], row["project"], row["session"]))


def set_identity_scope(db, task, scope):
    db.execute("""INSERT INTO assistant_process_context(task, identity_scope) VALUES (?, ?)
                  ON CONFLICT(task) DO UPDATE SET identity_scope=excluded.identity_scope""", (task, scope))


def run_result(base, row, prompt, cancelled):
    redact = privacy.redactor(base, read_key=provider.read_key)
    try:
        result = provider.run(base, row["project"], prompt, cancelled)
    except Unavailable as exc:
        return {"status": "failed", "reason": exc.reason, "error": redact(exc.detail)}
    except (OSError, ValueError) as exc:
        return {"status": "failed", "reason": "launch_failed", "error": redact(f"{type(exc).__name__}: {exc}")}
    status, reason = "completed", None
    if result.cancelled:
        status, reason = "cancelled", "cancelled_by_caller"
    elif result.timed_out:
        status, reason = "failed", "task_timeout"
    elif result.code or result.reported_error:
        status, reason = "failed", "claude_exit" if result.code else "claude_error"
    return {"status": status, "reason": reason, "model": result.model, "code": result.code, "output": result.output,
            "error": result.error, "reported_models": result.reported_models,
            "output_truncated": result.output_truncated, "error_truncated": result.error_truncated}


def execute(base, task, prompt=None):
    if os.getsid(0) != os.getpid():
        raise Unavailable("worker_session_required", "The task worker must start in its own process session")
    scope = processes.identity_scope()
    cancelled = False
    next_check = 0

    def request_cancel(_signal, _frame):
        nonlocal cancelled
        cancelled = True

    signal.signal(signal.SIGTERM, request_cancel)
    with closing(connect(base)) as db:
        with transaction(db):
            row = db.execute("SELECT * FROM assistant_tasks WHERE id=? AND status='queued'", (task,)).fetchone()
            if row is None:
                return
            ensure_options(db, row)
            process = processes.inspect(os.getpid())
            db.execute("UPDATE assistant_tasks SET status='running', started=?, pid=?, process_start=? WHERE id=?",
                       (time.time(), os.getpid(), process.start if process else None, task))
            db.execute("UPDATE assistant_task_options SET supervised=1 WHERE task=?", (task,))
            set_identity_scope(db, task, scope)

        def cancellation_requested():
            nonlocal next_check, cancelled
            now = time.monotonic()
            if not cancelled and now >= next_check:
                next_check = now + 0.4
                try:
                    requested, = db.execute("SELECT cancel_requested FROM assistant_task_options WHERE task=?",
                                            (task,)).fetchone()
                except sqlite3.OperationalError:
                    return cancelled
                cancelled = cancelled or requested is not None
            return cancelled

        result = run_result(base, row, row["prompt"] if prompt is None else prompt, cancellation_requested)
        if cancellation_requested() and result["status"] != "cancelled":
            processes.stop(os.getsid(0), lambda: None)
            result.update(status="cancelled", reason="cancelled_by_caller")
        result["ended"] = time.time()
        try:
            save_result(base, task, result)
        except (OSError, Unavailable):
            # Retain the result in SQLite if the spool itself cannot be written.
            fields = {key: value for key, value in result.items()
                      if key not in ("reported_models", "output_truncated", "error_truncated")}
            finish(db, task, **fields)
            return
        for _ in range(2):
            try:
                publish(base, db, task)
                break
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0)
                if code & 0xff not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    break
        # If publication is still blocked, the next reader can recover the file.


def leader(row):
    process = processes.inspect(row["pid"])
    if process and process.session == process.pid and process.start == row["process_start"]:
        return process
    return None


def remaining(row):
    pid = row["pid"]
    if not pid or not row["process_start"]:
        return []
    current = processes.inspect(pid)
    if current and current.start != row["process_start"]:
        return []
    return processes.members(pid)


def grace_elapsed(row):
    requested = row["cancel_requested"]
    return requested is not None and time.time() - requested >= processes.GRACE_SECONDS


def refresh_task(base, db, row):
    if row["status"] not in ACTIVE and row["reason"] != "worker_interrupted":
        return False
    task = row["id"]
    if publish(base, db, task):
        return True
    if row["status"] not in ACTIVE:
        return False
    # A process number from a different PID namespace cannot establish a local exit.
    scope = row["identity_scope"]
    if scope is None or scope != processes.identity_scope():
        return False
    process = leader(row)
    if process:
        if not row["supervised"] and grace_elapsed(row):
            for member in remaining(row):
                processes.send(member, signal.SIGKILL)
        return False
    if publish(base, db, task):
        return True
    if row["cancel_requested"] is not None:
        survivors = remaining(row)
        if survivors:
            if grace_elapsed(row):
                for process in survivors:
                    processes.send(process, signal.SIGKILL)
            return False
        finish(db, task, "cancelled", reason="cancelled_by_caller")
    elif row["pid"] and not row["process_start"] and processes.inspect(row["pid"]):
        # A newly starting worker can populate its own identity.
        return False
    else:
        finish(db, task, "failed", reason="worker_interrupted",
               error="The local task process exited before recording its result")
    return True


def refresh(base, db, project=""):
    clause = " AND t.project=?" if project else ""
    args = (project,) if project else ()
    rows = db.execute(SELECT_TASK + " WHERE t.status IN ('queued', 'running')" + clause, args).fetchall()
    for row in rows:
        refresh_task(base, db, row)
    directory = base / "pending-results"
    if directory.is_dir():
        for path in directory.glob("*.json"):
            row = db.execute("SELECT project, status, reason FROM assistant_tasks WHERE id=?", (path.stem,)).fetchone()
            if row and (not project or row["project"] == project):
                publish(base, db, path.stem)


def public_status(row):
    return "cancelling" if row["cancel_requested"] is not None and row["status"] in ACTIVE else row["status"]


def load_task(db, project, task):
    row = db.execute(SELECT_TASK + " WHERE t.project=? AND t.id=?", (project, task)).fetchone()
    if row is None:
        raise Unavailable("unknown_task", task)
    return row


def current(base, db, project, task):
    row = load_task(db, project, task)
    if refresh_task(base, db, row):
        row = load_task(db, project, task)
    return row


def get(base, db, project, task):
    row = current(base, db, project, task)
    result = {key: row[key] for key in ("id", "project", "session", "category", "status", "model", "created",
                                        "started", "ended", "exit_code", "reason", "output", "error")}
    redact = privacy.redactor(base, read_key=provider.read_key)
    result.update(status=public_status(row), requested_model=row["model"],
                  reported_models=json.loads(row["reported_models"]) if row["reported_models"] else [],
                  output_truncated=bool(row["output_truncated"]), error_truncated=bool(row["error_truncated"]))
    for key in ("output", "error"):
        result[key] = redact(result[key])
    return result


def ready(base, db, project, session, *, reliable=False, ack_ids=None, source_session=None, limit=250):
    if not 1 <= limit <= 2000:
        raise Unavailable("invalid_limit", "Use a limit from 1 to 2000")
    if ack_ids is not None and (not reliable or len(ack_ids) > 2000):
        raise Unavailable("invalid_receipts", "Acknowledging up to 2000 IDs requires reliable=true")
    refresh(base, db, project)
    with transaction(db):
        if reliable:
            origin = session if source_session is None else source_session
            for task in dict.fromkeys(ack_ids or []):
                db.execute("""INSERT OR IGNORE INTO assistant_receipts
                              SELECT id, ?, ? FROM assistant_tasks
                              WHERE id=? AND project=? AND session=? AND ended IS NOT NULL""",
                           (time.time(), session, task, project, origin))
            rows = db.execute("""SELECT t.id, t.status, t.category, t.reason, t.ended FROM assistant_tasks t
                                 LEFT JOIN assistant_receipts r ON r.task=t.id
                                 WHERE t.project=? AND t.session=? AND t.ended IS NOT NULL AND r.task IS NULL
                                 ORDER BY t.ended, t.id LIMIT ?""", (project, origin, limit)).fetchall()
        else:
            rows = db.execute("""SELECT id, status, category, reason, ended FROM assistant_tasks
                                 WHERE project=? AND ended IS NOT NULL AND delivered IS NULL
                                 ORDER BY ended, id LIMIT ?""", (project, limit)).fetchall()
            db.executemany("UPDATE assistant_tasks SET delivered=?, delivered_session=? WHERE id=?",
                           [(time.time(), session, row["id"]) for row in rows])
    return [dict(row) for row in rows]


def cancel(base, db, project, task):
    current(base, db, project, task)
    scope = processes.identity_scope()
    with transaction(db):
        row = load_task(db, project, task)
        if row["status"] not in ACTIVE:
            return {"status": row["status"]}
        if row["status"] == "queued":
            finish(db, task, "cancelled", reason="cancelled_by_caller")
            return {"status": "cancelled"}
        same_scope = row["identity_scope"] == scope
        if row["identity_scope"] is None:
            if not leader(row):
                raise Unavailable("worker_identity_unknown", "Cannot verify the process for this legacy task")
            set_identity_scope(db, task, scope)
            same_scope = True
        if not same_scope and not row["supervised"]:
            raise Unavailable("worker_outside_namespace", "Cancel this legacy task from its own PID namespace")
        ensure_options(db, row)
        db.execute("""UPDATE assistant_task_options SET cancel_requested=COALESCE(cancel_requested, ?) WHERE task=?""",
                   (time.time(), task))
    if same_scope and row["cancel_requested"] is None:
        process = leader(row)
        if row["supervised"] and process:
            processes.send(process, signal.SIGTERM)
        elif not row["supervised"]:
            # A worker that started before the upgrade has no local stop handler.
            for member in remaining(row):
                processes.send(member, signal.SIGTERM)
    deadline = time.monotonic() + processes.GRACE_SECONDS + 1
    while True:
        row = current(base, db, project, task)
        status = public_status(row)
        if status != "cancelling" or time.monotonic() >= deadline:
            return {"status": status}
        time.sleep(0.05)
