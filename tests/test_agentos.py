import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from agentos import find, root_for, search
from git_local import GitOutputLimit, git_chunks, git_records


LAUNCHER = Path(__file__).resolve().parents[1] / "agentos"


class GitLimits(unittest.TestCase):
    def test_exact_cap_and_records_cross_read_boundaries(self):
        command = [sys.executable, "-c",
                   "import os; os.write(2, b'x' * 100000); "
                   "os.write(1, b'a' * 65536 + b'b\\0last\\0')"]
        expected = [b"a" * 65536 + b"b", b"last"]
        size = sum(len(record) + 1 for record in expected)
        self.assertEqual(list(git_records(command, max_bytes=size)), expected)
        with self.assertRaises(GitOutputLimit):
            list(git_records(command, max_bytes=size - 1))

    def test_deadline_covers_reading_and_waiting_for_exit(self):
        for setup in ("", "os.close(1); "):
            with self.subTest(setup=setup):
                command = [sys.executable, "-c",
                           "import os, time; " + setup + "time.sleep(30)"]
                with self.assertRaises(subprocess.TimeoutExpired):
                    list(git_chunks(command, max_bytes=8, timeout=0.25))


class AgentOSLauncher(unittest.TestCase):
    def test_direct_and_symlinked_launch_from_nested_worktree(self):
        area = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkout = area / "AgentOS checkout"
        (checkout / "scripts").mkdir(parents=True)
        launcher = shutil.copy2(LAUNCHER, checkout / "agentos")
        for name in ("agentos.py", "git_local.py"):
            shutil.copy2(LAUNCHER.parent / "scripts" / name, checkout / "scripts")
        bin_dir = area / "user home" / ".local/bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "agentos").symlink_to(launcher)

        root = area / "target repo"
        nested = root / "nested directory"
        nested.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", root], check=True)
        for name in ("a file.txt", "b file.txt"):
            (root / name).write_text("payment settlement")
        subprocess.run(["git", "-C", root, "add", "."], check=True)

        env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
        for executable in (launcher, "agentos"):
            with self.subTest(executable=executable):
                result = json.loads(subprocess.check_output(
                    [executable, "find", "payment settlement", "--native", "--limit", "1"],
                    cwd=nested, env=env, timeout=10))
                self.assertEqual(result["paths"], ["a file.txt"])
                self.assertTrue(result["more"])

    def test_help_and_version_outside_worktree(self):
        with tempfile.TemporaryDirectory() as cwd:
            help_text = subprocess.check_output(
                [LAUNCHER, "--help"], cwd=cwd, text=True, timeout=10)
            for command in ("find", "remember", "recall", "forget", "stats", "--version"):
                with self.subTest(command=command):
                    self.assertIn(command, help_text)
            version = subprocess.check_output(
                [LAUNCHER, "--version"], cwd=cwd, text=True, timeout=10)
            self.assertRegex(version, r"^agentos \d+\.\d+\.\d+\n$")


class AgentOSSearch(unittest.TestCase):
    def test_native_scope_and_output_budget(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        subprocess.run(["git", "init", "-q", root], check=True)
        long_path = root.joinpath("x" * 175, "y" * 175, "z" * 175, "source.txt")
        long_path.parent.mkdir(parents=True)
        long_path.write_text("sensitive needle")
        path = root / "zz-api-token.txt"
        path.write_text("sensitive needle")
        linked = root / "zz-linked.txt"
        os.link(path, linked)
        (root / "zzz-last.toml").write_text("sensitive needle")
        subprocess.run(["git", "-C", root, "add", "."], check=True)
        native = find(root, "sensitive needle", 1)
        self.assertEqual(native["paths"], [path.name])
        self.assertTrue(native["more"])
        self.assertEqual(search(root, "sensitive needle", 1)["paths"], native["paths"])
        cap = sum(len(os.fsencode(p.relative_to(root))) + 1 for p in (long_path, path, linked))
        with patch("agentos.SEARCH_OUTPUT_LIMIT", cap):
            with self.assertRaises(GitOutputLimit):
                find(root, "sensitive needle", 1)

    def test_ranked_git_output_limit_allows_native_fallback(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        subprocess.run(["git", "init", "-q", root], check=True)
        (root / "tracked.txt").write_text("bounded output")
        subprocess.run(["git", "-C", root, "add", "."], check=True)
        with patch("ranked_search.SEARCH_OUTPUT_LIMIT", 4):
            result = search(root, "bounded output", 5)
        self.assertEqual(result["paths"], ["tracked.txt"])
        self.assertEqual(result["fallback"], "Ranked search unavailable or failed")

    def test_local_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", tmp], check=True)
            (root / "src").mkdir()
            (root / "src/a.py").write_text("Payment\nsettlement\n")
            (root / "src/b.py").write_text("payment settlement")
            (root / "src/c.py").write_text("payment only")
            subprocess.run(["git", "-C", tmp, "add", "src"], check=True)
            (root / "secret.txt").write_text("payment settlement")
            self.assertEqual(root_for(root / "src"), root.resolve())
            self.assertEqual(find(root, "payment settlement")["paths"],
                             ["src/a.py", "src/b.py"])
            self.assertTrue(find(root, "payment settlement", 1)["more"])
            self.assertEqual(find(root, "missing")["paths"], [])
            (root / "src/a.py").write_text("changed")
            self.assertEqual(find(root, "payment settlement")["paths"], ["src/b.py"])

    def test_git_environment_does_not_redirect_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            subprocess.run(["git", "init", "-q", root], check=True)
            (root / "tracked.txt").write_text("ordinary text")
            subprocess.run(["git", "-C", root, "add", "tracked.txt"], check=True)
            with patch.dict(os.environ, {"GIT_DIR": str(root / "absent"),
                                         "GIT_WORK_TREE": str(root.parent),
                                         "GIT_INDEX_FILE": str(root / "alternate-index")}):
                self.assertEqual(root_for(root), root)
                self.assertEqual(find(root, "ordinary")["paths"], ["tracked.txt"])
                self.assertEqual(search(root, "ordinary", 5)["results"][0]["path"], "tracked.txt")

    def test_invalid_queries(self):
        for query, limit in [("", 5), ("x", 0), ("x", 21), ("x" * 257, 5)]:
            with self.assertRaises(ValueError):
                find(Path("."), query, limit)

    def test_cli_default_ranked_native_and_empty_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", tmp], check=True)
            (root / "a.py").write_text("def paymentSettlement(): pass\n")
            (root / "a.toml").write_text("unsupported = true\n")
            subprocess.run(["git", "-C", tmp, "add", "."], check=True)
            script = Path(__file__).resolve().parents[1] / "scripts/agentos.py"

            def run(query, *options):
                return json.loads(subprocess.check_output(
                    [sys.executable, str(script), "find", query, *options], cwd=root))

            default = run("payment settlement")
            self.assertEqual(default["results"][0]["symbol"], "paymentSettlement")
            self.assertNotIn("cache", default)
            self.assertEqual(run("paymentSettlement", "--native")["paths"], ["a.py"])
            self.assertEqual(run("unsupported")["paths"], ["a.toml"])
            self.assertEqual(run("unsupported", "--ranked")["results"], [])

    def test_sqlite_failure_falls_back_to_native(self):
        import sqlite3

        with patch("ranked_search.ranked", side_effect=sqlite3.OperationalError), \
                patch("agentos.find", return_value={"paths": ["a.py"]}) as native:
            result = search(Path("."), "payment", 5)
        native.assert_called_once_with(Path("."), "payment", 5)
        self.assertEqual(result["fallback"], "FTS5 unavailable or failed")
