"""Exercise real local Git remotes and SQLite, without touching GitHub or user data."""
from __future__ import annotations

import json
import importlib.util
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import mathbank_sync as sync
from mathbank_runtime import ExitController
from flask import Flask


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args],
                            capture_output=True, text=True, check=False)
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout.strip()


def row_count(path):
    connection = sqlite3.connect(path)
    try:
        return connection.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    finally:
        connection.close()


class LocalGitBackupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mathbank-test-")
        self.base = Path(self.temporary.name)
        self.remote = self.base / "remote.git"
        self.remote.mkdir()
        git(self.remote, "init", "--bare", "-b", "main")
        self.project = self.base / "project"
        self.project.mkdir()
        (self.project / "Math_Bank.py").write_text("# current code\n", encoding="utf-8")
        (self.project / "README.md").write_text("current readme\n", encoding="utf-8")
        shutil.copy2(ROOT / ".gitignore", self.project / ".gitignore")
        (self.project / "uploads").mkdir()
        (self.project / "uploads" / "diagram.png").write_bytes(b"image-content")
        connection = sqlite3.connect(self.project / "mathbank.sqlite3")
        connection.execute("CREATE TABLE questions (id INTEGER PRIMARY KEY, title TEXT)")
        connection.execute("INSERT INTO questions(title) VALUES ('first')")
        connection.commit()
        connection.close()
        # Transport is a real filesystem Git remote. Production still validates GitHub URLs.
        self.validation = patch.object(sync, "validate_github_url", side_effect=lambda url: url)
        self.validation.start()
        self.addCleanup(self.validation.stop)
        self.addCleanup(self.temporary.cleanup)

    def connect(self):
        return sync.connect_github(self.project, str(self.remote), name="MathBank Test", email="test@example.invalid")

    def clone(self, name="download"):
        target = self.base / name
        git(self.base, "clone", str(self.remote), str(target))
        return target

    def test_saved_database_and_attachments_are_downloadable(self):
        self.connect()
        result = sync.sync_to_github(self.project)
        self.assertTrue(result.ok, result.message)
        clone = self.clone()
        self.assertEqual(row_count(clone / "mathbank.sqlite3"), 1)
        self.assertEqual((clone / "uploads" / "diagram.png").read_bytes(), b"image-content")
        self.assertFalse((clone / sync.CONFIG_NAME).exists())
        self.assertFalse((clone / sync.LOCAL_DIR).exists())
        self.assertNotIn(sync.CONFIG_NAME, git(self.project, "ls-files"))

    def test_second_save_does_not_create_an_empty_commit(self):
        self.connect()
        self.assertTrue(sync.sync_to_github(self.project).ok)
        first = git(self.project, "rev-parse", "HEAD")
        result = sync.sync_to_github(self.project)
        self.assertTrue(result.ok, result.message)
        self.assertFalse(result.committed)
        self.assertEqual(git(self.project, "rev-parse", "HEAD"), first)

    def test_existing_remote_history_does_not_replace_local_data(self):
        seed = self.base / "seed"
        seed.mkdir()
        git(seed, "init", "-b", "main")
        git(seed, "config", "user.name", "Remote Test")
        git(seed, "config", "user.email", "remote@example.invalid")
        (seed / "README.md").write_text("older version\n", encoding="utf-8")
        git(seed, "add", ".")
        git(seed, "commit", "-m", "existing history")
        git(seed, "remote", "add", "origin", str(self.remote))
        git(seed, "push", "origin", "main")
        old_head = git(seed, "rev-parse", "HEAD")
        original_database = (self.project / "mathbank.sqlite3").read_bytes()
        self.connect()
        self.assertEqual((self.project / "mathbank.sqlite3").read_bytes(), original_database)
        self.assertEqual((self.project / "README.md").read_text(), "current readme\n")
        self.assertEqual(git(self.project, "rev-parse", "HEAD"), old_head)
        result = sync.sync_to_github(self.project)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(git(self.project, "rev-parse", "HEAD^"), old_head)

    def test_failed_push_retains_commit_and_retries(self):
        self.connect()
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        failed = sync.sync_to_github(self.project)
        self.assertFalse(failed.ok)
        self.assertTrue(failed.committed)
        saved_commit = git(self.project, "rev-parse", "HEAD")
        self.assertEqual(row_count(self.project / "mathbank.sqlite3"), 1)
        self.assertEqual(git(self.project, "diff", "--cached", "--name-only"), "")
        hook.unlink()
        retried = sync.sync_to_github(self.project)
        self.assertTrue(retried.ok, retried.message)
        self.assertFalse(retried.committed)
        self.assertEqual(git(self.remote, "rev-parse", "main"), saved_commit)

    def test_newer_remote_is_not_overwritten(self):
        self.connect()
        self.assertTrue(sync.sync_to_github(self.project).ok)
        other = self.clone("other")
        git(other, "config", "user.name", "Other Test")
        git(other, "config", "user.email", "other@example.invalid")
        (other / "README.md").write_text("another machine\n", encoding="utf-8")
        git(other, "add", "README.md")
        git(other, "commit", "-m", "remote update")
        git(other, "push")
        remote_commit = git(self.remote, "rev-parse", "main")
        connection = sqlite3.connect(self.project / "mathbank.sqlite3")
        connection.execute("INSERT INTO questions(title) VALUES ('local edit')")
        connection.commit()
        connection.close()
        result = sync.sync_to_github(self.project)
        self.assertFalse(result.ok)
        self.assertIn("更新", result.message)
        self.assertEqual(git(self.remote, "rev-parse", "main"), remote_commit)
        self.assertEqual(row_count(self.project / "mathbank.sqlite3"), 2)
        self.assertEqual(git(self.project, "diff", "--cached", "--name-only"), "")

    def test_manual_staged_work_is_preserved(self):
        self.connect()
        (self.project / "notes.txt").write_text("manual work\n", encoding="utf-8")
        git(self.project, "add", "notes.txt")
        result = sync.sync_to_github(self.project)
        self.assertFalse(result.ok)
        self.assertEqual(git(self.project, "diff", "--cached", "--name-only"), "notes.txt")

    def test_wal_changes_are_in_the_pushed_database(self):
        self.connect()
        connection = sqlite3.connect(self.project / "mathbank.sqlite3")
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("INSERT INTO questions(title) VALUES ('written in WAL')")
            connection.commit()
            result = sync.sync_to_github(self.project)
            self.assertTrue(result.ok, result.message)
            downloaded = self.clone()
            self.assertEqual(row_count(downloaded / "mathbank.sqlite3"), 2)
        finally:
            connection.close()

    def test_no_opt_in_does_not_create_a_repository(self):
        result = sync.sync_to_github(self.project)
        self.assertTrue(result.ok)
        self.assertFalse(result.enabled)
        self.assertFalse((self.project / ".git").exists())

    def test_existing_sync_lock_is_not_removed(self):
        self.connect()
        state = self.project / sync.LOCAL_DIR
        state.mkdir()
        lock = state / "sync.lock"
        lock.write_text("another sync")
        self.assertFalse(sync.sync_to_github(self.project).ok)
        self.assertTrue(lock.exists())


class GitHubUrlTests(unittest.TestCase):
    def test_accepts_explicit_https_and_ssh(self):
        for url in ("https://github.com/Blueberry1266/Math_Bank.git", "git@github.com:Blueberry1266/Math_Bank.git"):
            self.assertEqual(sync.validate_github_url(url), url)

    def test_rejects_embedded_credentials_and_other_hosts(self):
        for url in ("https://secret@github.com/u/r.git", "https://example.com/u/r.git", "--upload-pack=bad"):
            with self.assertRaises(sync.SyncError):
                sync.validate_github_url(url)


class ExitButtonTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.add_url_rule("/", "index", lambda: "index")
        self.controller = ExitController(ROOT)
        self.stopped = threading.Event()
        class Server:
            shutdown = lambda server_self: self.stopped.set()
        self.controller.server = Server()
        self.controller.register(self.app)
        self.client = self.app.test_client()

    def test_cross_site_exit_is_rejected(self):
        with patch("mathbank_runtime.sync_to_github") as upload:
            self.assertEqual(self.client.post("/mathbank/save-and-exit").status_code, 403)
            upload.assert_not_called()
        self.assertFalse(self.stopped.is_set())

    def test_sync_failure_keeps_program_open_and_offers_retry(self):
        with patch("mathbank_runtime.sync_to_github", return_value=sync.SyncResult(False, True, "offline")):
            response = self.client.post("/mathbank/save-and-exit", data={"token": self.controller.token})
        self.assertEqual(response.status_code, 503)
        self.assertIn("重试同步并退出", response.get_data(as_text=True))
        self.assertFalse(self.stopped.is_set())

    def test_local_exit_does_not_attempt_upload(self):
        with patch("mathbank_runtime.sync_to_github") as upload:
            response = self.client.post("/mathbank/save-and-exit", data={"token": self.controller.token, "action": "local"})
            upload.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.stopped.wait(2))

    def test_successful_sync_then_shutdown(self):
        with patch("mathbank_runtime.sync_to_github", return_value=sync.SyncResult(True, True, "updated")) as upload:
            response = self.client.post("/mathbank/save-and-exit", data={"token": self.controller.token})
            upload.assert_called_once()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.stopped.wait(2))
        self.assertTrue(self.controller.sync_finished)


class FullApplicationTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node 未安装，跳过可选的编辑器脚本检查。")
    def test_in_flight_lesson_save_is_flushed_before_exit(self):
        result = subprocess.run([shutil.which("node"), str(ROOT / "tests" / "test_editor_exit.cjs")],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_actual_templates_and_exit_route_without_network(self):
        with tempfile.TemporaryDirectory(prefix="mathbank-wsgi-test-") as temporary:
            root = Path(temporary)
            shutil.copy2(ROOT / "Math_Bank.py", root / "Math_Bank.py")
            shutil.copytree(ROOT / "static", root / "static")
            name = "mathbank_isolated_test_application"
            spec = importlib.util.spec_from_file_location(name, root / "Math_Bank.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
                control = ExitController(root)
                stopped = threading.Event()
                class Server:
                    shutdown = lambda self: stopped.set()
                control.server = Server()
                control.register(module.app)
                client = module.app.test_client()
                response = client.get("/")
                self.assertEqual(response.status_code, 200)
                page = response.get_data(as_text=True)
                self.assertIn("保存并退出", page)
                self.assertIn(control.token, page)
                response = client.post("/mathbank/save-and-exit", data={"token": control.token})
                self.assertEqual(response.status_code, 200)
                self.assertTrue(stopped.wait(2))
                self.assertTrue((root / "mathbank.sqlite3").exists())
            finally:
                sys.modules.pop(name, None)

    def test_actual_application_serves_exit_button_and_shuts_down(self):
        with tempfile.TemporaryDirectory(prefix="mathbank-app-test-") as temporary:
            root = Path(temporary)
            for name in ("Math_Bank.py", "mathbank_runtime.py", "mathbank_sync.py"):
                shutil.copy2(ROOT / name, root / name)
            shutil.copytree(ROOT / "static", root / "static")
            with socket.socket() as reserve:
                try:
                    reserve.bind(("127.0.0.1", 0))
                except PermissionError:
                    self.skipTest("当前沙箱不允许绑定本地端口；另有实际应用 WSGI 集成测试。")
                port = reserve.getsockname()[1]
            env = os.environ.copy()
            env.update(MATHBANK_PORT=str(port), MATHBANK_NO_BROWSER="1", PYTHONDONTWRITEBYTECODE="1")
            log_path = root / "server.log"
            with log_path.open("w") as log:
                process = subprocess.Popen([sys.executable, str(root / "Math_Bank.py")], cwd=root,
                                           env=env, stdout=log, stderr=subprocess.STDOUT)
                try:
                    url = "http://127.0.0.1:" + str(port)
                    deadline = time.monotonic() + 12
                    page = None
                    while time.monotonic() < deadline and process.poll() is None:
                        try:
                            page = urllib.request.urlopen(url, timeout=0.5).read().decode("utf-8")
                            break
                        except OSError:
                            time.sleep(0.05)
                    self.assertIsNotNone(page, log_path.read_text())
                    self.assertIn("保存并退出", page)
                    token = re.search(r'name="token" value="([^"]+)"', page).group(1)
                    body = urllib.parse.urlencode({"token": token}).encode()
                    response = urllib.request.urlopen(url + "/mathbank/save-and-exit", data=body, timeout=5)
                    self.assertIn("已保存并退出", response.read().decode("utf-8"))
                    self.assertEqual(process.wait(timeout=8), 0, log_path.read_text())
                    self.assertTrue((root / "mathbank.sqlite3").exists())
                    self.assertFalse((root / sync.CONFIG_NAME).exists())
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
