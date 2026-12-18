"""Local Git plumbing shared by search and memory."""
import hashlib
import json
import os
from pathlib import Path
import selectors
import stat
import subprocess
import time


SEARCH_OUTPUT_LIMIT = 16 * 1024 * 1024
GIT_METADATA_LIMIT = 16 * 1024


class GitOutputLimit(subprocess.SubprocessError):
    pass


def git_env():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    # An incomplete local object database must not trigger a lazy fetch.
    env["GIT_ALLOW_PROTOCOL"] = ""
    return env


def git_command(root, *args):
    return ["git", "-C", str(root), "-c", "core.fsmonitor=false",
            "-c", "core.hooksPath=/dev/null", *args]


def git_chunks(command, *, max_bytes, timeout=10, ok=(0,)):
    """Read bounded stdout and discard stderr under one deadline."""
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as ready, subprocess.Popen(
            command, env=git_env(), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            ready.register(process.stdout, selectors.EVENT_READ)
            remaining = max_bytes
            while True:
                wait = deadline - time.monotonic()
                if wait <= 0 or not ready.select(wait):
                    raise subprocess.TimeoutExpired(command, timeout)
                chunk = os.read(process.stdout.fileno(), min(65_536, remaining + 1))
                if not chunk:
                    break
                remaining -= len(chunk)
                if remaining < 0:
                    raise GitOutputLimit("Excess Git output")
                yield chunk
            status = process.wait(timeout=max(0, deadline - time.monotonic()))
            if status not in ok:
                raise subprocess.CalledProcessError(status, command)
        finally:
            if process.poll() is None:
                process.kill()


def git_records(command, **limits):
    """Yield complete NUL-delimited records, including across reads."""
    pending = bytearray()
    for chunk in git_chunks(command, **limits):
        *records, tail = chunk.split(b"\0")
        if records:
            pending.extend(records[0])
            yield bytes(pending)
            yield from records[1:]
            pending.clear()
        pending.extend(tail)
    if pending:
        raise subprocess.SubprocessError("Incomplete Git output")


def git(root, *args, max_bytes=GIT_METADATA_LIMIT):
    output = b"".join(git_chunks(git_command(root, *args), max_bytes=max_bytes))
    return os.fsdecode(output).rstrip("\n")


def root_for(cwd):
    return Path(git(cwd, "rev-parse", "--show-toplevel"))


def repository(root):
    common, worktree, revision = git(
        root, "rev-parse", "--path-format=absolute", "--git-common-dir",
        "--absolute-git-dir", "--verify", "HEAD^{commit}").splitlines()
    command = git_command(root, "worktree", "list", "--porcelain", "-z")
    target = b"worktree " + os.fsencode(root)
    registered = False
    for record in git_records(command, max_bytes=4 * 1024 * 1024):
        registered |= record == target
    if not registered:
        raise ValueError("Current directory is outside a registered Git worktree")
    # Local filesystem identity also distinguishes repositories with identical history and origins.
    parts = []
    for location in (root, Path(common), Path(common) / "objects", Path(worktree)):
        real = location.resolve(strict=True)
        info = real.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Invalid Git directory")
        parts.append((str(real), info.st_dev, info.st_ino))
    return "s" + hashlib.sha256(json.dumps(parts).encode()).hexdigest(), revision


