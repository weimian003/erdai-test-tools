import copy
import ctypes
import json
import sys
import threading

import webview

from .api import exposed
from .config import DEFAULTS
from .reports import SCRIPTS


class FloatingWindow:
    def __init__(self, desktop, window):
        self._desktop = desktop
        self._main = window
        self._lock = threading.RLock()
        self._settings = None
        self._closed = False
        self._configured = False
        self.visible = False
        self._widget = webview.create_window(
            "二代测试工具 · 快捷挂件", url=str(desktop._bundle / "web" / "widget.html"),
            js_api=FloatingApi(desktop, self), width=324, height=404, min_size=(324, 404),
            resizable=False, hidden=True, frameless=True, easy_drag=False, on_top=True,
            background_color="#ffffff",
        )
        window.events.minimized += self._on_minimized
        window.events.restored += self._on_restored
        window.events.maximized += self._on_restored
        window.events.closed += self._on_closed
        self._widget.events.shown += self._configure
        self._widget.events.closing += self._on_widget_closing

    def settings(self):
        with self._lock:
            return copy.deepcopy(self._settings or self._desktop._settings.value)

    def update_settings(self, values):
        if not isinstance(values, dict):
            raise ValueError("挂件配置必须是对象")
        with self._lock:
            # Draft form values are validated by the existing action, not saved on minimize.
            self._settings = copy.deepcopy({key: values.get(key, self._desktop._settings.value[key]) for key in DEFAULTS})

    def _configure(self):
        with self._lock:
            if self._configured or self._closed:
                return
            self._configured = True
        if sys.platform == "win32":
            try:
                from System import Func, Type
                from System.Drawing import Point
                from System.Windows.Forms import Screen

                def configure():
                    native = self._widget.native
                    # Changing WinForms.ShowInTaskbar recreates the WebView2 handle.
                    user32 = ctypes.windll.user32
                    get_style = user32.GetWindowLongPtrW
                    get_style.argtypes = [ctypes.c_void_p, ctypes.c_int]
                    get_style.restype = ctypes.c_ssize_t
                    set_style = user32.SetWindowLongPtrW
                    set_style.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
                    set_style.restype = ctypes.c_ssize_t
                    handle = native.Handle.ToInt64()
                    set_style(handle, -20, (get_style(handle, -20) | 0x80) & ~0x40000)
                    area = Screen.FromControl(self._main.native).WorkingArea
                    native.Location = Point(max(area.Left, area.Right - native.Width - 20), area.Top + 40)

                self._widget.native.Invoke(Func[Type](configure))
            except Exception as error:
                self._desktop._log("error", f"挂件初始位置设置失败：{error}")

    def _on_minimized(self):
        with self._lock:
            if self._closed or self._desktop._closing:
                return
            try:
                values = self._main.evaluate_js("window.navdeskWidgetSettings ? window.navdeskWidgetSettings() : null")
                if values is not None:
                    self.update_settings(values)
            except Exception as error:
                self._desktop._log("error", f"挂件读取当前参数失败，使用上次配置：{error}")
            self.visible = True
            self._widget.show()
            self._widget.run_js("window.refreshWidget && window.refreshWidget()")

    def _on_restored(self):
        with self._lock:
            if not self._closed:
                self.visible = False
                self._widget.hide()

    def restore(self, view="overview"):
        if view not in ("overview", "monitor", "scripts", "files", "commands", "settings"):
            raise ValueError("不支持的窗口页面")
        with self._lock:
            if self._closed:
                raise ValueError("软件正在退出")
            self.visible = False
            self._widget.hide()
            self._main.restore()
            self._main.show()
            self._main.run_js(f"window.navdeskShowView && window.navdeskShowView({json.dumps(view)})")

    def _on_widget_closing(self):
        if self._closed:
            return True
        # Closing the shortcut surface must never stop a recording or close the app.
        threading.Thread(target=self.restore, daemon=True, name="restore-main").start()
        return False

    def _on_closed(self):
        with self._lock:
            self._closed = True
            self.visible = False
        self._widget.destroy()


class FloatingApi:
    def __init__(self, desktop, controller):
        self._desktop = desktop
        self._controller = controller
        self._log = desktop._log

    @exposed
    def poll(self):
        if not self._controller.visible:
            return {"visible": False}
        result = self._desktop.poll(self._desktop._sequence)
        if not result["ok"]:
            raise ValueError(result["error"])
        data = result["data"]
        monitor = data["monitor"]
        return {"visible": True, "connection": data["connection"], "jobs": data["jobs"],
                "screen": {key: value for key, value in data["screen"].items() if key != "preview"},
                "monitor": {key: monitor.get(key) for key in ("status", "latest", "sample_count", "error")},
                "settings": self._controller.settings(), "scripts": [{"id": key, "name": value["name"]} for key, value in SCRIPTS.items()],
                "closing": data["closing"]}

    @exposed
    def restore(self, view="overview"):
        self._controller.restore(view)

    @exposed
    def execute(self, action, script_id=None):
        with self._desktop._operation_lock:
            if self._desktop._closing:
                raise ValueError("正在停止任务并退出，请稍候")
            settings = self._controller.settings()
            starts = {"navigation": self._desktop.start_recording, "screen": self._desktop.start_screen,
                      "monitor": self._desktop.start_monitor}
            if action in starts:
                result = starts[action](settings)
            elif action == "script":
                result = self._desktop.run_script(script_id, settings)
            elif action in ("stop-navigation", "stop-monitor", "stop-script"):
                kind = {"stop-navigation": "recorder", "stop-monitor": "monitor", "stop-script": "script"}[action]
                job = next((job for job in self._desktop._active_jobs() if job["kind"] == kind and
                            (kind != "script" or job.get("script_id") == script_id)), None)
                if job is None or job["status"] in ("stopping", "exporting"):
                    return None
                result = self._desktop.stop_job(job["id"])
            elif action == "stop-screen":
                result = self._desktop.stop_screen()
            elif action == "results":
                result = self._desktop.open_local("results")
            else:
                raise ValueError("不支持的挂件操作")
            if not result["ok"]:
                raise ValueError(result["error"])
            return result.get("data")
