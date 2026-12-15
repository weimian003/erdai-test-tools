import csv
import io
import json
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from navdesk.api import DesktopApi
from navdesk.config import DEFAULTS
from navdesk.monitor import ResourceMonitor
from navdesk.vendor import device_monitor as engine


def fixture_text(tick):
    def process(pid, collector=False):
        fields = ["0"] * 50
        for index, value in {0: "R", 1: 1, 11: 20 + tick * 20, 17: 4, 19: 1000, 20: 1048576, 21: 1024 + tick * 10}.items():
            fields[index] = str(value)
        stat = f"{pid} ({'collector' if collector else 'nav-worker'}) " + " ".join(fields)
        return f"SEEN\t{pid}\nSTAT\t{stat}\nCHECK\t{stat}\n"
    return (f"===MONITOR:uptime===\n{100 + tick} 0\n===MONITOR:stat===\n"
            f"cpu {100 + tick * 20} 0 {100 + tick * 10} {800 + tick * 70} 0 0 0 0\n"
            f"cpu0 {100 + tick * 20} 0 {100 + tick * 10} {800 + tick * 70} 0 0 0 0\n"
            "===MONITOR:meminfo===\nMemTotal: 8388608 kB\nMemAvailable: 4194304 kB\nSwapTotal: 1048576 kB\nSwapFree: 524288 kB\n"
            f"===MONITOR:process_start===\n{100 + tick} 0\n===MONITOR:processes===\nCOLLECTOR\t99\n"
            + process(42) + process(99, True) + f"===MONITOR:process_end===\n{100 + tick + .02} 0\n"
            + f"===MONITOR:temperature===\nhwmon\t/sys/class/hwmon/hwmon2/temp1_input\tcoretemp\tPackage id 0\t{45000 + tick * 100}\n"
            + "===MONITOR:frequency===\npolicy0\t0\t/sys/devices/system/cpu/cpufreq/policy0/cpuinfo_cur_freq\t1800000\n")


class ReadChannel:
    def __init__(self, output):
        self.output = output.encode()
        self.closed = False

    def recv_ready(self):
        return bool(self.output)

    def recv(self, count):
        output, self.output = self.output[:count], self.output[count:]
        return output

    def recv_stderr_ready(self):
        return False

    def exit_status_ready(self):
        return not self.output

    def recv_exit_status(self):
        return 0

    def close(self):
        self.closed = True


class MonitorClient:
    def __init__(self):
        self.commands = []
        self.channels = []
        self.tick = 0
        self.active = True
        self.closed = False
        self.before_read = None
        self.sensor_data = True
        self.frequency_source = "cpuinfo_cur_freq"
        self.sudo_result = "1700000\n"
        self.stdin = []

    def get_transport(self):
        return self

    def is_active(self):
        return self.active

    def get_remote_server_key(self):
        return Mock(asbytes=lambda: b"test-only-host-key")

    def exec_command(self, command, timeout):
        self.commands.append(command)
        if command == engine.PROBE_COMMAND:
            text = "===MONITOR:hostname===\nfixture-device\n===MONITOR:os_release===\nPRETTY_NAME=\"Linux Fixture\"\n===MONITOR:cpuinfo===\nmodel name: Fixture CPU\n===MONITOR:architecture===\nx86_64\n===MONITOR:clock_ticks===\n100\n===MONITOR:page_size===\n4096\n"
        elif command.startswith(engine.SNAPSHOT_COMMAND):
            if self.before_read:
                self.before_read(self.tick)
            text = fixture_text(self.tick)
            if not self.sensor_data:
                text = text.split("===MONITOR:temperature===")[0]
            text = text.replace("cpuinfo_cur_freq", self.frequency_source)
            self.tick += 1
        elif command.startswith("sudo "):
            text = self.sudo_result
        else:
            text = ""
        channel = ReadChannel(text)
        self.channels.append(channel)
        stream = Mock(channel=channel)
        stdin = Mock()
        self.stdin.append((command, stdin))
        return stdin, stream, stream

    def close(self):
        self.closed = True


def cheap_report(session, reason):
    Image.new("RGB", (500, 300), "#d2ece1").save(session / "report.png")
    with zipfile.ZipFile(session / "data.zip", "w") as archive:
        archive.write(session / "samples.csv", "samples.csv")
    return {"stop_reason": reason}


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.api = DesktopApi(Path(self.temp.name) / "config")
        self.client = MonitorClient()
        self.api._client = self.client
        self.api._connection.update(status="connected", host="fixture-host", port=22, username="fixture-user")
        self.settings = dict(DEFAULTS, host="edited-settings-host", local_results=str(Path(self.temp.name) / "results"),
                             monitor_interval=.2, monitor_duration=.45)

    def start(self):
        response = self.api.start_monitor(self.settings)
        self.assertTrue(response["ok"], response)
        job = self.api._jobs[response["data"]["id"]]
        def cleanup():
            job["cancel"].set()
            job["thread"].join(10)
        self.addCleanup(cleanup)
        return job

    def finish(self, job):
        job["thread"].join(15)
        self.assertFalse(job["thread"].is_alive())
        return self.api._reports.get(job["report_id"])

    def wait_for(self, condition):
        deadline = time.monotonic() + 5
        while not condition() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(condition())

    def test_real_engine_generates_local_png_and_verified_data_bundle(self):
        report = self.finish(self.start())
        self.assertEqual(report["status"], "completed", report.get("error"))
        directory = Path(report["local_dir"])
        self.assertEqual({path.name for path in directory.iterdir()}, {"report.png", "summary.md", "data.zip"})
        self.assertIn("CPU 核心组频率", (directory / "summary.md").read_text(encoding="utf-8"))
        with Image.open(directory / "report.png") as bitmap:
            self.assertEqual(bitmap.size, (2880, 3960))
        with zipfile.ZipFile(directory / "data.zip") as archive:
            self.assertIsNone(archive.testzip())
            rows = list(csv.DictReader(io.StringIO(archive.read("samples.csv").decode())))
            self.assertGreaterEqual(len(rows), 1)
            self.assertAlmostEqual(float(rows[0]["cpu_busy_pct"]), 30)
            self.assertAlmostEqual(float(rows[0]["memory_used_pct"]), 50)
            self.assertIn("process_samples.csv", archive.namelist())
            self.assertGreater(float(rows[0]["temperature_c"]), 45)
            self.assertEqual(float(rows[0]["cpu_frequency_mhz"]), 1800)
            summary = json.loads(archive.read("summary.json"))
            self.assertEqual(summary["metrics"]["cpu_frequency_mhz"]["average"], 1800)
            self.assertGreater(summary["metrics"]["temperature_c"]["samples"], 0)
        monitor = self.api.poll()["data"]["monitor"]
        self.assertTrue(monitor["processes"])
        self.assertEqual(monitor["processes"][0]["pid"], 42)
        self.assertEqual(monitor["host"], "fixture-host")
        self.assertEqual(report["username"], "fixture-user")
        self.assertTrue(self.api.report_image(report["id"], 0)["ok"])
        self.assertFalse(self.client.closed)
        self.assertTrue(all(channel.closed for channel in self.client.channels))

    def test_manual_stop_does_not_stop_navigation_screen_or_reset_host_keys(self):
        self.settings["monitor_duration"] = 0
        nav = self.api._new_job("navigation fixture", "recorder")
        nav.update(status="running", channel=Mock())
        with patch.object(engine, "render_reports", side_effect=cheap_report), patch.object(engine, "ssh_client") as connect, patch.object(engine, "replace_known_host") as replace, patch.object(self.api._screen, "stop") as stop_screen:
            job = self.start()
            self.wait_for(lambda: self.api._monitor.snapshot()["sample_count"] > 0)
            for _ in range(5):
                self.assertTrue(self.api.stop_job(job["id"])["ok"])
            report = self.finish(job)
        self.assertEqual(job["status"], "stopped")
        self.assertEqual(report["status"], "completed")
        self.assertFalse(nav["cancel"].is_set())
        nav["channel"].sendall.assert_not_called()
        stop_screen.assert_not_called()
        connect.assert_not_called()
        replace.assert_not_called()
        self.assertFalse(self.client.closed)

    def test_sudo_frequency_reuses_session_password_only_on_stdin(self):
        self.client.frequency_source = "scaling_cur_freq"
        self.api._ssh_password = "frequency-test-secret"
        with patch.object(engine, "render_reports", side_effect=cheap_report):
            report = self.finish(self.start())
        self.assertEqual(report["status"], "completed")
        row = self.api._monitor.snapshot()["latest"]
        self.assertEqual(row["cpu_frequency_mhz"], 1700)
        self.assertEqual(json.loads(row["frequency_readings"])[0]["source"], "cpuinfo_cur_freq")
        sudo_inputs = [(command, stdin) for command, stdin in self.client.stdin if command.startswith("sudo ")]
        self.assertGreater(len(sudo_inputs), 1, "Hardware frequency must be refreshed for each sample")
        for command, stdin in sudo_inputs:
            self.assertEqual(command, "sudo -S -p '' -- /bin/cat -- /sys/devices/system/cpu/cpufreq/policy0/cpuinfo_cur_freq")
            stdin.write.assert_called_once_with("frequency-test-secret\n")
        self.assertNotIn("frequency-test-secret", json.dumps(self.api.poll()))
        self.assertNotIn("frequency-test-secret", self.api._settings.path.read_text(encoding="utf-8"))
        self.assertNotIn("frequency-test-secret", self.api._log_path.read_text(encoding="utf-8"))
        self.assertNotIn("frequency-test-secret", "\n".join(self.client.commands))

    def test_sudo_failure_falls_back_without_repeated_attempts(self):
        self.client.frequency_source = "scaling_cur_freq"
        self.client.sudo_result = "sudo denied\n"
        self.api._ssh_password = "frequency-test-secret"
        with patch.object(engine, "render_reports", side_effect=cheap_report):
            report = self.finish(self.start())
        self.assertEqual(report["status"], "completed")
        self.assertEqual(sum(command.startswith("sudo ") for command in self.client.commands), 1)
        row = self.api._monitor.snapshot()["latest"]
        self.assertEqual(row["cpu_frequency_mhz"], 1800)
        self.assertEqual(json.loads(row["frequency_readings"])[0]["source"], "scaling_cur_freq")

    def test_disabled_sudo_frequency_and_missing_sensors_remain_usable(self):
        self.client.frequency_source = "scaling_cur_freq"
        self.settings["monitor_sudo_frequency"] = False
        with patch.object(engine, "render_reports", side_effect=cheap_report):
            report = self.finish(self.start())
        self.assertEqual(report["status"], "completed")
        self.assertFalse(any(command.startswith("sudo ") for command in self.client.commands))
        self.client.sensor_data = False
        with patch.object(engine, "render_reports", side_effect=cheap_report):
            report = self.finish(self.start())
        self.assertEqual(report["status"], "completed")
        row = self.api._monitor.snapshot()["latest"]
        self.assertEqual(row["temperature_c"], "")
        self.assertEqual(row["cpu_frequency_mhz"], "")
        self.assertEqual(row["frequency_readings"], "[]")

    def test_sleep_resume_refreshes_baseline_without_closing_shared_ssh(self):
        self.settings["monitor_duration"] = 1
        guard = Mock()
        guard.resumed_seconds.side_effect = [0, 0, 0, 5, 0] + [0] * 30
        with patch.object(engine, "WindowsPowerGuard", return_value=guard), patch.object(engine, "render_reports", side_effect=cheap_report):
            job = self.start()
            report = self.finish(job)
        self.assertEqual(report["status"], "completed")
        self.assertFalse(self.client.closed)
        guard.start.assert_called_once()
        guard.close.assert_called_once()
        history = self.api._monitor.snapshot()["history"]
        self.assertEqual(history[0]["collection_segment"], 0)
        self.assertEqual(history[-1]["collection_segment"], 1)

    def test_sleep_guard_is_released_after_initial_read_failure(self):
        self.client.before_read = Mock(side_effect=RuntimeError("initial failure"))
        guard = Mock()
        with patch.object(engine, "WindowsPowerGuard", return_value=guard):
            report = self.finish(self.start())
        self.assertEqual(report["status"], "failed")
        guard.close.assert_called_once()
        self.assertFalse(self.client.closed)

    def test_exporting_blocks_duplicate_start_stop_and_disconnect(self):
        exporting, release = threading.Event(), threading.Event()
        def delayed_report(session, reason):
            exporting.set()
            release.wait(5)
            return cheap_report(session, reason)
        with patch.object(engine, "render_reports", side_effect=delayed_report):
            job = self.start()
            try:
                self.assertTrue(exporting.wait(5))
                self.assertEqual(job["status"], "exporting")
                self.assertFalse(self.api.start_monitor(self.settings)["ok"])
                self.assertFalse(self.api.disconnect()["ok"])
                self.api.stop_job(job["id"])
                self.assertEqual(job["status"], "exporting")
                self.assertFalse(job["cancel"].is_set())
            finally:
                release.set()
                report = self.finish(job)
        self.assertEqual(report["status"], "completed")

    def test_disconnect_preserves_partial_report_without_reconnecting(self):
        self.settings["monitor_duration"] = 0
        def disconnect(tick):
            if tick == 2:
                self.client.active = False
        self.client.before_read = disconnect
        with patch.object(engine, "render_reports", side_effect=cheap_report), patch.object(engine, "ssh_client") as connect:
            job = self.start()
            report = self.finish(job)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(report["status"], "partial")
        self.assertTrue((Path(report["local_dir"]) / "data.zip").is_file())
        connect.assert_not_called()
        self.assertFalse(self.client.closed)

    def test_render_failure_keeps_raw_data_and_failed_status(self):
        with patch.object(engine, "render_reports", side_effect=RuntimeError("render fixture failed")):
            job = self.start()
            report = self.finish(job)
        self.assertEqual(job["status"], "failed")
        self.assertIn("render fixture failed", report["error"])
        self.assertTrue((Path(report["local_dir"]) / "samples.csv").is_file())
        self.assertFalse((Path(report["local_dir"]) / "data.zip").exists())

    def test_system_only_omits_process_scans_and_local_report_needs_no_ssh(self):
        self.settings["monitor_processes"] = False
        with patch.object(engine, "render_reports", side_effect=cheap_report):
            report = self.finish(self.start())
        self.assertFalse(any("/proc/[0-9]" in command for command in self.client.commands))
        self.assertFalse(self.api._monitor.snapshot()["processes"])
        self.api._client = None
        self.assertTrue(self.api.report_image(report["id"], 0)["ok"])
        self.assertIn("本机", self.api.retry_report(report["id"])["error"])

    def test_history_is_bounded_and_snapshots_are_independent(self):
        monitor = ResourceMonitor(Mock(), Mock())
        for index in range(400):
            monitor.history.append({"elapsed_seconds": index})
        snapshot = monitor.snapshot()
        self.assertEqual(len(snapshot["history"]), 360)
        snapshot["history"][0]["elapsed_seconds"] = -1
        self.assertEqual(monitor.history[0]["elapsed_seconds"], 40)

    def test_invalid_settings_and_disconnected_start_are_rejected(self):
        for key, value in [("monitor_interval", 0), ("monitor_duration", -1), ("monitor_cpu_high", 101), ("monitor_memory_high", float("nan")), ("monitor_rss_jump", 0), ("monitor_processes", "true"), ("monitor_sudo_frequency", "true")]:
            with self.subTest(key=key):
                self.assertFalse(self.api.start_monitor(dict(self.settings, **{key: value}))["ok"])
        self.assertFalse(self.api._active_jobs())
        self.api._client = None
        self.assertFalse(self.api.start_monitor(self.settings)["ok"])

    def test_report_index_failure_does_not_leave_an_active_job(self):
        with patch.object(self.api._reports, "create", side_effect=PermissionError("index denied")):
            self.assertFalse(self.api.start_monitor(self.settings)["ok"])
        self.assertFalse(self.api._active_jobs())
        self.assertFalse(self.client.commands)

    def test_cancel_during_initial_read_does_not_probe_or_close_shared_ssh(self):
        entered, release = threading.Event(), threading.Event()
        def blocked(tick):
            entered.set()
            release.wait(5)
        self.client.before_read = blocked
        job = self.start()
        try:
            self.assertTrue(entered.wait(3))
            self.api.stop_job(job["id"])
        finally:
            release.set()
            report = self.finish(job)
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(report["status"], "cancelled")
        self.assertNotIn(engine.PROBE_COMMAND, self.client.commands)
        self.assertFalse(self.client.closed)


if __name__ == "__main__":
    unittest.main()
