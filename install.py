#!/usr/bin/env python3
"""Install the managed Codex MCP integration without starting a daemon."""

import argparse
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parent
MARK = "codex-assisted managed"
INSTRUCTION = (
    "Когда отдельное поручение Z.ai может сэкономить время или дать независимую проверку, используй MCP codex-assisted. "
    "Вызови get_assisted_status для текущего проекта и учитывай обновляемые рекомендации. "
    "Поручи через submit_task конкретную работу, продолжай основную задачу и проверь итог через task_status или get_ready_findings. "
    "После проверки ответа запиши, принёс ли он пользу, и почему. При сбое назови стадию и доступную ошибку."
)
PREVIOUS = (
    "При независимой проверяемой подзадаче в разрешённом проекте используй навык codex-assisted, если его MCP доступен. Продолжай основную работу во время фоновой проверки.",
    "При ревью кода или сложной отладке один раз вызови get_assisted_status для корня проекта, если доступен MCP codex-assisted. "
    "При file_scope=automatic выбери нужные исходники текущего проекта. Если независимая проверка сэкономит время, "
    "поставь её через submit_task, продолжай основную работу и вызови get_ready_findings перед отчётом.",
)
OLD_SKILL_HASH = "7f9123b672dd0d24d199ae9b25450d9cdf3ce77cd7439c4f1a543f2799c51dce"


def read(path):
    if path.is_symlink():
        raise ValueError(f"Символическая ссылка вместо файла: {path}")
    return path.read_bytes() if path.exists() else None


def change(path, before, after, *, mode=0o600, backup=False):
    if read(path) != before:
        raise ValueError(f"Файл изменился во время установки: {path}")
    if before == after:
        return
    if backup and before is not None:
        stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S%f")
        shutil.copy2(path, path.with_name(path.name + ".backup-" + stamp))
    if after is None:
        path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(after)
            file.flush()
            os.fchmod(file.fileno(), mode)
            os.fsync(file.fileno())
            if read(path) != before:
                raise ValueError(f"Файл изменился во время установки: {path}")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def managed(path, original, body, *, md, uninstall, remove_empty, binpath):
    text = (original or b"").decode()
    start, end = [f"<!-- {MARK} {part} -->" if md else f"# {MARK} {part}" for part in ("begin", "end")]
    block = "\n" + start + "\n" + body + "\n" + end + "\n"
    if start in text or end in text:
        if text.count(start) != 1 or text.count(end) != 1 or text.index(start) > text.index(end):
            raise ValueError(f"Изменены маркеры установки: {path}")
        before, _, tail = text.partition(start)
        current, _, after = tail.partition(end)
        if md:
            if current.strip() not in (*PREVIOUS, INSTRUCTION):
                raise ValueError(f"Изменён управляемый блок: {path}")
        else:
            config = tomllib.loads(current)
            server = config.get("mcp_servers", {}).get("codex-assisted", {})
            if set(config) != {"mcp_servers"} or set(config["mcp_servers"]) != {"codex-assisted"}:
                raise ValueError(f"Изменён управляемый блок: {path}")
            if (server.get("command"), server.get("args")) != (str(binpath), ["mcp"]):
                raise ValueError(f"Изменён запуск MCP: {path}")
            if not uninstall:
                return original
        text = before.removesuffix("\n") + ("" if uninstall else block) + after.removeprefix("\n")
    elif not uninstall:
        if not md and "codex-assisted" in tomllib.loads(text).get("mcp_servers", {}):
            raise ValueError("Имя MCP codex-assisted уже занято")
        text += block
    if uninstall and not text and remove_empty:
        return None
    if not md:
        tomllib.loads(text)
    return text.encode() if original is not None or text else None


def setup_python(python, supplied):
    if not python.exists() and not supplied:
        subprocess.run(["uv", "venv", "--python", sys.executable, str(python.parent.parent)], check=True)
    check = [str(python), "-I", "-c", "import importlib.metadata as m; from mcp.server.mcpserver import MCPServer; assert m.version('mcp')=='2.3.0'"]
    if subprocess.run(check, stderr=subprocess.DEVNULL).returncode:
        if supplied:
            raise ValueError("В выбранной среде нужен mcp 2.3.0")
        subprocess.run(["uv", "pip", "install", "--python", str(python), "--require-hashes",
                        "-r", str(ROOT / "requirements.lock")], check=True)
        subprocess.run(check, check=True)


def stop_legacy(base):
    path = base / "ledger.sqlite"
    if not path.exists():
        return
    db = sqlite3.connect(path, timeout=5)
    try:
        with db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"settings", "jobs"} <= tables:
                return
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM jobs WHERE status IN ('queued', 'running') LIMIT 1").fetchone():
                raise ValueError("Дождитесь завершения старых фоновых поручений перед обновлением")
            db.execute("UPDATE settings SET v='1' WHERE k='stop'")
    finally:
        db.close()


def install(args, base, prefix, home, codex_home):
    manifest = base / "installation.json"
    original_record = read(manifest)
    previous = json.loads(original_record) if original_record else {}
    if args.uninstall and not previous:
        return
    python = Path(args.python or previous.get("python") or ROOT / ".venv/bin/python").absolute()
    binpath = prefix / "bin/codex-assisted" if prefix else home / ".local/bin/codex-assisted"
    skill = (prefix or home) / ".agents/skills/codex-assisted/SKILL.md"
    connected = not prefix or args.connect_codex or previous.get("connected", False)
    record = dict(root=str(ROOT), python=str(python), bin=str(binpath), skill=str(skill))
    if prefix:
        record["prefix"] = str(prefix)
        if connected:
            record.update(connected=True, connected_home=str(codex_home))
    else:
        record["codex"] = str(codex_home)
    if any(key in previous and previous[key] != value for key, value in record.items()):
        raise ValueError("Пути отличаются от существующей установки")
    if not args.uninstall:
        setup_python(python, args.python)

    command = f"[mcp_servers.codex-assisted]\ncommand = {json.dumps(str(binpath))}\n"
    command += 'args = ["mcp"]\nrequired = false\nstartup_timeout_sec = 5\ntool_timeout_sec = 10'
    launcher = (
        "#!/bin/sh\nexport ASSISTED_HOME=" + shlex.quote(str(base)) + "\nexec " +
        shlex.join([str(python), "-E", "-s", str(ROOT / "codex-assisted")]) + ' "$@"\n'
    ).encode()
    artifacts = {binpath: (launcher, 0o700),
                 skill: ((ROOT / "integration/codex-assisted/SKILL.md").read_bytes(), 0o600)}
    if prefix:
        overrides = ["mcp_servers.codex-assisted." + line.replace(" = ", "=", 1)
                     for line in command.splitlines()[1:]]
        flags = shlex.join([part for entry in overrides for part in ("-c", entry)])
        artifacts[prefix / "bin/codex-with-assisted"] = (f'#!/bin/sh\nexec codex {flags} "$@"\n'.encode(), 0o700)

    changes, hashes = [], {}
    for path, (data, mode) in artifacts.items():
        before = read(path)
        sha = previous.get("hashes", {}).get(str(path), OLD_SKILL_HASH if path == skill else "")
        if before is not None and (not previous or before != data and hashlib.sha256(before).hexdigest() != sha):
            raise ValueError(f"Конфликт файла: {path}")
        hashes[str(path)] = hashlib.sha256(data).hexdigest()
        changes.append((path, before, None if args.uninstall else data, mode, False))

    initial = dict(previous.get("initial", {}))
    if connected and (not prefix or args.connect_codex or args.uninstall):
        for name, body, md in (("config.toml", command, False), ("AGENTS.md", INSTRUCTION, True)):
            path = codex_home / name
            before = read(path)
            initial.setdefault(str(path), before is not None)
            after = managed(path, before, body, md=md, uninstall=args.uninstall,
                            remove_empty=not initial[str(path)], binpath=binpath)
            mode = path.stat().st_mode & 0o777 if before is not None else 0o600
            changes.append((path, before, after, mode, True))
    record.update(hashes=hashes, initial=initial)

    if previous:
        stop_legacy(base)
    for path, before, after, mode, backup in changes:
        change(path, before, after, mode=mode, backup=backup)
    change(manifest, original_record, None if args.uninstall else json.dumps(record, indent=2).encode())
    if args.uninstall:
        print("Интеграция удалена. Ключ и журнал сохранены.")
    else:
        subprocess.run([str(binpath), "init"], check=True)
        print("MCP codex-assisted подключён." if connected else f"Запускатель: {prefix / 'bin/codex-with-assisted'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--python")
    parser.add_argument("--prefix", type=Path)
    parser.add_argument("--connect-codex", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    home = Path.home()
    codex_home = Path(os.environ.get("CODEX_HOME", home / ".codex"))
    prefix = args.prefix.absolute() if args.prefix else None
    default = Path(os.environ.get("XDG_STATE_HOME", home / ".local/state")) / "codex-assisted"
    base = prefix / "state" if prefix else Path(os.environ.get("ASSISTED_HOME", default)).absolute()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if base.is_symlink() or base.stat().st_uid != os.getuid() or base.stat().st_mode & 0o077:
        raise ValueError(f"Требуется приватный каталог состояния: {base}")
    with (base / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        install(args, base, prefix, home, codex_home)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
