import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ranked_search import ranked
from git_local import repository


class RankedSearch(unittest.TestCase):
    def test_many_rows_keep_best_location_per_path_and_distinct_more(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        subprocess.run(["git", "init", "-q", root], check=True)
        for name in ("code/b.py", "code/c.py", "tests/b.py", "experimental/b.py"):
            path = root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("def dispatch(): pass\n" * 100)
        subprocess.run(["git", "-C", root, "add", "."], check=True)
        expected = [
            {"path": path, "line": 100, "symbol": "dispatch"}
            for path in ("code/b.py", "code/c.py", "tests/b.py", "experimental/b.py")
        ]
        limited = ranked(root, "dispatch", limit=2)
        self.assertEqual(limited["results"], expected[:2])
        self.assertTrue(limited["more"])
        complete = ranked(root, "dispatch", limit=4)
        self.assertEqual(complete["results"], expected)
        self.assertFalse(complete["more"])

    def test_symbol_priority_and_freshness(self):
        with sqlite3.connect(":memory:") as db:
            try:
                db.execute("CREATE VIRTUAL TABLE probe USING fts5(x)")
            except sqlite3.OperationalError:
                self.skipTest("FTS5 unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            subprocess.run(["git", "init", "-q", tmp], check=True)
            (root / "README.md").write_text("payment settlement")
            (root / "service.py").write_text("# header\ndef paymentSettlement():\n    pass\n")
            (root / "ignored.py").write_text("def paymentSettlement(): pass")
            subprocess.run(["git", "-C", tmp, "add", "README.md", "service.py"], check=True)
            result = ranked(root, "payment settlement", 1)
            self.assertEqual(result["results"][0]["path"], "service.py")
            self.assertEqual(result["results"][0]["line"], 2)
            self.assertEqual(result["results"][0]["symbol"], "paymentSettlement")
            self.assertTrue(result["more"])
            all_hits = ranked(root, "payment settlement", 5)["results"]
            self.assertEqual(len(all_hits), 2)
            self.assertEqual(len({h["path"] for h in all_hits}), 2)
            (root / "service.py").write_text("def unrelated(): pass")
            self.assertEqual(ranked(root, "payment settlement")["results"][0]["path"], "README.md")


class HybridSearch(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = base / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "src").mkdir()
        self.source = self.repo / "src/service.py"
        self.source.write_text("# header\ndef dispatch(): pass\nDispatchEvent = dispatch\n")
        (self.repo / "README.md").write_text("Dispatch operator instructions\n")
        (self.repo / "notes.md").write_text("Dispatch notes\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")

        self.snapshot = base / "snapshot"
        self.snapshot.mkdir()
        self.manifest_path = self.snapshot / "manifest.json"
        self.graph_path = self.snapshot / "graph.json"
        identity, head = repository(self.repo)
        self.manifest = {"version": 1, "worktree": identity, "head": head,
                         "sources": {"src/service.py": self.sha(self.source.read_bytes())}}
        self.graph = {"nodes": [
            {"id": "stub", "label": "DispatchEvent"},
            {"id": "node", "label": "DispatchEvent()", "source_file": "src/service.py",
             "source_location": "L3-L3"},
            {"id": "duplicate-path", "label": "DispatchEvent()", "source_file": "src/service.py",
             "source_location": "L2"},
        ], "links": [{"source": "stub", "target": "node"}]}
        self.write_snapshot()

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), "-c", "user.name=Test",
             "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", *args],
            stderr=subprocess.PIPE, text=True, timeout=10).strip()

    @staticmethod
    def sha(data):
        return hashlib.sha256(data).hexdigest()

    def write_snapshot(self):
        raw = json.dumps(self.graph).encode()
        self.graph_path.write_bytes(raw)
        self.manifest["graph_sha256"] = self.sha(raw)
        self.manifest_path.write_text(json.dumps(self.manifest))

    def search(self, query="dispatch", limit=5, *, root=None):
        return ranked(root or self.repo, query, limit, graph_snapshot=self.snapshot)

    def assert_falls_back(self, *, root=None):
        self.assertEqual(self.search(root=root), ranked(root or self.repo, "dispatch"))

    def test_graph_locations_lead_and_sqlite_fills_unique_files(self):
        result = self.search(limit=2)
        self.assertEqual(result["results"][0],
                         {"path": "src/service.py", "line": 3, "symbol": "DispatchEvent"})
        self.assertEqual(len(result["results"]), 2)
        self.assertTrue(result["more"])
        complete = self.search(limit=3)
        self.assertEqual({row["path"] for row in complete["results"]},
                         {"src/service.py", "README.md", "notes.md"})
        self.assertFalse(complete["more"])
        graph_only = self.search("DispatchEvent", limit=1)
        self.assertEqual(graph_only["results"], result["results"][:1])
        self.assertFalse(graph_only["more"])

    def test_exact_graph_matches_precede_earlier_partial_matches(self):
        self.manifest["sources"]["notes.md"] = self.sha((self.repo / "notes.md").read_bytes())
        self.graph["nodes"][:0] = [
            {"id": "partial-same", "label": "DispatchEventExtra",
             "source_file": "src/service.py", "source_location": "L1"},
            {"id": "partial-other", "label": "DispatchEventExtra",
             "source_file": "notes.md", "source_location": "L1"},
        ]
        self.write_snapshot()
        result = self.search("dispatch event", limit=1)
        self.assertIn("graph-assisted symbol", result["scope"])
        self.assertEqual(result["results"],
                         [{"path": "src/service.py", "line": 3, "symbol": "DispatchEvent"}])
        self.assertTrue(result["more"])
        result = self.search("dispatch event", limit=2)
        self.assertEqual([hit["path"] for hit in result["results"]], ["src/service.py", "notes.md"])
        self.assertFalse(result["more"])

    def test_tracked_sensitive_and_hard_linked_sources_invalidate_snapshot(self):
        name = "src/api-key.py"
        (self.repo / name).write_bytes(self.source.read_bytes())
        self.git("add", name)
        self.manifest["sources"][name] = self.sha(self.source.read_bytes())
        self.write_snapshot()
        self.assert_falls_back()
        del self.manifest["sources"][name]
        self.write_snapshot()
        os.link(self.source, self.snapshot / "source-copy.py")
        self.assert_falls_back()

    def test_cli_snapshot_is_opt_in(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "agentos.py"

        def run(*options):
            return subprocess.run([sys.executable, str(script), "find", "dispatch", *options],
                                  cwd=self.repo, capture_output=True, timeout=15)

        self.assertEqual(json.loads(run().stdout), ranked(self.repo, "dispatch"))
        option = ("--graph-snapshot", str(self.snapshot))
        self.assertEqual(json.loads(run(*option).stdout), self.search())
        self.assertEqual(run("--native", *option).returncode, 2)

    def test_stale_source_or_commit_falls_back_to_sqlite(self):
        original = self.source.read_text()
        self.source.write_text("# changed\n" + original)
        self.assert_falls_back()
        self.source.write_text(original)
        self.git("commit", "--allow-empty", "-qm", "new revision")
        self.assert_falls_back()

    def test_missing_digest_mismatch_and_malformed_json(self):
        self.graph_path.unlink()
        self.assert_falls_back()
        self.write_snapshot()
        self.graph_path.write_bytes(self.graph_path.read_bytes() + b" ")
        self.assert_falls_back()
        self.manifest_path.write_text('{"version":1,"version":1}')
        self.assert_falls_back()
        self.manifest_path.unlink()
        self.assert_falls_back()

    def test_duplicate_ids_bad_ids_and_dangling_edges_reject_snapshot(self):
        nodes = self.graph["nodes"].copy()
        for bad in (nodes[0], {"id": "bad id", "label": "dispatch"}, {"id": 9, "label": "dispatch"}):
            with self.subTest(bad=bad):
                self.graph["nodes"] = nodes + [bad]
                self.write_snapshot()
                self.assert_falls_back()
        self.graph["nodes"] = nodes
        self.graph["links"].append({"source": "stub", "target": "missing"})
        self.write_snapshot()
        self.assert_falls_back()

    def test_unsafe_untracked_and_unreviewed_paths(self):
        for path in ("/src/service.py", "./src/service.py", "src//service.py",
                     "src/../notes.md", "src/.hidden", "src/api_token.txt", "src\\service.py",
                     "untracked.py"):
            with self.subTest(path=path):
                (self.repo / "untracked.py").write_text("dispatch\n")
                self.manifest["sources"][path] = self.sha(b"dispatch\n")
                self.write_snapshot()
                self.assert_falls_back()
                del self.manifest["sources"][path]
        self.graph["nodes"][1]["source_file"] = "README.md"
        self.write_snapshot()
        self.assert_falls_back()

    def test_bad_line_ranges_reject_snapshot(self):
        for value in ("L0", "L2-L1", "L2-4", "L4", "L2 junk", 2):
            with self.subTest(value=value):
                self.graph["nodes"][1]["source_location"] = value
                self.write_snapshot()
                self.assert_falls_back()

    def test_symlinks_and_oversized_snapshot_files(self):
        real_graph = self.graph_path.rename(self.snapshot / "real.json")
        self.graph_path.symlink_to(real_graph)
        self.assert_falls_back()
        self.graph_path.unlink()
        real_graph.rename(self.graph_path)
        real_snapshot = self.snapshot
        self.snapshot = real_snapshot.with_name("alias")
        self.snapshot.symlink_to(real_snapshot, target_is_directory=True)
        self.assert_falls_back()
        alias_parent = real_snapshot.with_name("alias-parent")
        alias_parent.symlink_to(real_snapshot.parent, target_is_directory=True)
        self.snapshot = alias_parent / real_snapshot.name
        self.assert_falls_back()
        self.snapshot = real_snapshot
        with patch("graph_snapshot.MAX_GRAPH", 1):
            self.assert_falls_back()
        with patch("graph_snapshot.MAX_MANIFEST", 1):
            self.assert_falls_back()

    def test_symlink_working_source_and_symlink_index_entry(self):
        real = self.source.rename(self.snapshot / "external.py")
        self.source.symlink_to(real)
        self.assert_falls_back()
        self.git("add", str(self.source.relative_to(self.repo)))
        self.source.unlink()
        self.source.write_bytes(real.read_bytes())
        self.assert_falls_back()

    def test_foreign_same_commit_worktree_and_clone(self):
        other = self.repo.with_name("feature")
        clone = self.repo.with_name("clone")
        self.git("worktree", "add", "--detach", str(other), "HEAD")
        self.git("clone", "--local", str(self.repo), str(clone))
        for checkout in (other, clone):
            with self.subTest(checkout=checkout):
                self.assertEqual((checkout / "src/service.py").read_bytes(), self.source.read_bytes())
                self.assert_falls_back(root=checkout)
        self.assertEqual(self.search()["results"][0]["symbol"], "DispatchEvent")


class PersistentSearch(unittest.TestCase):
    def setUp(self):
        import os
        from unittest.mock import patch

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = Path(self.tmp.name).resolve() / "home"
        home.mkdir()
        env = patch.dict(os.environ, {"HOME": str(home)})
        env.start()
        self.addCleanup(env.stop)
        self.home = home
        self.root = Path(self.tmp.name).resolve() / "repo"
        self.root.mkdir()
        self.git("init", "-q")
        with sqlite3.connect(":memory:") as db:
            try:
                db.execute("CREATE VIRTUAL TABLE probe USING fts5(x)")
            except sqlite3.OperationalError:
                self.skipTest("FTS5 unavailable")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), *args], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def write(self, name, content, track=True):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        if track:
            self.git("add", "--", name)
        return p

    def search(self, query="payment settlement"):
        result = ranked(self.root, query, cached=True)
        counts = result.pop("cache")
        self.assertEqual(result, ranked(self.root, query))
        return result, counts

    def test_persistent_reuse_and_content_freshness(self):
        import os
        from unittest.mock import patch
        from ranked_search import index_file

        path = self.write("service.py", "def paymentSettlement(): pass\n")
        self.write("README.md", "payment settlement")
        self.assertEqual(self.search()[1], {"updated": 2, "reused": 0, "removed": 0})
        # The warm cached search must not extract/insert declarations again.
        with patch("ranked_search.index_file", wraps=index_file) as extract:
            result = ranked(self.root, "payment settlement", cached=True)
            extract.assert_not_called()
        self.assertEqual(result["cache"], {"updated": 0, "reused": 2, "removed": 0})
        self.assertEqual(result["results"][0]["symbol"], "paymentSettlement")
        before = path.stat()
        path.write_text("def paymentWithdrawal(): pass\n")
        self.assertEqual(path.stat().st_size, before.st_size)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        result, counts = self.search()
        self.assertEqual(counts, {"updated": 1, "reused": 1, "removed": 0})
        self.assertEqual([x["path"] for x in result["results"]], ["README.md"])
        self.assertEqual(self.search("payment withdrawal")[0]["results"][0]["symbol"],
                         "paymentWithdrawal")

    def test_rename_delete_new_tracked_and_branch_switch(self):
        self.write("a.py", "def paymentSettlement(): pass")
        self.write("b.py", "def paymentConfirm(): pass")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "base")
        self.git("branch", "original")
        self.search()
        self.git("switch", "-qc", "experiment")
        self.git("mv", "a.py", "c.py")
        (self.root / "b.py").unlink()
        self.write("ignored.py", "def paymentSettlement(): pass", track=False)
        self.write("d.py", "def paymentSettlement(): pass")
        result, counts = self.search()
        self.assertEqual(counts, {"updated": 2, "reused": 0, "removed": 2})
        self.assertEqual({x["path"] for x in result["results"]}, {"c.py", "d.py"})
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qam", "changes")
        self.git("switch", "-q", "original")
        result, counts = self.search()
        self.assertEqual(counts, {"updated": 2, "reused": 0, "removed": 2})
        self.assertEqual([x["path"] for x in result["results"]], ["a.py"])

    def test_reject_symlinks_sensitive_and_invalid_sources(self):
        outside = self.home / "outside.py"
        outside.write_text("def paymentSettlement(): pass")
        (self.home / "code.py").write_text("def paymentSettlement(): pass")
        self.write("a.py", "def paymentSettlement(): pass")
        self.write("secrets.py", "def paymentSettlement(): pass")
        self.write("nested/code.py", "def paymentSettlement(): pass")
        self.search()
        (self.root / "a.py").unlink()
        (self.root / "a.py").symlink_to(outside)
        (self.root / "nested/code.py").unlink()
        (self.root / "nested").rmdir()
        (self.root / "nested").symlink_to(self.home, target_is_directory=True)
        self.write("bad.py", "temporary")
        (self.root / "bad.py").write_bytes(b"\x00")
        result, counts = self.search()
        self.assertEqual(result["results"], [])
        self.assertEqual(counts, {"updated": 0, "reused": 0, "removed": 2})

    def test_cache_version_and_hard_link_eligibility(self):
        from ranked_search import cache_database

        source = self.write("service.py", "def paymentSettlement(): pass")
        for path in ("api-key.py", "tokens/handler.py", "id_ed25519.txt", "wallet.md"):
            self.write(path, "payment settlement")
        fresh = cache_database(self.root)
        self.assertTrue(fresh.name.startswith("ranked-v2-"))
        prior = fresh.with_name(fresh.name.replace("ranked-v2-", "ranked-v1-"))
        prior.write_bytes(b"old index")
        result, counts = self.search()
        self.assertEqual([hit["path"] for hit in result["results"]], ["service.py"])
        self.assertEqual(counts["updated"], 1)
        alias = self.home / "service-copy.py"
        os.link(source, alias)
        result, counts = self.search()
        self.assertEqual(result["results"], [])
        self.assertEqual(counts["removed"], 1)
        alias.unlink()
        self.assertEqual(self.search()[1]["updated"], 1)
        self.assertEqual(prior.read_bytes(), b"old index")

    def test_cache_private_and_worktree_isolated(self):
        import stat
        from ranked_search import cache_database

        self.write("a.py", "def paymentSettlement(): pass")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "base")
        first = ranked(self.root, "payment settlement", cached=True)
        db = cache_database(self.root)
        self.assertEqual(stat.S_IMODE(db.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(db.parent.stat().st_mode), 0o700)
        worktree = self.root.with_name("another")
        self.git("worktree", "add", "--detach", str(worktree), "HEAD")
        (worktree / "a.py").write_text("def paymentWithdrawal(): pass")
        other = ranked(worktree, "payment settlement", cached=True)
        self.assertEqual(other["results"], [])
        self.assertNotEqual(cache_database(worktree), db)
        self.assertEqual(ranked(self.root, "payment settlement", cached=True)["results"],
                         first["results"])
        db.chmod(0o644)
        with self.assertRaises(OSError):
            ranked(self.root, "payment settlement", cached=True)

    def test_cache_failure_falls_back_without_overwriting(self):
        import json
        from ranked_search import cache_database

        self.write("a.py", "def paymentSettlement(): pass")
        db = cache_database(self.root)
        db.write_bytes(b"not a database")
        script = Path(__file__).resolve().parents[1] / "scripts" / "agentos.py"
        result = json.loads(subprocess.check_output(
            [sys.executable, str(script), "find", "payment settlement", "--cached"],
            cwd=self.root))
        self.assertEqual(result["results"][0]["symbol"], "paymentSettlement")
        self.assertEqual(result["cache"]["status"], "unavailable; used in-memory index")
        self.assertEqual(db.read_bytes(), b"not a database")

    def test_transaction_rollback_and_retry(self):
        from unittest.mock import patch

        self.write("a.py", "def paymentSettlement(): pass")
        self.search()
        self.write("a.py", "def paymentWithdrawal(): pass", track=False)
        with patch("ranked_search.index_file", side_effect=sqlite3.OperationalError("test")):
            with self.assertRaises(sqlite3.OperationalError):
                ranked(self.root, "payment settlement", cached=True)
        self.write("a.py", "def paymentSettlement(): pass", track=False)
        result, counts = self.search()
        self.assertEqual(counts, {"updated": 0, "reused": 1, "removed": 0})
        self.assertEqual(result["results"][0]["path"], "a.py")

    def test_graph_lookup_runs_after_cache_writer_releases_lock(self):
        from ranked_search import cache_database

        self.write("a.py", "def paymentSettlement(): pass")
        database = cache_database(self.root)

        def lookup(*args):
            db = sqlite3.connect(database, timeout=0)
            try:
                with db:
                    db.execute("BEGIN IMMEDIATE")
            finally:
                db.close()
            return []

        with patch("graph_snapshot.graph_hits", side_effect=lookup) as graph:
            ranked(self.root, "payment settlement", cached=True, graph_snapshot=self.root)
        graph.assert_called_once()

    def test_budget_eviction(self):
        from unittest.mock import patch

        self.write("a.py", "def paymentSettlement(): pass")
        self.write("b.py", "def paymentSettlement(): pass")
        self.search()
        with patch("ranked_search.MAX_FILES", 1):
            result, counts = self.search()
            self.assertEqual([x["path"] for x in result["results"]], ["a.py"])
            self.assertEqual(counts, {"updated": 0, "reused": 1, "removed": 1})
            self.assertEqual(result["skipped"], 1)
        self.assertEqual(self.search()[1], {"updated": 1, "reused": 1, "removed": 0})

    def test_concurrent_processes(self):
        import json

        self.write("a.py", "def paymentSettlement(): pass")
        script = Path(__file__).resolve().parents[1] / "scripts" / "agentos.py"
        cmd = [sys.executable, str(script), "find", "payment settlement", "--cached"]
        processes = [subprocess.Popen(cmd, cwd=self.root, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) for _ in range(4)]
        counts = []
        for proc in processes:
            out, err = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, err)
            result = json.loads(out)
            self.assertEqual(result["results"][0]["path"], "a.py")
            counts.append(result["cache"]["updated"])
        self.assertEqual(sum(counts), 1)

    def test_cache_directory_and_database_symlinks_refused(self):
        from ranked_search import cache_database

        self.write("a.py", "def paymentSettlement(): pass")
        db = cache_database(self.root)
        db.unlink()
        target = self.home / "untouched"
        target.write_text("original")
        db.symlink_to(target)
        with self.assertRaises(OSError):
            ranked(self.root, "payment settlement", cached=True)
        self.assertEqual(target.read_text(), "original")
        db.unlink()
        db.parent.rmdir()
        db.parent.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError):
            ranked(self.root, "payment settlement", cached=True)
        self.assertEqual(list(self.root.glob("*.sqlite3")), [])
