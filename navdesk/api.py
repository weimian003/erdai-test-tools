import codecs
import copy
import functools
import os
import posixpath
import re
import shlex
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import paramiko
import webview

from .config import DEFAULTS, Settings, checked_recorder_command, preset_command, recorder_command, remote_path, shell_command
from .reports import ReportStore, SCRIPTS
from .monitor import ResourceMonitor
from .screen import ScreenRecorder
from .ssh import Cancelled, UntrustedHost, connect_client, download, fingerprint, upload


ACTIVE = {"queued", "running", "stopping", "collecting", "exporting"}
REMOTE_STOP_NOTICE_SECONDS = 30
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")


def exposed(method):
    @functools.wraps(method)
    def wrapped(self, *args, **kwargs):
        try:
            return {"ok": True, "data": method(self, *args, **kwargs)}
        except paramiko.BadHostKeyException:
            message = "SSH 主机指纹与已保存的记录不一致，连接已拒绝。请核实主机，或在环境与设置中开启自动更新指纹。"
        except paramiko.AuthenticationException:
            message = "SSH 认证失败，请检查用户名、密码或私钥口令"
        except Exception as error:
            message = str(error) or type(error).__name__
        self._log("error", message)
        return {"ok": False, "error": message}
    return wrapped


class DesktopApi:
    def __init__(self, directory=None, bundle=None):
        self._settings = Settings(directory)
        self._bundle = Path(bundle or Path(__file__).resolve().parent.parent)
        self._lock = threading.RLock()
        self._connection_lock = threading.RLock()
        self._operation_lock = threading.RLock()
        self._transfer_lock = threading.Lock()
        self._client = None
        self._window = None
        self._floating = None
        self._connection = {"status": "disconnected", "host": "", "port": None, "username": "", "fingerprint": ""}
        self._jobs = {}
        self._events = []
        self._sequence = 0
        self._closing = False
        self._allow_close = False
        self._pending_trust = None
        logs = self._settings.directory / "logs"
        logs.mkdir(exist_ok=True)
        self._log_path = logs / (datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".log")
        self._screen = ScreenRecorder(self._log, self._bundle)
        self._reports = ReportStore(self._settings.directory)
        self._monitor = ResourceMonitor(self._log, self._reports)
        self._log("system", "二代测试工具已就绪")
        if self._settings.warning:
            self._log("error", self._settings.warning)
        if self._reports.warning:
            self._log("error", self._reports.warning)

    @contextmanager
    def _sftp_slot(self, cancel):
        while not self._transfer_lock.acquire(timeout=.2):
            if cancel.is_set():
                raise Cancelled("传输已取消")
        try:
            if cancel.is_set():
                raise Cancelled("传输已取消")
            yield
        finally:
            self._transfer_lock.release()

    def _log(self, source, message):
        text = ANSI.sub("", str(message)).replace("\r", "")
        if not text:
            return
        with self._lock:
            self._sequence += 1
            event = {"id": self._sequence, "time": datetime.now().strftime("%H:%M:%S"), "source": source, "text": text}
            self._events.append(event)
            self._events = self._events[-1500:]
            try:
                with self._log_path.open("a", encoding="utf-8") as stream:
                    stream.write(f"[{event['time']}] [{source}] {text}\n")
            except OSError:
                pass

    def _require_client(self):
        with self._connection_lock:
            if not self._client or not self._client.get_transport() or not self._client.get_transport().is_active():
                self._connection["status"] = "disconnected"
                raise ValueError("SSH 未连接，请先连接导航后台")
            return self._client

    def _active_jobs(self):
        with self._lock:
            return [job for job in self._jobs.values() if job["status"] in ACTIVE]

    def _new_job(self, name, kind):
        with self._lock:
            if len(self._active_jobs()) >= 8:
                raise ValueError("最多同时运行 8 个任务")
            job = {"id": uuid.uuid4().hex, "name": name, "kind": kind, "status": "queued", "started": time.monotonic(),
                   "time": datetime.now().astimezone().isoformat(), "exit_code": None, "error": "", "done": 0, "total": 0,
                   "path": "", "cancel": threading.Event(), "channel": None, "thread": None}
            self._jobs[job["id"]] = job
            completed = [key for key, value in self._jobs.items() if value["status"] not in ACTIVE]
            for key in completed[:-100]:
                del self._jobs[key]
            return job

    def _job_snapshot(self, job):
        result = {key: value for key, value in job.items() if key not in ("cancel", "channel", "thread", "started")}
        result["elapsed"] = round(job.get("elapsed", time.monotonic() - job["started"]), 1)
        return result

    @exposed
    def bootstrap(self):
        return {"settings": copy.deepcopy(self._settings.value), "config_dir": str(self._settings.directory),
                "log_path": str(self._log_path), "warning": self._settings.warning,
                "scripts": [{"id": key, **value} for key, value in SCRIPTS.items()]}

    @exposed
    def save_settings(self, values):
        with self._operation_lock:
            return self._settings.save(values)

    @exposed
    def poll(self, cursor=0):
        with self._connection_lock:
            if self._client and (not self._client.get_transport() or not self._client.get_transport().is_active()):
                if self._connection["status"] == "connected":
                    self._log("error", "SSH 已断开；若远端正在录制，需要重新连接确认其状态")
                self._connection["status"] = "disconnected"
            connection = dict(self._connection)
        with self._lock:
            events = [event for event in self._events if event["id"] > int(cursor)]
            return {"connection": connection, "jobs": [self._job_snapshot(job) for job in reversed(list(self._jobs.values()))],
                    "screen": self._screen.snapshot(), "events": events, "cursor": self._sequence, "closing": self._closing,
                    "reports": self._reports.snapshot(), "monitor": self._monitor.snapshot()}

    @exposed
    def start_monitor(self, values):
        with self._operation_lock:
            client = self._require_client()
            if any(job["kind"] == "monitor" for job in self._active_jobs()):
                raise ValueError("资源监控已在运行或正在生成报告")
            settings = self._settings.save(values)
            identity = dict(self._connection)
            job = self._new_job("CPU 与内存监控", "monitor")
            report_id = datetime.now().strftime("%Y%m%d_%H%M%S_") + job["id"][:10]
            root = Path(settings["local_results"]).expanduser().resolve() / "resources"
            try:
                record = self._reports.create({"id": report_id, "name": "CPU 与内存监控", "kind": "monitor", "local_only": True,
                    "time": datetime.now().astimezone().isoformat(), "host": identity["host"], "port": identity["port"], "username": identity["username"],
                    "local_root": str(root), "local_dir": str(root / report_id), "status": "queued", "images": [], "error": "", "execution_status": None})
            except Exception as error:
                with self._lock:
                    job.update(status="failed", error=str(error))
                raise
            job.update(report_id=report_id, path=record["local_dir"])
            self._monitor.prepare(job, record)
            def set_status(status, error=""):
                with self._lock:
                    if job["cancel"].is_set() and status in ("queued", "running"):
                        status = "stopping"
                    job.update(status=status, error=error)
            def worker():
                try:
                    self._monitor.run(client, job, record, settings, set_status)
                except Exception as error:
                    set_status("failed", str(error))
                    self._monitor.update(status="failed", error=str(error))
                    self._log("error", f"资源监控：{error}")
                finally:
                    with self._lock:
                        job["elapsed"] = time.monotonic() - job["started"]
            job["thread"] = threading.Thread(target=worker, daemon=True, name="monitor-" + job["id"])
            job["thread"].start()
            return self._job_snapshot(job)

    @exposed
    def connect(self, values, password="", approved=None):
        with self._operation_lock:
            if self._active_jobs():
                raise ValueError("请先停止远端任务并完成传输，再切换连接")
            settings = self._settings.validated(values)
            # A bridge caller cannot bypass the previously displayed fingerprint.
            trust_identity = (settings["host"].strip(), settings["port"], approved)
            if approved and trust_identity != self._pending_trust:
                raise ValueError("主机信任请求已失效，请重新连接并核对指纹")
            with self._connection_lock:
                if self._client:
                    self._client.close()
                    self._client = None
                self._connection["status"] = "connecting"
            try:
                client = connect_client(settings, password, self._settings.directory / "known_hosts", approved,
                    on_host_key_change=lambda identity, old, new: self._log("ssh", f"已自动更新 SSH 主机指纹：{identity}\n旧指纹：{old}\n新指纹：{new}"))
            except UntrustedHost as error:
                with self._connection_lock:
                    self._connection["status"] = "disconnected"
                self._pending_trust = (settings["host"].strip(), settings["port"], fingerprint(error.key))
                return {"trust_required": True, "host": error.hostname, "algorithm": error.key.get_name(), "fingerprint": fingerprint(error.key)}
            except Exception:
                with self._connection_lock:
                    self._connection["status"] = "disconnected"
                self._pending_trust = None
                raise
            with self._connection_lock:
                self._client = client
                self._connection = {"status": "connected", "host": settings["host"], "port": settings["port"], "username": settings["username"],
                                    "fingerprint": fingerprint(client.get_transport().get_remote_server_key())}
            self._pending_trust = None
            self._settings.save(settings)
            self._log("ssh", f"已连接 {settings['username']}@{settings['host']}:{settings['port']}")
            return {"trust_required": False, "connection": dict(self._connection)}

    @exposed
    def disconnect(self):
        with self._operation_lock:
            if self._active_jobs():
                raise ValueError("请先停止远端任务并完成传输，再断开连接")
            with self._connection_lock:
                if self._client:
                    self._client.close()
                self._client = None
                self._connection["status"] = "disconnected"
            self._log("ssh", "SSH 已主动断开")

    @exposed
    def list_remote(self, path):
        client = self._require_client()
        path = remote_path(path)
        with client.open_sftp() as sftp:
            sftp.get_channel().settimeout(20)
            items = sftp.listdir_attr(path)
            return {"path": path, "items": sorted([
                {"name": item.filename, "directory": stat.S_ISDIR(item.st_mode), "symlink": stat.S_ISLNK(item.st_mode),
                 "size": item.st_size, "modified": item.st_mtime} for item in items
            ], key=lambda item: (not item["directory"], item["name"].casefold()))}

    def _start_remote(self, command, name, kind, settings, environment=True, owns_screen=False, prepare=None, finalize=None, report_id=None, script_id=None):
        client = self._require_client()
        full_command = shell_command(command, settings, environment)
        job = self._new_job(name, kind)
        job["command"] = command
        job["owns_screen"] = owns_screen
        if report_id:
            job["report_id"] = report_id
        if script_id:
            job["script_id"] = script_id
        def worker():
            channel = None
            try:
                if job["cancel"].is_set():
                    raise Cancelled("任务在执行前已取消")
                if prepare:
                    prepare(client, job)
                if job["cancel"].is_set():
                    raise Cancelled("任务在执行前已取消")
                channel = client.get_transport().open_session(timeout=15)
                channel.get_pty(term="xterm", width=160, height=40)
                channel.exec_command(full_command)
                channel.settimeout(1)
                with self._lock:
                    job["channel"] = channel
                    job["status"] = "stopping" if job["cancel"].is_set() else "running"
                self._log(name, "$ " + (full_command if kind == "recorder" else command))
                decoder = codecs.getincrementaldecoder("utf-8")("replace")
                interrupted = False
                notice_at = None
                while True:
                    if job["cancel"].is_set() and not interrupted:
                        channel.sendall(b"\x03")
                        interrupted = True
                        notice_at = time.monotonic() + REMOTE_STOP_NOTICE_SECONDS
                        self._log(name, "已发送一次 Ctrl+C，等待远端收尾并保存数据")
                    if notice_at is not None and time.monotonic() >= notice_at:
                        self._log(name, "远端尚未退出，继续等待收尾；请查看远端输出确认进度")
                        notice_at = None
                    if channel.recv_ready():
                        self._log(name, decoder.decode(channel.recv(32768)))
                    elif channel.exit_status_ready():
                        break
                    elif not client.get_transport() or not client.get_transport().is_active():
                        raise ConnectionError("SSH 断开，远端进程状态未知；请重连后核实")
                    else:
                        time.sleep(0.05)
                self._log(name, decoder.decode(b"", final=True))
                code = channel.recv_exit_status()
                with self._lock:
                    job["exit_code"] = code
                    if code == -1:
                        job["status"] = "failed"
                        job["error"] = "远端未返回退出状态，不能确认数据已保存"
                    elif interrupted and code in (0, 130, 143):
                        job["status"] = "stopped"
                    else:
                        job["status"] = "completed" if code == 0 else "failed"
                        if code != 0:
                            job["error"] = f"远端命令退出码 {code}"
                            if kind == "recorder" and code in (74, 75):
                                job["error"] = ("导航录制前检查或录制脚本失败；请查看远端日志并核对环境、话题映射与附加节点要求" if code == 74 else
                                                "导航录制或数据核验失败，不能认定录到了有效数据；请保留 bag/ 和 session.log")
                    if finalize and code != -1:
                        job["execution_status"] = job["status"]
                        job["status"] = "collecting"
                        job["cancel"].clear()
                self._log(name, f"远端命令已退出，退出码 {code}；数据保存结果以远端日志为准")
                if kind == "recorder" and code in (74, 75):
                    self._log("error", job["error"])
            except Cancelled as error:
                with self._lock:
                    job.update(status="cancelled", error=str(error))
            except Exception as error:
                with self._lock:
                    job.update(status="failed", error=str(error))
                self._log("error", f"{name}：{error}")
            finally:
                if channel:
                    channel.close()
                with self._lock:
                    job["elapsed"] = time.monotonic() - job["started"]
                    job["channel"] = None
                if owns_screen:
                    self._screen.stop(wait=True)
                if finalize:
                    try:
                        finalize(client, job)
                    except Exception as error:
                        with self._lock:
                            job.update(status="failed", error=str(error))
                        self._log("error", f"{name}结果收集失败：{error}")
                with self._lock:
                    job["elapsed"] = time.monotonic() - job["started"]
        job["thread"] = threading.Thread(target=worker, name="ssh-" + job["id"], daemon=True)
        job["thread"].start()
        return self._job_snapshot(job)

    @exposed
    def start_recording(self, values):
        with self._operation_lock:
            self._require_client()
            if any(job["kind"] == "recorder" for job in self._active_jobs()):
                raise ValueError("导航数据已在录制")
            settings = self._settings.save(values)
            recorder_command(settings)
            source = self._bundle / "scripts/resources/navdesk_recording_check.py"
            if not source.is_file():
                raise ValueError("随软件附带的导航录制核验脚本不存在")
            deployment = posixpath.join(remote_path(settings["remote_scripts"]), "navdesk_recording_checks", uuid.uuid4().hex)
            helper = posixpath.join(deployment, source.name)
            command = checked_recorder_command(settings, helper, posixpath.join(deployment, "state.json"))
            def prepare(client, job):
                self._log("sftp", "正在上传本次导航录制核验脚本")
                with self._sftp_slot(job["cancel"]), client.open_sftp() as sftp:
                    sftp.get_channel().settimeout(20)
                    upload(sftp, [source], deployment, job["cancel"], lambda done, total, path: None)
            screen_started = False
            if settings["sync_screen"]:
                self._screen.start(settings["local_output"], settings["label"], settings["fps"], settings["all_screens"], settings["screen_resolution"],
                                   settings["screen_encoder"], settings["screen_quality"], settings["screen_audio"], settings["screen_cursor"])
                screen_started = True
            try:
                result = self._start_remote(command, "导航数据录制", "recorder", settings, owns_screen=screen_started, prepare=prepare)
            except Exception:
                if screen_started:
                    self._screen.stop(wait=True)
                raise
            self._log("system", "已发起导航录制前检查；使用 SSH 交互式登录环境，不强制覆盖 DDS 配置；话题未出现时等待导航数据，停止后核验 bag 消息数" + ("；屏幕与导航并行录制，不是硬件时间同步" if screen_started else ""))
            return result

    @exposed
    def run_preset(self, preset_id, values):
        with self._operation_lock:
            settings = self._settings.save(values)
            item = next((item for item in settings["presets"] if item["id"] == preset_id), None)
            if not item:
                raise ValueError("快捷命令不存在")
            if any(job["name"] == item["name"] for job in self._active_jobs()):
                raise ValueError("此命令已经运行，请先停止")
            original = next((entry for entry in DEFAULTS["presets"] if entry["id"] == preset_id), None)
            if preset_id in SCRIPTS and original and item["command"] == original["command"]:
                return self._run_script(preset_id, settings, item["environment"])
            return self._start_remote(preset_command(item, settings), item["name"], "command", settings, item["environment"])

    @exposed
    def run_script(self, script_id, values):
        with self._operation_lock:
            self._require_client()
            settings = self._settings.save(values)
            return self._run_script(script_id, settings)

    def _run_script(self, script_id, settings, environment=True):
        self._require_client()
        if script_id not in SCRIPTS:
            raise ValueError("测试脚本不存在")
        script = SCRIPTS[script_id]
        if any(job["name"] == script["name"] for job in self._active_jobs()):
            raise ValueError("此测试脚本已经运行或正在收集结果")
        source = self._bundle / "scripts" / script["file"]
        if not source.is_file():
            raise ValueError("随软件附带的测试脚本不存在")
        report_id = datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:10]
        remote_dir = posixpath.join(remote_path(settings["remote_output"]), "metrics", report_id)
        deployment = posixpath.join(remote_path(settings["remote_scripts"]), "navdesk_runs", report_id)
        local_root = Path(settings["local_results"]).expanduser().resolve()
        local_root.mkdir(parents=True, exist_ok=True)
        connection = dict(self._connection)
        record = self._reports.create({"id": report_id, "name": script["name"], "script_id": script_id,
            "time": datetime.now().astimezone().isoformat(), "host": connection["host"], "port": connection["port"], "username": connection["username"],
            "status": "queued", "remote_dir": remote_dir, "local_root": str(local_root), "local_dir": str(local_root / report_id),
            "images": [], "error": "", "execution_status": None})
        arguments = [*script["interpreter"], posixpath.join(deployment, source.name),
                     "--duration", format(settings["script_duration"], ".15f").rstrip("0").rstrip(".") or "0",
                     "--output-dir", remote_dir]
        # Cruise scripts otherwise auto-detect a domain instead of using the prelude.
        if environment and settings["domain_id"] and script_id in ("cruise_goal", "cruise_path"):
            arguments.extend(["--domain-id", settings["domain_id"]])
        command = shlex.join(arguments)
        def prepare(client, job):
            self._log("sftp", f"正在上传本次测试脚本：{source.name}")
            with self._sftp_slot(job["cancel"]), client.open_sftp() as sftp:
                sftp.get_channel().settimeout(20)
                upload(sftp, [source], deployment, job["cancel"], lambda done, total, path: None)
            self._reports.update(report_id, status="running")
        def finalize(client, job):
            if not job.get("execution_status"):
                self._reports.update(report_id, status=job["status"], error=job["error"] or "远端未确认退出，不自动下载可能仍在写入的结果")
                return
            self._reports.update(report_id, execution_status=job["execution_status"], exit_code=job["exit_code"], execution_error=job["error"])
            self._collect_report(client, job, self._reports.get(report_id))
        try:
            return self._start_remote(command, script["name"], "script", settings, environment,
                                      prepare=prepare, finalize=finalize, report_id=report_id, script_id=script_id)
        except Exception as error:
            self._reports.update(record["id"], status="failed", error=str(error))
            raise

    def _collect_report(self, client, job, record, retry=False):
        report_id = record["id"]
        execution = job.get("execution_status") or record.get("execution_status")
        destination = Path(record["local_root"])
        if retry:
            destination = destination / "retries" / uuid.uuid4().hex[:12]
        try:
            destination.mkdir(parents=True, exist_ok=True)
            self._reports.update(report_id, status="collecting", error="")
            self._log("sftp", f"正在下载本次测试结果：{record['remote_dir']}")
            with self._sftp_slot(job["cancel"]), client.open_sftp() as sftp:
                sftp.get_channel().settimeout(20)
                def progress(done, total, path):
                    with self._lock:
                        job.update(done=done, total=total, path=path)
                local_dir = download(sftp, record["remote_dir"], destination, job["cancel"], progress)
            images = self._reports.scan_images(local_dir)
            report_status = "partial" if execution == "failed" else "completed"
            self._reports.update(report_id, status=report_status, local_dir=local_dir, images=images,
                                 error=record.get("execution_error", job.get("error", "")) if report_status == "partial" else "")
            with self._lock:
                job.update(status=execution, path=local_dir)
            self._log("results", f"本地结果已保存：{local_dir}；{len(images)} 张图片" + ("；远端执行异常，结果可能不完整" if report_status == "partial" else ""))
            if not images:
                self._log("error", "本次结果目录没有生成 PNG/JPEG 图片，请检查远端输出和绘图库依赖")
        except Exception as error:
            status = "cancelled" if isinstance(error, Cancelled) else "failed"
            self._reports.update(report_id, status=status, error=str(error))
            with self._lock:
                job.update(status=status, error=str(error))
            self._log("error", f"本次结果下载未完成：{error}；可重新下载，不会重新执行脚本")

    @exposed
    def retry_report(self, report_id):
        with self._operation_lock:
            report = self._reports.get(report_id)
            if report.get("local_only"):
                raise ValueError("资源报告已保存在本机，不需要从机器人下载")
            client = self._require_client()
            if not report.get("execution_status"):
                raise ValueError("未确认远端脚本退出，请先核实远端状态，不能自动下载")
            identity = (self._connection["host"], self._connection["port"], self._connection["username"])
            if identity != (report["host"], report["port"], report["username"]):
                raise ValueError("请连接生成本次结果的同一主机、端口和账号")
            if any(job.get("report_id") == report_id for job in self._active_jobs()):
                raise ValueError("该测试仍在运行或收集结果")
            job = self._new_job("重新下载：" + report["name"], "script")
            job.update(report_id=report_id, status="collecting", execution_status=report["execution_status"])
            def worker():
                self._collect_report(client, job, report, retry=True)
                with self._lock:
                    job["elapsed"] = time.monotonic() - job["started"]
            job["thread"] = threading.Thread(target=worker, daemon=True, name="results-" + job["id"])
            job["thread"].start()
            return self._job_snapshot(job)

    @exposed
    def report_image(self, report_id, index=0):
        try:
            return self._reports.image_data(report_id, index)
        except FileNotFoundError:
            self._reports.invalidate()
            return {"missing": True}

    @exposed
    def open_report_image(self, report_id, index=0):
        try:
            os.startfile(str(self._reports.image_path(report_id, index)))
        except FileNotFoundError:
            self._reports.invalidate()
            return {"missing": True}

    @exposed
    def open_report_folder(self, report_id):
        path = Path(self._reports.get(report_id)["local_dir"])
        if not path.is_dir():
            raise ValueError("本次结果尚未下载到本机")
        os.startfile(str(path.resolve()))

    @exposed
    def run_command(self, command, use_environment, values):
        with self._operation_lock:
            settings = self._settings.save(values)
            return self._start_remote(command, "自定义命令", "command", settings, bool(use_environment))

    @exposed
    def stop_job(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job["status"] not in ACTIVE:
                return None
            if job["status"] == "exporting":
                return self._job_snapshot(job)
            # Only the worker sends Ctrl+C; repeated requests must not interrupt cleanup.
            job["cancel"].set()
            job["status"] = "stopping"
            if job["kind"] == "monitor":
                self._monitor.update(status="stopping")
            return self._job_snapshot(job)

    @exposed
    def start_screen(self, values):
        with self._operation_lock:
            if any(job.get("owns_screen") for job in self._active_jobs()):
                raise ValueError("同步录制任务尚未结束，不能另起录屏")
            settings = self._settings.save(values)
            label = settings["label"].strip()
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", label):
                raise ValueError("录制标签只能包含字母、数字、下划线、点或短横线")
            return self._screen.start(settings["local_output"], label, settings["fps"], settings["all_screens"], settings["screen_resolution"],
                                      settings["screen_encoder"], settings["screen_quality"], settings["screen_audio"], settings["screen_cursor"])

    @exposed
    def stop_screen(self):
        return self._screen.stop()

    @exposed
    def open_recording(self):
        screen = self._screen.snapshot()
        path = Path(screen["path"])
        if screen["status"] not in ("completed", "failed") or not path.is_file() or path.suffix.lower() != ".mp4":
            raise ValueError("录屏文件尚未保存完成")
        os.startfile(str(path.resolve()))

    @exposed
    def minimize_window(self):
        if not self._window:
            raise ValueError("本机窗口尚未准备就绪")
        if self._floating:
            self._floating.hide()
        self._window.minimize()

    @exposed
    def show_widget(self, values):
        if not self._window or not self._floating:
            raise ValueError("快捷挂件尚未准备就绪")
        self._floating.show(values)

    def _start_transfer(self, name, operation):
        client = self._require_client()
        if any(job["kind"] == "transfer" for job in self._active_jobs()):
            raise ValueError("已有文件正在传输，请等待或取消")
        job = self._new_job(name, "transfer")
        def worker():
            try:
                with self._sftp_slot(job["cancel"]), client.open_sftp() as sftp:
                    sftp.get_channel().settimeout(20)
                    with self._lock:
                        job["status"] = "stopping" if job["cancel"].is_set() else "running"
                    def progress(done, total, path):
                        with self._lock:
                            job.update(done=done, total=total, path=path)
                    result = operation(sftp, job["cancel"], progress)
                    with self._lock:
                        job.update(status="completed", path=result)
                    self._log("sftp", f"{name}完成：{result}")
            except Cancelled as error:
                with self._lock:
                    job.update(status="cancelled", error=str(error))
                self._log("sftp", "传输已取消；已完成的文件保留，临时文件已清理")
            except Exception as error:
                with self._lock:
                    job.update(status="failed", error=str(error))
                self._log("error", f"{name}失败：{error}")
            finally:
                with self._lock:
                    job["elapsed"] = time.monotonic() - job["started"]
        job["thread"] = threading.Thread(target=worker, name="sftp-" + job["id"], daemon=True)
        job["thread"].start()
        return self._job_snapshot(job)

    @exposed
    def download_path(self, source, destination):
        source = remote_path(source)
        if not Path(destination).is_dir():
            raise ValueError("请选择本地下载目录")
        with self._operation_lock:
            output = remote_path(self._settings.value["remote_output"])
            overlaps_output = source == output or source.startswith(output + "/") or output.startswith(source.rstrip("/") + "/")
            if overlaps_output and any(job["kind"] == "recorder" for job in self._active_jobs()):
                raise ValueError("请先停止导航录制并等待远端退出，再下载正在写入的数据目录")
            return self._start_transfer("下载", lambda sftp, cancel, progress: download(sftp, source, destination, cancel, progress))

    @exposed
    def upload_paths(self, sources, destination):
        destination = remote_path(destination)
        if not isinstance(sources, list) or not sources:
            raise ValueError("请选择上传文件或目录")
        with self._operation_lock:
            return self._start_transfer("上传", lambda sftp, cancel, progress: upload(sftp, sources, destination, cancel, progress))

    @exposed
    def deploy_scripts(self, values):
        settings = self._settings.save(values)
        destination = remote_path(settings["remote_scripts"])
        sources = [self._bundle / "scripts" / "navigation", self._bundle / "scripts" / "cruise"]
        if not all(path.is_dir() for path in sources):
            raise ValueError("未找到随软件附带的监控脚本")
        with self._operation_lock:
            return self._start_transfer("部署监控脚本", lambda sftp, cancel, progress: upload(sftp, sources, destination, cancel, progress))

    @exposed
    def choose_path(self, kind):
        if not self._window:
            raise ValueError("本机窗口尚未准备就绪")
        if kind in ("folder", "upload_folder"):
            result = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        elif kind == "key":
            result = self._window.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=False)
        elif kind == "files":
            result = self._window.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=True)
        else:
            raise ValueError("不支持的文件选择方式")
        return list(result or [])

    @exposed
    def open_local(self, target):
        allowed = {"recordings": Path(self._settings.value["local_output"]), "logs": self._log_path.parent,
                   "config": self._settings.directory, "results": Path(self._settings.value["local_results"])}
        if target not in allowed:
            raise ValueError("不支持的本地位置")
        path = allowed[target].expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(str(path))

    def _on_closing(self):
        if self._allow_close:
            return True
        active = bool(self._active_jobs()) or self._screen.snapshot()["status"] in ("starting", "recording", "stopping")
        if active and not self._closing:
            if not self._window.create_confirmation_dialog("退出二代测试工具", "仍有任务在运行。停止远端任务和电脑录屏后退出？"):
                return False
        if self._closing:
            return False
        self._closing = True
        def shutdown():
            try:
                jobs = self._active_jobs()
                for job in jobs:
                    self.stop_job(job["id"])
                self._screen.stop(wait=True)
                deadline = time.monotonic() + 20
                for job in jobs:
                    if job["thread"]:
                        job["thread"].join(max(0, deadline - time.monotonic()))
                screen_status = self._screen.snapshot()["status"]
                if self._active_jobs() or screen_status in ("starting", "recording", "stopping"):
                    self._log("error", "任务尚未停止，已取消退出。请确认远端状态后重试")
                    self._closing = False
                    return
                with self._connection_lock:
                    if self._client:
                        self._client.close()
                    self._client = None
                self._allow_close = True
                self._window.destroy()
            except Exception as error:
                self._closing = False
                self._log("error", f"退出失败：{error}")
        threading.Thread(target=shutdown, daemon=True, name="shutdown").start()
        return False
