import sys
from pathlib import Path

from PIL import Image, ImageStat
from PyInstaller.archive.readers import CArchiveReader


def main():
    root = Path(__file__).resolve().parents[1]
    executable = Path(sys.argv[1]) if len(sys.argv) > 1 else root / "dist" / "v1.0.1" / "二代测试工具.exe"
    archive = CArchiveReader(str(executable))
    files = {name.replace("\\", "/") for name in archive.toc}
    required = {"assets/app-icon.ico", "assets/app-icon.png", "scripts/navigation/goal_accuracy_test.py",
                "scripts/cruise/goal_accuracy.sh", "scripts/cruise/path_deviation.sh",
                "native/bin/NavDeskRecorder.exe", "python313.dll", "web/index.html", "web/vendor/lucide.js",
                "web/assets/app-icon.png", "web/assets/app-icon.ico"}
    assert not required - files, f"Missing packaged resources: {required - files}"
    modules = archive.open_embedded_archive("PYZ.pyz").toc
    assert {"navdesk.api", "paramiko", "webview", "PIL.Image"} <= modules.keys()
    with Image.open(root / "assets" / "app-icon.ico") as icon:
        assert {(size, size) for size in (16, 24, 32, 48, 64, 128, 256)} <= icon.ico.sizes()
        assert max(ImageStat.Stat(icon.ico.getimage((32, 32)).convert("RGB")).stddev) > 20
    print("PASS: application embeds Python, SSH, native recorder, all three scripts, UI assets and nonblank multiresolution icon")


if __name__ == "__main__":
    main()
