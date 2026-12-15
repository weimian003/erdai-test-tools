import argparse
import copy
import csv
import math
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from .ssh import Cancelled
from .vendor import device_monitor as engine


RENDER_LOCK = threading.Lock()


class ResourceMonitor:
    def __init__(self, log, reports):
        self.log = log
        self.reports = reports
        self.lock = threading.RLock()
        self.history = deque(maxlen=360)
        self.state = {"status": "idle", "sample_count": 0, "latest": None, "processes": [], "metadata": {}, "error": "", "spikes": 0}

    def snapshot(self):
        with self.lock:
            return copy.deepcopy({**self.state, "history": list(self.history)})

    def update(self, **values):
        with self.lock:
            self.state.update(values)

    def prepare(self, job, record):
        with self.lock:
            self.history.clear()
            self.state = {"status": "queued", "sample_count": 0, "latest": None, "processes": [], "metadata": {},
                          "error": "", "spikes": 0, "job_id": job["id"], "report_id": record["id"],
                          "host": record["host"], "path": record["local_dir"]}

    def run(self, client, job, record, settings, set_status, password=None):
        parser = argparse.ArgumentParser()
        engine.add_arguments(parser)
        args = parser.parse_args([])
        args.host, args.port, args.user = record["host"], record["port"], record["username"]
        args.interval, args.duration = settings["monitor_interval"], settings["monitor_duration"]
        args.system_only = not settings["monitor_processes"]
        args.cpu_high, args.memory_high, args.rss_jump_mib = (settings[key] for key in ("monitor_cpu_high", "monitor_memory_high", "monitor_rss_jump"))
        args.timeout = 10
        session = Path(record["local_dir"])
        stop = job["cancel"]
        samples, segment, failures = 0, 0, 0
        reason, error = "duration reached", ""
        output = event_file = recorder = metadata = None
        frequency_reader = engine.HardwareFrequencyReader(password, enabled=settings["monitor_sudo_frequency"])
        power = engine.WindowsPowerGuard()
        last_row = None

        def log(message):
            self.log("资源监控", message)
            if event_file and not event_file.closed:
                event_file.write(f"{datetime.now().astimezone().isoformat()} {message}\n")
                event_file.flush()

        def status(value):
            set_status(value)
            self.update(status="stopping" if stop.is_set() and value in ("queued", "running") else value)

        def read(command):
            if stop.is_set():
                raise Cancelled("资源采样已停止")
            transport = client.get_transport()
            if not transport or not transport.is_active():
                raise ConnectionError("SSH 已断开，结束本次监控并保留已有样本")
            # No PTY, ROS environment, new connection, host-key mutation or global signals.
            return engine.remote_command(client, command, args.timeout)

        def read_snapshot():
            snapshot = engine.parse_snapshot(read(command))
            if stop.is_set():
                raise Cancelled("资源采样已停止")
            frequency_reader.update(client, snapshot, args.timeout, log)
            return snapshot

        def reset_baseline(message):
            nonlocal previous, last_row, segment
            previous = last_row = None
            segment += 1
            if recorder:
                recorder.reset()
            log(message)

        try:
            if stop.is_set():
                raise Cancelled("资源监控在开始前已取消")
            session.mkdir(parents=True, exist_ok=False)
            event_file = (session / "events.log").open("w", encoding="utf-8")
            power.start(log)
            command = engine.SNAPSHOT_COMMAND + ("" if args.system_only else engine.SNAPSHOT_SUFFIX)
            previous = read_snapshot()
            if power.resumed_seconds():
                previous = read_snapshot()
            if stop.is_set():
                raise Cancelled("资源采样已停止")
            metadata = engine.probe(client, args, previous)
            metadata["frequency_sudo_enabled"] = frequency_reader.enabled
            engine.write_json(session / "metadata.json", metadata)
            output = (session / "samples.csv").open("w", encoding="utf-8", newline="")
            writer = csv.DictWriter(output, fieldnames=engine.BASE_FIELDS + [f"{core}_busy_pct" for core in metadata["cores"]])
            writer.writeheader()
            output.flush()
            if not args.system_only:
                recorder = engine.DiagnosticRecorder(session, metadata, args)
            self.update(metadata=metadata)
            self.reports.update(record["id"], status="running")
            status("running")
            log(f"只读监控 {args.user}@{args.host}:{args.port}；{metadata['cpu_model']}；{len(metadata['cores'])} 核；RAM {metadata['memory_total_kib'] / 1048576:.2f} GiB")
            start = time.monotonic()
            deadline = start + args.duration if args.duration else math.inf
            next_sample = start + args.interval
            while not stop.is_set():
                if stop.wait(max(0, min(next_sample, deadline) - time.monotonic())):
                    break
                if time.monotonic() >= deadline and samples:
                    break
                try:
                    if power.resumed_seconds():
                        reset_baseline("电脑从睡眠恢复；丢弃旧采样基线，保留缺测区间")
                    current = read_snapshot()
                    if stop.is_set():
                        raise Cancelled("资源采样已停止")
                    if power.resumed_seconds():
                        reset_baseline("采样期间电脑从睡眠恢复；丢弃过期回复，重新建立基线")
                        continue
                    if previous is None:
                        previous = current
                        next_sample = time.monotonic() + args.interval
                        if time.monotonic() >= deadline:
                            break
                        continue
                    row = engine.sample_row(previous, current, time.monotonic() - start, metadata["cores"])
                    if row is not None and engine.sampling_clock_gap(last_row, row):
                        reset_baseline("本地与设备采样时钟不一致；丢弃过期回复，重新建立基线")
                        continue
                    if row is None:
                        segment += 1
                        last_row = None
                        if recorder:
                            recorder.reset()
                        log("设备重启或计数器重置；刷新基线，不将缺测计为零")
                    else:
                        row["collection_segment"] = segment
                        writer.writerow(row)
                        output.flush()
                        last_row = row
                        samples += 1
                        processes = engine.process_rows(previous, current, row, metadata) if recorder else []
                        processes = [{**item, "rss_mib": item["rss_kib"] / 1024 if item["rss_kib"] is not None else None}
                                     for item in processes if not item["is_collector"]]
                        leaders = {}
                        for key in ("cpu_core_pct", "rss_mib"):
                            for item in sorted(processes, key=lambda item: item[key] if item[key] is not None else -1, reverse=True)[:10]:
                                leaders[(item["pid"], item["start_ticks"])] = item
                        with self.lock:
                            self.history.append(row)
                            self.state.update(latest=row, sample_count=samples, processes=list(leaders.values()))
                        temperature = f"{row['temperature_c']:.1f} C" if row["temperature_c"] != "" else "无数据"
                        frequency = f"{row['cpu_frequency_mhz']:.1f} MHz" if row["cpu_frequency_mhz"] != "" else "无数据"
                        log(f"CPU {row['cpu_busy_pct']:.1f}%；RAM {row['memory_used_pct']:.1f}% ({row['memory_used_kib'] / 1048576:.2f} GiB)；温度 {temperature}；平均核频率 {frequency}")
                        if recorder:
                            recorder.record(previous, current, row, read, log)
                            self.update(spikes=recorder.counter)
                        failures = 0
                    previous = current
                except Cancelled:
                    break
                except ConnectionError:
                    raise
                except (OSError, EOFError, RuntimeError, ValueError, KeyError) as failure:
                    failures += 1
                    log(f"采样读取失败 ({failures}/3)：{failure}")
                    if failures >= 3 or not client.get_transport() or not client.get_transport().is_active():
                        raise RuntimeError("采样读取失败，导出已有数据") from failure
                    previous = None
                    last_row = None
                    segment += 1
                    if recorder:
                        recorder.reset()
                    stop.wait(min(failures, max(0, deadline - time.monotonic())))
                if time.monotonic() >= deadline:
                    break
                next_sample = start + (math.floor((time.monotonic() - start) / args.interval) + 1) * args.interval
            if stop.is_set():
                reason = "manual stop"
        except Cancelled:
            reason = "manual stop"
        except Exception as failure:
            error = str(failure)
            reason = "error: " + error
            self.log("error", "资源监控：" + error)
        finally:
            frequency_reader.close()
            power.close()
            if recorder:
                try:
                    recorder.close()
                except Exception as failure:
                    error = error or str(failure)
            for stream in (output, event_file):
                if stream:
                    stream.close()

        summary, images = {}, []
        if metadata and (session / "samples.csv").is_file():
            status("exporting")
            self.reports.update(record["id"], status="exporting")
            self.log("资源监控", f"采样结束（{samples} 个有效样本），正在本机生成 report.png、summary.md 和 data.zip")
            try:
                with RENDER_LOCK:
                    summary = engine.render_reports(session, reason)
                images = self.reports.scan_images(session)
                if samples == 0:
                    error = error or "本次未取得有效样本，报告仅包含设备信息"
            except Exception as failure:
                error = (error + "；" if error else "") + f"报告生成失败：{failure}；原始数据保留在 {session}"
                self.log("error", error)
        terminal = "failed" if error else "stopped" if stop.is_set() else "completed"
        if metadata is None and not error:
            terminal = "cancelled"
        report_status = "partial" if error and images else "failed" if error else "completed" if images else "cancelled"
        brief = {"sample_count": samples, "stop_reason": reason,
                 "cpu": summary.get("metrics", {}).get("cpu_busy_pct"), "memory": summary.get("metrics", {}).get("memory_used_pct"),
                 "temperature": summary.get("metrics", {}).get("temperature_c"), "frequency": summary.get("metrics", {}).get("cpu_frequency_mhz")}
        self.reports.update(record["id"], status=report_status, images=images, error=error, execution_status=terminal, summary=brief)
        self.update(status=terminal, error=error)
        set_status(terminal, error=error)
        if images:
            self.log("资源监控", f"本地报告已保存：{session / 'report.png'}" + ("；采样异常，结果可能不完整" if error else ""))
