import json
import time
from pathlib import Path

import cv2
import psutil

from navdesk.screen import ScreenRecorder


def run():
    output = Path(__file__).resolve().parent.parent / "qa-output" / "native-engine"
    results = []
    for label, resolution, fps, encoder, audio, all_screens in (
        ("4k30", "original", 30, "auto", False, False),
        ("1080p60_audio", "1080p", 60, "auto", True, False),
        ("720p_software", "720p", 30, "software", False, False),
        ("all_monitors", "1080p", 30, "auto", False, True),
    ):
        recorder = ScreenRecorder(lambda source, text: print(source, text, flush=True))
        try:
            start = time.monotonic()
            state = recorder.start(output, label, fps, all_screens, resolution, encoder, "balanced", audio, True)
            startup = time.monotonic() - start
            process = psutil.Process(recorder.process.pid)
            before = process.cpu_times()
            measure = time.monotonic()
            time.sleep(6)
            after = process.cpu_times()
            elapsed = time.monotonic() - measure
            cpu = 100 * ((after.user + after.system) - (before.user + before.system)) / elapsed
            memory = process.memory_info().rss / 1048576
            live = recorder.snapshot()
            assert live["status"] == "recording" and live["preview"], live
            stop = time.monotonic()
            final = recorder.stop(wait=True)
            stopping = time.monotonic() - stop
            assert final["status"] == "completed", final
            assert not Path(final["path"]).with_suffix(".json").exists(), "recording produces only MP4"
            assert final["engine"] == "wcap" and not final["error"]
            assert final["hardware"] == (encoder != "software")
            assert abs(final["video_seconds"] - 6) < .7, final
            capture = cv2.VideoCapture(final["path"])
            try:
                ok, frame = capture.read()
                assert ok and frame.std() > 5, "MP4 decodes and contains a visible desktop"
                assert list(frame.shape[1::-1]) == final["dimensions"]
                count = capture.get(cv2.CAP_PROP_FRAME_COUNT)
                actual_fps = capture.get(cv2.CAP_PROP_FPS)
                assert count > 30 and actual_fps > 1
                assert abs(count / actual_fps - final["video_seconds"]) < .7
                cv2.imwrite(str(output / (label + "_frame.png")), frame)
            finally:
                capture.release()
            results.append({"label": label, "startup_seconds": round(startup, 3), "stop_seconds": round(stopping, 3),
                            "cpu_percent_one_core": round(cpu, 2), "memory_mb": round(memory, 2),
                            "dimensions": final["dimensions"], "frames": final["frames"],
                            "video_seconds": round(final["video_seconds"], 3), "size_mb": round(final["size_bytes"] / 1048576, 2),
                            "hardware": final["hardware"], "audio": final["audio"], "path": final["path"]})
        finally:
            recorder.stop(wait=True)
    (output / "benchmark.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"result": "PASS", "recordings": results}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    run()
