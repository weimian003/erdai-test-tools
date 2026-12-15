#!/usr/bin/env python3
"""Read-only SSH monitoring for langyi@192.168.121.1; reports stay local."""

from __future__ import annotations

import argparse
import base64
from bisect import bisect_left
from collections import deque
from contextlib import closing, contextmanager
import csv
from datetime import datetime, timedelta
import getpass
import hashlib
import importlib
import ipaddress
import json
import math
import os
from pathlib import Path
import shutil
import signal
import site
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import zipfile


# Process attribution and spike evidence.
def add_arguments(parser):
    parser.add_argument("--system-only", action="store_true", help="disable process collection and spike evidence")
    parser.add_argument("--top", type=int, default=10, help="number of leaders saved per sample (default: 10)")
    parser.add_argument("--cpu-high", type=float, default=80, help="system CPU high threshold (percent)")
    parser.add_argument("--cpu-jump", type=float, default=25, help="system CPU increase threshold (percentage points per sample)")
    parser.add_argument("--process-cpu-high", type=float, default=90, help="process CPU threshold (100 percent = one core)")
    parser.add_argument("--memory-high", type=float, default=85, help="RAM high threshold (percent)")
    parser.add_argument("--memory-jump", type=float, default=5, help="RAM increase threshold (percentage points per sample)")
    parser.add_argument("--rss-jump-mib", type=float, default=128, help="process RSS growth threshold in MiB per sample")
    parser.add_argument("--iowait-high", type=float, default=15, help="I/O wait high threshold (percent)")
    parser.add_argument("--context-seconds", type=float, default=10, help="before/after spike window in seconds")
    parser.add_argument("--spike-cooldown", type=float, default=30, help="minimum seconds between spike captures")
    parser.add_argument("--include-command-line", action="store_true", help="include full process arguments in spike details; may contain secrets")


def validate_arguments(parser, args):
    if not 1 <= args.top <= 20:
        parser.error("top must be 1..20")
    for key in ("cpu_high", "cpu_jump", "memory_high", "memory_jump", "iowait_high"):
        value = getattr(args, key)
        if not math.isfinite(value) or not 0 < value <= 100:
            parser.error(key.replace("_", "-") + " must be in (0, 100]")
    for key in ("process_cpu_high", "rss_jump_mib", "context_seconds", "spike_cooldown"):
        value = getattr(args, key)
        if not math.isfinite(value) or value <= 0:
            parser.error(key.replace("_", "-") + " must be finite and greater than zero")
    if args.context_seconds > 120:
        parser.error("context-seconds must not exceed 120 (bounded evidence buffer)")
    if args.spike_cooldown < args.context_seconds:
        parser.error("spike-cooldown must be at least context-seconds")


# Shell builtins do the per-PID reads, avoiding a cat/ps subprocess per process.
SNAPSHOT_SUFFIX = r"""
monitor_read_file() {
    while IFS= read -r monitor_line; do printf '%s\n' "$monitor_line"; done < "$1"
}
printf '===MONITOR:loadavg===\n'
monitor_read_file /proc/loadavg 2>/dev/null
printf '===MONITOR:vmstat===\n'
monitor_read_file /proc/vmstat 2>/dev/null
for monitor_kind in cpu memory io; do
    printf '===MONITOR:pressure_%s===\n' "$monitor_kind"
    monitor_read_file "/proc/pressure/$monitor_kind" 2>/dev/null
done
printf '===MONITOR:process_start===\n'
monitor_read_file /proc/uptime 2>/dev/null
printf '===MONITOR:processes===\n'
printf 'COLLECTOR\t%s\n' "$$"
for monitor_path in /proc/[0-9]*; do
    monitor_pid=${monitor_path##*/}
    printf 'SEEN\t%s\n' "$monitor_pid"
    if { IFS= read -r monitor_stat < "$monitor_path/stat"; } 2>/dev/null; then
        printf 'STAT\t%s\n' "$monitor_stat"
        if [ -r "$monitor_path/io" ]; then
            { while read -r monitor_key monitor_value monitor_rest; do
                case "$monitor_key" in
                    read_bytes:|write_bytes:)
                        printf 'IO\t%s\t%s\t%s\n' "$monitor_pid" "$monitor_key" "$monitor_value";;
                esac
            done < "$monitor_path/io"; } 2>/dev/null
        fi
        if { IFS= read -r monitor_check < "$monitor_path/stat"; } 2>/dev/null; then
            printf 'CHECK\t%s\n' "$monitor_check"
        fi
    fi
done
printf '===MONITOR:process_end===\n'
monitor_read_file /proc/uptime 2>/dev/null
"""

PROBE_SUFFIX = """printf '===MONITOR:clock_ticks===\\n'
getconf CLK_TCK 2>/dev/null || true
printf '===MONITOR:page_size===\\n'
getconf PAGESIZE 2>/dev/null || getconf PAGE_SIZE 2>/dev/null || true
"""


def clean_name(value):
    return "".join(character if character.isprintable() else " " for character in value)[:160]


def parse_process_stat(raw):
    opening = raw.find("(")
    closing = raw.rfind(")")
    if opening < 1 or closing <= opening:
        raise ValueError("Incomplete process stat")
    pid = int(raw[:opening].strip())
    fields = raw[closing + 1:].split()
    if len(fields) < 22 or len(fields[0]) != 1:
        raise ValueError("Incomplete process stat fields")
    # Fields after comm start at Linux field 3 (state).
    result = {
        "pid": pid, "name": clean_name(raw[opening + 1:closing]),
        "state": fields[0], "ppid": int(fields[1]),
        "minor_faults": int(fields[7]), "major_faults": int(fields[9]),
        "cpu_ticks": int(fields[11]) + int(fields[12]),
        "threads": int(fields[17]), "start_ticks": int(fields[19]),
        "virtual_bytes": int(fields[20]), "rss_pages": max(0, int(fields[21])),
    }
    if pid < 1 or result["start_ticks"] < 0 or result["cpu_ticks"] < 0:
        raise ValueError("Invalid process counters")
    return result


def parse_processes(text):
    processes, checks, io = {}, {}, {}
    seen = set()
    errors = 0
    collector_pid = None
    for line in text.splitlines():
        tag, _, value = line.partition("\t")
        try:
            if tag == "SEEN":
                seen.add(int(value))
            elif tag == "COLLECTOR":
                collector_pid = int(value)
            elif tag in ("STAT", "CHECK"):
                process = parse_process_stat(value)
                (processes if tag == "STAT" else checks)[process["pid"]] = process
            elif tag == "IO":
                pid, key, counter = value.split("\t")
                io.setdefault(int(pid), {})[key.rstrip(":")] = max(0, int(counter))
        except (ValueError, IndexError):
            errors += 1
    valid = {}
    for pid, process in processes.items():
        check = checks.get(pid)
        if check is None or check["start_ticks"] != process["start_ticks"]:
            continue
        check.update(io.get(pid, {}))
        check["is_collector"] = pid == collector_pid or check["ppid"] == collector_pid
        valid[pid] = check
    return valid, {
        "seen": len(seen), "readable": len(valid), "parse_errors": errors,
        "inaccessible_or_exited": max(0, len(seen) - len(valid)),
        "io_readable": sum("read_bytes" in process for process in valid.values()),
        "collector_pid": collector_pid,
    }


def numeric_pairs(text, separator=None):
    result = {}
    for line in text.splitlines():
        fields = line.replace(":", " ").split() if separator == ":" else line.split()
        if len(fields) > 1:
            try:
                result[fields[0]] = int(fields[1])
            except ValueError:
                continue
    return result


def parse_diagnostics(data):
    pressure = {}
    for kind in ("cpu", "memory", "io"):
        for line in data.get(f"pressure_{kind}", "").splitlines():
            fields = line.split()
            if fields and fields[0] in ("some", "full"):
                values = {}
                for field in fields[1:]:
                    name, _, value = field.partition("=")
                    try:
                        number = float(value)
                        if math.isfinite(number) and number >= 0:
                            values[name] = number
                    except ValueError:
                        pass
                pressure[f"{kind}_{fields[0]}"] = values
    load = data.get("loadavg", "").split()
    try:
        loadavg = [float(value) for value in load[:3]] if len(load) >= 3 else []
    except ValueError:
        loadavg = []
    processes, coverage = parse_processes(data.get("processes", ""))
    start = end = None
    try:
        start = float(data["process_start"].split()[0])
        end = float(data["process_end"].split()[0])
        if not (math.isfinite(start) and math.isfinite(end) and end >= start):
            start = end = None
    except (KeyError, ValueError, IndexError):
        pass
    return {
        "processes": processes, "coverage": coverage,
        "process_time": (start + end) / 2 if start is not None else None,
        "collection_seconds": end - start if start is not None else None,
        "vmstat": numeric_pairs(data.get("vmstat", "")),
        "memory_breakdown_kib": numeric_pairs(data.get("meminfo", ""), ":"),
        "pressure": pressure, "loadavg": loadavg,
    }


def counter_delta(previous, current, key):
    old, new = previous.get(key), current.get(key)
    if old is None or new is None or new < old:
        return None
    return new - old


PROCESS_FIELDS = [
    "timestamp", "elapsed_seconds", "window_seconds", "pid", "start_ticks", "ppid", "name", "state", "threads",
    "cpu_core_pct", "cpu_machine_pct", "rss_kib", "rss_delta_kib", "newly_observed",
    "read_kib_s", "write_kib_s", "minor_faults_s", "major_faults_s", "is_collector",
]


def process_rows(previous, current, row, metadata):
    old_diag, new_diag = previous["diagnostics"], current["diagnostics"]
    old_time = old_diag["process_time"]
    new_time = new_diag["process_time"]
    dt = new_time - old_time if old_time is not None and new_time is not None else row["window_seconds"]
    if dt <= 0 or current["uptime"] <= previous["uptime"]:
        return []
    total_delta = sum(current["cpu"]["cpu"]) - sum(previous["cpu"]["cpu"])
    hz = metadata.get("clock_ticks")
    page = metadata.get("page_size")
    core_count = sum(key != "cpu" for key in current["cpu"])
    result = []
    for pid, process in new_diag["processes"].items():
        old = old_diag["processes"].get(pid)
        same = old is not None and old["start_ticks"] == process["start_ticks"]
        delta = counter_delta(old, process, "cpu_ticks") if same else None
        machine_pct = delta / total_delta * 100 if delta is not None and total_delta > 0 else None
        core_pct = delta / (hz * dt) * 100 if delta is not None and hz else (
            machine_pct * core_count if machine_pct is not None else None
        )
        rss = process["rss_pages"] * page / 1024 if page else None
        rss_delta = (process["rss_pages"] - old["rss_pages"]) * page / 1024 if same and page else None
        item = {
            "timestamp": row["timestamp"], "elapsed_seconds": row["elapsed_seconds"],
            "window_seconds": dt,
            **{key: process[key] for key in ("pid", "start_ticks", "ppid", "name", "state", "threads", "is_collector")},
            "cpu_core_pct": core_pct, "cpu_machine_pct": machine_pct,
            "rss_kib": rss, "rss_delta_kib": rss_delta, "newly_observed": not same,
        }
        for counter, field, divisor in (("read_bytes", "read_kib_s", 1024), ("write_bytes", "write_kib_s", 1024),
                                        ("minor_faults", "minor_faults_s", 1), ("major_faults", "major_faults_s", 1)):
            value = counter_delta(old, process, counter) if same else None
            item[field] = value / divisor / dt if value is not None else None
        result.append(item)
    return result


def top(rows, key, limit):
    candidates = [row for row in rows if row.get(key) is not None]
    return sorted(candidates, key=lambda row: row[key], reverse=True)[:limit]


def sample_evidence(previous, current, row, processes, top_count):
    diag = current["diagnostics"]
    old = previous["diagnostics"]
    dt = row["window_seconds"]
    vm_delta = {}
    for key in ("oom_kill", "pswpin", "pswpout", "pgmajfault", "pgscan_direct", "pgscan_kswapd", "allocstall"):
        delta = counter_delta(old["vmstat"], diag["vmstat"], key)
        vm_delta[key] = delta
    irq = {}
    for name, position in (("irq_pct", 5), ("softirq_pct", 6)):
        total = sum(current["cpu"]["cpu"]) - sum(previous["cpu"]["cpu"])
        delta = current["cpu"]["cpu"][position] - previous["cpu"]["cpu"][position]
        irq[name] = delta / total * 100 if total > 0 and delta >= 0 else None
    mem = diag["memory_breakdown_kib"]
    mem_delta = {key: mem.get(key, 0) - old["memory_breakdown_kib"].get(key, 0)
                 for key in ("AnonPages", "Cached", "Shmem", "Slab", "SUnreclaim", "Dirty", "Writeback")
                 if key in mem and key in old["memory_breakdown_kib"]}
    attributed = [item for item in processes if not item["is_collector"]]
    return {
        "timestamp": row["timestamp"], "elapsed_seconds": row["elapsed_seconds"],
        "system": {key: row[key] for key in ("cpu_busy_pct", "cpu_user_pct", "cpu_system_pct", "cpu_iowait_pct",
                                             "cpu_steal_pct", "memory_used_pct", "memory_used_kib", "swap_used_kib")},
        "window_seconds": dt, "loadavg": diag["loadavg"], "pressure": diag["pressure"],
        "vmstat_delta": vm_delta, "memory_breakdown_kib": {key: mem[key] for key in mem_delta},
        "memory_delta_kib": mem_delta, **irq,
        "process_coverage": diag["coverage"], "collection_seconds": diag["collection_seconds"],
        "blocked_processes": sum(item["state"] == "D" for item in processes),
        "new_process_count": sum(item["newly_observed"] for item in processes),
        "top_cpu": top(attributed, "cpu_core_pct", top_count),
        "top_memory": top(attributed, "rss_kib", top_count),
        "top_memory_growth": top([item for item in attributed if (item["rss_delta_kib"] or 0) > 0], "rss_delta_kib", top_count),
        "top_new_memory": top([item for item in attributed if item["newly_observed"]], "rss_kib", top_count),
        "top_read_io": top(attributed, "read_kib_s", top_count),
        "top_write_io": top(attributed, "write_kib_s", top_count),
    }


def trigger_reasons(evidence, previous, args):
    system = evidence["system"]
    reasons = []
    if system["cpu_busy_pct"] >= args.cpu_high:
        reasons.append("system_cpu_high")
    if previous and system["cpu_busy_pct"] - previous["system"]["cpu_busy_pct"] >= args.cpu_jump:
        reasons.append("system_cpu_jump")
    if evidence["top_cpu"] and evidence["top_cpu"][0]["cpu_core_pct"] >= args.process_cpu_high:
        reasons.append("process_cpu_high")
    if system["memory_used_pct"] >= args.memory_high:
        reasons.append("system_memory_high")
    if previous and system["memory_used_pct"] - previous["system"]["memory_used_pct"] >= args.memory_jump:
        reasons.append("system_memory_jump")
    if evidence["top_memory_growth"] and evidence["top_memory_growth"][0]["rss_delta_kib"] >= args.rss_jump_mib * 1024:
        reasons.append("process_memory_growth")
    if system["cpu_iowait_pct"] >= args.iowait_high:
        reasons.append("iowait_high")
    if (evidence["vmstat_delta"].get("oom_kill") or 0) > 0:
        reasons.append("oom_kill_counter_increased")
    return reasons


def clues(evidence):
    messages = []
    system = evidence["system"]
    if evidence["top_cpu"]:
        process = evidence["top_cpu"][0]
        messages.append(f"CPU 占用最高：PID {process['pid']}，{process['name']}，单核口径 {process['cpu_core_pct']:.1f}%。该进程是观测到的占用贡献者，不能证明根因已确定。")
    if evidence["top_memory_growth"]:
        process = evidence["top_memory_growth"][0]
        messages.append(f"RSS 增长最多：PID {process['pid']}，{process['name']}，本次间隔增加 {process['rss_delta_kib'] / 1024:.1f} MiB。持续增长值得排查，但一次激增不能据此判定内存泄漏。")
    if system["cpu_iowait_pct"] >= 10:
        messages.append("I/O 等待偏高：检查存储延迟和事件中的读写排行；单凭等待比例不能确认责任磁盘或 PID。")
    if (evidence.get("softirq_pct") or 0) >= 10:
        messages.append("软中断时间偏高：检查中断或网络负载；这部分内核工作不一定完整归入某个普通进程的 CPU。")
    if (evidence.get("irq_pct") or 0) >= 10:
        messages.append("硬件中断时间偏高：检查设备中断活动；本次采样不能直接确定具体 IRQ 来源。")
    if system["cpu_steal_pct"] >= 10:
        messages.append("steal 时间偏高：虚拟机可能在等待宿主机 CPU，不一定是虚拟机内某个程序导致。")
    vm = evidence["vmstat_delta"]
    if (vm.get("pswpin") or 0) + (vm.get("pswpout") or 0) > 0:
        messages.append("换入/换出计数增加：结合内存压力、主要缺页和高内存进程排查。")
    if (vm.get("oom_kill") or 0) > 0:
        messages.append("内核 oom_kill 计数增加：观测到了 OOM 杀进程事件；受害 PID 和具体原因仍需内核或服务日志。")
    for kind in ("memory", "io"):
        values = evidence["pressure"].get(f"{kind}_some", {})
        if values.get("avg10", 0) >= 10:
            kind_name = "内存" if kind == "memory" else "I/O"
            messages.append(f"{kind_name} PSI avg10 偏高：任务发生资源等待；结合缺页、换页和服务日志判断。")
    changes = evidence["memory_delta_kib"]
    key = max(changes, key=changes.get) if changes else None
    if key and changes[key] >= 32 * 1024:
        messages.append(f"记录的内存分类中，{key} 增加最多：{changes[key] / 1024:.1f} MiB。分类可能重叠，不能直接求和。")
    if evidence["new_process_count"]:
        messages.append("出现新 PID：其 CPU/RSS 增量暂时没有基线，请检查 top_new_memory 及后续样本。")
    if evidence["process_coverage"]["inaccessible_or_exited"]:
        messages.append("部分 PID 不可读取或在采集中退出，进程归因不完整。")
    if evidence["process_coverage"]["readable"] and not evidence["process_coverage"]["io_readable"]:
        messages.append("进程 I/O 计数不可读取，可能受权限限制；不能当作 I/O 为零。")
    if not messages:
        messages.append("进程证据不足，请检查前后样本和应用日志。")
    return messages


def detail_command(candidates, include_command_line=False):
    blocks = []
    for process in candidates[:20]:
        pid, start = int(process["pid"]), int(process["start_ticks"])
        # Only numeric PIDs and constant paths are interpolated into remote commands.
        block = f"""printf '===MONITOR:pid_{pid}===\\n'
printf 'expected_start_ticks: {start}\\n'
cat /proc/{pid}/stat 2>/dev/null || printf 'stat_unavailable\\n'
printf '\\n--exe--\\n'
readlink /proc/{pid}/exe 2>/dev/null || printf 'exe_unavailable\\n'
printf '\\n--status--\\n'
cat /proc/{pid}/status 2>/dev/null || printf 'status_unavailable\\n'
printf '\\n--cgroup--\\n'
cat /proc/{pid}/cgroup 2>/dev/null || printf 'cgroup_unavailable\\n'
printf '\\n--smaps_rollup--\\n'
cat /proc/{pid}/smaps_rollup 2>/dev/null || printf 'smaps_rollup_unavailable\\n'
"""
        if include_command_line:
            block += f"printf '\\n--command_line--\\n'\ntr '\\000' ' ' < /proc/{pid}/cmdline 2>/dev/null || printf 'cmdline_unavailable\\n'\nprintf '\\n'\n"
        block += f"printf '\\n--identity_check--\\n'\ncat /proc/{pid}/stat 2>/dev/null || printf 'stat_unavailable\\n'\n"
        blocks.append(block)
    return "".join(blocks)


def validate_details(raw, candidates):
    expected = {item["pid"]: item["start_ticks"] for item in candidates}
    result = []
    for pid, start in expected.items():
        marker = f"===MONITOR:pid_{pid}===\n"
        if marker not in raw:
            continue
        section = raw.split(marker, 1)[1].split("===MONITOR:pid_", 1)[0]
        try:
            first_stat = section.splitlines()[1]
            final_stat = section.split("--identity_check--\n", 1)[1].splitlines()[0]
            if parse_process_stat(first_stat)["start_ticks"] != start or parse_process_stat(final_stat)["start_ticks"] != start:
                raise ValueError("PID identity changed")
            result.append({"pid": pid, "start_ticks": start, "identity_verified": True, "raw": section})
        except (ValueError, IndexError):
            result.append({"pid": pid, "start_ticks": start, "identity_verified": False,
                           "notice": "Process exited, became unreadable or PID was reused; details discarded."})
    return result


class DiagnosticRecorder:
    def __init__(self, session, metadata, args):
        self.session, self.metadata, self.args = session, metadata, args
        self.process_file = (session / "process_samples.csv").open("w", encoding="utf-8", newline="")
        self.writer = csv.DictWriter(self.process_file, fieldnames=PROCESS_FIELDS)
        self.writer.writeheader()
        self.process_file.flush()
        self.evidence_file = (session / "diagnostics.jsonl").open("w", encoding="utf-8")
        self.history = deque()
        self.active = None
        self.last_trigger = -math.inf
        self.counter = 0
        self.gap = False

    def reset(self):
        self.history.clear()
        self.gap = True
        if self.active:
            self.save_active(notice="A disconnect/counter reset interrupted the after-context window.")
            self.active = None

    def save_active(self, complete=False, notice=None):
        if self.active is None:
            return
        self.active["after_context_complete"] = complete
        if notice:
            self.active["context_notice"] = notice
        self.active["after_context_collected_seconds"] = sum(item["window_seconds"] for item in self.active["after"])
        path = self.session / "spikes" / f"spike_{self.active['id']:04d}.json"
        temp = path.with_suffix(".tmp")
        with temp.open("w", encoding="utf-8") as handle:
            json.dump(self.active, handle, ensure_ascii=True, indent=2, allow_nan=False)
        temp.replace(path)

    def record(self, previous, current, row, remote_read, log):
        processes = process_rows(previous, current, row, self.metadata)
        self.writer.writerows(processes)
        self.process_file.flush()
        evidence = sample_evidence(previous, current, row, processes, self.args.top)
        evidence["preceded_by_collection_gap"] = self.gap
        self.gap = False
        self.evidence_file.write(json.dumps(evidence, ensure_ascii=True, allow_nan=False) + "\n")
        self.evidence_file.flush()
        cutoff = row["elapsed_seconds"] - self.args.context_seconds
        while self.history and self.history[0]["elapsed_seconds"] < cutoff:
            self.history.popleft()
        if self.active:
            self.active["after"].append(evidence)
            complete = sum(item["window_seconds"] for item in self.active["after"]) >= self.args.context_seconds
            self.save_active(complete=complete)
            if complete:
                self.active = None
        previous_evidence = self.history[-1] if self.history else None
        reasons = trigger_reasons(evidence, previous_evidence, self.args)
        if reasons and self.active is None and row["elapsed_seconds"] - self.last_trigger >= self.args.spike_cooldown:
            self.counter += 1
            self.last_trigger = row["elapsed_seconds"]
            (self.session / "spikes").mkdir(exist_ok=True)
            self.active = {
                "id": self.counter, "reasons": reasons, "trigger": evidence,
                "before": list(self.history), "after": [], "clues": clues(evidence),
                "details": [], "command_line_included": self.args.include_command_line,
            }
            self.save_active()
            candidates = {}
            for category in ("top_cpu", "top_memory_growth", "top_memory", "top_read_io", "top_write_io", "top_new_memory"):
                for item in evidence[category][:3]:
                    candidates[(item["pid"], item["start_ticks"])] = item
            if candidates:
                try:
                    selected = list(candidates.values())[:20]
                    raw = remote_read(detail_command(selected, self.args.include_command_line))
                    self.active["details"] = validate_details(raw, selected)
                except Exception as error:
                    self.active["details_error"] = f"{type(error).__name__}: {error}"
                    log(f"Spike details unavailable; baseline evidence preserved: {error}")
                self.save_active()
            log(f"SPIKE #{self.counter}: {', '.join(reasons)}; evidence: spikes/spike_{self.counter:04d}.json")
        if evidence["top_cpu"]:
            process = evidence["top_cpu"][0]
            log(f"  CPU leader PID {process['pid']} {process['name']}: {process['cpu_core_pct']:.1f}% (one-core scale)")
        self.history.append(evidence)

    def close(self):
        try:
            if self.active:
                self.save_active(notice="Monitoring ended before the full after-context window was collected.")
        finally:
            self.process_file.close()
            self.evidence_file.close()


def aggregate_processes(session):
    source = session / "process_samples.csv"
    if not source.exists():
        return None
    # SQLite keeps process churn from growing the report generator's Python heap.
    with tempfile.TemporaryDirectory(prefix="process_report_", dir=session) as directory:
        with closing(sqlite3.connect(str(Path(directory) / "summary.sqlite3"))) as database:
            database.execute("""CREATE TABLE process (
                pid INTEGER, start_ticks INTEGER, name TEXT, ppid INTEGER,
                observations INTEGER, cpu_count INTEGER, cpu_sum REAL, cpu_weight REAL, cpu_peak REAL,
                rss_peak REAL, rss_growth_peak REAL, read_peak REAL, write_peak REAL,
                first_at TEXT, last_at TEXT, collector INTEGER, cpu_peak_at TEXT, rss_peak_at TEXT,
                PRIMARY KEY(pid, start_ticks))""")
            statement = """INSERT INTO process VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(pid,start_ticks) DO UPDATE SET
                name=excluded.name, ppid=excluded.ppid, observations=observations+1,
                cpu_count=cpu_count+excluded.cpu_count, cpu_sum=cpu_sum+excluded.cpu_sum,
                cpu_weight=cpu_weight+excluded.cpu_weight,
                cpu_peak=max(cpu_peak, excluded.cpu_peak), rss_peak=max(rss_peak, excluded.rss_peak),
                rss_growth_peak=max(rss_growth_peak, excluded.rss_growth_peak),
                read_peak=max(read_peak, excluded.read_peak), write_peak=max(write_peak, excluded.write_peak),
                last_at=excluded.last_at, collector=max(collector, excluded.collector),
                cpu_peak_at=CASE WHEN excluded.cpu_peak > cpu_peak THEN excluded.cpu_peak_at ELSE cpu_peak_at END,
                rss_peak_at=CASE WHEN excluded.rss_peak > rss_peak THEN excluded.rss_peak_at ELSE rss_peak_at END"""
            with source.open(encoding="utf-8", newline="") as handle:
                batch = []
                for item in csv.DictReader(handle):
                    number = lambda key: float(item[key]) if item.get(key, "") != "" else -1.0
                    cpu = number("cpu_core_pct")
                    weight = interval_weight(item)
                    batch.append((int(item["pid"]), int(item["start_ticks"]), item["name"], int(item["ppid"]),
                                  1, int(cpu >= 0), max(0, cpu) * weight, weight if cpu >= 0 else 0, cpu, number("rss_kib"),
                                  max(0, number("rss_delta_kib")), number("read_kib_s"), number("write_kib_s"),
                                  item["timestamp"], item["timestamp"], int(item["is_collector"] == "True"),
                                  item["timestamp"] if cpu >= 0 else None,
                                  item["timestamp"] if number("rss_kib") >= 0 else None))
                    if len(batch) >= 1000:
                        database.executemany(statement, batch)
                        batch.clear()
                if batch:
                    database.executemany(statement, batch)
            columns = ["pid", "start_ticks", "name", "ppid", "observations", "cpu_samples", "cpu_average_core_pct",
                       "cpu_peak_core_pct", "rss_peak_kib", "rss_growth_peak_kib", "read_peak_kib_s",
                       "write_peak_kib_s", "first_at", "last_at", "is_collector", "cpu_peak_at", "rss_peak_at"]
            select = """SELECT pid,start_ticks,name,ppid,observations,cpu_count,
                        CASE WHEN cpu_weight > 0 THEN cpu_sum/cpu_weight ELSE NULL END,
                        NULLIF(cpu_peak,-1),NULLIF(rss_peak,-1),rss_growth_peak,
                        NULLIF(read_peak,-1),NULLIF(write_peak,-1),first_at,last_at,collector,cpu_peak_at,rss_peak_at FROM process"""
            with (session / "process_summary.csv").open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(columns)
                writer.writerows(database.execute(select + " ORDER BY cpu_peak DESC"))
            rankings = {}
            for category, field in (("top_cpu", "cpu_peak"), ("top_memory", "rss_peak"), ("top_memory_growth", "rss_growth_peak")):
                rankings[category] = [dict(zip(columns, row)) for row in database.execute(select + f" WHERE collector=0 ORDER BY {field} DESC LIMIT 20")]
            rankings["tracked_processes"] = database.execute("SELECT count(*) FROM process").fetchone()[0]
    return rankings


def render_diagnostic_reports(session, metadata, export_image=True):
    rankings = aggregate_processes(session)
    if rankings is None:
        return None
    import matplotlib.pyplot as plt
    summary = {**rankings, "spike_count": 0, "spike_reasons": {},
               "definitions": {"cpu": "100% = one CPU core; duration-weighted valid intervals; legacy CSV without window_seconds uses equal weights",
                               "rss": "Resident memory includes shared pages; do not sum across PIDs"}}
    report = ["# 进程与占用激增分析", "",
              "以下是采样证据和排查线索，不是已经证明的函数级根因。", "",
              "进程 CPU 的 100% 代表一个逻辑核心，可超过 100%；总 CPU 图的 100% 代表整机。",
              "进程 RSS 包含共享页，不可直接把各 PID 的 RSS 相加当作整机已用内存。",
              "新出现的 PID 没有增量基线；采样之间启动又退出的短命进程可能无法捕获。",
              "CPU 排行按监控期间峰值排序，均值按该 PID 的有效观测时长加权；缺少 window_seconds 的旧记录按样本平均。", "",
              "## CPU 峰值排行", "", "| PID | 程序 | 峰值（单核%） | 均值（单核%） | 峰值时间 |", "| --- | --- | --- | --- | --- |"]
    for item in rankings["top_cpu"][:10]:
        if item["cpu_peak_core_pct"] is not None:
            name = item["name"].replace("|", "\\|")
            report.append(f"| {item['pid']} | {name} | {item['cpu_peak_core_pct']:.1f} | {item['cpu_average_core_pct']:.1f} | {item['cpu_peak_at']} |")
    report.extend(["", "## 内存峰值排行", "", "| PID | 程序 | 峰值 RSS（MiB） | 最大单次增长（MiB） | 峰值时间 |", "| --- | --- | --- | --- | --- |"])
    for item in rankings["top_memory"][:10]:
        if item["rss_peak_kib"] is not None:
            name = item["name"].replace("|", "\\|")
            report.append(f"| {item['pid']} | {name} | {item['rss_peak_kib'] / 1024:.1f} | {item['rss_growth_peak_kib'] / 1024:.1f} | {item['rss_peak_at']} |")
    report.extend(["", "## 激增事件", ""])
    for path in sorted((session / "spikes").glob("spike_*.json")):
        try:
            event = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report.append(f"事件文件无法读取：{path.name}")
            continue
        summary["spike_count"] += 1
        for reason in event["reasons"]:
            summary["spike_reasons"][reason] = summary["spike_reasons"].get(reason, 0) + 1
        report.extend([f"### 事件 {event['id']}：{event['trigger']['timestamp']}", "",
                       "触发条件：" + ", ".join(event["reasons"]), "",
                       f"证据文件：`spikes/{path.name}`；前置样本 {len(event['before'])} 个，后置样本 {len(event['after'])} 个。"])
        system = event["trigger"]["system"]
        coverage = event["trigger"]["process_coverage"]
        report.append(f"整机 CPU {system['cpu_busy_pct']:.1f}%，RAM {system['memory_used_pct']:.1f}%，I/O 等待 {system['cpu_iowait_pct']:.1f}%；可读进程 {coverage['readable']}/{coverage['seen']}。")
        if not event.get("after_context_complete"):
            report.append("后置窗口未完整采集，结论受限。")
        if event.get("context_notice"):
            report.append(event["context_notice"])
        for message in event["clues"]:
            report.append("- " + message)
        report.append("")
    if not summary["spike_count"]:
        report.append("没有达到配置阈值的事件；这不表示不存在性能问题，可先查看进程排行并调整阈值。")
    report.extend(["", "## 数据与局限", "",
                   "`process_samples.csv` 保留所有可读取 PID 的逐次数据；`process_summary.csv` 区分 PID 与启动时间。",
                   "`diagnostics.jsonl` 保留每次采样的高占用 PID、I/O、内存分类变化、换页/OOM 计数增量和 PSI。",
                   "事件文件保留触发前后窗口，以及重点 PID 的可执行文件、状态、cgroup 和可读取的 smaps_rollup。",
                   "权限受限、进程退出、采样开销和 SSH 断线都会限制归因；is_collector 采集进程保留在原始数据，但不参与排行。",
                   "准确定位到某个函数、请求或内存泄漏，需要进一步结合应用日志或性能分析器。"])
    (session / "diagnosis.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    with (session / "process_summary.json").open("w", encoding="utf-8") as handle:
        json.dump(summary, handle, indent=2, ensure_ascii=True, allow_nan=False)
    if not export_image:
        return summary
    fig, axes = plt.subplots(1, 2, figsize=(12, 6))
    fig.suptitle(f"Process Resource Peaks | {metadata['hostname']} ({metadata['host']})", fontsize=14)
    for axis, category, key, factor, title, xlabel, color in (
        (axes[0], "top_cpu", "cpu_peak_core_pct", 1, "CPU peak", "CPU (%) | 100% = one core", "#137c66"),
        (axes[1], "top_memory", "rss_peak_kib", 1024, "Resident memory peak", "RSS (MiB) | shared pages included", "#ab4472"),
    ):
        items = [item for item in rankings[category] if item[key] is not None][:10]
        if items:
            labels = [f"{item['pid']} " + clean_name(item["name"])[:18] for item in items]
            axis.barh(range(len(items)), [item[key] / factor for item in items], color=color)
            axis.set_yticks(range(len(items)), labels)
            axis.invert_yaxis()
        else:
            axis.text(0.5, 0.5, "No readable process samples", ha="center", transform=axis.transAxes)
        axis.set(title=title, xlabel=xlabel)
        axis.grid(axis="x", alpha=0.2)
        axis.set_axisbelow(True)
    fig.tight_layout(rect=(0, 0.035, 1, 0.93), w_pad=4)
    fig.text(0.02, 0.015, "Peak ranking across observed samples; separate PIDs can peak at different times.", fontsize=8)
    fig.savefig(session / "process_summary.png", dpi=160)
    plt.close(fig)
    return summary


# Complete-session report rendering.
PALETTE = ["#147d68", "#aa4273", "#347bb6", "#bd8127", "#664fa6", "#5b6067"]


def font_style():
    from matplotlib import font_manager
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/simhei.ttf"),
                 Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")):
        if path.is_file():
            font_manager.fontManager.addfont(str(path))
            return {"font.family": font_manager.FontProperties(fname=str(path)).get_name(), "axes.unicode_minus": False}, True
    return {}, False


def sampling_clock_gap(previous, current):
    if previous is None or current.get("window_seconds") in (None, ""):
        return False
    try:
        elapsed = float(current["elapsed_seconds"]) - float(previous["elapsed_seconds"])
        window = float(current["window_seconds"])
    except (ValueError, TypeError, KeyError):
        return False
    # A stale reply after suspend has a short device window but a long local interval.
    return (math.isfinite(elapsed) and math.isfinite(window) and window > 0
            and elapsed >= 30 and elapsed - window >= max(10, elapsed / 2))


def gap_timestamps(session):
    path = session / "diagnostics.jsonl"
    result = set()
    if path.exists():
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    evidence = json.loads(line)
                    if evidence.get("preceded_by_collection_gap"):
                        result.add(evidence["timestamp"])
                except (ValueError, KeyError):
                    continue
    samples = session / "samples.csv"
    if samples.exists():
        previous = None
        with samples.open(encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                if sampling_clock_gap(previous, row):
                    result.add(row["timestamp"])
                previous = row
    return result


def timeline_quality(session, data):
    gap_flags = gap_timestamps(session)
    intervals = []
    gaps = []
    previous = None
    with (session / "samples.csv").open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            if previous is not None:
                interval = float(row["elapsed_seconds"]) - float(previous["elapsed_seconds"])
                intervals.append(interval)
                if row.get("collection_segment", "0") != previous.get("collection_segment", "0") or row["timestamp"] in gap_flags:
                    gaps.append([float(previous["elapsed_seconds"]), float(row["elapsed_seconds"])])
            previous = row
    expected = data.get("expected_interval", 1)
    return {
        "median_interval_seconds": statistics.median(intervals) if intervals else None,
        "maximum_interval_seconds": max(intervals) if intervals else None,
        "delayed_intervals": sum(interval > expected * 2.5 for interval in intervals),
        "confirmed_collection_gaps": gaps,
        "definition": "Reset/reconnect flags or a substantial local/device sampling-window mismatch "
                      "mark gaps; ordinary polling delays never break curves.",
    }


def selected_processes(rankings, category, limit=5):
    if not rankings:
        return []
    field = "cpu_peak_core_pct" if category == "top_cpu" else "rss_peak_kib"
    return [item for item in rankings[category] if not item["is_collector"] and item[field] is not None and item[field] > 0][:limit]


def process_series(session, points, selected):
    ends = [point["elapsed_end"] for point in points]
    keys = {(item["pid"], item["start_ticks"]) for item in selected}
    result = {key: {"cpu_core_pct": [math.nan] * len(points), "rss_kib": [math.nan] * len(points)} for key in keys}
    counters = {key: {field: [0.0] * len(points) for field in fields} for key, fields in result.items()}
    source = session / "process_samples.csv"
    if not source.exists() or not points:
        return result
    with source.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            key = (int(row["pid"]), int(row["start_ticks"]))
            if key not in result:
                continue
            elapsed = float(row["elapsed_seconds"])
            index = bisect_left(ends, elapsed)
            if index >= len(points) or elapsed < points[index]["elapsed_start"] - 0.001:
                continue
            for field in result[key]:
                if row.get(field, "") != "":
                    value = float(row[field])
                    weight = interval_weight(row) if field == "cpu_core_pct" else 1.0
                    if counters[key][field][index] == 0:
                        result[key][field][index] = 0
                    result[key][field][index] += value * weight
                    counters[key][field][index] += weight
    for key, fields in result.items():
        for field, values in fields.items():
            for index, count in enumerate(counters[key][field]):
                if count:
                    values[index] /= count
    return result


def events_for_report(session, limit=12):
    events = []
    count = 0
    for path in sorted((session / "spikes").glob("spike_*.json")):
        try:
            event = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        count += 1
        if len(events) < limit:
            events.append(event)
    return count, events


def draw_report(session, metadata, data, process_summary, destination):
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter, MaxNLocator
    import numpy as np

    fonts, chinese = font_style()
    label = lambda zh, en: zh if chinese else en
    style = {"font.size": 10, "axes.titlesize": 12, "axes.spines.top": False, "axes.spines.right": False,
             "figure.facecolor": "white", "axes.titlepad": 10, **fonts}
    data["expected_interval"] = metadata["interval_seconds"]
    quality = timeline_quality(session, data)
    points = data["points"]
    metrics = data["metrics"]
    if data["first_sample_at"]:
        first_time = datetime.fromisoformat(data["first_sample_at"])
        first_elapsed = points[0]["elapsed_start"]
        origin = first_time - timedelta(seconds=first_elapsed)
    else:
        origin = datetime.fromisoformat(metadata["started_at"])
    end = max(points[-1]["elapsed_end"] if points else 0, metadata["interval_seconds"])
    x = np.array([point["elapsed_seconds"] for point in points])
    values = lambda key: np.array([point.get(key, math.nan) for point in points])
    cpu_selected = selected_processes(process_summary, "top_cpu")
    mem_selected = selected_processes(process_summary, "top_memory")
    series = process_series(session, points, cpu_selected + mem_selected)
    spike_count, _ = events_for_report(session)
    total_gib = metadata.get("memory_total_kib", metrics["memory_total_kib"]["maximum"] or 0) / 1048576

    def stat(key, scale=1):
        metric = metrics[key]
        if not metric["samples"]:
            return label("无完整采样", "No complete sample")
        return (label("平均", "Average") + f" {metric['average'] / scale:.2f}  |  "
                + label("最低", "Minimum") + f" {metric['minimum'] / scale:.2f}  |  "
                + label("最高", "Maximum") + f" {metric['maximum'] / scale:.2f}")

    def axis_timeline(axis):
        axis.set_xlim(0, end)
        axis.xaxis.set_major_locator(MaxNLocator(8))
        axis.xaxis.set_major_formatter(FuncFormatter(lambda value, position: (origin + timedelta(seconds=value)).strftime("%H:%M:%S")))
        axis.set_xlabel(label("时间", "Time"))
        axis.grid(alpha=0.18)
        axis.set_axisbelow(True)
        for start, stop in quality["confirmed_collection_gaps"]:
            axis.axvspan(start, stop, color="#777777", alpha=0.16, linewidth=0)

    def line(axis, y, color, name, width=1.15):
        # Ordinary slow reads remain valid; reset/resume evidence breaks a line.
        if not points:
            return
        begins = [0]
        gaps = quality["confirmed_collection_gaps"]
        for index in range(1, len(points)):
            if any(points[index - 1]["elapsed_end"] <= start and points[index]["elapsed_start"] >= stop for start, stop in gaps):
                begins.append(index)
        begins.append(len(points))
        for segment, (start, stop) in enumerate(zip(begins, begins[1:])):
            axis.plot(x[start:stop], y[start:stop], color=color, label=name if segment == 0 else None,
                      linewidth=width, marker="." if stop - start == 1 else None, markersize=3)

    with plt.rc_context(style):
        fig = plt.figure(figsize=(16, 22))
        grid = fig.add_gridspec(6, 2, height_ratios=[0.95, 1.45, 1.3, 1.4, 1.2, 1.5],
                                left=0.13, right=0.95, top=0.882, bottom=0.035, hspace=0.67, wspace=0.37)
        fig.text(0.085, 0.967, label("设备全程性能报告", "Complete Performance Report"), fontsize=21, weight="bold")
        hardware = textwrap.shorten(f"{metadata['hostname']} ({metadata['host']})  |  {metadata['cpu_model']}  |  {len(metadata['cores'])} cores  |  {total_gib:.2f} GiB RAM", width=130)
        fig.text(0.085, 0.943, hardware, fontsize=11, color="#444444")
        range_text = f"{data['first_sample_at'] or metadata['started_at']}  -  {data['last_sample_at'] or '--'}"
        fig.text(0.085, 0.925, range_text, fontsize=10, color="#555555")
        interval = quality["median_interval_seconds"]
        interval_text = f"{interval:.2f}s" if interval is not None else "--"
        status = label(f"{data['sample_count']} 个样本  |  实际间隔中位数 {interval_text}  |  确认缺测 {len(quality['confirmed_collection_gaps'])} 段  |  阈值事件 {spike_count} 次",
                       f"{data['sample_count']} samples  |  median interval {interval_text}  |  {len(quality['confirmed_collection_gaps'])} confirmed gaps  |  {spike_count} threshold events")
        fig.text(0.085, 0.908, status, fontsize=10)

        summary_ax = fig.add_subplot(grid[0, :])
        summary_ax.axis("off")
        summary_ax.set_title(label("全程统计", "Session Statistics"), loc="left")
        summary_rows = []
        for key, name in (("temperature_c", label("CPU 温度 (°C)", "CPU temperature (°C)")),
                          ("cpu_busy_pct", label("CPU 占用率 (%)", "CPU utilization (%)")),
                          ("memory_used_pct", label("内存占用率 (%)", "Memory utilization (%)")),
                          ("cpu_frequency_mhz", label("CPU 平均核频率 (MHz)", "CPU mean core frequency (MHz)"))):
            metric = metrics[key]
            cells = [f"{metric[field]:.2f}" if metric["samples"] else label("无数据", "N/A")
                     for field in ("average", "minimum", "maximum")]
            summary_rows.append([name, *cells])
        table = summary_ax.table(cellText=summary_rows,
                                 colLabels=[label("指标", "Metric"), label("平均值", "Average"),
                                            label("最低值", "Minimum"), label("最高值", "Maximum")],
                                 colWidths=[0.4, 0.2, 0.2, 0.2], cellLoc="center", bbox=[0, 0, 1, 0.96])
        table.auto_set_font_size(False)
        table.set_fontsize(10)
        for (row, column), cell in table.get_celld().items():
            cell.set_edgecolor("#d9dde0")
            cell.set_linewidth(0.5)
            cell.set_facecolor("#f0f2f3" if row == 0 else "white")
            if row == 0:
                cell.get_text().set_weight("bold")

        cpu_ax = fig.add_subplot(grid[1, :])
        for key, color, name in (("cpu_busy_pct", PALETTE[0], label("总占用", "Busy")),
                                 ("cpu_user_pct", PALETTE[2], label("用户态", "User")),
                                 ("cpu_system_pct", PALETTE[1], label("内核态", "System")),
                                 ("cpu_iowait_pct", PALETTE[3], label("I/O 等待", "I/O wait"))):
            line(cpu_ax, values(key), color, name)
        if data["bucket_size"] > 1:
            line(cpu_ax, values("cpu_peak_pct"), "#c6433e", label("桶内峰值", "Bucket peak"), 0.6)
        cpu_ax.set(title=label("整机 CPU (%)", "System CPU (%)") + "  |  " + stat("cpu_busy_pct"), ylabel="%", ylim=(0, 100))
        if points:
            cpu_ax.legend(loc="upper left", ncol=5, frameon=False, fontsize=9)
            peak_index = int(np.nanargmax(values("cpu_peak_pct")))
            cpu_ax.annotate(f"{metrics['cpu_busy_pct']['maximum']:.2f}%", xy=(x[peak_index], values("cpu_peak_pct")[peak_index]),
                            xytext=(-8, 13), textcoords="offset points", ha="right", fontsize=9)
        else:
            cpu_ax.text(0.5, 0.45, label("无完整采样间隔", "No complete sampling interval"), transform=cpu_ax.transAxes, ha="center")
        axis_timeline(cpu_ax)

        memory_ax = fig.add_subplot(grid[2, :])
        line(memory_ax, values("memory_used_kib") / 1048576, PALETTE[1], label("已用 RAM", "Used RAM"), 1.5)
        line(memory_ax, values("swap_used_kib") / 1048576, PALETTE[2], label("已用 Swap", "Used swap"), 1)
        if data["bucket_size"] > 1:
            line(memory_ax, values("memory_peak_pct") / 100 * total_gib, "#c6433e", label("桶内峰值", "Bucket peak"), 0.6)
        memory_ax.set(title=label("内存 (GiB)", "Memory (GiB)") + "  |  " + stat("memory_used_kib", 1048576) + f"  |  RAM {total_gib:.2f} GiB", ylabel="GiB", ylim=(0, None))
        axis_timeline(memory_ax)
        if points:
            memory_ax.legend(loc="upper left", ncol=3, frameon=False, fontsize=9)
            available = metrics["memory_available_kib"]
            memory_ax.text(0.99, 0.91, label("最低可用内存", "Minimum available RAM") + f" {available['minimum'] / 1048576:.2f} GiB",
                           transform=memory_ax.transAxes, ha="right", fontsize=9,
                           bbox={"facecolor": "white", "edgecolor": "none", "alpha": 0.9, "pad": 2})
        if total_gib:
            secondary = memory_ax.secondary_yaxis("right", functions=(lambda gib: gib / total_gib * 100, lambda percent: percent * total_gib / 100))
            secondary.set_ylabel(label("RAM 使用率 (%)", "RAM usage (%)"))

        for axis, items, field, scale, title, unit in (
            (fig.add_subplot(grid[3, 0]), cpu_selected, "cpu_core_pct", 1, label("重点进程 CPU 全程走势", "Leading process CPU timeline"), label("单核 %", "One-core %")),
            (fig.add_subplot(grid[3, 1]), mem_selected, "rss_kib", 1024, label("重点进程内存全程走势", "Leading process memory timeline"), "RSS MiB"),
        ):
            for index, item in enumerate(items):
                series_values = np.array(series[(item["pid"], item["start_ticks"])][field]) / scale
                line(axis, series_values, PALETTE[index], f"{item['pid']} {item['name'][:20]}")
            axis.set(title=title, ylabel=unit, ylim=(0, None))
            axis_timeline(axis)
            if items:
                axis.legend(loc="upper left", fontsize=8, frameon=False, ncol=2)
            else:
                axis.text(0.5, 0.5, label("无可读取进程数据", "No readable process data"), transform=axis.transAxes, ha="center")

        for axis, category, field, scale, title, unit, color in (
            (fig.add_subplot(grid[4, 0]), "top_cpu", "cpu_peak_core_pct", 1, label("进程 CPU 峰值排行", "Process CPU peak ranking"), label("单核 %，100% = 一个核心", "CPU %, 100% = one core"), PALETTE[0]),
            (fig.add_subplot(grid[4, 1]), "top_memory", "rss_peak_kib", 1024, label("进程内存峰值排行", "Process memory peak ranking"), label("RSS MiB，含共享页", "RSS MiB, shared pages included"), PALETTE[1]),
        ):
            items = selected_processes(process_summary, category, 6)
            if items:
                peaks = [item[field] / scale for item in items]
                axis.barh(range(len(items)), peaks, color=color, height=0.65)
                axis.set_yticks(range(len(items)), [f"{item['pid']} {item['name'][:20]}" for item in items], fontsize=9)
                axis.invert_yaxis()
                axis.set_xlim(0, max(peaks) * 1.17)
                for index, value in enumerate(peaks):
                    axis.text(value + max(peaks) * 0.02, index, f"{value:.1f}", va="center", fontsize=9)
            axis.set(title=title, xlabel=unit)
            axis.grid(axis="x", alpha=0.18)
            axis.set_axisbelow(True)

        frequency_ax = fig.add_subplot(grid[5, :])
        frequency_ax.set(title=label("CPU 频率 (MHz)", "CPU Frequency (MHz)") + "  |  " + stat("cpu_frequency_mhz"),
                         ylabel="MHz")
        line(frequency_ax, values("cpu_frequency_mhz"), "#222222", label("可读核心均值", "Readable-core mean"), 1.8)
        policies = sorted(data["frequency_policies"], key=lambda policy: (-len(data["frequency_policies"][policy]["cores"]), policy))
        for index, policy in enumerate(policies[:5]):
            core_ids = data["frequency_policies"][policy]["cores"]
            core_text = ",".join(str(core) for core in core_ids[:8]) + (",..." if len(core_ids) > 8 else "")
            line(frequency_ax, values(f"frequency_{policy}_mhz"), PALETTE[index], f"{policy} / CPU {core_text}")
        if data["bucket_size"] > 1 and policies:
            line(frequency_ax, values("frequency_low_mhz"), "#888888", label("桶内最低核频率", "Bucket core minimum"), 0.6)
            line(frequency_ax, values("frequency_high_mhz"), "#bd8127", label("桶内最高核频率", "Bucket core maximum"), 0.6)
        if metrics["cpu_frequency_mhz"]["samples"]:
            frequency_ax.legend(loc="upper left", ncol=2, frameon=False, fontsize=9)
        else:
            frequency_ax.text(0.5, 0.5, label("无 CPU 频率数据（设备未提供或旧记录未采集）", "No CPU frequency data (unsupported device or legacy recording)"),
                              transform=frequency_ax.transAxes, ha="center")
        frequency_peak = max((metric["maximum"] or 0 for key, metric in metrics.items() if key.endswith("_mhz")), default=0)
        frequency_ax.set_ylim(0, max(1, frequency_peak) * (1.6 if len(frequency_ax.lines) > 6 else 1.3))
        axis_timeline(frequency_ax)
        fig.text(0.085, 0.014, label("频率优先读取硬件接口，回退值可能为驱动请求频率。摘要与事件见 summary.md；全部原始数据见 data.zip。",
                                  "Frequency: hardware interface preferred; fallback may be driver-requested. Findings: summary.md. Raw data: data.zip."), fontsize=9, color="#555555")
        temporary = destination.with_suffix(".tmp")
        try:
            fig.savefig(temporary, format="png", dpi=180)
            temporary.replace(destination)
        finally:
            if temporary.exists():
                temporary.unlink()
            plt.close(fig)
    return quality


# Verified raw-data bundles and offline report sources.
GENERATED_FILES = (
    "samples.csv", "metadata.json", "events.log", "summary.json",
    "process_samples.csv", "diagnostics.jsonl", "process_summary.csv", "process_summary.json",
    "diagnosis.md", "cpu_summary.png", "memory_summary.png", "process_summary.png",
)


def digest_stream(handle):
    digest = hashlib.sha256()
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def digest_file(path):
    with path.open("rb") as handle:
        return digest_stream(handle)


def compact_session(session):
    session = Path(session).resolve()
    if not (session / "report.png").is_file():
        raise RuntimeError("A complete report.png is required before compacting results")
    sources = [session / name for name in GENERATED_FILES if (session / name).is_file()]
    sources += sorted((session / "spikes").glob("spike_*.json"))
    destination = session / "data.zip"
    temporary = session / "data.zip.tmp"
    hashes = {}
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            source_names = {path.relative_to(session).as_posix() for path in sources}
            if destination.exists():
                with zipfile.ZipFile(destination) as previous:
                    if previous.testzip() is not None:
                        raise RuntimeError("Existing data.zip failed integrity verification")
                    for member in previous.infolist():
                        if member.filename not in source_names:
                            with previous.open(member) as source, archive.open(member.filename, "w") as target:
                                shutil.copyfileobj(source, target)
            for source in sources:
                # Resolve before file deletion; symlinks outside the session are never removed.
                source.resolve().relative_to(session)
                name = source.relative_to(session).as_posix()
                hashes[name] = digest_file(source)
                archive.write(source, name)
        with zipfile.ZipFile(temporary) as archive:
            if archive.testzip() is not None:
                raise RuntimeError("New data.zip failed CRC verification; original files retained")
            for name, expected in hashes.items():
                with archive.open(name) as handle:
                    actual = digest_stream(handle)
                if actual != expected:
                    raise RuntimeError(f"Archive verification failed for {name}; original files retained")
        destination_hash = digest_file(temporary)
        temporary.replace(destination)
        if digest_file(destination) != destination_hash:
            raise RuntimeError("Published archive changed; original files retained")
        for source in sources:
            name = source.relative_to(session).as_posix()
            if digest_file(source) != hashes[name]:
                raise RuntimeError(f"Source changed while bundling: {name}; original files retained")
        for source in sources:
            source.unlink()
        spikes = session / "spikes"
        if spikes.is_dir() and not any(spikes.iterdir()):
            spikes.rmdir()
    finally:
        if temporary.exists():
            temporary.unlink()
    return destination


@contextmanager
def session_source(session):
    session = Path(session).resolve()
    if (session / "samples.csv").exists() and (session / "metadata.json").exists():
        yield session
        return
    archive_path = session / "data.zip"
    if not archive_path.exists():
        raise FileNotFoundError("Session has neither raw samples nor data.zip")
    with tempfile.TemporaryDirectory(prefix="monitor_render_") as directory:
        root = Path(directory).resolve()
        with zipfile.ZipFile(archive_path) as archive:
            if archive.testzip() is not None:
                raise RuntimeError("data.zip failed integrity verification")
            for member in archive.infolist():
                # Explicit containment checks avoid Zip Slip on imported bundles.
                relative = Path(member.filename.replace("\\", "/"))
                if relative.is_absolute() or ".." in relative.parts or ":" in member.filename:
                    raise ValueError("Unsafe archive path: " + member.filename)
                target = (root / relative).resolve()
                target.relative_to(root)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member) as source, target.open("wb") as output:
                        shutil.copyfileobj(source, output)
        yield root


# SSH collection and command-line entry point.
DEFAULT_HOST = "192.168.121.1"
DEFAULT_USER = "langyi"
MARKER = "===MONITOR:"
TEMPERATURE_COMMAND = r"""printf '===MONITOR:temperature===\n'
monitor_temperature_emit() {
    monitor_temperature_value=
    { IFS= read -r monitor_temperature_value < "$2"; } 2>/dev/null || return 0
    printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4" "$monitor_temperature_value"
}
for monitor_temperature_device in /sys/class/hwmon/hwmon*; do
    monitor_temperature_driver=
    { IFS= read -r monitor_temperature_driver < "$monitor_temperature_device/name"; } 2>/dev/null || continue
    case "$monitor_temperature_driver" in
        coretemp|cpu*thermal|bigcore*thermal|littlecore*thermal|soc-thermal|soc_thermal) ;;
        *) continue ;;
    esac
    for monitor_temperature_path in "$monitor_temperature_device"/temp[0-9]*_input; do
        monitor_temperature_label=
        { IFS= read -r monitor_temperature_label < "${monitor_temperature_path%_input}_label"; } 2>/dev/null || true
        monitor_temperature_fault=
        if { IFS= read -r monitor_temperature_fault < "${monitor_temperature_path%_input}_fault"; } 2>/dev/null && [ "$monitor_temperature_fault" != 0 ]; then
            continue
        fi
        monitor_temperature_emit hwmon "$monitor_temperature_path" "$monitor_temperature_driver" "$monitor_temperature_label"
    done
done
for monitor_temperature_device in /sys/class/thermal/thermal_zone*; do
    monitor_temperature_driver=
    { IFS= read -r monitor_temperature_driver < "$monitor_temperature_device/type"; } 2>/dev/null || continue
    monitor_temperature_emit thermal "$monitor_temperature_device/temp" "$monitor_temperature_driver" ""
done
true
"""
TEMPERATURE_DEFINITION = (
    "CPU package sensor preferred: coretemp Package id, then x86_pkg_temp; "
    "otherwise hottest readable CPU sensor, including RK3588 bigcore/littlecore thermal zones; "
    "soc-thermal is a fallback only when CPU sensors are unavailable. "
    "GPU, NPU and center sensors are excluded. Values are Celsius; missing readings are not zero."
)
FREQUENCY_COMMAND = r"""printf '===MONITOR:frequency===\n'
monitor_frequency_emit() {
    monitor_frequency_cores=
    { IFS= read -r monitor_frequency_cores < "$2/affected_cpus"; } 2>/dev/null || true
    if [ -z "$monitor_frequency_cores" ]; then
        { IFS= read -r monitor_frequency_cores < "$2/related_cpus"; } 2>/dev/null || true
    fi
    [ -n "$monitor_frequency_cores" ] || monitor_frequency_cores="$3"
    for monitor_frequency_file in cpuinfo_cur_freq scaling_cur_freq; do
        monitor_frequency_value=
        { IFS= read -r monitor_frequency_value < "$2/$monitor_frequency_file"; } 2>/dev/null || continue
        printf '%s\t%s\t%s\t%s\n' "$1" "$monitor_frequency_cores" "$2/$monitor_frequency_file" "$monitor_frequency_value"
    done
}
monitor_frequency_policies=0
for monitor_frequency_device in /sys/devices/system/cpu/cpufreq/policy[0-9]*; do
    [ -d "$monitor_frequency_device" ] || continue
    monitor_frequency_policies=1
    monitor_frequency_emit "${monitor_frequency_device##*/}" "$monitor_frequency_device" ""
done
if [ "$monitor_frequency_policies" = 0 ]; then
    for monitor_frequency_device in /sys/devices/system/cpu/cpu[0-9]*; do
        [ -d "$monitor_frequency_device/cpufreq" ] || continue
        monitor_frequency_cpu="${monitor_frequency_device##*/}"
        monitor_frequency_emit "$monitor_frequency_cpu" "$monitor_frequency_device/cpufreq" "${monitor_frequency_cpu#cpu}"
    done
fi
true
"""
FREQUENCY_DEFINITION = (
    "Read CPUFreq policies once per snapshot; prefer positive cpuinfo_cur_freq, otherwise scaling_cur_freq. "
    "When needed, sudo reads only fixed CPUFreq cpuinfo_cur_freq files using a password sent through SSH stdin. "
    "sysfs kHz is converted to MHz. scaling_cur_freq can be a driver-requested frequency, not a hardware measurement. "
    "The overall value is the mean across readable online cores, counting each core once; "
    "session averages are arithmetic means of observed snapshots, not time averages. Missing readings are excluded."
)
SNAPSHOT_COMMAND = """printf '===MONITOR:uptime===\\n'
cat /proc/uptime || exit 1
printf '===MONITOR:stat===\\n'
cat /proc/stat || exit 1
printf '===MONITOR:meminfo===\\n'
cat /proc/meminfo || exit 1
""" + TEMPERATURE_COMMAND + FREQUENCY_COMMAND
PROBE_COMMAND = """test "$(uname -s)" = Linux || exit 1
printf '===MONITOR:hostname===\\n'
hostname
printf '===MONITOR:kernel===\\n'
uname -r
printf '===MONITOR:architecture===\\n'
uname -m
printf '===MONITOR:os_release===\\n'
cat /etc/os-release 2>/dev/null || true
printf '===MONITOR:cpuinfo===\\n'
cat /proc/cpuinfo
""" + PROBE_SUFFIX


def sections(output: str) -> dict[str, str]:
    result: dict[str, list[str]] = {}
    current = None
    for line in output.splitlines():
        if line.startswith(MARKER) and line.endswith("==="):
            current = line[len(MARKER):-3]
            result[current] = []
        elif current is not None:
            result[current].append(line)
    return {key: "\n".join(value) for key, value in result.items()}


def parse_cpu(text: str) -> dict[str, tuple[int, ...]]:
    cpus = {}
    for line in text.splitlines():
        fields = line.split()
        if not fields:
            continue
        name = fields[0]
        if name != "cpu" and not (name.startswith("cpu") and name[3:].isdigit()):
            continue
        if len(fields) < 5:
            raise ValueError(f"Incomplete /proc/stat entry: {name}")
        # guest/guest_nice are already included in user/nice; never double-count.
        counters = [int(value) for value in fields[1:9]]
        counters.extend([0] * (8 - len(counters)))
        if any(value < 0 for value in counters):
            raise ValueError("Negative CPU counter")
        cpus[name] = tuple(counters)
    if "cpu" not in cpus:
        raise ValueError("No aggregate CPU counters in /proc/stat")
    return cpus


def cpu_delta(previous: tuple[int, ...], current: tuple[int, ...]) -> dict | None:
    delta = [new - old for old, new in zip(previous, current)]
    if len(delta) != 8 or any(value < 0 for value in delta):
        return None
    total = sum(delta)
    if total <= 0:
        return None
    percent = lambda value: value * 100.0 / total
    return {
        "busy": percent(total - delta[3] - delta[4]),
        "user": percent(delta[0] + delta[1]),
        "system": percent(delta[2] + delta[5] + delta[6]),
        "iowait": percent(delta[4]),
        "steal": percent(delta[7]),
    }


def parse_memory(text: str) -> dict:
    values = {}
    for line in text.splitlines():
        name, separator, rest = line.partition(":")
        fields = rest.split()
        if separator and fields:
            values[name] = int(fields[0])
    total = values.get("MemTotal", 0)
    if total <= 0:
        raise ValueError("Invalid MemTotal in /proc/meminfo")
    estimated = "MemAvailable" not in values
    available = values.get("MemAvailable")
    if available is None:
        available = sum(values.get(key, 0) for key in (
            "MemFree", "Buffers", "Cached", "SReclaimable"
        )) - values.get("Shmem", 0)
    available = min(total, max(0, available))
    swap_total = max(0, values.get("SwapTotal", 0))
    swap_used = swap_total - min(swap_total, max(0, values.get("SwapFree", 0)))
    return {
        "total_kib": total,
        "used_kib": total - available,
        "available_kib": available,
        "used_pct": (total - available) * 100.0 / total,
        "swap_total_kib": swap_total,
        "swap_used_kib": swap_used,
        "available_estimated": estimated,
    }


def parse_temperature(text):
    candidates = []
    for line in text.splitlines():
        try:
            kind, path, driver, sensor_label, raw = line.split("\t")
            celsius = int(raw) / 1000.0
        except (ValueError, OverflowError):
            continue
        if not -50 <= celsius <= 150:
            continue
        chip = driver.strip().lower().replace("_", "-")
        sensor = sensor_label.strip().lower()
        if kind == "hwmon" and chip == "coretemp":
            priority = 0 if sensor.startswith("package id ") else 2
        elif kind == "thermal" and chip == "x86-pkg-temp":
            priority = 1
        elif (kind in ("hwmon", "thermal")
              and not any(component in chip for component in ("gpu", "npu", "center"))
              and ("cpu" in chip or chip in ("bigcore0-thermal", "bigcore1-thermal", "littlecore-thermal"))):
            priority = 3
        elif kind in ("hwmon", "thermal") and chip == "soc-thermal":
            priority = 4
        else:
            continue
        source = clean_name(f"{path} ({driver}/{sensor_label})")
        candidates.append({"celsius": celsius, "source": source, "priority": priority})
    if not candidates:
        return {"celsius": None, "source": "", "sources": []}
    priority = min(item["priority"] for item in candidates)
    selected = [item for item in candidates if item["priority"] == priority]
    hottest = max(selected, key=lambda item: item["celsius"])
    return {"celsius": hottest["celsius"], "source": hottest["source"],
            "sources": [item["source"] for item in selected]}


def parse_frequency(text, cpu_names=None):
    online = None if cpu_names is None else {int(name[3:]) for name in cpu_names if name.startswith("cpu") and name[3:].isdigit()}
    policies = {}
    for line in text.splitlines():
        try:
            policy, raw_cores, path, raw = line.split("\t")
            prefix = "policy" if policy.startswith("policy") else "cpu"
            if not policy.startswith(prefix) or not policy[len(prefix):].isdigit():
                continue
            source = path.rsplit("/", 1)[-1]
            if source not in ("cpuinfo_cur_freq", "scaling_cur_freq"):
                continue
            mhz = int(raw) / 1000.0
            if not 0 < mhz <= 100000:
                continue
            cores = set()
            for token in raw_cores.replace(",", " ").split():
                ends = token.split("-")
                first, last = int(ends[0]), int(ends[-1])
                if len(ends) > 2 or not 0 <= first <= last < 65536:
                    raise ValueError("Invalid CPU list")
                cores.update(range(first, last + 1))
            if online is not None:
                cores.intersection_update(online)
            if not cores:
                continue
        except (ValueError, OverflowError):
            continue
        candidate = {"policy": policy, "cores": sorted(cores), "mhz": mhz, "source": source, "path": path}
        existing = policies.get(policy)
        if existing is None or (source == "cpuinfo_cur_freq" and existing["source"] != source):
            policies[policy] = candidate
    readings = sorted(policies.values(), key=lambda item: (int(item["policy"].removeprefix("policy").removeprefix("cpu")), item["policy"]))
    core_values = {}
    for reading in readings:
        for core in reading["cores"]:
            core_values.setdefault(core, reading["mhz"])
    return {"mhz": statistics.mean(core_values.values()) if core_values else None, "readings": readings}


def parse_snapshot(output: str) -> dict:
    data = sections(output)
    uptime = float(data["uptime"].split()[0])
    if not math.isfinite(uptime) or uptime < 0:
        raise ValueError("Invalid device uptime")
    cpu = parse_cpu(data["stat"])
    return {
        "uptime": uptime,
        "cpu": cpu,
        "memory": parse_memory(data["meminfo"]),
        "temperature": parse_temperature(data.get("temperature", "")),
        "frequency": parse_frequency(data.get("frequency", ""), cpu),
        "diagnostics": parse_diagnostics(data),
    }


def fingerprint(key) -> str:
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def replace_known_host(path: Path, hostname: str, key=None) -> int:
    import paramiko

    path = Path(path).resolve()
    existed = path.exists()
    original = path.read_bytes() if existed else b""
    retained = []
    removed = 0
    for raw in original.splitlines(keepends=True):
        line = raw.decode("utf-8", errors="surrogateescape").strip()
        if not line or line.startswith(("#", "@")):
            retained.append(raw)
            continue
        fields = line.split()
        entry = paramiko.hostkeys.HostKeyEntry.from_line(" ".join(fields[:3]))
        if entry is None:
            retained.append(raw)
            continue
        remaining = []
        for name in entry.hostnames:
            matches = name == hostname
            if name.startswith("|1|"):
                try:
                    matches = paramiko.HostKeys.hash_host(hostname, name) == name
                except (ValueError, AssertionError):
                    matches = False
            if not matches:
                remaining.append(name)
        if len(remaining) == len(entry.hostnames):
            retained.append(raw)
            continue
        removed += 1
        if remaining:
            # Keep shared aliases and the original spacing, comment and newline.
            token = fields[0].encode("utf-8", errors="surrogateescape")
            start = raw.index(token)
            retained.append(raw[:start] + ",".join(remaining).encode("utf-8", errors="surrogateescape") + raw[start + len(token):])
    updated = b"".join(retained)
    if key is not None:
        if updated and not updated.endswith((b"\n", b"\r")):
            updated += b"\n"
        updated += paramiko.hostkeys.HostKeyEntry([hostname], key).to_line().encode("utf-8")
    if updated == original:
        return removed
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix=".known_hosts_", delete=False) as output:
            temporary = Path(output.name)
            output.write(updated)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, path.stat().st_mode & 0o777 if existed else 0o600)
        if path.exists() != existed or (existed and path.read_bytes() != original):
            raise RuntimeError("known_hosts changed during the update; existing records retained")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return removed


def ssh_client(args, password: str):
    import paramiko

    hostname = args.host if args.port == 22 else f"[{args.host}]:{args.port}"
    refresh = not getattr(args, "strict_host_key", False) and not args.host_key_sha256
    session_key = getattr(args, "_session_host_key", None)
    session_pin = session_key[1] if session_key and session_key[0] == hostname else None

    class VerifyHost(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, client, hostname, key):
            actual = fingerprint(key)
            pin = args.host_key_sha256 or session_pin
            if pin:
                if actual != pin:
                    raise paramiko.SSHException(
                        f"Host fingerprint mismatch: expected {pin}, got {actual}"
                    )
                return
            if refresh:
                print(f"Automatically trusting {hostname}: {actual}", flush=True)
            elif not sys.stdin.isatty():
                raise paramiko.SSHException(
                    f"Unknown host {hostname}, {actual}. Verify it and use --host-key-sha256."
                )
            else:
                answer = input(f"New SSH host {hostname}\n{key.get_name()} {actual}\nTrust this key? [yes/no]: ")
                if answer.strip().lower() != "yes":
                    raise paramiko.SSHException("Host key was not accepted")
            replace_known_host(known_hosts, hostname, key)
            client.get_host_keys().add(hostname, key.get_name(), key)
            if refresh:
                args._session_host_key = (hostname, actual)

    client = paramiko.SSHClient()
    known_hosts = Path.home() / ".ssh" / "known_hosts"
    try:
        # Refresh only once per run; reconnects keep the first accepted fingerprint.
        if refresh and getattr(args, "_host_key_reset_target", None) != hostname:
            print("WARNING: old target host keys will be removed; the first new key is trusted without identity verification.", flush=True)
            removed = replace_known_host(known_hosts, hostname)
            args._host_key_reset_target = hostname
            print(f"Removed {removed} old host-key record(s) for {hostname}.", flush=True)
        elif not refresh and not args.host_key_sha256:
            client.load_system_host_keys()
            if known_hosts.exists():
                client.load_host_keys(str(known_hosts))
        client.set_missing_host_key_policy(VerifyHost())
        client.connect(
            args.host, port=args.port, username=args.user, password=password,
            look_for_keys=False, allow_agent=False, timeout=args.timeout,
            banner_timeout=args.timeout, auth_timeout=args.timeout,
        )
        client.get_transport().set_keepalive(15)
        return client
    except BaseException:
        client.close()
        raise


def remote_command(client, command: str, timeout: float, input_data: str | None = None) -> str:
    stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
    channel = stdout.channel
    try:
        try:
            if input_data is not None:
                stdin.write(input_data)
                stdin.flush()
        finally:
            stdin.close()
        output_chunks, error_chunks = [], []
        deadline = time.monotonic() + timeout
        wall_deadline = time.time() + timeout
        output_size = error_size = 0
        # Drain both streams and enforce a wall-clock deadline even for chatty commands.
        while True:
            if time.monotonic() >= deadline or time.time() >= wall_deadline:
                raise TimeoutError(f"Remote read exceeded {timeout:g} seconds")
            if channel.recv_ready():
                chunk = channel.recv(65536)
                output_chunks.append(chunk)
                output_size += len(chunk)
                if output_size > 32 * 1024 * 1024:
                    raise RuntimeError("Remote sample exceeded 32 MiB safety limit")
            if channel.recv_stderr_ready():
                chunk = channel.recv_stderr(65536)
                if error_size < 65536:
                    error_chunks.append(chunk[:65536 - error_size])
                    error_size += len(chunk)
            if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                break
            time.sleep(0.005)
        output = b"".join(output_chunks).decode("utf-8", errors="replace")
        error = b"".join(error_chunks).decode("utf-8", errors="replace")
        if channel.recv_exit_status() != 0:
            secret = input_data.rstrip("\r\n") if input_data else ""
            if secret:
                error = error.replace(secret, "[redacted]")
            raise RuntimeError("Remote command failed: " + error.strip()[:300])
        return output
    finally:
        channel.close()


class HardwareFrequencyReader:
    def __init__(self, password, enabled=True):
        self.password = password
        self.enabled = enabled
        self.client = None
        self.failed = False
        self.reported = False

    @staticmethod
    def hardware_path(policy):
        if policy.startswith("policy") and policy[6:].isdigit():
            return f"/sys/devices/system/cpu/cpufreq/{policy}/cpuinfo_cur_freq"
        if policy.startswith("cpu") and policy[3:].isdigit():
            return f"/sys/devices/system/cpu/{policy}/cpufreq/cpuinfo_cur_freq"
        return None

    def update(self, client, snapshot, timeout, log):
        if not self.enabled:
            return
        if self.client is not client:
            self.client = client
            self.failed = self.reported = False
        if self.failed:
            return
        readings = snapshot.get("frequency", {}).get("readings", [])
        candidates = [(item, self.hardware_path(item["policy"])) for item in readings
                      if item["source"] == "scaling_cur_freq"]
        candidates = [(item, path) for item, path in candidates if path]
        if not candidates:
            return
        if not isinstance(self.password, str) or any(value in self.password for value in ("\r", "\n", "\0")):
            self.failed = True
            log("WARNING: sudo frequency password unavailable/invalid; using ordinary readable frequency interfaces.")
            return
        # Only cat gets elevated, and every argument is a validated, fixed sysfs path.
        command = "sudo -S -p '' -- /bin/cat -- " + " ".join(path for item, path in candidates)
        try:
            output = remote_command(client, command, min(timeout, 5), input_data=self.password + "\n")
            values = output.splitlines()
            if len(values) != len(candidates):
                raise ValueError("Incomplete hardware frequency batch")
            hardware = []
            for (item, path), value in zip(candidates, values):
                khz = int(value)
                if 0 < khz <= 100000000:
                    hardware.append(f"{item['policy']}\t{' '.join(map(str, item['cores']))}\t{path}\t{khz}")
            existing = [f"{item['policy']}\t{' '.join(map(str, item['cores']))}\t{item['path']}\t{round(item['mhz'] * 1000)}"
                        for item in readings]
            snapshot["frequency"] = parse_frequency("\n".join(existing + hardware), snapshot["cpu"])
            if not self.reported:
                log(f"CPU frequency: sudo hardware interface readable for {len(hardware)}/{len(candidates)} groups; invalid readings retain the ordinary fallback.")
                self.reported = True
        except (RuntimeError, TimeoutError, ValueError):
            self.failed = True
            log("WARNING: sudo hardware-frequency read failed or was denied; using ordinary readable interfaces. Retry after SSH reconnect.")

    def close(self):
        self.password = None
        self.client = None


def probe(client, args, snapshot: dict) -> dict:
    data = sections(remote_command(client, PROBE_COMMAND, args.timeout))
    model = "Unknown CPU"
    for line in data.get("cpuinfo", "").splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip() in ("model name", "Hardware", "Model"):
            model = value.strip()
            break
    os_name = "Linux"
    for line in data.get("os_release", "").splitlines():
        if line.startswith("PRETTY_NAME="):
            os_name = line.split("=", 1)[1].strip('"')
    def probe_integer(name):
        try:
            value = int(data.get(name, "").strip())
            return value if value > 0 else None
        except ValueError:
            return None
    return {
        "host": args.host, "port": args.port, "user": args.user,
        "hostname": data.get("hostname", "").strip() or args.host,
        "os": os_name, "kernel": data.get("kernel", "").strip(),
        "architecture": data.get("architecture", "").strip(),
        "cpu_model": model,
        "cores": sorted((key for key in snapshot["cpu"] if key != "cpu"), key=lambda key: int(key[3:])),
        "memory_total_kib": snapshot["memory"]["total_kib"],
        "ssh_host_key": fingerprint(client.get_transport().get_remote_server_key()),
        "interval_seconds": args.interval,
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "memory_available_estimated": snapshot["memory"]["available_estimated"],
        "cpu_definition": "100 * (total - idle - iowait) / total; guest not counted twice",
        "memory_definition": "MemTotal - MemAvailable (reclaimable cache excluded)",
        "temperature_definition": TEMPERATURE_DEFINITION,
        "temperature_sources": snapshot.get("temperature", {}).get("sources", []),
        "frequency_definition": FREQUENCY_DEFINITION,
        "frequency_policies": snapshot.get("frequency", {}).get("readings", []),
        "clock_ticks": probe_integer("clock_ticks"), "page_size": probe_integer("page_size"),
        "process_monitoring": not args.system_only,
        "process_cpu_definition": "100% = one core; CLK_TCK/uptime delta, or machine-share * cores when CLK_TCK unavailable",
        "spike_config": {key: getattr(args, key) for key in (
            "cpu_high", "cpu_jump", "process_cpu_high", "memory_high", "memory_jump", "rss_jump_mib",
            "iowait_high", "context_seconds", "spike_cooldown", "top", "include_command_line")},
    }


BASE_FIELDS = [
    "timestamp", "elapsed_seconds", "window_seconds", "device_uptime_seconds",
    "cpu_busy_pct", "cpu_user_pct", "cpu_system_pct", "cpu_iowait_pct", "cpu_steal_pct",
    "memory_total_kib", "memory_used_kib", "memory_available_kib", "memory_used_pct",
    "swap_total_kib", "swap_used_kib", "memory_available_estimated",
    "temperature_c", "temperature_source",
    "cpu_frequency_mhz", "frequency_readings",
    "collection_segment",
]


def sample_row(previous: dict, current: dict, elapsed: float, cores: list[str]) -> dict | None:
    if current["uptime"] <= previous["uptime"]:
        return None
    overall = cpu_delta(previous["cpu"]["cpu"], current["cpu"]["cpu"])
    if overall is None:
        return None
    row = {
        "timestamp": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "elapsed_seconds": round(elapsed, 4),
        "window_seconds": current["uptime"] - previous["uptime"],
        "device_uptime_seconds": current["uptime"],
        "collection_segment": 0,
    }
    for key, value in overall.items():
        row[f"cpu_{key}_pct"] = round(value, 4)
    for key, value in current["memory"].items():
        row[key if key.startswith("swap_") else f"memory_{key}"] = value
    temperature = current.get("temperature", {})
    row["temperature_c"] = temperature.get("celsius") if temperature.get("celsius") is not None else ""
    row["temperature_source"] = temperature.get("source", "")
    frequency = current.get("frequency", {})
    row["cpu_frequency_mhz"] = frequency.get("mhz") if frequency.get("mhz") is not None else ""
    row["frequency_readings"] = json.dumps(frequency.get("readings", []), separators=(",", ":"), allow_nan=False)
    for core in cores:
        utilization = None
        if core in previous["cpu"] and core in current["cpu"]:
            utilization = cpu_delta(previous["cpu"][core], current["cpu"][core])
        row[f"{core}_busy_pct"] = round(utilization["busy"], 4) if utilization else ""
    return row


def interval_weight(row):
    # Legacy CSV files without interval durations retain equal sample weights.
    raw = row.get("window_seconds")
    weight = 1.0 if raw in (None, "") else float(raw)
    if not math.isfinite(weight) or weight <= 0:
        raise ValueError("Sampling window must be finite and greater than zero")
    return weight


class Metric:
    def __init__(self):
        self.count = 0
        self.total = 0.0
        self.weight = 0.0
        self.minimum = math.inf
        self.maximum = -math.inf
        self.peak_at = ""

    def add(self, value: float, timestamp: str, weight: float = 1.0):
        self.count += 1
        self.total += value * weight
        self.weight += weight
        self.minimum = min(self.minimum, value)
        if value > self.maximum:
            self.maximum = value
            self.peak_at = timestamp

    def summary(self) -> dict:
        return {
            "samples": self.count,
            "average": self.total / self.weight if self.weight else None,
            "minimum": self.minimum if self.count else None,
            "maximum": self.maximum if self.count else None,
            "peak_at": self.peak_at or None,
        }


def recorded_frequencies(row):
    try:
        readings = json.loads(row.get("frequency_readings") or "[]")
    except (ValueError, TypeError):
        return []
    if not isinstance(readings, list):
        return []
    lines = []
    for item in readings:
        try:
            if not isinstance(item, dict) or not isinstance(item["cores"], list):
                continue
            mhz = float(item["mhz"])
            if not math.isfinite(mhz) or not 0 < mhz <= 100000:
                continue
            cores = " ".join(str(int(core)) for core in item["cores"])
            source = item["source"]
            if source not in ("cpuinfo_cur_freq", "scaling_cur_freq"):
                continue
            lines.append(f"{item['policy']}\t{cores}\t{source}\t{round(mhz * 1000)}")
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
    return parse_frequency("\n".join(lines))["readings"]


def report_data(csv_path: Path, cores: list[str], max_points: int = 3000) -> dict:
    count = 0
    policies = {}
    with csv_path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            count += 1
            for reading in recorded_frequencies(row):
                info = policies.setdefault(reading["policy"], {"cores": set(), "sources": set()})
                info["cores"].update(reading["cores"])
                info["sources"].add(reading["source"])
    bucket_size = max(1, math.ceil(count / max_points))
    names = ["cpu_busy_pct", "cpu_user_pct", "cpu_system_pct", "cpu_iowait_pct", "cpu_steal_pct",
             "memory_used_pct", "memory_used_kib", "memory_available_kib", "memory_total_kib",
             "swap_used_kib", "swap_total_kib", "temperature_c", "cpu_frequency_mhz"] + [f"{core}_busy_pct" for core in cores]
    names += [f"frequency_{policy}_mhz" for policy in policies]
    metrics = {name: Metric() for name in names}
    cpu_names = {name for name in names if name.startswith("cpu") and name.endswith("_pct")}
    points = []
    bucket_count = 0
    bucket_sums = {name: 0.0 for name in names}
    bucket_weights = {name: 0.0 for name in names}
    bucket_elapsed = 0.0
    bucket_cpu_peak = 0.0
    bucket_memory_peak = 0.0
    bucket_frequency_low = math.inf
    bucket_frequency_high = -math.inf
    first_at = last_at = None
    gap_flags = gap_timestamps(csv_path.parent)
    current_segment = 0
    source_segment = None
    bucket_start = bucket_end = None

    def finish_bucket():
        nonlocal bucket_count, bucket_elapsed, bucket_cpu_peak, bucket_memory_peak
        nonlocal bucket_frequency_low, bucket_frequency_high
        point = {"elapsed_seconds": bucket_elapsed / bucket_count}
        point.update(elapsed_start=bucket_start, elapsed_end=bucket_end, collection_segment=current_segment)
        for name in names:
            point[name] = bucket_sums[name] / bucket_weights[name] if bucket_weights[name] else math.nan
            bucket_sums[name] = 0.0
            bucket_weights[name] = 0.0
        point["cpu_peak_pct"] = bucket_cpu_peak
        point["memory_peak_pct"] = bucket_memory_peak
        point["frequency_low_mhz"] = bucket_frequency_low if math.isfinite(bucket_frequency_low) else math.nan
        point["frequency_high_mhz"] = bucket_frequency_high if math.isfinite(bucket_frequency_high) else math.nan
        points.append(point)
        bucket_count = 0
        bucket_elapsed = 0.0
        bucket_cpu_peak = bucket_memory_peak = 0.0
        bucket_frequency_low, bucket_frequency_high = math.inf, -math.inf

    with csv_path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            row_segment = int(row.get("collection_segment") or 0)
            segment = current_segment if source_segment is not None else row_segment
            if source_segment is not None and (row_segment != source_segment or row["timestamp"] in gap_flags):
                segment += 1
            source_segment = row_segment
            if segment != current_segment:
                if bucket_count:
                    finish_bucket()
                current_segment = segment
            if bucket_count == 0:
                bucket_start = float(row["elapsed_seconds"])
            bucket_end = float(row["elapsed_seconds"])
            first_at = first_at or row["timestamp"]
            last_at = row["timestamp"]
            window = interval_weight(row)
            for reading in recorded_frequencies(row):
                row[f"frequency_{reading['policy']}_mhz"] = reading["mhz"]
                bucket_frequency_low = min(bucket_frequency_low, reading["mhz"])
                bucket_frequency_high = max(bucket_frequency_high, reading["mhz"])
            for name in names:
                if row.get(name, "") != "":
                    value = float(row[name])
                    if not math.isfinite(value):
                        continue
                    if name == "temperature_c" and not -50 <= value <= 150:
                        continue
                    if name.endswith("_mhz") and not 0 < value <= 100000:
                        continue
                    weight = window if name in cpu_names else 1.0
                    metrics[name].add(value, row["timestamp"], weight)
                    bucket_sums[name] += value * weight
                    bucket_weights[name] += weight
            bucket_count += 1
            bucket_elapsed += float(row["elapsed_seconds"])
            bucket_cpu_peak = max(bucket_cpu_peak, float(row["cpu_busy_pct"]))
            bucket_memory_peak = max(bucket_memory_peak, float(row["memory_used_pct"]))
            if bucket_count == bucket_size:
                finish_bucket()
    if bucket_count:
        finish_bucket()
    return {
        "sample_count": count, "first_sample_at": first_at, "last_sample_at": last_at,
        "bucket_size": bucket_size, "points": points,
        "metrics": {key: value.summary() for key, value in metrics.items()},
        "frequency_policies": {policy: {"cores": sorted(info["cores"]), "sources": sorted(info["sources"])}
                               for policy, info in policies.items()},
        "average_definitions": {
            "cpu": "Duration-weighted valid sampling windows; confirmed gaps excluded; legacy CSV without window_seconds uses equal weights",
            "memory": "Arithmetic mean of observed memory snapshots, not a measured interval average",
            "temperature": "Arithmetic mean of valid observed CPU temperature readings; missing readings excluded",
            "frequency": FREQUENCY_DEFINITION,
        },
    }


def write_json(path: Path, value: dict):
    with path.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, ensure_ascii=True, allow_nan=False)
        handle.write("\n")


def write_session_summary(source, metadata, data, process_summary, quality, reason, destination):
    def cell(value):
        return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")

    def metric_cells(metric):
        return [f"{metric[field]:.2f}" if metric["samples"] else "无数据" for field in ("average", "minimum", "maximum")]

    lines = ["# 事件与结果摘要", "",
             f"- 设备：{cell(metadata['hostname'])} ({cell(metadata['host'])})",
             f"- CPU：{cell(metadata['cpu_model'])}；逻辑核心数：{len(metadata['cores'])}",
             f"- 采样时间：{data['first_sample_at'] or metadata['started_at']} 至 {data['last_sample_at'] or '无完整采样'}",
             f"- 有效样本：{data['sample_count']}；结束原因：{cell(reason)}", "",
             "## 全程统计", "", "| 指标 | 平均值 | 最低值 | 最高值 | 有效样本 |", "| --- | --- | --- | --- | --- |"]
    for key, name in (("temperature_c", "CPU 温度 (°C)"), ("cpu_busy_pct", "CPU 占用率 (%)"),
                      ("memory_used_pct", "内存占用率 (%)"), ("cpu_frequency_mhz", "CPU 平均核频率 (MHz)")):
        metric = data["metrics"][key]
        lines.append("| " + " | ".join([name, *metric_cells(metric), str(metric["samples"])]) + " |")
    lines.extend(["", "CPU 占用均值按有效采样时长加权；温度、内存和频率均值按有效快照计算，不是精确时间平均。缺测不按零计算。",
                  "CPU 平均核频率是每次采样中可读取在线核心的均值，同一核心只计一次；不同核心组的实际频率见下表。", "",
                  "## CPU 核心组频率", "", "| 核心组 | CPU 核心 | 平均 (MHz) | 最低 (MHz) | 最高 (MHz) | 有效样本 | 读取接口 |",
                  "| --- | --- | --- | --- | --- | --- | --- |"])
    for policy, info in sorted(data["frequency_policies"].items()):
        metric = data["metrics"][f"frequency_{policy}_mhz"]
        lines.append("| " + " | ".join([policy, ", ".join(map(str, info["cores"])), *metric_cells(metric),
                                         str(metric["samples"]), ", ".join(info["sources"])]) + " |")
    if not data["frequency_policies"]:
        lines.extend(["", "无可读取频率：设备未提供接口、权限不足，或历史记录没有采集。不能补回过去的频率。"])
    lines.extend(["", "优先读取 `cpuinfo_cur_freq`，不可用时回退到 `scaling_cur_freq`，将 kHz 转为 MHz。",
                  "`scaling_cur_freq` 可能仅代表驱动请求频率，并非硬件实测值；实际接口逐次记录在 `samples.csv` 的 `frequency_readings` 中。",
                  "频率降低本身不能证明温控降频，需要结合温度、负载及设备的限频信息。大图最多显示五个核心组，所有核心组统计均在本摘要和数据包中。", "",
                  "## 缺测与采样质量", ""])
    gaps = quality["confirmed_collection_gaps"]
    if gaps:
        lines.extend([f"共 {len(gaps)} 段已确认缺测，大图灰色区域不插值补造。", "",
                      "| 距监控开始 (秒) | 恢复 (秒) | 缺测时长 (秒) |", "| --- | --- | --- |"])
        for start, stop in gaps:
            lines.append(f"| {start:.2f} | {stop:.2f} | {stop - start:.2f} |")
    else:
        lines.append("未发现断线、计数重置或采样时钟不一致造成的缺测；普通读取延迟不会切断曲线。")
    lines.extend(["", f"大图每个显示桶最多 {data['bucket_size']} 个样本，统计使用全部有效原始数据；CPU、内存及核心组频率极值保留。",
                  "进程尚未启动或已退出时，进程曲线会自然中断。", "", "## 结果线索", ""])
    cpu = selected_processes(process_summary, "top_cpu", 1)
    memory = selected_processes(process_summary, "top_memory", 1)
    if cpu:
        item = cpu[0]
        lines.append(f"- CPU 峰值进程：{cell(item['name'])}，PID {item['pid']}，单核 {item['cpu_peak_core_pct']:.1f}%，时间 {item['cpu_peak_at']}。")
    if memory:
        item = memory[0]
        lines.append(f"- 内存峰值进程：{cell(item['name'])}，PID {item['pid']}，RSS {item['rss_peak_kib'] / 1024:.1f} MiB，最大单次增长 {item['rss_growth_peak_kib'] / 1024:.1f} MiB。")
    event_count, _ = events_for_report(source, limit=0)
    lines.append(f"- 阈值事件：{event_count} 次。")
    if process_summary is None:
        lines.append("- 没有可用的进程诊断记录；不能据此判定没有高占用进程或激增事件。")
    elif not event_count:
        lines.append("- 未达到配置阈值；仍可查看完整曲线和进程排行。")
    lines.extend(["", "能定位高占用程序及排查线索，不等同于已经证明函数级根因或内存泄漏；进程 RSS 含共享页，不能直接相加。", "",
                  "全部原始 CSV、逐次诊断、事件证据和日志保存在 `data.zip`；大图为 `report.png`。"])
    diagnosis = source / "diagnosis.md"
    if diagnosis.is_file():
        lines.extend(["", "---", "", diagnosis.read_text(encoding="utf-8").rstrip()])
    temporary = destination.with_suffix(".md.tmp")
    try:
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def render_reports(session: Path, reason: str = "render-only", detailed_output: bool = False) -> dict:
    import matplotlib
    matplotlib.use("Agg")
    session = Path(session).resolve()
    session.mkdir(parents=True, exist_ok=True)
    with session_source(session) as source:
        metadata = json.loads((source / "metadata.json").read_text(encoding="utf-8"))
        data = report_data(source / "samples.csv", metadata["cores"])
        if reason == "render-only" and (source / "summary.json").exists():
            reason = json.loads((source / "summary.json").read_text(encoding="utf-8")).get("stop_reason", reason)
        summary = {
            "device": metadata, "stop_reason": reason,
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            **{key: value for key, value in data.items() if key != "points"},
        }
        process_summary = render_diagnostic_reports(source, metadata, export_image=False)
        if process_summary is not None:
            summary["process_diagnostics"] = process_summary
        summary["timeline_quality"] = draw_report(source, metadata, data, process_summary, session / "report.png")
        write_session_summary(source, metadata, data, process_summary, summary["timeline_quality"], reason, session / "summary.md")
        write_json(source / "summary.json", summary)
        if source != session:
            # Replace only generated metadata; raw archived samples remain untouched.
            for name in GENERATED_FILES:
                if (source / name).is_file():
                    shutil.copy2(source / name, session / name)
            if (source / "spikes").is_dir():
                shutil.copytree(source / "spikes", session / "spikes", dirs_exist_ok=True)
        if not detailed_output:
            compact_session(session)
    return summary


class WindowsPowerGuard:
    def __init__(self):
        self.kernel32 = None
        self.previous_state = None
        self.suspend_offset = None

    def start(self, log):
        if sys.platform != "win32":
            return
        import ctypes

        self.ctypes = ctypes
        try:
            self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self.kernel32.SetThreadExecutionState.argtypes = [ctypes.c_uint]
            self.kernel32.SetThreadExecutionState.restype = ctypes.c_uint
            previous = self.kernel32.SetThreadExecutionState(0x80000001)
            if previous:
                self.previous_state = previous
                log("Windows automatic sleep prevented during monitoring; the display may turn off.")
            else:
                log("WARNING: Windows automatic-sleep prevention failed; keep the computer awake.")
        except (OSError, AttributeError) as error:
            self.kernel32 = None
            log(f"WARNING: Windows power API unavailable: {error}; keep the computer awake.")
            return
        try:
            self.kernel32.GetTickCount64.argtypes = []
            self.kernel32.GetTickCount64.restype = ctypes.c_ulonglong
            self.kernel32.QueryUnbiasedInterruptTime.argtypes = [ctypes.POINTER(ctypes.c_ulonglong)]
            self.kernel32.QueryUnbiasedInterruptTime.restype = ctypes.c_int
            self.suspend_offset = self._offset()
        except (OSError, AttributeError) as error:
            log(f"WARNING: Windows resume detection unavailable: {error}; sampling-clock checks remain enabled.")

    def _offset(self):
        awake = self.ctypes.c_ulonglong()
        if not self.kernel32.QueryUnbiasedInterruptTime(self.ctypes.byref(awake)):
            raise OSError("QueryUnbiasedInterruptTime failed")
        return self.kernel32.GetTickCount64() / 1000 - awake.value / 10000000

    def resumed_seconds(self):
        if self.suspend_offset is None:
            return 0.0
        try:
            offset = self._offset()
        except (OSError, AttributeError):
            self.suspend_offset = None
            return 0.0
        delta = offset - self.suspend_offset
        self.suspend_offset = offset
        return delta if delta >= 1 else 0.0

    def close(self):
        if self.previous_state is not None:
            previous, self.previous_state = self.previous_state, None
            try:
                if not self.kernel32.SetThreadExecutionState(previous | 0x80000000):
                    print("WARNING: Windows sleep-request restoration failed.", file=sys.stderr)
            except (OSError, AttributeError) as error:
                print(f"WARNING: Could not restore Windows sleep request: {error}", file=sys.stderr)


def monitor(args, password: str) -> int:
    import paramiko
    args._session_host_key = None
    args._host_key_reset_target = None
    stop = threading.Event()
    client = None
    session = None
    output = None
    event_file = None
    recorder = None
    frequency_reader = HardwareFrequencyReader(
        getattr(args, "_sudo_password", os.environ.get("DEVICE_SUDO_PASSWORD", password)),
        enabled=not getattr(args, "no_sudo_frequency", False),
    )
    power = WindowsPowerGuard()
    last_row = None
    collection_segment = 0
    reason = "completed"
    exit_code = 0
    old_handler = signal.getsignal(signal.SIGINT)

    def interrupted(signum, frame):
        if not stop.is_set():
            print("\nStopping; finishing the current read and generating reports...", flush=True)
        stop.set()

    def log(message: str):
        try:
            print(message, flush=True)
        except UnicodeEncodeError:
            encoding = sys.stdout.encoding or "utf-8"
            print(message.encode(encoding, errors="backslashreplace").decode(encoding), flush=True)
        if event_file:
            event_file.write(f"{datetime.now().astimezone().isoformat()} {message}\n")
            event_file.flush()

    signal.signal(signal.SIGINT, interrupted)
    try:
        power.start(log)
        log(f"Connecting to {args.user}@{args.host}:{args.port} ...")
        client = ssh_client(args, password)
        if stop.is_set():
            return 0
        snapshot_command = SNAPSHOT_COMMAND + ("" if args.system_only else SNAPSHOT_SUFFIX)
        def read_snapshot():
            snapshot = parse_snapshot(remote_command(client, snapshot_command, args.timeout))
            frequency_reader.update(client, snapshot, args.timeout, log)
            return snapshot
        previous = read_snapshot()
        metadata = probe(client, args, previous)
        metadata["frequency_sudo_enabled"] = frequency_reader.enabled
        args.output.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        session = args.output / f"{args.host.replace(':', '_')}_{stamp}"
        session.mkdir()
        write_json(session / "metadata.json", metadata)
        event_file = (session / "events.log").open("a", encoding="utf-8")
        output = (session / "samples.csv").open("w", encoding="utf-8", newline="")
        writer = csv.DictWriter(output, fieldnames=BASE_FIELDS + [f"{core}_busy_pct" for core in metadata["cores"]])
        writer.writeheader()
        output.flush()
        if not args.system_only:
            recorder = DiagnosticRecorder(session, metadata, args)
        start = time.monotonic()
        deadline = start + args.duration if args.duration else math.inf
        next_sample = start + args.interval
        failures = 0
        samples = 0
        log(f"Device: {metadata['hostname']} | {metadata['os']} | {metadata['architecture']}")
        log(f"CPU: {metadata['cpu_model']} | {len(metadata['cores'])} logical cores")
        log(f"RAM: {metadata['memory_total_kib'] / (1024 * 1024):.2f} GiB")
        temperature = previous.get("temperature", {})
        if temperature.get("celsius") is not None:
            log(f"CPU temperature: {temperature['celsius']:.2f} C | {temperature['source']}")
        else:
            log("CPU temperature unavailable; missing readings will be left blank, not recorded as zero.")
        frequency = previous.get("frequency", {})
        if frequency.get("mhz") is not None:
            for reading in frequency["readings"]:
                log(f"CPU frequency: {reading['policy']} | CPU {','.join(map(str, reading['cores']))} | {reading['mhz']:.2f} MHz | {reading['source']}")
        else:
            log("CPU frequency unavailable; missing readings will be left blank, not recorded as zero.")
        if recorder:
            coverage = previous["diagnostics"]["coverage"]
            log(f"Process coverage: {coverage['readable']}/{coverage['seen']} PIDs; readable I/O: {coverage['io_readable']}")
            if metadata["page_size"] is None:
                log("Page size unavailable: process RSS attribution is disabled, not assumed to be zero.")
            if metadata["clock_ticks"] is None:
                log("CLK_TCK unavailable: process CPU uses the approximate machine-share * core-count scale.")
            if args.include_command_line:
                log("WARNING: full process command lines will be saved in spike evidence and may contain secrets.")
        log(f"Results: {session.resolve()}")
        log("Monitoring. Press Ctrl+C to stop and generate report.png + summary.md + data.zip.")
        while not stop.is_set():
            wait = max(0, min(next_sample, deadline) - time.monotonic())
            if stop.wait(wait):
                reason = "Ctrl+C"
                break
            try:
                suspended = power.resumed_seconds()
                if suspended:
                    log(f"Windows resumed after {suspended:.1f} seconds; refreshing SSH and the CPU baseline.")
                    if recorder:
                        recorder.reset()
                    if client is not None:
                        client.close()
                        client = None
                if client is None:
                    client = ssh_client(args, password)
                    previous = read_snapshot()
                    if power.resumed_seconds():
                        raise RuntimeError("Windows resumed during baseline collection; stale reply discarded")
                    last_row = None
                    collection_segment += 1
                    if recorder:
                        recorder.reset()
                    log("Reconnected; CPU baseline reset (the gap is not measured).")
                    next_sample = time.monotonic() + args.interval
                    if time.monotonic() >= deadline:
                        reason = "duration reached"
                        break
                    continue
                current = read_snapshot()
                if power.resumed_seconds():
                    raise RuntimeError("Windows resumed during collection; stale reply discarded")
                row = sample_row(previous, current, time.monotonic() - start, metadata["cores"])
                if row is not None and sampling_clock_gap(last_row, row):
                    raise RuntimeError("Local/device sampling clocks disagree; stale reply discarded, baseline will be refreshed")
                if row is None:
                    collection_segment += 1
                    log("CPU counter reset/reboot detected; baseline refreshed, sample skipped.")
                    if recorder:
                        recorder.reset()
                else:
                    row["collection_segment"] = collection_segment
                    writer.writerow(row)
                    output.flush()
                    last_row = row
                    samples += 1
                    log(f"{row['timestamp']}  CPU {row['cpu_busy_pct']:6.2f}%  "
                        f"RAM {row['memory_used_pct']:6.2f}% "
                        f"({row['memory_used_kib'] / 1048576:.2f}/{row['memory_total_kib'] / 1048576:.2f} GiB)  "
                        + (f"TEMP {row['temperature_c']:.2f} C" if row['temperature_c'] != "" else "TEMP N/A")
                        + (f"  FREQ {row['cpu_frequency_mhz']:.2f} MHz" if row['cpu_frequency_mhz'] != "" else "  FREQ N/A"))
                    if recorder:
                        recorder.record(previous, current, row,
                                        lambda command: remote_command(client, command, args.timeout), log)
                    failures = 0
                previous = current
                if time.monotonic() >= deadline:
                    reason = "duration reached"
                    break
                next_sample = start + (math.floor((time.monotonic() - start) / args.interval) + 1) * args.interval
            except (paramiko.BadHostKeyException, paramiko.AuthenticationException):
                raise
            except (OSError, EOFError, paramiko.SSHException, RuntimeError, ValueError, KeyError) as error:
                failures += 1
                log(f"Read/connect failed ({failures}/{args.retries}): {error}")
                if recorder:
                    recorder.reset()
                if client is not None:
                    client.close()
                    client = None
                if failures >= args.retries:
                    raise RuntimeError("Retry limit reached; exporting collected samples") from error
                if time.monotonic() >= deadline:
                    reason = "duration reached during disconnect"
                    break
                delay = min(2 ** (failures - 1), 15, max(0, deadline - time.monotonic()))
                stop.wait(delay)
                next_sample = time.monotonic()
        if stop.is_set():
            reason = "Ctrl+C"
        log(f"Stopped: {reason}; {samples} complete samples.")
    except Exception as error:
        reason = f"error: {type(error).__name__}: {error}"
        log(reason)
        if isinstance(error, paramiko.BadHostKeyException):
            log(f"Current host key: {fingerprint(error.key)}")
            log("Do not delete known_hosts blindly. Verify the device, then use --host-key-sha256 if it changed.")
        exit_code = 1
    finally:
        try:
            if client is not None:
                client.close()
            if output is not None:
                output.close()
            if event_file is not None:
                event_file.close()
            if recorder is not None:
                try:
                    recorder.close()
                except Exception as error:
                    print(f"Could not finalize spike evidence: {error}", file=sys.stderr)
                    exit_code = 1
            if session is not None and (session / "samples.csv").exists():
                print("Generating the complete report and data bundle...", flush=True)
                try:
                    render_reports(session, reason, getattr(args, "detailed_output", False))
                    print(f"Complete report: {session / 'report.png'}", flush=True)
                    print(f"Session summary: {session / 'summary.md'}", flush=True)
                    if not getattr(args, "detailed_output", False):
                        print(f"Raw data: {session / 'data.zip'}", flush=True)
                except Exception as error:
                    print(f"Report generation failed: {error}\nCSV retained at {session / 'samples.csv'}", file=sys.stderr)
                    exit_code = 1
        finally:
            frequency_reader.close()
            try:
                power.close()
            finally:
                signal.signal(signal.SIGINT, old_handler)
    return exit_code


def positive_float(text: str) -> float:
    number = float(text)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be finite and greater than zero")
    return number


def target_host(text: str) -> str:
    host = text.strip()
    if not host or any(character.isspace() or ord(character) < 32 or character in "/\\" for character in host):
        raise argparse.ArgumentTypeError("enter an IP address or hostname, not a URL or path")
    if ":" in host or all(character in "0123456789." for character in host):
        try:
            ipaddress.ip_address(host)
        except ValueError as error:
            raise argparse.ArgumentTypeError("invalid IP address") from error
    return host


def prompt_host(default: str) -> str:
    while True:
        value = input(f"Target IP/hostname [{default}]: ").strip()
        try:
            return target_host(value or default)
        except argparse.ArgumentTypeError as error:
            print(f"Invalid target: {error}. Please try again.", file=sys.stderr)


REQUIRED_PACKAGES = (
    ("paramiko", "paramiko>=3.4,<6"),
    ("matplotlib", "matplotlib>=3.8,<4"),
)


def ensure_dependencies() -> bool:
    missing = []
    for module, requirement in REQUIRED_PACKAGES:
        try:
            importlib.import_module(module)
        except ImportError:
            missing.append(requirement)
    if not missing:
        return True
    print("Missing dependencies; installing automatically: " + ", ".join(missing), flush=True)
    if not sys.executable:
        print("Cannot locate the running Python interpreter to install dependencies.", file=sys.stderr)
        return False
    try:
        try:
            importlib.import_module("pip")
        except ImportError:
            print("pip is missing; setting it up with ensurepip...", flush=True)
            subprocess.run([sys.executable, "-m", "ensurepip", "--upgrade"], check=True, timeout=120)
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
             "--no-input", "--timeout", "15", "--retries", "2", *missing],
            check=True, timeout=300,
        )
        # A user-site directory created by pip was not on sys.path at startup.
        if site.ENABLE_USER_SITE:
            user_sites = site.getusersitepackages()
            for directory in ([user_sites] if isinstance(user_sites, str) else user_sites):
                if Path(directory).is_dir() and directory not in sys.path:
                    site.addsitedir(directory)
        importlib.invalidate_caches()
        for module, _ in REQUIRED_PACKAGES:
            importlib.import_module(module)
    except (OSError, subprocess.SubprocessError, ImportError) as error:
        print(f"Automatic dependency installation failed: {error}", file=sys.stderr)
        print("Check the network and Python installation permissions, then run the script again.", file=sys.stderr)
        return False
    print("Dependencies are ready; continuing...", flush=True)
    return True


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", "--ip", dest="host", type=target_host, default=DEFAULT_HOST,
                        help="target IP address or hostname (default: %(default)s)")
    parser.add_argument("--prompt-host", action="store_true", help="ask for the target IP before monitoring; Enter keeps the default")
    parser.add_argument("--user", default=DEFAULT_USER)
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--interval", type=positive_float, default=1.0, help="sampling interval in seconds (default: 1)")
    parser.add_argument("--duration", type=positive_float, help="stop after this many seconds; omit for continuous monitoring")
    parser.add_argument("--timeout", type=positive_float, default=10.0)
    parser.add_argument("--retries", type=int, default=5)
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parent / "results")
    parser.add_argument("--host-key-sha256", help="explicitly verified SHA256 host-key pin; leaves known_hosts unchanged")
    parser.add_argument("--strict-host-key", action="store_true", help="keep existing host-key verification; default: reset and trust the target key once per run")
    parser.add_argument("--render-only", type=Path, metavar="SESSION_DIR", help="regenerate the complete report from raw files or data.zip")
    parser.add_argument("--detailed-output", action="store_true", help="keep raw CSV, JSON, logs and spike files unpacked; default: report.png + summary.md + data.zip")
    parser.add_argument("--no-sudo-frequency", action="store_true", help="disable sudo reads of CPU hardware-frequency files")
    parser.add_argument("--prompt-sudo-password", action="store_true", help="ask for a separate sudo password; default: DEVICE_SUDO_PASSWORD or the SSH password")
    add_arguments(parser)
    args = parser.parse_args(argv)
    validate_arguments(parser, args)
    if args.no_sudo_frequency and args.prompt_sudo_password:
        parser.error("prompt-sudo-password cannot be combined with no-sudo-frequency")
    if not 1 <= args.port <= 65535 or args.retries < 1:
        parser.error("port must be 1..65535; retries must be at least 1")
    if args.interval < 0.2:
        parser.error("interval must be at least 0.2 seconds to limit SSH overhead")
    if args.host_key_sha256:
        try:
            pin = args.host_key_sha256
            if not pin.startswith("SHA256:") or len(pin) != 50:
                raise ValueError
            if len(base64.b64decode(pin[7:] + "=", validate=True)) != 32:
                raise ValueError
        except ValueError:
            parser.error("host-key-sha256 must be an OpenSSH SHA256 fingerprint")
    if args.prompt_host and not args.render_only:
        try:
            args.host = prompt_host(args.host)
        except (KeyboardInterrupt, EOFError):
            print("\nCancelled.")
            return 130
    try:
        if not ensure_dependencies():
            return 1
    except KeyboardInterrupt:
        print("\nDependency installation cancelled.", file=sys.stderr)
        return 130
    if args.render_only:
        try:
            render_reports(args.render_only, detailed_output=args.detailed_output)
            print(f"Complete report regenerated: {args.render_only.resolve() / 'report.png'}")
            print(f"Session summary regenerated: {args.render_only.resolve() / 'summary.md'}")
            return 0
        except Exception as error:
            print(f"Could not regenerate reports: {error}", file=sys.stderr)
            return 1
    password = os.environ.get("DEVICE_SSH_PASSWORD")
    if password is None:
        try:
            password = getpass.getpass(f"SSH password for {args.user}@{args.host}: ")
        except (KeyboardInterrupt, EOFError):
            print("\nCancelled.")
            return 130
    args._sudo_password = os.environ.get("DEVICE_SUDO_PASSWORD", password)
    if args.prompt_sudo_password:
        try:
            args._sudo_password = getpass.getpass(f"sudo password for {args.user}@{args.host}: ")
        except (KeyboardInterrupt, EOFError):
            print("\nCancelled.")
            return 130
    return monitor(args, password)


if __name__ == "__main__":
    raise SystemExit(main())
