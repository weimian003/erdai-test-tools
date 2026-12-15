import copy
import json
import math
import os
import re
import shlex
import tempfile
from pathlib import Path


DEFAULTS = {
    "host": "", "port": 22, "username": "langyi", "auth": "password",
    "auto_update_host_key": True,
    "remember_password": False,
    "private_key": "", "environment": "source /opt/ros/jazzy/setup.bash\nsource /opt/nerva_nav/install/setup.bash",
    "domain_id": "10", "label": "a2_nav", "remote_output": "/home/langyi/nmpcc_test_runs",
    "recording_nodes": "",
    "recording_topics": "/FollowPath/refiner_timing\n/controller_server/FollowPath/nmpcc_diagnostics",
    "recording_mode": "builtin",
    "recording_command": "ros2 run nav2_test_recorder record_nav2_test.sh --label {label} --output-dir {output} {obfuscated} --record-cloud {cloud}",
    "recording_verify": False,
    "remote_scripts": "/home/langyi/nav_test_tools", "obfuscated": True, "record_cloud": True,
    "local_output": str(Path.home() / "Videos" / "NavTestDesk"), "fps": 30, "all_screens": False,
    "screen_resolution": "1080p", "screen_encoder": "auto", "screen_quality": "balanced", "screen_audio": False, "screen_cursor": True,
    "local_results": str(Path.home() / "Documents" / "NavTestDesk" / "Reports"), "script_duration": 0,
    "sync_screen": True,
    "monitor_interval": 1.0, "monitor_duration": 0.0, "monitor_processes": True,
    "monitor_sudo_frequency": True,
    "monitor_cpu_high": 80.0, "monitor_memory_high": 85.0, "monitor_rss_jump": 128.0,
    "presets": [
        {"id": "topics", "name": "查看 ROS 话题", "command": "ros2 topic list", "environment": True},
        {"id": "nodes", "name": "查看 ROS 节点", "command": "ros2 node list", "environment": True},
        {"id": "disk", "name": "磁盘使用情况", "command": "df -h", "environment": False},
        {"id": "navigation", "name": "导航到点精度", "command": "python3 -u {scripts}/navigation/goal_accuracy_test.py --output-dir {output}/metrics", "environment": True},
        {"id": "cruise_goal", "name": "巡航到点精度", "command": "bash {scripts}/cruise/goal_accuracy.sh --output-dir {output}/metrics", "environment": True},
        {"id": "cruise_path", "name": "巡航路线偏离", "command": "bash {scripts}/cruise/path_deviation.sh --output-dir {output}/metrics", "environment": True},
    ],
}


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".settings-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class Settings:
    def __init__(self, directory=None):
        self.directory = Path(directory or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "NavTestDesk")
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "settings.json"
        self.warning = ""
        self.value = copy.deepcopy(DEFAULTS)
        if self.path.exists():
            try:
                self.value = self.validated(json.loads(self.path.read_text(encoding="utf-8")))
                # Upgrade only the old bundled prelude; keep user-defined environments.
                if self.value["environment"].strip().splitlines() in (
                    ["source /opt/ros/jazzy/setup.bash", "source /opt/topo_graph_ws/install/setup.bash"],
                    ["source /opt/ros/jazzy/setup.bash", "source /opt/nerva_nav/install/setup.bash"],
                    ["source /opt/ros/jazzy/setup.bash", "source /opt/nerva_nav/install/setup.bash",
                     "export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp",
                     "export CYCLONEDDS_URI=file:///opt/driver/common/cyclonedds_remote.xml",
                     "export ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST"],
                ):
                    self.value["environment"] = DEFAULTS["environment"]
                for preset in self.value["presets"]:
                    if (preset["id"], preset["command"]) in (("topics", "ros2 topic list --no-daemon --spin-time 5"), ("nodes", "ros2 node list --no-daemon --spin-time 5")):
                        preset["command"] = next(item["command"] for item in DEFAULTS["presets"] if item["id"] == preset["id"])
                if self.value["recording_nodes"].strip().splitlines() == ["controller_server", "bt_navigator"]:
                    self.value["recording_nodes"] = ""
            except (ValueError, TypeError, OSError) as error:
                self.warning = f"配置读取失败，已使用默认值；原文件未覆盖：{error}"

    def validated(self, values):
        if not isinstance(values, dict):
            raise ValueError("配置必须是 JSON 对象")
        merged = copy.deepcopy(self.value)
        for key in DEFAULTS:
            if key in values:
                merged[key] = values[key]
        for key in ("host", "username", "private_key", "environment", "domain_id", "label", "remote_output", "remote_scripts", "local_output", "local_results", "recording_nodes", "recording_topics", "recording_mode", "recording_command"):
            if not isinstance(merged[key], str):
                raise ValueError(f"{key} 必须是文本")
        merged["port"] = int(merged["port"])
        merged["fps"] = int(merged["fps"])
        merged["script_duration"] = float(merged["script_duration"])
        for key in ("monitor_interval", "monitor_duration", "monitor_cpu_high", "monitor_memory_high", "monitor_rss_jump"):
            merged[key] = float(merged[key])
            if not math.isfinite(merged[key]):
                raise ValueError("资源监控参数必须是有限数值")
        if not .2 <= merged["monitor_interval"] <= 60 or merged["monitor_duration"] < 0:
            raise ValueError("资源采样间隔须在 0.2 到 60 秒，监控时长须为非负秒数")
        if any(not 0 < merged[key] <= 100 for key in ("monitor_cpu_high", "monitor_memory_high")) or merged["monitor_rss_jump"] <= 0:
            raise ValueError("CPU/RAM 阈值须在 0 到 100 之间，RSS 增长阈值须大于零")
        if not math.isfinite(merged["script_duration"]) or merged["script_duration"] < 0:
            raise ValueError("脚本测试时长必须是非负有限秒数")
        if not merged["local_results"].strip():
            raise ValueError("请选择本地结果保存目录")
        if not 1 <= merged["port"] <= 65535:
            raise ValueError("SSH 端口必须在 1 到 65535 之间")
        if not 1 <= merged["fps"] <= 60:
            raise ValueError("录屏帧率必须在 1 到 60 之间")
        if merged["screen_resolution"] not in ("original", "1080p", "720p"):
            raise ValueError("录屏分辨率必须是原始、1080p 或 720p")
        if merged["screen_encoder"] not in ("auto", "software"):
            raise ValueError("录屏编码模式必须是自动或软件编码")
        if merged["screen_quality"] not in ("compact", "balanced", "high"):
            raise ValueError("录屏画质必须是省空间、均衡或高画质")
        if merged["auth"] not in ("password", "key", "agent"):
            raise ValueError("不支持的认证方式")
        if merged["recording_mode"] not in ("builtin", "custom"):
            raise ValueError("导航录制模式无效")
        validate_command(merged["recording_command"])
        if merged["domain_id"] and (not merged["domain_id"].isdigit() or not 0 <= int(merged["domain_id"]) <= 232):
            raise ValueError("ROS_DOMAIN_ID 必须是 0 到 232，或留空")
        for key in ("obfuscated", "record_cloud", "all_screens", "sync_screen", "screen_audio", "screen_cursor", "monitor_processes", "monitor_sudo_frequency", "auto_update_host_key", "remember_password", "recording_verify"):
            if not isinstance(merged[key], bool):
                raise ValueError(f"{key} 必须是布尔值")
        if not isinstance(merged["presets"], list) or len(merged["presets"]) > 100:
            raise ValueError("最多保存 100 个快捷命令")
        presets = []
        for item in merged["presets"]:
            if not isinstance(item, dict) or not all(isinstance(item.get(key), str) and item[key].strip() for key in ("id", "name", "command")):
                raise ValueError("快捷命令需要编号、名称和命令")
            presets.append({key: item[key] for key in ("id", "name", "command") } | {"environment": bool(item.get("environment", True))})
        if len({item["id"] for item in presets}) != len(presets):
            raise ValueError("快捷命令编号不能重复")
        merged["presets"] = presets
        recording_requirements(merged)
        return merged

    def save(self, values):
        merged = self.validated(values)
        atomic_json(self.path, merged)
        self.value = merged
        self.warning = ""
        return copy.deepcopy(merged)


def remote_path(value):
    if not isinstance(value, str) or not value.startswith("/") or "\x00" in value or "\n" in value or "\r" in value:
        raise ValueError("远端路径必须是绝对路径，且不能包含换行或空字符")
    return value.rstrip("/") or "/"


def recorder_command(settings):
    label = settings["label"].strip()
    if not label or len(label) > 100 or not re.fullmatch(r"[A-Za-z0-9_.-]+", label):
        raise ValueError("录制标签只能包含字母、数字、下划线、点或短横线，最多 100 个字符")
    if settings.get("recording_mode", "builtin") == "custom":
        return expand_command(settings["recording_command"], {
            "label": shlex.quote(label), "output": shlex.quote(remote_path(settings["remote_output"])),
            "scripts": shlex.quote(remote_path(settings["remote_scripts"])), "domain": shlex.quote(settings["domain_id"]),
            "cloud": "true" if settings["record_cloud"] else "false", "obfuscated": "--obfuscated-topics" if settings["obfuscated"] else ""})
    command = ["ros2", "run", "nav2_test_recorder", "record_nav2_test.sh", "--label", label,
               "--output-dir", remote_path(settings["remote_output"])]
    if settings["obfuscated"]:
        command.append("--obfuscated-topics")
    command.extend(["--record-cloud", "true" if settings["record_cloud"] else "false"])
    return shlex.join(command)


def validate_command(command):
    if not isinstance(command, str) or not command.strip() or "\x00" in command or len(command) > 20000:
        raise ValueError("命令须为非空文本，不能包含空字符，最多 20000 字符")


def expand_command(command, replacements):
    validate_command(command)
    pattern = r"(?<!\$)\{(" + "|".join(re.escape(key) for key in replacements) + r")\}"
    return re.sub(pattern, lambda match: replacements[match.group(1)], command.replace("\r\n", "\n").strip())


def recording_requirements(settings):
    result = {}
    for key in ("recording_nodes", "recording_topics"):
        names = settings[key].splitlines()
        names = list(dict.fromkeys(name.strip() for name in names if name.strip()))
        if (key == "recording_topics" and not names) or len(names) > 100 or any(not re.fullmatch(r"/?[A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z_][A-Za-z0-9_]*)*", name) for name in names):
            raise ValueError("录制核验需要 1 到 100 个合法 ROS 话题；附加节点可留空，每行一个")
        if key == "recording_topics" and any(not name.startswith("/") for name in names):
            raise ValueError("录制必需话题须使用以 / 开头的完整名称")
        result[key] = names
    return result


def checked_recorder_command(settings, helper, state):
    requirements = recording_requirements(settings)
    preflight = ["python3", "-u", helper, "preflight", "--state", state,
                 "--output-dir", remote_path(settings["remote_output"]), "--label", settings["label"]]
    for key, option in (("recording_nodes", "--node"), ("recording_topics", "--topic")):
        for name in requirements[key]:
            preflight.extend([option, name])
    # A caught SIGINT must let Bash reach verification without sending another signal.
    command = recorder_command(settings)
    if settings.get("recording_mode") == "custom":
        command = "(\n" + command + "\n)"
    return "\n".join([shlex.join(preflight), "trap ':' INT", "record_status=0", "verify_status=0",
                      command + " || record_status=$?",
                      shlex.join(["python3", "-u", helper, "verify", "--state", state]) + " || verify_status=$?",
                      'if [ "$verify_status" -ne 0 ]; then exit "$verify_status"; fi', 'exit "$record_status"'])


def shell_command(command, settings, use_environment=True, protect_interrupt=False, exit_status_path=None):
    if not isinstance(command, str) or not command.strip() or "\x00" in command:
        raise ValueError("命令不能为空或包含空字符")
    lines = ["set -e"]
    if protect_interrupt:
        # Catch, rather than ignore, SIGINT so child scripts still receive it.
        lines.append("trap ':' INT")
    if exit_status_path:
        path = remote_path(exit_status_path)
        temporary = shlex.quote(path + ".tmp")
        target = shlex.quote(path)
        finish = "navdesk_exit_status=$?; trap - EXIT; " + f"printf '%s\\n' \"$navdesk_exit_status\" > {temporary} && mv -- {temporary} {target} || :; " + 'exit "$navdesk_exit_status"'
        lines.append("trap " + shlex.quote(finish) + " EXIT")
    if use_environment:
        lines.append(settings["environment"])
        if settings["domain_id"]:
            lines.append("export ROS_DOMAIN_ID=" + shlex.quote(settings["domain_id"]))
    lines.append(command)
    payload = shlex.quote("\n".join(lines))
    if not use_environment:
        return ("exec " if protect_interrupt else "") + "bash -lc " + payload
    # Load terminal startup files, then replace the login shell before enabling
    # errexit: a failing .bash_logout must not overwrite the command's exit code.
    bootstrap = "set +m\nexec bash -c " + payload
    return "exec bash -lic " + shlex.quote(bootstrap)


def preset_command(preset, settings):
    command = preset["command"]
    for token, key in (("{scripts}", "remote_scripts"), ("{output}", "remote_output")):
        command = command.replace(token, shlex.quote(remote_path(settings[key])))
    return command
