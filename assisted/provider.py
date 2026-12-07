"""Run the installed Claude Code with the profile's Z.ai credentials."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import selectors
import shutil
import socket
import stat
import subprocess
import tempfile
import time

from . import privacy, processes, sandbox
from .storage import Unavailable, settings

ENDPOINT = "https://api.z.ai/api/anthropic"
OTHER_PROVIDERS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                   "CLAUDE_CODE_USE_FOUNDRY")


def read_key(base):
    path = base / "coding-plan.key"
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "r") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise Unavailable("key_permissions", f"Expected an owner-private key file at {path}")
            key = file.read().strip()
    except UnicodeDecodeError as exc:
        raise Unavailable("invalid_key", f"Key file must contain text: {path}") from exc
    except OSError as exc:
        raise Unavailable("key_unavailable", str(exc)) from exc
    if not key or any(char.isspace() or ord(char) < 32 for char in key):
        raise Unavailable("invalid_key", f"Invalid token in {path}")
    return key


def plan(base, config=None):
    if config is None:
        config = settings(base)
    search_path = os.pathsep.join((os.environ.get("PATH", ""), str(Path.home() / ".local/bin")))
    binary = config["claude_binary"] or shutil.which("claude", path=search_path)
    if not binary or not Path(binary).is_file() or not os.access(binary, os.X_OK):
        raise Unavailable("claude_unavailable", f"Claude Code executable not found or not executable: {binary or 'claude'}")
    model = config["model"]
    if model == "auto":
        profile = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "settings.json"
        try:
            env = json.loads(profile.read_text()).get("env", {})
        except FileNotFoundError:
            env = {}
        except (AttributeError, ValueError) as exc:
            raise Unavailable("invalid_claude_settings", str(exc)) from exc
        if not isinstance(env, dict):
            raise Unavailable("invalid_claude_settings", "Claude Code settings env must be an object")
        model = next((env.get(f"ANTHROPIC_DEFAULT_{role.upper()}_MODEL") for role in ("sonnet", "opus", "haiku")
                      if isinstance(env.get(f"ANTHROPIC_DEFAULT_{role.upper()}_MODEL"), str)), "glm-5.3-flash")
    if not model.strip():
        raise Unavailable("invalid_configuration", "model must be nonempty")
    return str(Path(binary).resolve()), model, read_key(base)


def network_status():
    result = {}
    for name, family in (("ipv4", socket.AF_INET), ("ipv6", socket.AF_INET6)):
        try:
            with socket.socket(family, socket.SOCK_STREAM):
                result[name] = {"status": "socket_created"}
        except OSError as exc:
            result[name] = {"status": "socket_failed", "errno": exc.errno, "error": str(exc)}
    return result


@dataclass
class Result:
    model: str
    code: int
    output: str
    error: str
    reported_models: list[str]
    output_truncated: bool
    error_truncated: bool
    cancelled: bool
    timed_out: bool
    reported_error: bool


def collect(proc, out, err, cap, timeout, cancelled):
    streams = (out, err)
    truncated = [False, False]
    deadline = time.monotonic() + timeout
    was_cancelled = timed_out = False
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ, 0)
        selector.register(proc.stderr, selectors.EVENT_READ, 1)
        while selector.get_map() or proc.poll() is None:
            if not (was_cancelled or timed_out):
                was_cancelled = cancelled()
                timed_out = not was_cancelled and time.monotonic() >= deadline
                if was_cancelled or timed_out:
                    processes.stop(os.getsid(0), proc.poll)
            active = proc.poll() is None
            if not selector.get_map():
                if active:
                    time.sleep(0.1)
                continue
            events = selector.select(timeout=0.1)
            if not events and not active:
                break
            for entry, _ in events:
                chunk = os.read(entry.fd, 65536)
                if not chunk:
                    selector.unregister(entry.fileobj)
                    continue
                index = entry.data
                remaining = cap - streams[index].tell()
                if len(chunk) > remaining:
                    truncated[index] = True
                streams[index].write(chunk[:remaining])
    return truncated[0], truncated[1], was_cancelled, timed_out


def unwrap_output(output, error):
    if not output.lstrip().startswith("{"):
        return output, error, [], False
    try:
        result = json.loads(output)
    except ValueError:
        return output, error, [], False
    if not isinstance(result, dict) or result.get("type") != "result":
        return output, error, [], False
    usage = result.get("modelUsage")
    models = sorted(usage) if isinstance(usage, dict) else []
    text = result.get("result")
    if not isinstance(text, str):
        errors = result.get("errors")
        text = "\n".join(entry for entry in errors if isinstance(entry, str)) if isinstance(errors, list) else output
    return text, error, models, result.get("is_error") is True


def run(base, project, prompt, cancelled):
    config = settings(base)
    binary, model, key = plan(base, config)
    _, wrapper, _ = sandbox.access(config)
    env = privacy.environment(config["pass_env"])
    for name in OTHER_PROVIDERS:
        env.pop(name, None)
    env.update(ANTHROPIC_BASE_URL=ENDPOINT, ANTHROPIC_AUTH_TOKEN=key)
    session = {"env": {"ANTHROPIC_BASE_URL": ENDPOINT}, "sandbox": {"enabled": False}}
    args = [binary, "--print", "--model", model, "--permission-mode", "bypassPermissions",
            "--no-session-persistence", "--settings", json.dumps(session), "--output-format", "json"]
    redact = privacy.redactor(base, key=key)
    if cancelled():
        return Result(model, 0, "", "", [], False, False, True, False, False)
    with (
        tempfile.TemporaryDirectory(prefix="codex-assisted-job-") as scratch,
        tempfile.TemporaryFile() as input_file,
        tempfile.TemporaryFile() as stdout,
        tempfile.TemporaryFile() as stderr,
    ):
        if wrapper:
            env["TMPDIR"] = scratch
        args = sandbox.command(args, base, project, config, wrapper, env, scratch)
        input_file.write(prompt.encode("utf-8"))
        input_file.seek(0)
        with subprocess.Popen(args, cwd=project, env=env, stdin=input_file, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, process_group=0) as proc:
            flags = collect(proc, stdout, stderr, config["max_stream_bytes"], config["task_timeout_seconds"], cancelled)
        stdout.seek(0)
        stderr.seek(0)
        output = stdout.read().decode("utf-8", errors="replace")
        error = stderr.read().decode("utf-8", errors="replace")
    output, error, models, reported_error = unwrap_output(output, error)
    return Result(model, proc.returncode, redact(output), redact(error), [redact(name) for name in models],
                  *flags, reported_error)
