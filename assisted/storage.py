"""Shared local journal. The older ledger tables remain readable in place."""

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import tomllib


LIMITS = {
    "max_active_tasks": (32, 1024),
    "task_timeout_seconds": (8 * 60 * 60, 7 * 24 * 60 * 60),
    "max_stream_bytes": (16 * 1024 * 1024, 256 * 1024 * 1024),
    "max_prompt_bytes": (4 * 1024 * 1024, 64 * 1024 * 1024),
}


class Unavailable(Exception):
    def __init__(self, reason, detail=""):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail or reason


def state_path():
    default = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "codex-assisted"
    base = Path(os.environ.get("ASSISTED_HOME", default)).absolute()
    return private_directory(base)


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if path.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Unavailable("state_permissions", f"Expected an owner-private state directory at {path}")
    return path


def settings(base):
    try:
        with (base / "config.toml").open("rb") as file:
            config = tomllib.load(file)
    except FileNotFoundError:
        config = {}
    except tomllib.TOMLDecodeError as exc:
        raise Unavailable("invalid_configuration", str(exc)) from exc
    for name, default in (("model", "glm-5.3-flash[1m]"), ("claude_binary", "")):
        value = config.setdefault(name, default)
        if not isinstance(value, str):
            raise Unavailable("invalid_configuration", f"{name} must be a string")
    for name, (default, maximum) in LIMITS.items():
        value = config.setdefault(name, default)
        if type(value) is not int or not 1 <= value <= maximum:
            raise Unavailable("invalid_configuration", f"{name} must be an integer from 1 to {maximum}")
    if config.setdefault("access_mode", "auto") not in ("auto", "workspace", "trusted"):
        raise Unavailable("invalid_configuration", "access_mode must be auto, workspace or trusted")
    for name in ("writable_paths", "pass_env"):
        value = config.setdefault(name, [])
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            raise Unavailable("invalid_configuration", f"{name} must be an array of nonempty strings")
    return config


def project_root(project):
    if not project:
        raise Unavailable("project_required", "Provide the current project directory")
    root = Path(project).resolve(strict=True)
    if not root.is_dir():
        raise Unavailable("not_a_directory", str(root))
    return str(root)


SCHEMA = """
CREATE TABLE IF NOT EXISTS assistant_tasks (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    session TEXT NOT NULL,
    category TEXT NOT NULL,
    prompt TEXT NOT NULL,
    model TEXT,
    status TEXT NOT NULL,
    created REAL NOT NULL,
    started REAL,
    ended REAL,
    pid INTEGER,
    process_start TEXT,
    exit_code INTEGER,
    reason TEXT,
    output TEXT,
    error TEXT,
    delivered REAL,
    delivered_session TEXT
);
CREATE INDEX IF NOT EXISTS assistant_tasks_inbox ON assistant_tasks(project, delivered, ended);

CREATE TABLE IF NOT EXISTS assistant_verdicts (
    task TEXT PRIMARY KEY REFERENCES assistant_tasks(id),
    decision TEXT NOT NULL,
    evidence TEXT NOT NULL,
    review_seconds INTEGER,
    estimated_saved_seconds INTEGER,
    updated REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS assistant_guidance (
    id INTEGER PRIMARY KEY,
    project TEXT NOT NULL,
    category TEXT NOT NULL,
    at REAL NOT NULL,
    task TEXT NOT NULL REFERENCES assistant_tasks(id),
    previous TEXT NOT NULL,
    recommendation TEXT NOT NULL,
    useful INTEGER NOT NULL,
    reviewed INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS assistant_guidance_scope ON assistant_guidance(project, category, id);
"""


EXTENSIONS = """
CREATE TABLE IF NOT EXISTS assistant_task_options (
    task TEXT PRIMARY KEY REFERENCES assistant_tasks(id),
    project TEXT NOT NULL,
    session TEXT NOT NULL,
    request_key TEXT,
    fingerprint TEXT,
    independent INTEGER NOT NULL DEFAULT 1,
    review_minutes INTEGER,
    saved_minutes INTEGER,
    supervised INTEGER NOT NULL DEFAULT 0,
    cancel_requested REAL,
    reported_models TEXT,
    output_truncated INTEGER NOT NULL DEFAULT 0,
    error_truncated INTEGER NOT NULL DEFAULT 0,
    UNIQUE(project, session, request_key)
);

CREATE TABLE IF NOT EXISTS assistant_receipts (
    task TEXT PRIMARY KEY REFERENCES assistant_tasks(id),
    acknowledged REAL NOT NULL,
    acknowledged_session TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assistant_verdict_details (
    task TEXT PRIMARY KEY REFERENCES assistant_tasks(id),
    severity TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assistant_process_context (
    task TEXT PRIMARY KEY REFERENCES assistant_tasks(id),
    identity_scope TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS assistant_tasks_origin ON assistant_tasks(project, session, ended);
CREATE INDEX IF NOT EXISTS assistant_tasks_active ON assistant_tasks(status, project);
"""


def connect(base):
    db = sqlite3.connect(base / "ledger.sqlite", isolation_level=None, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='assistant_guidance'").fetchone():
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("BEGIN IMMEDIATE;" + SCHEMA + EXTENSIONS + "COMMIT;")
        elif not db.execute("SELECT 1 FROM sqlite_master WHERE name='assistant_process_context'").fetchone():
            db.executescript("BEGIN IMMEDIATE;" + EXTENSIONS + "COMMIT;")
    except BaseException:
        db.close()
        raise
    return db


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        if db.in_transaction:
            db.rollback()
        raise
