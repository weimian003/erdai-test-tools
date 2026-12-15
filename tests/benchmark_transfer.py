"""Compare repository-baseline transfers and optimized transfers on loopback SSH."""
import argparse
import hashlib
import json
from pathlib import Path
import statistics
import subprocess
import sys
import threading
import time
import types

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import paramiko
from navdesk import ssh
from tests.transfer_ssh_fixture import LoopbackSFTP


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--delay", type=float, default=.001)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    output = root / "qa-output" / ("transfer-benchmark-" + str(time.time_ns()))
    output.mkdir(parents=True)
    remote = output / "remote"
    remote.mkdir()
    source = output / "source"
    source.mkdir()
    (source / "large.bag").write_bytes(bytes(range(256)) * (16 * 1024 * 1024 // 256))
    small = source / "many-files"
    small.mkdir()
    for index in range(80):
        (small / f"{index:03d}.bin").write_bytes(bytes([index]) * 8192)
    baseline = types.ModuleType("baseline_transfer")
    previous = subprocess.run(["git", "show", "HEAD:navdesk/ssh.py"], cwd=root, capture_output=True, check=True).stdout.decode("utf-8")
    exec(compile(previous, "baseline/navdesk/ssh.py", "exec"), baseline.__dict__)
    results = []
    with LoopbackSFTP(remote, delay=args.delay) as fixture:
        client = paramiko.SSHClient()
        client.get_host_keys().add(f"[127.0.0.1]:{fixture.port}", fixture.key.get_name(), fixture.key)
        client.connect("127.0.0.1", port=fixture.port, username="test", password="test-only", allow_agent=False, look_for_keys=False)
        try:
            for case, path in (("large-file", source / "large.bag"), ("many-small-files", small)):
                expected = {file.relative_to(path).as_posix(): digest(file) for file in path.rglob("*") if file.is_file()} if path.is_dir() else {path.name: digest(path)}
                size = sum(file.stat().st_size for file in path.rglob("*") if file.is_file()) if path.is_dir() else path.stat().st_size
                for label, engine in (("baseline", baseline), ("optimized", ssh)):
                    for index in range(args.rounds):
                        factory = lambda: ssh.open_transfer_sftp(client)
                        options = {"sftp_factory": factory} if label == "optimized" else {}
                        endpoint = f"/{case}-{label}-{index}"
                        start = time.perf_counter()
                        with factory() if label == "optimized" else client.open_sftp() as sftp:
                            engine.upload(sftp, [path], endpoint, threading.Event(), lambda *values: None, **options)
                        uploaded = time.perf_counter() - start
                        start = time.perf_counter()
                        with factory() if label == "optimized" else client.open_sftp() as sftp:
                            destination = Path(engine.download(sftp, endpoint + "/" + path.name, output / f"local-{case}-{label}-{index}",
                                                               threading.Event(), lambda *values: None, **options))
                        downloaded = time.perf_counter() - start
                        actual = {file.relative_to(destination).as_posix(): digest(file) for file in destination.rglob("*") if file.is_file()} if destination.is_dir() else {destination.name: digest(destination)}
                        assert actual == expected, "SHA256 mismatch"
                        item = {"case": case, "engine": label, "round": index + 1, "bytes": size,
                                "upload_seconds": uploaded, "download_seconds": downloaded, "sha256_verified": True}
                        results.append(item)
                        print(json.dumps(item), flush=True)
        finally:
            client.close()
    medians = []
    for case in ("large-file", "many-small-files"):
        for direction in ("upload", "download"):
            baseline_time = statistics.median(item[direction + "_seconds"] for item in results if item["case"] == case and item["engine"] == "baseline")
            optimized_time = statistics.median(item[direction + "_seconds"] for item in results if item["case"] == case and item["engine"] == "optimized")
            medians.append({"case": case, "direction": direction, "baseline_seconds": baseline_time,
                            "optimized_seconds": optimized_time, "speedup": baseline_time / optimized_time})
    report = {"environment": "loopback Paramiko SFTP with artificial per-operation delay, not a robot/network benchmark",
              "delay_seconds": args.delay, "rounds": args.rounds, "results": results, "medians": medians}
    (output / "benchmark.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({"medians": medians, "report": str(output / "benchmark.json")}), flush=True)


if __name__ == "__main__":
    main()
