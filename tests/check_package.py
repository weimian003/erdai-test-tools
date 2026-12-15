import sys
import types
from pathlib import Path

from PIL import Image, ImageStat
from PyInstaller.archive.readers import CArchiveReader

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from navdesk import APP_NAME, VERSION


def main():
    root = Path(__file__).resolve().parents[1]
    executable = Path(sys.argv[1]) if len(sys.argv) > 1 else root / "dist" / ("v" + VERSION) / (APP_NAME + ".exe")
    archive = CArchiveReader(str(executable))
    files = {name.replace("\\", "/") for name in archive.toc}
    required = {"assets/app-icon.ico", "assets/app-icon.png", "scripts/navigation/goal_accuracy_test.py",
                "scripts/cruise/goal_accuracy.sh", "scripts/cruise/path_deviation.sh", "scripts/resources/navdesk_recording_check.py",
                "native/bin/NavDeskRecorder.exe", "python313.dll", "web/index.html", "web/theme.css", "web/vendor/lucide.js",
                "web/assets/app-icon.png", "web/assets/app-icon.ico", "web/monitor.js", "scripts/resources/device_monitor.py",
                "web/widget.html", "web/widget.js", "web/widget.css", "web/scripts.js", "web/terminal.js", "web/terminal.css",
                "web/vendor/xterm.js", "web/vendor/xterm.css", "web/vendor/addon-fit.js",
                "web/vendor/XTERM-LICENSE.txt", "web/vendor/XTERM-FIT-LICENSE.txt"}
    assert not required - files, f"Missing packaged resources: {required - files}"
    for name in ("index.html", "widget.html", "theme.css", "widget.css"):
        assert archive.extract("web\\" + name) == (root / "web" / name).read_bytes(), f"Outdated UI was bundled: {name}"
    assert ("<title>" + APP_NAME + "</title>").encode("utf-8") in archive.extract("web\\index.html")
    helper = archive.extract("scripts\\resources\\navdesk_recording_check.py")
    assert b"def resolve_topic_aliases" in helper and b"def verify_bag" in helper and b"allow_pending_topics=True" in helper, "Outdated recording helper was bundled"
    assert "等待导航数据".encode("utf-8") in helper, "Pending navigation warning was not bundled"
    monitor = archive.extract("scripts\\resources\\device_monitor.py")
    assert monitor == (root / "navdesk/vendor/device_monitor.py").read_bytes(), "Outdated monitoring engine was bundled"
    assert b"class HardwareFrequencyReader" in monitor and b"def parse_temperature" in monitor and b"def write_session_summary" in monitor
    modules = archive.open_embedded_archive("PYZ.pyz").toc
    assert {"navdesk.api", "navdesk.scripts", "navdesk.credentials", "navdesk.terminal", "navdesk.floating", "navdesk.monitor", "navdesk.vendor.device_monitor", "paramiko", "webview", "PIL.Image", "numpy", "matplotlib", "matplotlib.backends.backend_agg"} <= modules.keys()
    assert not {"pandas", "scipy", "openpyxl", "cv2"} & modules.keys(), "Unneeded optional libraries were bundled"
    def code_signature(code):
        return (code.co_code, code.co_names, code.co_varnames,
                tuple(code_signature(value) if isinstance(value, types.CodeType) else value for value in code.co_consts))
    packaged = archive.open_embedded_archive("PYZ.pyz").extract("navdesk.ssh")
    source = compile((root / "navdesk/ssh.py").read_text(encoding="utf-8"), "navdesk/ssh.py", "exec")
    assert code_signature(packaged) == code_signature(source), "Outdated SSH/transfer implementation was bundled"
    assert any("mpl-data/fonts/ttf" in name for name in files), "Bundled report fonts are missing"
    with Image.open(root / "assets" / "app-icon.ico") as icon:
        assert {(size, size) for size in (16, 24, 32, 48, 64, 128, 256)} <= icon.ico.sizes()
        assert max(ImageStat.Stat(icon.ico.getimage((32, 32)).convert("RGB")).stddev) > 20
    print("PASS: application embeds Python, SSH, native recorder, all three scripts, UI assets and nonblank multiresolution icon")


if __name__ == "__main__":
    main()
