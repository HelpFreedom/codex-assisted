"""Broad workspace access with an explicit compatibility mode for trusted tasks."""

from functools import lru_cache
import os
from pathlib import Path
import shutil
import subprocess

from .storage import Unavailable

PRIVATE_DIRECTORIES = (".ssh", ".aws", ".gnupg", ".azure", ".kube", ".config/gcloud")
PRIVATE_FILES = (".netrc", ".git-credentials", ".config/gh/hosts.yml")


@lru_cache(maxsize=8)
def usable(binary):
    true = shutil.which("true", path=os.defpath)
    if not true:
        return False
    try:
        outcome = subprocess.run(
            [binary, "--unshare-pid", "--die-with-parent", "--ro-bind", "/", "/",
             "--dev", "/dev", "--proc", "/proc", true],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return outcome.returncode == 0


def access(config):
    mode = config["access_mode"]
    if mode == "trusted":
        return "trusted", None, None
    binary = shutil.which("bwrap")
    if binary and usable(binary):
        return "workspace", binary, None
    message = "Workspace isolation needs a working bubblewrap on this host"
    if mode == "workspace":
        raise Unavailable("workspace_unavailable", message)
    return "trusted", None, message


def command(args, base, project, config, binary, env, scratch):
    if binary is None:
        return args
    home = Path.home()
    cache = Path(env.get("XDG_CACHE_HOME") or home / ".cache").expanduser()
    writable = [Path(project), Path(scratch), cache]
    for name in config["writable_paths"]:
        path = Path(name).expanduser()
        if not path.is_absolute() or not path.is_dir():
            raise Unavailable("invalid_configuration", f"writable_paths requires an existing absolute directory: {name}")
        writable.append(path)

    wrapped = [binary, "--unshare-pid", "--die-with-parent", "--ro-bind", "/", "/",
               "--dev", "/dev", "--proc", "/proc"]
    for path in sorted({path.resolve() for path in writable if path.is_dir()}, key=lambda path: (len(path.parts), path)):
        wrapped.extend(("--bind", str(path), str(path)))
    private = {base.resolve()} | {home / name for name in PRIVATE_DIRECTORIES if (home / name).is_dir()}
    for path in sorted({path.resolve() for path in private}, key=lambda path: (len(path.parts), path)):
        if path == Path(project) or path in Path(project).parents:
            raise Unavailable("protected_workspace", f"The task directory overlaps protected storage: {path}")
        wrapped.extend(("--tmpfs", str(path)))
    for name in PRIVATE_FILES:
        path = home / name
        if path.is_file():
            path = path.resolve()
            wrapped.extend(("--ro-bind", "/dev/null", str(path)))
    return [*wrapped, "--", *args]
