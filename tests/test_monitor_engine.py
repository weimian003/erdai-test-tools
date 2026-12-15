import csv
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from navdesk.vendor import device_monitor as engine


def temperature(driver, value, label="", kind="thermal"):
    return f"{kind}\t/sys/class/thermal/thermal_zone0/temp\t{driver}\t{label}\t{value}\n"


def frequency(policy, cores, value, source="scaling_cur_freq"):
    return f"{policy}\t{cores}\t/sys/devices/system/cpu/cpufreq/{policy}/{source}\t{value}\n"


class MonitorEngineTests(unittest.TestCase):
    def test_intel_package_temperature_ignores_hotter_gpu_and_cores(self):
        raw = (temperature("coretemp", 45000, "Package id 0", "hwmon")
               + temperature("coretemp", 90000, "Core 0", "hwmon")
               + temperature("gpu-thermal", 100000))
        self.assertEqual(engine.parse_temperature(raw)["celsius"], 45)

    def test_rk3588_temperature_uses_hottest_cpu_group_not_gpu_npu_or_soc(self):
        raw = "".join(temperature(driver, value) for driver, value in (
            ("bigcore0-thermal", 43000), ("bigcore1-thermal", 47000),
            ("littlecore-thermal", 44000), ("gpu-thermal", 99000),
            ("npu-thermal", 98000), ("soc-thermal", 95000)))
        self.assertEqual(engine.parse_temperature(raw)["celsius"], 47)

    def test_invalid_and_unsupported_temperature_is_missing_not_zero(self):
        for raw in ("", temperature("gpu-thermal", 40000), temperature("coretemp", "nan"),
                    temperature("cpu-thermal", 999000)):
            with self.subTest(raw=raw):
                self.assertIsNone(engine.parse_temperature(raw)["celsius"])

    def test_frequency_mean_is_weighted_by_online_cores_and_hardware_preferred(self):
        raw = (frequency("policy0", "0 1 2 3", 1800000)
               + frequency("policy4", "4 5", 2400000)
               + frequency("policy6", "6 7", 2200000)
               + frequency("policy0", "0 1 2 3", 1700000, "cpuinfo_cur_freq"))
        parsed = engine.parse_frequency(raw, [f"cpu{i}" for i in range(8)])
        self.assertEqual(parsed["mhz"], 2000)
        self.assertEqual(parsed["readings"][0]["source"], "cpuinfo_cur_freq")
        self.assertEqual(engine.parse_frequency(raw, ["cpu0", "cpu4"])["mhz"], 2050)

    def test_invalid_frequency_and_unsafe_sudo_paths_are_rejected(self):
        for value in (0, -1, "nan", "bad"):
            self.assertIsNone(engine.parse_frequency(frequency("policy0", "0", value))["mhz"])
        for policy in ("../policy0", "policy0;id", "cpu2\ncat /etc/shadow"):
            self.assertIsNone(engine.HardwareFrequencyReader.hardware_path(policy))

    def test_ordinary_delay_does_not_become_a_gap_but_stale_clock_does(self):
        previous = {"elapsed_seconds": 1}
        self.assertFalse(engine.sampling_clock_gap(previous, {"elapsed_seconds": 6, "window_seconds": 5}))
        self.assertFalse(engine.sampling_clock_gap(previous, {"elapsed_seconds": 61, "window_seconds": 60}))
        self.assertTrue(engine.sampling_clock_gap(previous, {"elapsed_seconds": 61, "window_seconds": 1}))

    def test_legacy_samples_render_without_fabricating_sensor_data_and_can_rerender_zip(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory)
            engine.write_json(session / "metadata.json", {
                "hostname": "legacy-device", "host": "fixture", "cpu_model": "Fixture CPU",
                "cores": ["cpu0"], "memory_total_kib": 8388608, "interval_seconds": 1,
                "started_at": "2026-12-14T12:00:00+08:00",
            })
            rows = [dict(timestamp=f"2026-12-14T12:00:0{i + 1}+08:00", elapsed_seconds=i + 1,
                         window_seconds=1 if i == 0 else 3, cpu_busy_pct=10 if i == 0 else 50,
                         memory_used_pct=50, memory_total_kib=8388608, memory_used_kib=4194304,
                         memory_available_kib=4194304, swap_total_kib=0, swap_used_kib=0)
                    for i in range(2)]
            with (session / "samples.csv").open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=rows[0].keys())
                writer.writeheader()
                writer.writerows(rows)
            summary = engine.render_reports(session, "legacy test")
            self.assertEqual(summary["metrics"]["cpu_busy_pct"]["average"], 40)
            self.assertEqual(summary["metrics"]["temperature_c"]["samples"], 0)
            self.assertEqual(summary["metrics"]["cpu_frequency_mhz"]["samples"], 0)
            self.assertEqual({p.name for p in session.iterdir()}, {"report.png", "summary.md", "data.zip"})
            with Image.open(session / "report.png") as bitmap:
                self.assertEqual(bitmap.size, (2880, 3960))
            rerendered = engine.render_reports(session)
            self.assertEqual(rerendered["sample_count"], 2)
            self.assertIsNone(rerendered["metrics"]["temperature_c"]["average"])
            self.assertIn("无可读取频率", (session / "summary.md").read_text(encoding="utf-8"))
            json.dumps(rerendered, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
