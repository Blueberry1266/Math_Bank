"""Exercise refresh updates against an isolated copy of the real application."""
from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from werkzeug.test import Client
from werkzeug.wrappers import Response

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from mathbank_runtime import ExitController, ReloadingApplication
from mathbank_sync import SyncResult


class RefreshUpdateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mathbank-refresh-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "Math_Bank.py"
        self.original = (ROOT / "Math_Bank.py").read_text(encoding="utf-8").replace(
            "<body>", '<body data-refresh-version="one">', 1
        )
        self.source.write_text(self.original, encoding="utf-8")
        shutil.copytree(ROOT / "static", self.root / "static")
        module_name = "mathbank_refresh_test_application"
        spec = importlib.util.spec_from_file_location(module_name, self.source)
        self.module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = self.module
        self.addCleanup(sys.modules.pop, module_name, None)
        spec.loader.exec_module(self.module)
        self.control = ExitController(self.root)
        self.stopped = threading.Event()
        self.control.server = SimpleNamespace(shutdown=self.stopped.set)
        self.control.register(self.module.app)
        self.application = ReloadingApplication(self.module.app, self.control)
        self.addCleanup(sys.modules.pop, self.application.module_name, None)
        self.client = Client(self.application, Response)
        upload = patch("mathbank_runtime.sync_to_github", return_value=SyncResult(True, True, "saved"))
        self.upload = upload.start()
        self.addCleanup(upload.stop)

    def update_source(self, version="two", suffix=""):
        updated = self.original.replace('data-refresh-version="one"', f'data-refresh-version="{version}"')
        self.source.write_text(updated + suffix, encoding="utf-8")

    def test_refresh_loads_changes_even_with_same_size_and_timestamp(self):
        first = self.client.get("/")
        self.assertIn('data-refresh-version="one"', first.text)
        stamp = self.source.stat()
        self.update_source()
        self.assertEqual(self.source.stat().st_size, stamp.st_size)
        os.utime(self.source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        second = self.client.get("/", headers={"Accept": "text/html"})
        self.assertEqual(second.status_code, 200)
        self.assertIn('data-refresh-version="two"', second.text)
        self.assertEqual(second.headers["Cache-Control"], "no-store")
        self.upload.assert_not_called()
        self.assertFalse(self.stopped.is_set())

    def test_reload_retains_saved_lesson_attachments_session_and_exit_token(self):
        created = self.client.post("/lesson/new")
        lesson_url = created.headers["Location"]
        lesson_id = int(lesson_url.split("/")[2])
        saved = self.client.post(f"/api/lesson/{lesson_id}/save", json={
            "title": "Keep this lesson", "content_latex": r"\section{Saved notes}",
        })
        self.assertEqual(saved.status_code, 200)
        attachment = self.root / "uploads" / "keep.txt"
        attachment.write_text("saved attachment", encoding="utf-8")
        serializer = self.module.app.session_interface.get_signing_serializer(self.module.app)
        self.client.set_cookie("session", serializer.dumps({"selection": [17, 23]}))
        token = self.control.token
        self.update_source()
        self.source.write_text(self.source.read_text().replace("0.25pt", "0.30pt"), encoding="utf-8")
        page = self.client.get(lesson_url)
        self.assertEqual(page.status_code, 200)
        self.assertIn('data-refresh-version="two"', page.text)
        self.assertIn("Keep this lesson", page.text)
        self.assertIn(r"\section{Saved notes}", page.text)
        self.assertIn('id="selection-count" class="badge text-bg-primary">2</span>', page.text)
        self.assertIn(token, page.text)
        self.assertEqual(attachment.read_text(), "saved attachment")
        exported = self.client.get(f"/lesson/{lesson_id}/export.tex")
        self.assertEqual(exported.status_code, 200)
        self.assertIn(r"\setlength{\answerlinethickness}{0.30pt}", exported.text)
        self.upload.assert_not_called()

    def test_autosave_api_and_assets_do_not_reload_mid_edit(self):
        created = self.client.post("/lesson/new")
        lesson_id = int(created.headers["Location"].split("/")[2])
        self.update_source(suffix='\nraise RuntimeError("unfinished update")\n')
        saved = self.client.post(f"/api/lesson/{lesson_id}/save", json={"content_latex": "Latest edit"})
        self.assertEqual(saved.status_code, 200)
        api = self.client.get("/api/lesson/problems", headers={"Accept": "application/json"})
        self.assertEqual(api.status_code, 200)
        asset = self.client.get("/static/vendor/bootstrap/bootstrap.min.css")
        self.assertEqual(asset.status_code, 200)
        asset.close()
        self.assertEqual(self.control.reload_error, "")
        page = self.client.get("/")
        self.assertIn("unfinished update", page.text)
        self.assertIn('data-refresh-version="one"', page.text)
        self.upload.assert_not_called()

    def test_syntax_error_keeps_last_version_and_recovers_after_fix(self):
        self.update_source(suffix="\ndef unfinished(\n")
        broken = self.client.get("/")
        self.assertEqual(broken.status_code, 200)
        self.assertIn('data-refresh-version="one"', broken.text)
        self.assertIn("SyntaxError", broken.text)
        self.assertIn("代码更新未能加载", broken.text)
        self.update_source()
        repaired = self.client.get("/")
        self.assertIn('data-refresh-version="two"', repaired.text)
        self.assertNotIn("代码更新未能加载", repaired.text)
        self.upload.assert_not_called()

    def test_runtime_import_failure_keeps_previous_loaded_application(self):
        self.update_source()
        self.assertIn('data-refresh-version="two"', self.client.get("/").text)
        self.update_source("new", '\nraise RuntimeError("test import failure")\n')
        broken = self.client.get("/")
        self.assertEqual(broken.status_code, 200)
        self.assertIn('data-refresh-version="two"', broken.text)
        self.assertIn("test import failure", broken.text)
        self.update_source("new")
        repaired = self.client.get("/")
        self.assertIn('data-refresh-version="new"', repaired.text)
        self.assertNotIn("代码更新未能加载", repaired.text)
        self.upload.assert_not_called()

    def test_temporarily_missing_source_recovers_with_original_content(self):
        self.source.unlink()
        self.assertIn("FileNotFoundError", self.client.get("/").text)
        self.source.write_text(self.original, encoding="utf-8")
        repaired = self.client.get("/")
        self.assertIn('data-refresh-version="one"', repaired.text)
        self.assertNotIn("代码更新未能加载", repaired.text)
        self.upload.assert_not_called()

    def test_existing_exit_button_still_syncs_and_stops_after_reload(self):
        token = self.control.token
        self.update_source()
        self.client.get("/")
        self.upload.assert_not_called()
        response = self.client.post("/mathbank/save-and-exit", data={"token": token})
        self.assertEqual(response.status_code, 200)
        self.upload.assert_called_once_with(self.root)
        self.assertTrue(self.stopped.wait(2))
        self.assertTrue(self.control.sync_finished)


if __name__ == "__main__":
    unittest.main()
