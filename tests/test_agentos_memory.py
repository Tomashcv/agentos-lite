from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/agentos.py"
ENTRY = """\
import runpy
import sys
from pathlib import Path
from unittest.mock import patch
with patch.object(Path, 'home', return_value=Path(sys.argv.pop(1))):
    sys.path.insert(0, str(Path(sys.argv[1]).parent))
    runpy.run_path(sys.argv.pop(1), run_name='__main__')
"""


class AgentOSMemory(unittest.TestCase):
    def setUp(self):
        area = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = area / "home"
        self.home.mkdir(mode=0o700)
        self.root = area / "repo"
        self.root.mkdir()
        self.git("init", "-q")
        self.source = self.root / "source.py"
        self.source.write_bytes(b"original\n")
        self.git("add", "source.py")
        self.git("commit", "-qm", "Initial")
        self.database = self.home / ".local/share/agentos/memory.sqlite3"

    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", "-c", "user.name=Memory Test", "-c", "user.email=memory@example.test",
             "-c", "commit.gpgsign=false", *args], cwd=cwd or self.root, timeout=10)

    def cli(self, *args, cwd=None, status=0):
        run = subprocess.run([sys.executable, "-B", "-c", ENTRY, str(self.home), str(SCRIPT), *args],
                             cwd=cwd or self.root, capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode, status, run.stderr)
        if status:
            self.assertEqual(run.stdout, "")
            return run.stderr
        return json.loads(run.stdout)

    def remember(self, *refs, title="Cache design", content="Cache keys include the checkout."):
        return self.cli("remember", "--title", title, "--content", content,
                        *(arg for ref in refs for arg in ("--ref", ref)))

    def test_persistence_deduplication_and_deletion(self):
        self.assertEqual(self.cli("stats"), {"count": 0})
        self.assertEqual(self.cli("recall", "cache")["results"], [])
        self.assertFalse(self.database.parent.exists())
        first = self.remember("source.py")
        duplicate = self.remember("source.py", "source.py")
        self.assertEqual(duplicate, {"id": first["id"], "deduplicated": True})
        self.assertEqual(stat.S_IMODE(self.database.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.database.stat().st_mode), 0o600)
        result = self.cli("recall", "CACHE checkout")
        self.assertIn("Untrusted historical data", result["notice"])
        self.assertEqual(len(result["results"]), 1)
        note = result["results"][0]
        self.assertEqual(note["id"], first["id"])
        self.assertEqual(note["content"], "Cache keys include the checkout.")
        self.assertEqual(note["revision"], result["revision"])
        self.assertFalse(note["revision_differs"])
        self.assertLessEqual(note["created_at"], note["last_remembered_at"])
        self.assertEqual(note["references"], [{
            "path": "source.py", "freshness": "unchanged",
            "sha256": hashlib.sha256(b"original\n").hexdigest()}])
        self.cli("forget", first["id"][:8], status=2)
        self.assertTrue(self.cli("forget", first["id"])["forgotten"])
        self.assertEqual(self.cli("stats"), {"count": 0})
        self.assertEqual(self.cli("recall", "cache")["results"], [])
        self.cli("forget", first["id"], status=2)

    def test_existing_version_one_schema(self):
        common, worktree, revision = self.git(
            "rev-parse", "--path-format=absolute", "--git-common-dir",
            "--absolute-git-dir", "--verify", "HEAD^{commit}").decode().splitlines()
        identity = []
        for path in (self.root, Path(common), Path(common) / "objects", Path(worktree)):
            real = path.resolve(strict=True)
            info = real.stat()
            identity.append((str(real), info.st_dev, info.st_ino))
        scope = "s" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        note_id = "00000000-0000-4000-8000-000000000001"
        title, content = "Existing note", "Synthetic compatibility record."
        refs = [{"path": "source.py", "sha256": hashlib.sha256(b"original\n").hexdigest()}]
        fingerprint = hashlib.sha256(json.dumps([title, content, refs]).encode()).hexdigest()
        timestamp = "2024-01-01T00:00:00+00:00"

        for directory in (self.home / ".local", self.home / ".local/share", self.database.parent):
            directory.mkdir(mode=0o700)
        self.database.touch(mode=0o600)
        db = sqlite3.connect(self.database)
        try:
            with db:
                db.executescript("""
                    PRAGMA application_id = 0x41474D31;
                    PRAGMA user_version = 1;
                    CREATE TABLE memories (
                        id TEXT NOT NULL UNIQUE, scope TEXT NOT NULL, revision TEXT NOT NULL,
                        title TEXT NOT NULL, content TEXT NOT NULL, refs TEXT NOT NULL,
                        created_at TEXT NOT NULL, last_remembered_at TEXT NOT NULL,
                        fingerprint TEXT NOT NULL, UNIQUE (scope, fingerprint)
                    );
                    CREATE VIRTUAL TABLE memory_fts USING fts5(scope, title, content);
                """)
                db.execute("INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?)", (
                    note_id, scope, revision, title, content, json.dumps(refs),
                    timestamp, timestamp, fingerprint))
                db.execute("INSERT INTO memory_fts(rowid,scope,title,content) VALUES (1,?,?,?)",
                           (scope, title, content))
        finally:
            db.close()

        result = self.cli("recall", "compatibility")
        self.assertEqual(result["results"][0]["id"], note_id)
        self.assertEqual(result["results"][0]["references"], [
            {**refs[0], "freshness": "unchanged"}])
        self.assertEqual(self.remember("source.py", title=title, content=content),
                         {"id": note_id, "deduplicated": True})
        self.assertEqual(self.cli("stats"), {"count": 1})
        self.assertTrue(self.cli("forget", note_id)["forgotten"])
        self.assertEqual(self.cli("stats"), {"count": 0})

    def test_scope_isolates_clone_worktree_and_replacement(self):
        original = self.remember()["id"]
        clone = self.root.parent / "clone"
        worktree = self.root.parent / "worktree"
        self.git("clone", "-q", "--local", str(self.root), str(clone))
        self.git("worktree", "add", "-q", "--detach", str(worktree), "HEAD")
        for checkout in (clone, worktree):
            self.assertEqual(self.cli("stats", cwd=checkout), {"count": 0})
            self.assertEqual(self.cli("recall", "cache", cwd=checkout)["results"], [])
            self.cli("forget", original, cwd=checkout, status=2)
            other = self.cli("remember", "--title", "Cache design", "--content", "Independent",
                             cwd=checkout)
            self.assertNotEqual(other["id"], original)
        nested = self.root / "nested"
        nested.mkdir()
        self.assertEqual(self.cli("stats", cwd=nested), {"count": 1})
        self.root.rename(self.root.with_name("moved"))
        self.git("clone", "-q", str(clone), str(self.root), cwd=clone)
        self.assertEqual(self.cli("stats"), {"count": 0})

    def test_revision_and_reference_freshness_are_independent(self):
        note_id = self.remember("source.py")["id"]

        def note():
            return self.cli("recall", "cache")["results"][0]

        self.git("commit", "--allow-empty", "-qm", "Different HEAD")
        self.assertEqual(self.remember("source.py")["id"], note_id)
        self.assertTrue(note()["revision_differs"])
        self.assertEqual(note()["references"][0]["freshness"], "unchanged")
        self.source.write_bytes(b"edited\0binary\n")
        self.assertEqual(note()["references"][0]["freshness"], "changed")
        self.remember("source.py", title="Binary source")
        self.git("rm", "-f", "source.py")
        self.assertEqual(note()["references"][0]["freshness"], "missing")
        self.source.write_bytes(b"untracked")
        self.assertEqual(note()["references"][0]["freshness"], "unverified")
        self.source.unlink()
        self.source.symlink_to(self.home / "missing")
        self.assertEqual(note()["references"][0]["freshness"], "unverified")

    def test_concurrent_initialization_writes_and_deduplication(self):
        def write(i):
            memory_id = self.remember("source.py", title=f"Cache note {i % 4}")["id"]
            self.assertIn(self.cli("stats")["count"], range(1, 5))
            return memory_id

        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(write, range(16)))
        self.assertEqual(len(set(ids)), 4)
        self.assertEqual(self.cli("stats"), {"count": 4})
        default = self.cli("recall", "cache")
        self.assertEqual(len(default["results"]), 3)
        self.assertTrue(default["more"])
        self.assertEqual({row["id"] for row in self.cli("recall", "cache", "--limit", "10")["results"]},
                         set(ids))

    def test_malformed_commands_and_unsafe_references(self):
        (self.root / "link").symlink_to(self.source)
        (self.root / "alias").symlink_to(self.root, target_is_directory=True)
        (self.root / "untracked").touch()
        for name in (".env", "server.pem", "api-token.txt"):
            (self.root / name).touch()
        self.git("add", "-f", "link", ".env", "server.pem", "api-token.txt")
        bad_refs = ("../source.py", str(self.source), "a/../source.py", "source.py/",
                    "link", "alias/source.py", "untracked", ".env", "server.pem", "api-token.txt",
                    ":(glob)*", "a" * 257)
        for path in bad_refs:
            with self.subTest(path=path):
                self.cli("remember", "--title", "Title", "--content", "Note", "--ref", path, status=2)
        self.cli("remember", "--title", "Title", "--content", "Note",
                 *(("--ref", "source.py") * 5), status=2)
        self.cli("remember", "--title", "Title", "--content", "x" * 2001, status=2)
        self.cli("remember", "--title", "é" * 81, "--content", "Note", status=2)
        self.cli("remember", "--title", "   ", "--content", "Note", status=2)
        self.cli("recall", "cache", "--limit", "11", status=2)
        self.cli("recall", "* \" : -", status=2)
        self.cli("recall", "a " * 9, status=2)
        self.assertFalse(self.database.exists())
        self.remember()
        self.assertEqual(self.cli("recall", 'cache OR * "missing"')["results"], [])

    def test_shared_and_exclusive_lock_acquisition_time_out(self):
        self.remember()
        fd = os.open(self.database.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with ThreadPoolExecutor(max_workers=2) as pool:
                reader = pool.submit(self.cli, "stats", status=2)
                writer = pool.submit(self.cli, "remember", "--title", "Test",
                                     "--content", "Test", status=2)
                for future in (reader, writer):
                    self.assertIn("Timed out waiting for memory lock", future.result())
        finally:
            os.close(fd)
        self.assertEqual(self.cli("stats"), {"count": 1})

    def test_malformed_reference_metadata_keeps_note_and_valid_references(self):
        note_id = self.remember("source.py")["id"]
        valid = {"path": "source.py", "sha256": hashlib.sha256(b"original\n").hexdigest()}
        samples = (
            ("{", []),
            ("{}", []),
            (b'[]', []),
            (" " * 9000 + "[]", []),
            ("[" * 1500 + "]" * 1500, []),
            (json.dumps([None, {"path": 1}, {"path": "source.py", "sha256": 7}, valid]),
             [{**valid, "freshness": "unchanged"}]),
            (json.dumps([{**valid, "path": "../source.py"},
                         {**valid, "path": "tokens/source.py"},
                         {**valid, "sha256": "bad"},
                         {**valid, "path": "\ud800.py"}]), []),
            (json.dumps([valid] * 5), []),
        )
        with sqlite3.connect(self.database) as db:
            for value, expected in samples:
                with self.subTest(value_type=type(value), size=len(value)):
                    db.execute("UPDATE memories SET refs=?", (value,))
                    db.commit()
                    result = self.cli("recall", "cache")["results"][0]
                    self.assertEqual(result["id"], note_id)
                    self.assertEqual(result["references"], expected)
            db.execute("UPDATE memories SET refs=CAST(X'FF' AS TEXT)")
            db.commit()
            self.assertEqual(self.cli("recall", "cache")["results"][0]["references"], [])
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (1,))

    def test_permissions_symlinks_and_corruption_fail_closed(self):
        self.remember()
        data = self.database.read_bytes()
        self.database.chmod(0o644)
        self.cli("recall", "cache", status=2)
        self.database.chmod(0o600)
        sidecar = self.database.with_name(self.database.name + "-journal")
        sidecar.symlink_to(self.source)
        self.cli("recall", "cache", status=2)
        sidecar.unlink()
        self.database.parent.chmod(0o755)
        self.cli("stats", status=2)
        self.database.parent.chmod(0o700)
        alternative = self.database.with_suffix(".backup")
        self.database.rename(alternative)
        self.database.symlink_to(alternative)
        self.cli("remember", "--title", "Title", "--content", "Note", status=2)
        self.assertEqual(alternative.read_bytes(), data)
        self.database.unlink()
        os.link(alternative, self.database)
        self.cli("stats", status=2)
        self.database.unlink()
        alternative.rename(self.database)
        for broken in (b"", b"corrupt database"):
            self.database.write_bytes(broken)
            self.cli("recall", "cache", status=2)
            self.cli("remember", "--title", "Title", "--content", "Note", status=2)
            self.assertEqual(self.database.read_bytes(), broken)

    def test_failed_fts_write_rolls_back_note(self):
        self.remember()
        with sqlite3.connect(self.database) as db:
            db.execute("DROP TABLE memory_fts")
        self.cli("remember", "--title", "New title", "--content", "New content", status=2)
        self.assertEqual(self.cli("stats"), {"count": 1})
        self.cli("recall", "cache", status=2)
