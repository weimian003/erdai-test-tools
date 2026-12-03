import base64
import ctypes
import io
import json
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import uuid
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

from PIL import Image

START_TIMEOUT = 15
STOP_TIMEOUT = 15
RESOLUTIONS = {"original": None, "1080p": (1920, 1080), "720p": (1280, 720)}
ERRORS = {
    "unsupported-windows": "原生录屏需要 Windows 10 1903 或更新版本",
    "encoder-unavailable": "H.264 编码器不可用，请更新显卡驱动或切换为软件编码",
    "audio-unavailable": "系统音频设备不可用，请关闭系统声音录制后重试",
    "capture-create-failed": "Windows 屏幕采集启动失败，请检查桌面与显示器状态",
    "capture-closed": "被录制的显示器已关闭，录屏已停止",
    "display-changed": "显示器或分辨率发生变化，录屏已停止，请重新开始",
    "session-locked": "Windows 已锁屏，录屏已停止并保留已有画面",
    "system-suspend": "电脑进入睡眠，录屏已停止并保留已有画面",
    "gpu-lost": "显卡设备不可用，录屏已停止，请检查驱动后重试",
    "output-exists": "录屏文件已存在，拒绝覆盖",
    "no-monitor": "没有可录制的显示器",
    "desktop-too-large": "全部显示器的合并尺寸超出 16384 像素，请只录制主显示器",
    "too-many-monitors": "最多同时录制 16 台显示器",
    "first-frame-timeout": "Windows 未返回屏幕画面，请检查桌面状态",
    "hresult": "Windows 采集或编码失败，请检查磁盘空间、显卡驱动或尝试软件编码",
}


def output_dimensions(source, resolution):
    if resolution not in RESOLUTIONS:
        raise ValueError("不支持的录屏分辨率")
    width, height = source
    limit = RESOLUTIONS[resolution]
    if limit:
        scale = min(1, limit[0] / width, limit[1] / height)
        return max(2, int(width * scale) // 2 * 2), max(2, int(height * scale) // 2 * 2)
    return width + width % 2, height + height % 2


class StopSignal:
    def __init__(self):
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        self.kernel.CreateEventW.restype = wintypes.HANDLE
        self.kernel.SetEvent.argtypes = [wintypes.HANDLE]
        self.kernel.SetEvent.restype = wintypes.BOOL
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.restype = wintypes.BOOL
        self.name = "Local\\NavTestDesk.Screen." + uuid.uuid4().hex
        self.handle = self.kernel.CreateEventW(None, True, False, self.name)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def set(self):
        if self.handle:
            self.kernel.SetEvent(self.handle)

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


class ScreenRecorder:
    def __init__(self, logger, bundle=None):
        self.log = logger
        root = Path(bundle or Path(__file__).resolve().parent.parent)
        self.helper = root / "native" / "bin" / "NavDeskRecorder.exe"
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.ready = threading.Event()
        self.thread = None
        self.signal = None
        self.process = None
        self.startup_error = ""
        self.state = {"status": "idle", "path": "", "elapsed": 0, "frames": 0, "error": "", "preview": "", "engine": "wcap"}

    def snapshot(self):
        with self.lock:
            result = dict(self.state)
            if result["status"] in ("starting", "recording", "stopping"):
                result["elapsed"] = round(time.monotonic() - self.started, 1)
            path = Path(result["path"]) if result["path"] else None
            try:
                result["size_bytes"] = path.stat().st_size if path and path.is_file() else 0
            except OSError:
                result["size_bytes"] = 0
            return result

    def start(self, directory, label, fps, all_screens, resolution="original", encoder="auto", quality="balanced", audio=False, cursor=True):
        if resolution not in RESOLUTIONS or encoder not in ("auto", "software") or quality not in ("compact", "balanced", "high"):
            raise ValueError("不支持的录屏分辨率、编码模式或画质")
        if not isinstance(fps, int) or not 1 <= fps <= 60:
            raise ValueError("录屏帧率必须在 1 到 60 之间")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", label):
            raise ValueError("录制标签只能包含字母、数字、下划线、点或短横线")
        if not all(isinstance(value, bool) for value in (all_screens, audio, cursor)):
            raise ValueError("录屏范围、声音与鼠标设置必须是布尔值")
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ValueError("电脑屏幕已在录制")
            if not self.helper.is_file():
                raise RuntimeError("原生录屏引擎缺失，请运行 native/build.cmd 或使用完整新版 EXE")
            root = Path(directory).expanduser().resolve()
            root.mkdir(parents=True, exist_ok=True)
            path = root / f"{datetime.now():%Y%m%d_%H%M%S_%f}_{label}.mp4"
            self.signal = StopSignal()
            self.stop_event.clear()
            self.ready.clear()
            self.startup_error = ""
            self.started = time.monotonic()
            self.state = {"status": "starting", "path": str(path), "elapsed": 0, "frames": 0, "error": "", "preview": "",
                          "engine": "wcap", "codec": "H.264", "fps": fps, "audio": audio, "cursor": cursor,
                          "resolution": resolution, "quality": quality, "encoder": encoder, "dropped_frames": 0, "video_seconds": 0}
            self.thread = threading.Thread(target=self._record, args=(path, fps, all_screens, resolution, encoder, quality, audio, cursor),
                                           daemon=True, name="native-screen-recorder")
            self.thread.start()
        if not self.ready.wait(START_TIMEOUT):
            with self.lock:
                self.startup_error = "屏幕采集启动超时"
                self.state.update(status="stopping", error=self.startup_error)
                self.stop_event.set()
                if self.signal:
                    self.signal.set()
            raise RuntimeError(self.startup_error)
        result = self.snapshot()
        if result["status"] == "failed":
            raise RuntimeError(result["error"])
        if result["status"] != "recording":
            raise RuntimeError("屏幕录制在启动完成前已停止")
        return result

    def stop(self, wait=False):
        with self.lock:
            if self.thread and self.thread.is_alive():
                self.state["status"] = "stopping"
                self.stop_event.set()
                if self.signal:
                    self.signal.set()
            thread = self.thread
        if wait and thread:
            thread.join(STOP_TIMEOUT + 3)
        return self.snapshot()

    def _read_event(self, event, preview):
        kind = event.get("event")
        if kind == "ready":
            dimensions = event["dimensions"]
            source = event["source_dimensions"]
            if any(not isinstance(size, list) or len(size) != 2 or any(not isinstance(n, int) or not 1 <= n <= 16384 for n in size) for size in (dimensions, source)):
                raise RuntimeError("原生录屏返回无效尺寸")
            with self.lock:
                self.started = time.monotonic()
                self.state.update(dimensions=dimensions, source_dimensions=source, hardware=event["hardware"], bitrate_kbps=event["bitrate_kbps"],
                                  status="stopping" if self.stop_event.is_set() else "recording")
                self.ready.set()
            mode = "硬件 H.264" if event["hardware"] else "软件 H.264"
            self.log("screen", f"开始录屏：{self.state['path']} ({dimensions[0]}x{dimensions[1]}, {self.state['fps']} fps；wcap / {mode})")
        elif kind in ("stats", "completed"):
            with self.lock:
                for key in ("frames", "dropped_frames", "video_seconds"):
                    self.state[key] = event.get(key, self.state[key])
        elif kind == "preview":
            try:
                with Image.open(preview) as source:
                    image = source.convert("RGB")
                    buffer = io.BytesIO()
                    image.save(buffer, "JPEG", quality=70)
                with self.lock:
                    self.state["preview"] = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()
            except (OSError, ValueError):
                pass
        elif kind == "warning" and event.get("code") == "software-fallback":
            self.log("screen", "硬件编码器不可用，已自动切换为 Windows 软件 H.264 编码")
        elif kind == "error":
            error = ERRORS.get(event.get("code"), "原生录屏失败：" + str(event.get("code", "unknown")))
            if event.get("hresult"):
                error += " (" + event["hresult"] + ")"
            with self.lock:
                self.state["error"] = error

    def _record(self, path, fps, all_screens, resolution, encoder, quality, audio, cursor):
        completed = False
        process = None
        reader = None
        control = None
        error = ""
        try:
            control = tempfile.TemporaryDirectory(prefix="navdesk-screen-")
            preview = Path(control.name) / "preview.bmp"
            limit = RESOLUTIONS[resolution] or (0, 0)
            command = [str(self.helper), "--output", str(path), "--stop-event", self.signal.name, "--preview", str(preview),
                       "--fps", str(fps), "--max-width", str(limit[0]), "--max-height", str(limit[1]),
                       "--encoder", encoder, "--quality", str(("compact", "balanced", "high").index(quality)),
                       "--all-screens", str(int(all_screens)), "--audio", str(int(audio)), "--cursor", str(int(cursor)),
                       "--parent-pid", str(os.getpid())]
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            with self.lock:
                self.process = process
            events = queue.Queue()
            def read_output():
                try:
                    for line in process.stdout:
                        events.put(line)
                finally:
                    events.put(None)
            reader = threading.Thread(target=read_output, daemon=True, name="screen-status-reader")
            reader.start()
            stopping_at = None
            while True:
                if self.stop_event.is_set():
                    self.signal.set()
                    stopping_at = stopping_at or time.monotonic()
                    if time.monotonic() - stopping_at > STOP_TIMEOUT and process.poll() is None:
                        error = "原生编码器停止超时，已终止本次录屏进程；保留的片段可能不完整"
                        process.kill()
                try:
                    line = events.get(timeout=.2)
                except queue.Empty:
                    if process.poll() is not None and reader and not reader.is_alive():
                        break
                    continue
                if line is None:
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    if line.strip():
                        self.log("screen", line.strip()[:2000])
                    continue
                self._read_event(event, preview)
                if event.get("event") == "completed":
                    completed = True
            code = process.wait(timeout=STOP_TIMEOUT)
            with self.lock:
                error = error or self.startup_error or self.state["error"]
            if code and not error:
                error = f"原生录屏进程异常退出 ({code})，请检查显卡驱动或尝试软件编码"
            if not completed and not error:
                error = "原生录屏未确认文件保存完成"
            if not self.state["frames"] and not error:
                error = "屏幕录制在首帧写入前已停止"
            if (not path.is_file() or path.stat().st_size < 100) and not error:
                error = "录屏输出文件不存在或为空"
        except Exception as exception:
            error = self.startup_error or str(exception)
        finally:
            if process and process.poll() is None:
                self.signal.set()
                try:
                    process.wait(timeout=STOP_TIMEOUT)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            if reader:
                reader.join(2)
            if process and process.stdout:
                process.stdout.close()
            if control:
                try:
                    control.cleanup()
                except OSError as exception:
                    self.log("error", f"录屏临时预览清理失败：{exception}")
            elapsed = time.monotonic() - self.started
            with self.lock:
                error = error or self.startup_error
                self.state.update(status="failed" if error else "completed", error=error, elapsed=round(elapsed, 1))
                self.process = None
                if self.signal:
                    self.signal.close()
                    self.signal = None
            final = self.snapshot()
            if error:
                self.log("error", f"录屏异常结束：{error}；已有文件：{path}")
            else:
                self.log("screen", f"录屏已保存：{path}；视频 {final['video_seconds']:.1f} 秒，{final['size_bytes'] / 1048576:.1f} MB")
                if final.get("dropped_frames", 0):
                    self.log("screen", f"编码器丢弃了 {final['dropped_frames']} 帧，视频仍按实际时间保存；可降低分辨率或帧率")
            self.ready.set()
