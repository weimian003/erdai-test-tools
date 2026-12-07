import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from navdesk.api import DesktopApi
from navdesk.reports import ReportStore


class DeletedReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.directory = self.root / "result"
        self.directory.mkdir()
        self.first, self.second = self.directory / "first.png", self.directory / "second.png"
        for path in (self.first, self.second):
            Image.new("RGB", (80, 40), "green").save(path)
        self.api = DesktopApi(self.root / "config")
        self.store = self.api._reports
        self.store.create({"id": "deleted-report", "name": "Original test", "local_dir": str(self.directory),
                           "status": "completed", "images": ["first.png", "second.png"]})

    def test_partial_deletion_retains_history_and_correct_original_page_indexes(self):
        before = self.store.path.read_bytes()
        self.first.unlink()
        store = ReportStore(self.store.path.parent)
        report = store.snapshot()[0]
        self.assertEqual(report["images"], ["second.png"])
        self.assertEqual(report["image_indexes"], [1])
        self.assertEqual(report["missing_images"], 1)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(store.image_data(report["id"], report["image_indexes"][0])["name"], "second.png")
        self.assertEqual(store.path.read_bytes(), before)
        self.assertEqual(store.get(report["id"])["images"], ["first.png", "second.png"])

    def test_deleted_directory_is_reported_without_startup_errors(self):
        self.first.unlink()
        self.second.unlink()
        self.directory.rmdir()
        api = DesktopApi(self.root / "config")
        result = api.poll()
        self.assertTrue(result["ok"])
        report = result["data"]["reports"][0]
        self.assertFalse(report["local_available"])
        self.assertEqual(report["missing_images"], 2)
        self.assertEqual(report["images"], [])
        self.assertFalse([event for event in result["data"]["events"] if event["source"] == "error"])

    def test_missing_image_returns_quiet_missing_result_and_invalidates_cache(self):
        self.assertEqual(len(self.store.snapshot()[0]["images"]), 2)
        self.first.unlink()
        result = self.api.report_image("deleted-report", 0)
        self.assertEqual(result, {"ok": True, "data": {"missing": True}})
        self.assertEqual(self.store.snapshot()[0]["images"], ["second.png"])
        self.assertFalse([event for event in self.api._events if event["source"] == "error"])

    def test_file_deleted_between_path_check_and_open_does_not_log_an_error(self):
        with patch("navdesk.reports.Image.open", side_effect=FileNotFoundError("deleted during open")):
            self.assertEqual(self.api.report_image("deleted-report", 0), {"ok": True, "data": {"missing": True}})
        self.assertFalse([event for event in self.api._events if event["source"] == "error"])

    def test_periodic_refresh_notices_deletion_and_restoration(self):
        with patch("navdesk.reports.time.monotonic", return_value=10):
            self.assertEqual(len(self.store.snapshot()[0]["images"]), 2)
        self.first.unlink()
        with patch("navdesk.reports.time.monotonic", return_value=16):
            self.assertEqual(len(self.store.snapshot()[0]["images"]), 1)
        Image.new("RGB", (80, 40), "red").save(self.first)
        with patch("navdesk.reports.time.monotonic", return_value=22):
            self.assertEqual(len(self.store.snapshot()[0]["images"]), 2)

    def test_unsafe_paths_are_still_rejected_not_treated_as_deleted_files(self):
        self.store.update("deleted-report", images=["../outside.png"])
        report = self.store.snapshot()[0]
        self.assertEqual(report["unsafe_images"], 1)
        self.assertEqual(report["missing_images"], 0)
        result = self.api.report_image("deleted-report", 0)
        self.assertFalse(result["ok"])
        self.assertIn("路径不安全", result["error"])


if __name__ == "__main__":
    unittest.main()
