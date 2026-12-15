"""User-owned test scripts and editable launch commands, alongside bundled defaults."""
import json
import re
import shutil
import threading
import uuid
from pathlib import Path

from .config import atomic_json, validate_command
from .reports import SCRIPTS
from .ssh import safe_local_name


def default_command(filename):
    interpreter = "python3 -u" if Path(filename).suffix.lower() == ".py" else "bash"
    return interpreter + " {script} --duration {duration} --output-dir {output}"


class ScriptStore:
    def __init__(self, directory, bundle):
        self.root = Path(directory) / "test_scripts"
        self.path = Path(directory) / "test_scripts.json"
        self.bundle = Path(bundle) / "scripts"
        self.lock = threading.RLock()
        self.entries = []
        self.warning = ""
        if self.path.is_file():
            try:
                entries = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(entries, list) or len(entries) > 100:
                    raise ValueError("测试脚本列表无效")
                self.entries = [self._validated(entry) for entry in entries]
                if len({entry["id"] for entry in self.entries}) != len(self.entries):
                    raise ValueError("测试脚本编号重复")
            except (OSError, ValueError, TypeError) as error:
                self.entries = []
                self.warning = f"自定义脚本配置读取失败，原文件未覆盖：{error}"

    def _validated(self, entry):
        if not isinstance(entry, dict) or any(not isinstance(entry.get(key), str) for key in ("id", "name", "file", "command")):
            raise ValueError("测试脚本配置不完整")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", entry["id"]) or not entry["name"].strip() or len(entry["name"]) > 60:
            raise ValueError("测试脚本名称或编号无效")
        if not isinstance(entry.get("environment"), bool):
            raise ValueError("脚本环境选项无效")
        validate_command(entry["command"])
        if not re.search(r"(?<!\$)\{script\}", entry["command"]):
            raise ValueError("执行命令需要包含 {script}")
        file = entry["file"]
        if file:
            self._owned_file(file)
        elif entry["id"] not in SCRIPTS:
            raise ValueError("请选择测试脚本文件")
        return {key: entry[key] for key in ("id", "name", "file", "command", "environment")}

    def _owned_file(self, relative):
        path = Path(relative)
        target = self.root / path
        if (path.is_absolute() or len(path.parts) != 2 or not re.fullmatch(r"[a-f0-9]{32}", path.parts[0])
                or path.suffix.lower() not in (".py", ".sh", ".bash") or target.is_symlink()
                or not target.resolve().is_relative_to(self.root.resolve())):
            raise ValueError("自定义脚本路径不安全")
        safe_local_name(path.name)
        return target

    def get(self, script_id):
        with self.lock:
            builtin = SCRIPTS.get(script_id)
            override = next((entry for entry in self.entries if entry["id"] == script_id), None)
            if not builtin and not override:
                raise ValueError("测试脚本不存在")
            command = default_command(builtin["file"]) if builtin else ""
            if script_id in ("cruise_goal", "cruise_path"):
                command += " {domain_option}"
            result = {"id": script_id, "name": builtin["name"] if builtin else "", "file": "", "command": command, "environment": True}
            if override:
                result.update(override)
            source = self._owned_file(result["file"]) if result["file"] else self.bundle / builtin["file"]
            result.update(source=source, source_name=source.name, builtin=bool(builtin), modified=bool(override), available=source.is_file())
            return result

    def snapshot(self):
        with self.lock:
            ids = [*SCRIPTS, *(entry["id"] for entry in self.entries if entry["id"] not in SCRIPTS)]
            return [{key: value for key, value in self.get(script_id).items() if key not in ("source", "file")} for script_id in ids]

    def save(self, definition, source_path=""):
        with self.lock:
            if not isinstance(definition, dict):
                raise ValueError("测试脚本配置必须为对象")
            script_id = definition.get("id") or uuid.uuid4().hex
            existing = self.get(script_id) if script_id in SCRIPTS or any(entry["id"] == script_id for entry in self.entries) else None
            entry = {"id": script_id, "name": definition.get("name"), "command": definition.get("command"),
                     "environment": definition.get("environment", True), "file": existing["file"] if existing else ""}
            replacement = None
            if source_path:
                source = Path(source_path).expanduser().resolve()
                if not source.is_file() or source.suffix.lower() not in (".py", ".sh", ".bash") or source.stat().st_size > 20 * 1024 * 1024:
                    raise ValueError("请选择不超过 20 MiB 的 Python 或 Bash 脚本")
                safe_local_name(source.name)
                entry["file"] = uuid.uuid4().hex + "/" + source.name
                replacement = self._owned_file(entry["file"])
            entry = self._validated(entry)
            updated = [item for item in self.entries if item["id"] != script_id] + [entry]
            if len(updated) > 100:
                raise ValueError("最多保存 100 个自定义脚本配置")
            try:
                if replacement:
                    replacement.parent.mkdir(parents=True, exist_ok=False)
                    shutil.copyfile(source, replacement)
                atomic_json(self.path, updated)
            except Exception:
                if replacement:
                    self._remove_file(entry["file"])
                raise
            self.entries = updated
            self.warning = ""
            if existing and existing["file"] and existing["file"] != entry["file"]:
                self._remove_file(existing["file"])
            return script_id

    def remove(self, script_id):
        with self.lock:
            existing = self.get(script_id)
            updated = [entry for entry in self.entries if entry["id"] != script_id]
            atomic_json(self.path, updated)
            self.entries = updated
            if existing["file"]:
                self._remove_file(existing["file"])

    def _remove_file(self, relative):
        try:
            path = self._owned_file(relative)
            path.unlink(missing_ok=True)
            path.parent.rmdir()
        except OSError:
            pass
