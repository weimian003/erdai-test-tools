"""Prepare deleted and partially retained result fixtures in an isolated QA profile."""
import sys
from datetime import datetime
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from navdesk.config import Settings
from navdesk.reports import ReportStore


def main():
    profile = Path(sys.argv[1]).resolve()
    settings = Settings(profile / "NavTestDesk")
    store = ReportStore(settings.directory)
    surviving = profile / "sample-results"
    surviving.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (120, 60), "green").save(surviving / "second.png")
    common = {"status": "completed", "execution_status": "completed", "local_only": True,
              "time": datetime.now().astimezone().isoformat(), "error": ""}
    store.create({**common, "id": "qa-surviving", "name": "部分图片已删除", "local_dir": str(surviving), "images": ["first.png", "second.png"]})
    store.create({**common, "id": "qa-deleted", "name": "图片已删除", "local_dir": str(profile / "deleted-script-results"), "images": ["first.png", "second.png"]})
    store.create({**common, "id": "qa-deleted-monitor", "name": "资源报告已删除", "kind": "monitor", "host": "test-only",
                  "local_dir": str(profile / "deleted-monitor-results"), "images": ["report.png"]})
    print(profile)


if __name__ == "__main__":
    main()
