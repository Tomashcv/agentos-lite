import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class AgentOSInstaller(unittest.TestCase):
    def setUp(self):
        self.area = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.area / "user home"
        self.home.mkdir(mode=0o700)
        self.link = self.home / ".local/bin/agentos"
        self.env = dict(os.environ, HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1",
                        PATH=os.environ.get("PATH", os.defpath))
        self.checkout = self.area / "AgentOS checkout"
        self.caller = self.area / "caller repo"
        self.caller.mkdir()
        (self.checkout / "scripts").mkdir(parents=True)
        for name in ("install.sh", "agentos", "scripts/agentos.py",
                     "scripts/agentos_memory.py", "scripts/git_local.py", "scripts/graph_snapshot.py",
                     "scripts/ranked_search.py", "scripts/source_files.py"):
            shutil.copy2(ROOT / name, self.checkout / name)

    def run_command(self, command, *args, status=0):
        run = subprocess.run([command, *args], cwd=self.caller, env=self.env,
                             capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode, status, run.stderr)
        return run

    def install(self, *args, status=0):
        return self.run_command(self.checkout / "install.sh", *args, status=status)

    def test_lifecycle_and_data_preservation(self):
        self.assertIn("--uninstall", self.install("--help").stdout)
        self.install("--unknown", status=2)
        self.install("--uninstall")
        self.assertFalse(self.link.parent.parent.exists())

        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', self.install().stdout)
        self.assertEqual(os.readlink(self.link), str(self.checkout / "agentos"))
        original_inode = self.link.lstat().st_ino
        self.env["PATH"] = str(self.link.parent) + os.pathsep + self.env["PATH"]
        repeat = self.install("install")
        self.assertIn("already installed", repeat.stdout)
        self.assertNotIn("export PATH", repeat.stdout)
        self.assertEqual(self.link.lstat().st_ino, original_inode)
        self.assertRegex(self.run_command("agentos", "--version").stdout, r"^agentos \d+\.\d+\.\d+\n$")

        # The installed command should search and scope memory to its caller's repo.
        self.run_command("git", "init", "-q")
        source = self.caller / "tracked.txt"
        source.write_text("test installation\n")
        self.run_command("git", "add", "tracked.txt")
        self.run_command("git", "-c", "user.name=Installer Test", "-c",
                         "user.email=installer@example.test", "-c", "commit.gpgsign=false",
                         "commit", "-qm", "Initial")
        result = self.run_command("agentos", "find", "test installation", "--cached")
        self.assertEqual(json.loads(result.stdout)["results"][0]["path"], "tracked.txt")
        self.run_command("agentos", "remember", "--title", "Test note", "--content", "Keep this")
        database = self.home / ".local/share/agentos/memory.sqlite3"
        cache, = (self.home / ".cache/agentos-lite").glob("*.sqlite3")
        original_data = {path: path.read_bytes() for path in (database, cache, source)}

        self.install("--uninstall")
        self.assertFalse(os.path.lexists(self.link))
        self.install("--uninstall")
        self.assertEqual({path: path.read_bytes() for path in original_data}, original_data)
        self.install()
        recall = self.run_command("agentos", "recall", "test note")
        self.assertEqual(json.loads(recall.stdout)["results"][0]["content"], "Keep this")

    def test_install_checks_linux_and_git_version(self):
        tools = self.area / "tools"
        tools.mkdir()
        self.env["PATH"] = str(tools) + os.pathsep + self.env["PATH"]
        uname = tools / "uname"
        uname.write_text("#!/bin/sh\nprintf '%s\\n' Darwin\n")
        uname.chmod(0o700)
        self.assertIn("Linux is required", self.install(status=1).stderr)
        uname.unlink()
        git = tools / "git"
        git.touch(mode=0o700)
        for version in ("2.9.9", "2.35.9", "unknown"):
            with self.subTest(version=version):
                git.write_text(f"#!/bin/sh\nprintf '%s\\n' 'git version {version}'\n")
                self.assertIn("Git 2.36 or newer", self.install(status=1).stderr)
                self.assertFalse(self.link.parent.exists())
        git.write_text("#!/bin/sh\nprintf 'git version 2.36.0\\n%2048s' x\n")
        self.assertIn("Git 2.36 or newer", self.install(status=1).stderr)
        self.assertFalse(self.link.parent.exists())
        git.write_text("#!/bin/sh\nprintf '%s\\n' 'git version 2.36.0'\n")
        self.install()
        self.install("--uninstall")

    def test_refuses_unrelated_destination_entries(self):
        self.install()
        self.link.unlink()
        self.link.write_text("keep")
        for args in ((), ("--uninstall",)):
            self.assertIn("Refusing to modify", self.install(*args, status=1).stderr)
            self.assertEqual(self.link.read_text(), "keep")
        self.link.unlink()
        for target in (ROOT / "agentos", self.area / "missing"):
            with self.subTest(target=target):
                self.link.symlink_to(target)
                for args in ((), ("--uninstall",)):
                    self.assertIn("Refusing to modify", self.install(*args, status=1).stderr)
                    self.assertEqual(os.readlink(self.link), str(target))
                self.link.unlink()

    def test_rejects_symlink_parents(self):
        actual_bin = self.home / ".local/bin"
        actual_bin.mkdir(parents=True)
        for suffix in (Path(), Path(".local"), Path(".local/bin")):
            with self.subTest(suffix=suffix):
                alias_home = self.area / "alias home"
                alias = alias_home / suffix
                alias.parent.mkdir(parents=True, exist_ok=True)
                alias.symlink_to(self.home / suffix, target_is_directory=True)
                self.env["HOME"] = str(alias_home)
                for args in ((), ("--uninstall",)):
                    self.assertIn("Unsafe destination", self.install(*args, status=1).stderr)
                self.assertEqual(list(actual_bin.iterdir()), [])
                alias.unlink()
                if suffix == Path(".local/bin"):
                    alias.parent.rmdir()
                if suffix != Path():
                    alias_home.rmdir()
        alias_parent = self.area / "alias parent"
        alias_parent.symlink_to(self.area, target_is_directory=True)
        self.env["HOME"] = str(alias_parent / self.home.name)
        self.assertIn("Unsafe destination", self.install(status=1).stderr)
        self.assertEqual(list(actual_bin.iterdir()), [])

    def test_rejects_writable_or_non_directory_parents(self):
        self.link.parent.parent.write_text("keep")
        self.assertIn("Unsafe destination", self.install(status=1).stderr)
        self.assertEqual(self.link.parent.parent.read_text(), "keep")
        self.link.parent.parent.unlink()
        self.link.parent.parent.mkdir(mode=0o700)
        self.link.parent.mkdir(mode=0o700)
        for directory in (self.home, self.link.parent.parent, self.link.parent):
            with self.subTest(directory=directory):
                directory.chmod(0o770)
                for args in ((), ("--uninstall",)):
                    self.assertIn("Unsafe destination", self.install(*args, status=1).stderr)
                directory.chmod(0o700)
        self.assertFalse(os.path.lexists(self.link))
