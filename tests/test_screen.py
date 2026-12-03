import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from navdesk.screen import ScreenRecorder


class FakeSignal:
    def __init__(self):
        self.name = "test-stop-event"
        self.event = threading.Event()
        self.closed = False

    def set(self):
        self.event.set()

    def close(self):
        self.closed = True


class FakeStream:
    def __init__(self, process):
        self.process = process

    def __iter__(self):
        process = self.process
        if process.failure:
            yield json.dumps({"event": "error", "code": process.failure}) + "\n"
            process.code = 2
            return
        if process.delay:
            time.sleep(process.delay)
        process.output.write_bytes(b"MP4 fixture " * 32)
        yield json.dumps({"event": "ready", "dimensions": [1920, 1080], "source_dimensions": [3840, 2160],
                          "hardware": process.hardware, "bitrate_kbps": 8000}) + "\n"
        yield json.dumps({"event": "stats", "frames": 1, "dropped_frames": 0, "video_seconds": .033}) + "\n"
        Image.new("RGB", (480, 270), "#16805c").save(process.preview, "BMP")
        yield '{"event":"preview"}\n'
        process.signal.event.wait(3)
        if not process.missing_completion:
            yield json.dumps({"event": "completed", "frames": 300, "dropped_frames": 3, "video_seconds": 10}) + "\n"
        process.code = 0

    def close(self):
        pass


class FakeProcess:
    def __init__(self, command, signal, failure=None, delay=0, missing_completion=False, hardware=True):
        self.command = command
        self.signal = signal
        self.failure = failure
        self.delay = delay
        self.missing_completion = missing_completion
        self.hardware = hardware
        self.output = Path(command[command.index("--output") + 1])
        self.preview = Path(command[command.index("--preview") + 1])
        self.stdout = FakeStream(self)
        self.code = None

    def poll(self):
        return self.code

    def wait(self, timeout):
        deadline = time.monotonic() + timeout
        while self.code is None and time.monotonic() < deadline:
            time.sleep(.01)
        if self.code is None:
            raise subprocess.TimeoutExpired(self.command, timeout)
        return self.code

    def kill(self):
        self.code = -1
        self.signal.set()


class NativeRecorderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.logs = []
        self.recorder = ScreenRecorder(lambda source, text: self.logs.append((source, text)))
        self.recorder.helper = self.root / "helper.exe"
        self.recorder.helper.touch()
        self.options = {}
        self.processes = []
        self.signal_patch = patch("navdesk.screen.StopSignal", FakeSignal)
        self.signal_patch.start()
        self.addCleanup(self.signal_patch.stop)
        def launch(command, **kwargs):
            self.assertFalse(kwargs.get("shell", False))
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            process = FakeProcess(command, self.recorder.signal, **self.options)
            self.processes.append(process)
            return process
        self.process_patch = patch("navdesk.screen.subprocess.Popen", side_effect=launch)
        self.process_patch.start()
        self.addCleanup(self.process_patch.stop)
        self.addCleanup(lambda: self.recorder.stop(wait=True))

    def start(self, **kwargs):
        return self.recorder.start(self.root / "中文目录", "nav_test", 30, False, "1080p", **kwargs)

    def assert_no_sidecar(self, result):
        self.assertFalse(Path(result["path"]).with_suffix(".json").exists())
        self.assertEqual(list((self.root / "中文目录").glob("*.json")), [])

    def test_ready_then_stop_finalizes_without_changing_video_time(self):
        result = self.start()
        self.assertEqual(result["status"], "recording")
        signal = self.recorder.signal
        with self.assertRaises(ValueError):
            self.start()
        final = self.recorder.stop(wait=True)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["video_seconds"], 10)
        self.assertEqual(final["frames"], 300)
        self.assertEqual(final["dropped_frames"], 3)
        self.assertTrue(signal.closed)
        self.assertEqual(final["engine"], "wcap")
        self.assertEqual(final["error"], "")
        self.assertFalse(final["audio"])
        self.assertGreater(final["size_bytes"], 100)
        self.assert_no_sidecar(final)
        self.assertEqual(list(Path(result["path"]).parent.iterdir()), [Path(result["path"])])
        self.assertTrue(any("录屏已保存" in text and "10.0 秒" in text for _, text in self.logs))
        self.assertTrue(self.recorder.stop(wait=True)["status"] == "completed")

    def test_preview_comes_from_native_thumbnail_not_screen_grab(self):
        self.start()
        deadline = time.monotonic() + 1
        while not self.recorder.snapshot()["preview"] and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(self.recorder.snapshot()["preview"].startswith("data:image/jpeg;base64,"))

    def test_unicode_path_audio_cursor_quality_and_software_are_forwarded(self):
        self.options["hardware"] = False
        result = self.start(encoder="software", quality="high", audio=True, cursor=False)
        command = self.processes[0].command
        self.assertIn("中文目录", command[command.index("--output") + 1])
        for key, value in (("--audio", "1"), ("--cursor", "0"), ("--encoder", "software"), ("--quality", "2")):
            self.assertEqual(command[command.index(key) + 1], value)
        final = self.recorder.stop(wait=True)
        self.assertTrue(final["audio"])
        self.assertFalse(final["hardware"])
        self.assert_no_sidecar(final)

    def test_failure_never_logs_successful_save(self):
        self.options["failure"] = "encoder-unavailable"
        with self.assertRaisesRegex(RuntimeError, "编码器不可用"):
            self.start()
        final = self.recorder.stop(wait=True)
        self.assertEqual(final["status"], "failed")
        self.assertIn("编码器不可用", final["error"])
        self.assertFalse(any("录屏已保存" in text for _, text in self.logs))
        self.assert_no_sidecar(final)

    def test_missing_completion_is_not_a_success(self):
        self.options["missing_completion"] = True
        self.start()
        final = self.recorder.stop(wait=True)
        self.assertEqual(final["status"], "failed")
        self.assertIn("未确认", final["error"])
        self.assert_no_sidecar(final)

    def test_startup_timeout_signals_stop_and_preserves_error(self):
        self.options["delay"] = .15
        with patch("navdesk.screen.START_TIMEOUT", .02):
            with self.assertRaisesRegex(RuntimeError, "启动超时"):
                self.start()
        final = self.recorder.stop(wait=True)
        self.assertEqual(final["status"], "failed")
        self.assertIn("启动超时", final["error"])
        self.assertFalse(any("录屏已保存" in text for _, text in self.logs))
        self.assert_no_sidecar(final)

    def test_existing_json_is_not_deleted_or_changed(self):
        directory = self.root / "中文目录"
        directory.mkdir()
        existing = directory / "old_recording.json"
        content = '{"engine": "wcap"}'
        existing.write_text(content, encoding="utf-8")
        self.start()
        final = self.recorder.stop(wait=True)
        self.assertEqual(final["status"], "completed")
        self.assertFalse(Path(final["path"]).with_suffix(".json").exists())
        self.assertEqual(list(directory.glob("*.json")), [existing])
        self.assertEqual(existing.read_text(encoding="utf-8"), content)

    def test_missing_engine_and_invalid_settings_fail_before_launch(self):
        for values in ({"encoder": "bad"}, {"quality": "bad"}, {"audio": "true"}):
            with self.assertRaises(ValueError):
                self.start(**values)
        self.recorder.helper.unlink()
        with self.assertRaisesRegex(RuntimeError, "引擎缺失"):
            self.start()
        self.assertFalse(self.processes)

    def test_new_recording_has_fresh_stop_signal_and_output(self):
        first = self.start()
        self.recorder.stop(wait=True)
        second = self.start()
        self.assertNotEqual(first["path"], second["path"])
        self.assertEqual(second["status"], "recording")


if __name__ == "__main__":
    unittest.main()
