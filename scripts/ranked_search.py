"""Weighted local search; persist the rebuildable index only on explicit request."""
from functools import lru_cache
import hashlib
from heapq import nsmallest
import os
from pathlib import Path
import re
import sqlite3
import stat

from git_local import SEARCH_OUTPUT_LIMIT, git_command, git_records
from source_files import read_source, sensitive_name

WORDS = re.compile(r"[A-Za-z0-9_]+")
DECL = re.compile(r"^\s*(?:(?:export|default|async|public|private|static)\s+)*(?:def|function|class|interface|struct|fn|func)\s+([\w$]+)")
CODE = {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".go", ".rs", ".java", ".c", ".cpp", ".h", ".sol", ".sql"}
MAX_FILE = 256_000
MAX_FILES = 2000
MAX_BYTES = 16_000_000
# Bump on index schema, tokenization, extraction or source eligibility changes.
CACHE_VERSION = 2


class InvalidRankedQuery(ValueError):
    pass


def words(value):
    return " ".join(WORDS.findall(re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value).replace("_", " "))).lower()


def private_directory(path, mode, *, create=True):
    if create:
        path.mkdir(mode=mode, exist_ok=True)
    s = path.lstat()
    forbidden = 0o077 if mode == 0o700 else 0o022
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & forbidden:
        raise OSError("Unsafe cache directory")
    return s


def cache_database(root):
    # One database per resolved worktree; never put the cache in source control.
    home = Path.home().resolve()
    base = home / ".cache"
    directory = base / "agentos-lite"
    if directory.is_relative_to(root):
        raise OSError("Cache would be inside repository")
    private_directory(base, 0o755)
    private_directory(directory, 0o700)
    key = hashlib.sha256(os.fsencode(root)).hexdigest()
    path = directory / f"ranked-v{CACHE_VERSION}-{key}.sqlite3"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    s = path.lstat()
    if (not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid()
            or s.st_mode & 0o077 or s.st_nlink != 1):
        raise OSError("Unsafe cache database")
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        try:
            s = sidecar.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid()
                or s.st_mode & 0o077 or s.st_nlink != 1):
            raise OSError("Unsafe cache sidecar")
    return path


def index_file(db, rel, lines):
    p = Path(rel)
    title, path = words(p.stem), words(rel)
    # One file row plus declaration rows with nearby context.
    first = db.execute("INSERT INTO search VALUES (?,?,?,?,?,?,?)",
                       ("", title, path, words(" ".join(lines)), 1, rel, "")).lastrowid
    last = first
    if p.suffix.lower() in CODE:
        for i, line in enumerate(lines):
            m = DECL.match(line)
            if m:
                last = db.execute("INSERT INTO search VALUES (?,?,?,?,?,?,?)",
                                  (words(m[1]), title, path, words(" ".join(lines[i:i+12])),
                                   i+1, rel, m[1])).lastrowid
    return first, last


def refresh(db, root, paths):
    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(symbol, title, path, body, line UNINDEXED, file UNINDEXED, original UNINDEXED)")
    db.execute("""CREATE TABLE IF NOT EXISTS files (
        path TEXT PRIMARY KEY, digest BLOB NOT NULL,
        first_row INTEGER NOT NULL, last_row INTEGER NOT NULL)""")
    old = {p: (digest, first, last) for p, digest, first, last in
           db.execute("SELECT path,digest,first_row,last_row FROM files")}
    skipped = indexed = total_bytes = updated = reused = removed = 0

    def forget(rel, entry):
        # Each file's rows were inserted together under the same write transaction.
        db.execute("DELETE FROM search WHERE rowid BETWEEN ? AND ?", entry[1:])
        db.execute("DELETE FROM files WHERE path=?", (rel,))

    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for rel in paths:
            p = Path(rel)
            if (len(rel) > 512 or p.is_absolute() or ".." in p.parts
                    or p.suffix.lower() not in CODE | {".md", ".txt", ".rst"}):
                continue
            if any(part.startswith(".") or part.lower() in {"node_modules", "vendor", "dist", "build"}
                   or sensitive_name(part) for part in p.parts):
                continue
            if indexed >= MAX_FILES:
                skipped += 1
                continue
            try:
                rel.encode("utf-8")
                data = read_source(root_fd, p, min(MAX_FILE, MAX_BYTES - total_bytes),
                                   single_link=True)
                digest = hashlib.sha256(data).digest()
                entry = old.get(rel)
                unchanged = entry is not None and entry[0] == digest
                if not unchanged:
                    lines = data.decode("utf-8").splitlines()
            except (OSError, UnicodeError, ValueError):
                skipped += 1
                continue
            if unchanged:
                reused += 1
            else:
                if entry is not None:
                    forget(rel, entry)
                first, last = index_file(db, rel, lines)
                db.execute("INSERT INTO files VALUES (?,?,?,?)", (rel, digest, first, last))
                updated += 1
            old.pop(rel, None)
            indexed += 1
            total_bytes += len(data)
        # Drop deleted, excluded, unreadable and over-budget files before searching.
        for rel, entry in old.items():
            forget(rel, entry)
            removed += 1
    finally:
        os.close(root_fd)
    return indexed, skipped, {"updated": updated, "reused": reused, "removed": removed}


def path_weight(file):
    parts = Path(file.lower()).parts
    experimental = any(re.search(r"(?:^|[-_])(?:poc|prototype|legacy|archive|experimental)(?:$|[-_])", p)
                       for p in parts)
    test = any(p in {"test", "tests", "spec"} or ".test." in p or ".spec." in p for p in parts)
    return (0.25 if experimental else 1.0) * (0.6 if test else 1.0)


def ranked(root, query, limit=5, *, cached=False, graph_snapshot=None):
    terms = words(query).split()
    if not terms or len(terms) > 16 or len(query) > 256 or "\x00" in query or not 1 <= limit <= 20:
        raise InvalidRankedQuery("Invalid search")
    root = Path(root).resolve()
    database = cache_database(root) if cached else ":memory:"
    db = sqlite3.connect(database, timeout=2)
    weight = lru_cache(maxsize=MAX_FILES)(path_weight)
    best = {}
    try:
        # Serialize cache writers and roll back the entire refresh on failure.
        with db:
            db.execute("BEGIN IMMEDIATE")
            command = git_command(root, "ls-files", "-z")
            paths = sorted({os.fsdecode(p) for p in git_records(
                command, max_bytes=SEARCH_OUTPUT_LIMIT) if p})
            indexed, skipped, counts = refresh(db, root, paths)
            match = " AND ".join('"' + t + '"' for t in terms)
            hits = db.execute("""SELECT original,file,line,bm25(search,12,6,2,1,0,0,0) AS rank
                                 FROM search WHERE search MATCH ?""", (match,))
            for symbol, path, line, score in hits:
                # Preserve the first row for equal scores and locations.
                order = (score * weight(path), path, line)
                previous = best.get(path)
                if previous is None or order < previous[0]:
                    best[path] = (order, symbol)
    finally:
        db.close()

    structural = []
    if graph_snapshot is not None:
        from graph_snapshot import graph_hits

        structural = graph_hits(root, graph_snapshot, terms, limit + 1, words)
    unique = {hit["path"]: hit for hit in structural}
    for (_, path, line), symbol in nsmallest(
            limit + 1 - len(unique),
            (hit for path, hit in best.items() if path not in unique), key=lambda hit: hit[0]):
        unique[path] = {"path": path, "line": line, "symbol": symbol}
    scope = "tracked supported text; heuristic declarations; weighted FTS5"
    if structural:
        scope = "validated graph-assisted symbol locations; " + scope
    result = {"scope": scope,
              "indexed_files": indexed, "skipped": skipped,
              "results": list(unique.values())[:limit],
              "more": len(unique) > limit}
    if cached:
        result["cache"] = counts
    return result
