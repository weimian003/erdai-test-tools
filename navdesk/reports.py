import base64
import copy
import io
import json
import threading
from pathlib import Path

from PIL import Image

from .config import atomic_json


SCRIPTS = {
    "navigation": {"name": "导航到点精度", "file": "navigation/goal_accuracy_test.py", "interpreter": ["python3", "-u"]},
    "cruise_goal": {"name": "巡航到点精度", "file": "cruise/goal_accuracy.sh", "interpreter": ["bash"]},
    "cruise_path": {"name": "巡航路线偏离", "file": "cruise/path_deviation.sh", "interpreter": ["bash"]},
}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}


class ReportStore:
    def __init__(self, directory):
        self.path = Path(directory) / "reports.json"
        self.lock = threading.RLock()
        self.records = []
        self.warning = ""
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
            return copy.deepcopy(item)

    def get(self, report_id):
        with self.lock:
            item = next((item for item in self.records if item["id"] == report_id), None)
            if item is None:
                raise ValueError("测试结果不存在")
            return copy.deepcopy(item)

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(list(reversed(self.records)))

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
        relative = Path(images[index])
        target = root / relative
        if relative.is_absolute() or not target.resolve().is_relative_to(root) or target.is_symlink() or not target.is_file() or target.suffix.lower() not in IMAGE_SUFFIXES:
            raise ValueError("本地结果图片不存在或路径不安全")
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
