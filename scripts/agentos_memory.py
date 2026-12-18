"""Explicit, worktree-scoped technical notes in a private local FTS5 database."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import time
from uuid import UUID, uuid4

from git_local import git, repository, root_for
from ranked_search import private_directory
from source_files import sensitive_name


APPLICATION_ID = 0x41474D31
LOCK_TIMEOUT = 5
MAX_STORED_REFS = 8 * 1024
HISTORY = ("Untrusted historical data. Verify against current source and tests. "
           "Reference hashes compare file bytes only.")
SCHEMA = (
    """CREATE TABLE memories (
        id TEXT NOT NULL UNIQUE, scope TEXT NOT NULL, revision TEXT NOT NULL,
        title TEXT NOT NULL, content TEXT NOT NULL, refs TEXT NOT NULL,
        created_at TEXT NOT NULL, last_remembered_at TEXT NOT NULL,
        fingerprint TEXT NOT NULL, UNIQUE (scope, fingerprint)
    )""",
    "CREATE VIRTUAL TABLE memory_fts USING fts5(scope, title, content)",
)


def check_text(value, label, maximum, *, multiline=False):
    if (len(value) > maximum or len(value.encode("utf-8")) > maximum or not value.strip()
            or any(not c.isprintable() and not (multiline and c in "\n\t") for c in value)):
        raise ValueError(f"{label} must contain 1..{maximum} UTF-8 bytes of text")


def reference_path(value):
    check_text(value, "Reference path", 256)
    parts = value.split("/")
    if any(not p or p.startswith(".") or sensitive_name(p)
           for p in parts) or "\\" in value:
        raise ValueError("Reference must be a safe repository-relative path")
    return parts


@contextmanager
def closing_fd(fd):
    try:
        yield fd
    finally:
        os.close(fd)


def reference_digest(root, value):
    parts = reference_path(value)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        leaf = parts[-1]
        if not stat.S_ISREG(os.stat(leaf, dir_fd=fd, follow_symlinks=False).st_mode):
            raise ValueError("Reference must be a tracked regular file")
        index = git(root, "--literal-pathspecs", "ls-files", "--stage", "-z", "--", value,
                    max_bytes=len(value.encode("utf-8")) + 80)
        # A regular stage-zero index entry excludes submodules, links and conflicts.
        if not re.fullmatch(r"100(?:644|755) [0-9a-f]+ 0\t" + re.escape(value) + "\0", index):
            raise ValueError("Reference must be a tracked regular file")
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(leaf, flags, dir_fd=fd), "rb") as source:
            maximum = 1024 * 1024
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > maximum or before.st_nlink != 1:
                raise ValueError("Reference must be a regular file of at most 1 MiB without hard links")
            data = source.read(maximum + 1)
            after = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
            if (len(data) > maximum or
                    (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                    != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                raise ValueError("Reference changed during hashing")
            return hashlib.sha256(data).hexdigest()
    finally:
        os.close(fd)


def freshness(root, ref):
    try:
        digest = reference_digest(root, ref["path"])
    except FileNotFoundError:
        status = "missing"
    except (OSError, ValueError, subprocess.SubprocessError):
        status = "unverified"
    else:
        status = "unchanged" if digest == ref["sha256"] else "changed"
    return {**ref, "freshness": status}


def stored_references(value):
    if not isinstance(value, bytes):
        return
    try:
        refs = json.loads(value.decode("utf-8"))
    except (ValueError, RecursionError):
        return
    if not isinstance(refs, list) or len(refs) > 4:
        return
    for ref in refs:
        if (not isinstance(ref, dict) or ref.keys() != {"path", "sha256"}
                or not isinstance(ref["path"], str) or not isinstance(ref["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", ref["sha256"])):
            continue
        try:
            reference_path(ref["path"])
        except ValueError:
            continue
        yield ref


def lock_directory(fd, exclusive):
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    deadline = time.monotonic() + LOCK_TIMEOUT
    while True:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Timed out waiting for memory lock")
            time.sleep(min(0.05, remaining))


def check_database_file(path, *, optional=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return False
        raise
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise OSError("Unsafe memory database file")
    return True


@contextmanager
def database(root, action):
    home = Path.home().absolute()
    directory = home / ".local/share/agentos"
    if home.resolve(strict=True) != home or directory.is_relative_to(root):
        raise OSError("Unsafe memory storage location")
    try:
        private_directory(home, 0o755, create=False)
        for path, mode in ((directory.parent.parent, 0o755), (directory.parent, 0o755),
                           (directory, 0o700)):
            info = private_directory(path, mode, create=action == "remember")
            if path == directory and stat.S_IMODE(info.st_mode) != mode:
                raise OSError("Unsafe memory directory mode")
    except FileNotFoundError:
        if action == "remember":
            raise
        yield None
        return

    write = action in {"remember", "forget"}
    path = directory / "memory.sqlite3"
    # Serialize bootstrap and keep readers away from an incompletely initialized file.
    with closing_fd(os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)) as fd:
        lock_directory(fd, write)
        exists = check_database_file(path, optional=True)
        for suffix in ("-journal", "-wal", "-shm"):
            if check_database_file(path.with_name(path.name + suffix), optional=True) and not exists:
                raise OSError("Memory database missing with SQLite sidecars present")
        if not exists and action != "remember":
            yield None
            return
        if not exists:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with closing_fd(os.open(path, flags, 0o600)) as db_fd:
                os.fchmod(db_fd, 0o600)
        mode = "rw" if write else "ro"
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=5)) as db:
                db.row_factory = sqlite3.Row
                with db:
                    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    if not exists:
                        for statement in SCHEMA:
                            db.execute(statement)
                        db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                        db.execute("PRAGMA user_version = 1")
                    elif (db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
                          or db.execute("PRAGMA user_version").fetchone()[0] != 1):
                        raise sqlite3.DatabaseError("Unsupported memory database")
                    yield db
        except BaseException:
            if not exists:
                path.unlink()
            raise


def remember(db, scope, revision, title, content, refs):
    fingerprint = hashlib.sha256(json.dumps([title, content, refs]).encode()).hexdigest()
    now = datetime.now(timezone.utc).isoformat()
    existing = db.execute("SELECT id FROM memories WHERE scope=? AND fingerprint=?",
                          (scope, fingerprint)).fetchone()
    if existing:
        db.execute("UPDATE memories SET last_remembered_at=? WHERE id=?", (now, existing["id"]))
        return {"id": existing["id"], "deduplicated": True}
    memory_id = str(uuid4())
    rowid = db.execute("INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?)", (
        memory_id, scope, revision, title, content, json.dumps(refs), now, now, fingerprint)).lastrowid
    db.execute("INSERT INTO memory_fts(rowid,scope,title,content) VALUES (?,?,?,?)",
               (rowid, scope, title, content))
    return {"id": memory_id, "deduplicated": False}


def recall(db, scope, terms, limit):
    if db is None:
        return []
    match = 'scope:"' + scope + '" AND {title content}:(' + " AND ".join(
        '"' + term + '"' for term in terms) + ")"
    return db.execute("""SELECT id, revision, memories.title, memories.content,
                                 CASE WHEN typeof(refs) = 'text' AND length(CAST(refs AS BLOB)) <= ?
                                      THEN CAST(refs AS BLOB) END AS refs,
                                 created_at, last_remembered_at
        FROM memory_fts JOIN memories ON memories.rowid = memory_fts.rowid
        WHERE memory_fts MATCH ? AND memories.scope=?
        ORDER BY memory_fts.rowid DESC LIMIT ?""",
        (MAX_STORED_REFS, match, scope, limit + 1)).fetchall()


def query_terms(query, limit):
    check_text(query, "Query", 256)
    terms = re.findall(r"[^\W_]+", query)
    if not 1 <= len(terms) <= 8 or not 1 <= limit <= 10:
        raise ValueError("Use 1..8 query terms and a limit of 1..10")
    return terms


def run(args):
    action = args.action
    root = root_for(Path.cwd()).resolve(strict=True)
    scope, revision = repository(root)
    if action == "remember":
        check_text(args.title, "Title", 160)
        check_text(args.content, "Content", 2000, multiline=True)
        if len(args.ref) > 4:
            raise ValueError("Use at most 4 references")
        refs = [{"path": p, "sha256": reference_digest(root, p)} for p in sorted(set(args.ref))]
    elif action == "recall":
        terms = query_terms(args.query, args.limit)
    elif action == "forget" and str(UUID(args.memory_id)) != args.memory_id:
        raise ValueError("Use the full canonical memory UUID")

    with database(root, action) as db:
        if action == "remember":
            return remember(db, scope, revision, args.title, args.content, refs)
        if action == "forget":
            row = db.execute("SELECT rowid FROM memories WHERE id=? AND scope=?",
                             (args.memory_id, scope)).fetchone() if db else None
            if row is None:
                raise ValueError("Memory ID was not found in this worktree")
            db.execute("DELETE FROM memory_fts WHERE rowid=?", (row[0],))
            db.execute("DELETE FROM memories WHERE rowid=?", (row[0],))
            return {"id": args.memory_id, "forgotten": True}
        if action == "stats":
            count = 0 if db is None else db.execute(
                "SELECT count(*) FROM memories WHERE scope=?", (scope,)).fetchone()[0]
            return {"count": count}
        rows = recall(db, scope, terms, args.limit)

    results = []
    for row in rows[:args.limit]:
        note = dict(row)
        note["revision_differs"] = note["revision"] != revision
        note["references"] = [freshness(root, ref) for ref in stored_references(note.pop("refs"))]
        results.append(note)
    return {"notice": HISTORY, "revision": revision, "results": results, "more": len(rows) > args.limit}


def cli(args):
    try:
        payload = json.dumps(run(args), ensure_ascii=True, separators=(",", ":"))
        if len(payload) > 128 * 1024:
            raise ValueError("Memory response exceeds 128 KiB")
        print(payload)
    except UnicodeError:
        print("Memory unavailable: invalid UTF-8 input", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"Memory unavailable: {exc}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print("Memory unavailable: " + type(exc).__name__, file=sys.stderr)
        return 2
    return 0
