from datetime import datetime
from pathlib import Path
import sys

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from navdesk.reports import ReportStore


def main():
    root = Path(__file__).resolve().parents[1] / "qa-output"
    directory = root / "sample-report"
    directory.mkdir(parents=True, exist_ok=True)
    regular = ImageFont.truetype("C:/Windows/Fonts/segoeui.ttf", 19)
    heading = ImageFont.truetype("C:/Windows/Fonts/segoeuib.ttf", 26)
    for page in range(1, 3):
        image = Image.new("RGB", (1000, 620), "white")
        draw = ImageDraw.Draw(image)
        draw.text((40, 30), "Navigation Goal Accuracy", fill="#25382d", font=heading)
        draw.text((40, 72), f"QA sample data | 2026-12-03 | Page {page}/2", fill="#758a7b", font=regular)
        columns = [(50, "Index"), (195, "Position (cm)"), (440, "Angle (deg)"), (660, "Status"), (835, "Samples")]
        draw.rectangle((40, 130, 960, 180), fill="#e5efe8")
        for x, text in columns:
            draw.text((x, 142), text, fill="#426750", font=regular)
        for row in range(6):
            y = 180 + row * 60
            if row % 2 == 0:
                draw.rectangle((40, y, 960, y + 60), fill="#f6f8f6")
            data = [str(row + 1 + (page - 1) * 6), f"{1.5 + row * .2:.2f}", f"{.3 + row * .1:.2f}", "Succeeded", "80"]
            for (x, _), text in zip(columns, data):
                draw.text((x, y + 18), text, fill="#4e6756", font=regular)
            draw.line((40, y + 60, 960, y + 60), fill="#e5ebe6")
        image.save(directory / f"details_{page:03}.png")
    store = ReportStore(root / "native-profile" / "NavTestDesk")
    record = {"id": "qa-sample-report", "name": "QA sample (simulated data)", "time": datetime.now().astimezone().isoformat(),
              "local_dir": str(directory), "local_root": str(root), "status": "completed", "images": store.scan_images(directory),
              "execution_status": "completed", "host": "test-only", "port": 22, "username": "test", "error": ""}
    if any(item["id"] == record["id"] for item in store.snapshot()):
        store.update(record["id"], **{key: value for key, value in record.items() if key != "id"})
    else:
        store.create(record)


if __name__ == "__main__":
    main()
