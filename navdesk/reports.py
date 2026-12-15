import base64
import copy
import io
import json
import threading
import time
from pathlib import Path

from PIL import Image

from .config import atomic_json


SCRIPTS = {
    "navigation": {"name": "导航到点精度", "file": "navigation/goal_accuracy_test.py", "interpreter": ["python3", "-u"]},
    "cruise_goal": {"name": "巡航到点精度", "file": "cruise/goal_accuracy.sh", "interpreter": ["bash"]},
    "cruise_path": {"name": "巡航路线偏离", "file": "cruise/path_deviation.sh", "interpreter": ["bash"]},
}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}


UNCONFIRMED_EXIT_ERROR = "远端未返回退出状态，不能确认数据已保存"


def recoverable_report(record):
    return bool(not record.get("execution_status") and record.get("status") == "failed" and
                (record.get("exit_code") == -1 or record.get("error") == UNCONFIRMED_EXIT_ERROR or record.get("needs_export_verification")) and
                (record.get("exit_status_path") or record.get("script_id") in ("cruise_goal", "cruise_path")))


class ReportStore:
    def __init__(self, directory):
        self.path = Path(directory) / "reports.json"
        self.lock = threading.RLock()
        self.records = []
        self.warning = ""
        self._cache = None
        self._cache_time = 0
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(data, list) or any(not isinstance(item, dict) or not all(isinstance(item.get(key), str) for key in ("id", "name", "local_dir")) for item in data):
                    raise ValueError("结果索引格式不正确")
                self.records = data[-100:]
            except (ValueError, OSError, TypeError) as error:
                self.warning = f"本地结果索引读取失败，原文件未覆盖：{error}"

    def create(self, record):
        with self.lock:
            if any(item["id"] == record["id"] for item in self.records):
                raise ValueError("测试结果编号已存在")
            updated = (self.records + [copy.deepcopy(record)])[-100:]
            atomic_json(self.path, updated)
            self.records = updated
            self._cache = None
            return copy.deepcopy(record)

    def update(self, report_id, **values):
        with self.lock:
            updated = copy.deepcopy(self.records)
            item = next((item for item in updated if item["id"] == report_id), None)
            if item is None:
                raise ValueError("测试结果不存在")
            item.update(values)
            atomic_json(self.path, updated)
            self.records = updated
            self._cache = None
            return copy.deepcopy(item)

    def get(self, report_id):
        with self.lock:
            item = next((item for item in self.records if item["id"] == report_id), None)
            if item is None:
                raise ValueError("测试结果不存在")
            return copy.deepcopy(item)

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            if self._cache is None or now - self._cache_time >= 5:
                self._cache = [self._available_report(report) for report in reversed(self.records)]
                self._cache_time = now
            return copy.deepcopy(self._cache)

    def invalidate(self):
        with self.lock:
            self._cache = None

    def _available_report(self, record):
        report = copy.deepcopy(record)
        report["recoverable"] = recoverable_report(record)
        report.update(images=[], image_indexes=[], missing_images=0, unsafe_images=0)
        root = Path(record["local_dir"]).resolve()
        report["local_available"] = root.is_dir()
        for index, name in enumerate(record.get("images", [])):
            try:
                self._image_target(root, name)
            except FileNotFoundError:
                report["missing_images"] += 1
            except ValueError:
                report["unsafe_images"] += 1
            else:
                report["images"].append(name)
                report["image_indexes"].append(index)
        return report

    def scan_images(self, directory):
        root = Path(directory).resolve()
        images = []
        for path in root.rglob("*"):
            if path.suffix.lower() in IMAGE_SUFFIXES and path.is_file():
                if path.is_symlink() or not path.resolve().is_relative_to(root):
                    raise ValueError("结果图片包含不安全的链接路径")
                images.append(path.relative_to(root).as_posix())
        return sorted(images)

    def image_path(self, report_id, index):
        report = self.get(report_id)
        images = report.get("images", [])
        index = int(index)
        if not 0 <= index < len(images) or not isinstance(images[index], str):
            raise ValueError("结果图片页码不存在")
        root = Path(report["local_dir"]).resolve()
        return self._image_target(root, images[index])

    def _image_target(self, root, name):
        if not isinstance(name, str):
            raise ValueError("本地结果图片路径不安全")
        relative = Path(name)
        target = root / relative
        if relative.is_absolute() or not target.resolve().is_relative_to(root) or target.is_symlink() or target.suffix.lower() not in IMAGE_SUFFIXES:
            raise ValueError("本地结果图片路径不安全")
        if not target.is_file():
            raise FileNotFoundError("本地结果图片已删除或移动")
        return target

    def image_data(self, report_id, index):
        path = self.image_path(report_id, index)
        if path.stat().st_size > 30 * 1024 * 1024:
            raise ValueError("图片大于 30 MB，请使用系统图片查看器打开")
        with Image.open(path) as source:
            if source.format not in ("PNG", "JPEG") or source.width * source.height > 60_000_000:
                raise ValueError("图片格式不支持或尺寸过大，请使用系统图片查看器打开")
            dimensions = source.size
            source.thumbnail((3200, 9000))
            bitmap = source.convert("RGB")
            buffer = io.BytesIO()
            bitmap.save(buffer, format="PNG")
        return {"name": path.name, "path": str(path), "dimensions": dimensions,
                "data": "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()}
