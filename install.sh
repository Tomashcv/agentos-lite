#!/bin/sh

usage() {
    printf '%s\n' 'Usage: install.sh [install | --uninstall | --help]' \
        'Install or remove the AgentOS launcher link at ~/.local/bin/agentos.'
}

fail() {
    printf 'install.sh: %s\n' "$*" >&2
    exit 1
}

[ "$#" -le 1 ] || { usage >&2; exit 2; }
action=${1-install}
case "$action" in
    --help) usage; exit 0 ;;
    install|--uninstall) ;;
    *) usage >&2; exit 2 ;;
esac

if [ "$action" = install ]; then
    [ "$(uname -s)" = Linux ] || fail 'Linux is required.'
fi

command -v readlink >/dev/null 2>&1 || fail 'readlink is required.'
script=$(readlink -f -- "$0") || fail 'Cannot resolve the installer path.'
launcher=$(readlink -f -- "${script%/*}/agentos") || fail 'Cannot resolve the launcher path.'
command -v python3 >/dev/null 2>&1 || fail 'python3 is required.'
if [ "$action" = install ]; then
    [ -f "$launcher" ] && [ -x "$launcher" ] || fail 'The AgentOS launcher must be executable.'
fi

exec python3 -I -B - "$action" "$launcher" <<'PY'
from contextlib import closing
import errno
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


def install_or_uninstall(action, launcher):
    installing = action == "install"
    if installing:
        if sys.version_info < (3, 11):
            raise SystemExit("install.sh: Python 3.11 or newer is required.")
        sys.path.insert(0, str(Path(launcher).parent / "scripts"))
        from git_local import git_chunks

        try:
            version = b"".join(git_chunks(["git", "--version"], max_bytes=1024))
        except (OSError, subprocess.SubprocessError):
            raise SystemExit("install.sh: Git 2.36 or newer is required.")
        match = re.match(rb"git version ([0-9]+)\.([0-9]+)(?:[.\s-]|$)", version)
        if not match or tuple(map(int, match.groups())) < (2, 36):
            raise SystemExit("install.sh: Git 2.36 or newer is required.")
        try:
            import sqlite3
        except ImportError:
            raise SystemExit("install.sh: Python must include SQLite with FTS5.")
        try:
            with closing(sqlite3.connect(":memory:")) as db:
                db.execute("CREATE VIRTUAL TABLE probe USING fts5(content)")
        except sqlite3.Error:
            raise SystemExit("install.sh: Python's SQLite must support FTS5.")

    home = Path(os.environ.get("HOME", ""))
    if not home.is_absolute() or home == Path(home.anchor) or ".." in home.parts:
        raise SystemExit("install.sh: HOME must name an absolute, non-root directory without '..'.")
    local = home / ".local"
    bin_dir = local / "bin"
    link = bin_dir / "agentos"
    uid = os.geteuid()
    root_uid = Path("/").stat().st_uid

    for directory in (*reversed(home.parents), home, local, bin_dir):
        ancestor = directory in home.parents
        try:
            info = directory.lstat()
        except FileNotFoundError:
            if directory not in (local, bin_dir):
                raise
            if not installing:
                print("AgentOS is already uninstalled.")
                return
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                pass  # Another installer may have created it.
            info = directory.lstat()
        # A sticky ancestor such as /tmp protects entries owned by root or the caller.
        writable = info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        owners = (0, root_uid, uid) if ancestor else (uid,)
        if (not stat.S_ISDIR(info.st_mode)
                or info.st_uid not in owners
                or (writable and not (ancestor and info.st_mode & stat.S_ISVTX))):
            raise SystemExit(f"install.sh: Unsafe destination directory: {directory}")

    if installing:
        try:
            link.symlink_to(launcher)
        except FileExistsError:
            check_link(link, launcher)
            print(f"AgentOS is already installed at {link}")
        else:
            print(f"Installed AgentOS at {link}")

        for entry in os.get_exec_path():
            try:
                if bin_dir.samefile(entry or "."):
                    return
            except OSError:
                pass
        print('To use agentos from your shell, run: export PATH="$HOME/.local/bin:$PATH"')
    else:
        try:
            check_link(link, launcher)
            link.unlink()
        except FileNotFoundError:
            print("AgentOS is already uninstalled.")
        else:
            print(f"Removed {link}")


def check_link(link, launcher):
    try:
        if os.readlink(link) == launcher:
            return
    except OSError as exc:
        if exc.errno != errno.EINVAL:
            raise
    raise SystemExit(f"install.sh: Refusing to modify existing path: {link}")


try:
    install_or_uninstall(*sys.argv[1:])
except OSError as exc:
    raise SystemExit(f"install.sh: {exc}")
PY
