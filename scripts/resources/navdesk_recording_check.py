"""Read-only ROS graph preflight and completed rosbag metadata verification."""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname


def log(message):
    print("[recording-check] " + message, flush=True)


def check_environment(environment):
    for key in ("ROS_DOMAIN_ID", "RMW_IMPLEMENTATION", "CYCLONEDDS_URI", "ROS_AUTOMATIC_DISCOVERY_RANGE"):
        log(key + "=" + environment.get(key, "(unset)"))
    domain = environment.get("ROS_DOMAIN_ID", "0")
    if not domain.isdigit() or not 0 <= int(domain) <= 232:
        raise ValueError("ROS_DOMAIN_ID is invalid")
    uri = environment.get("CYCLONEDDS_URI", "")
    if environment.get("RMW_IMPLEMENTATION") == "rmw_cyclonedds_cpp" and uri:
        if uri.startswith("file://") and "," not in uri:
            parsed = urlparse(uri)
            if parsed.netloc not in ("", "localhost") or not parsed.path.startswith("/"):
                raise ValueError("CycloneDDS configuration must be a local absolute file URI")
            source = Path(url2pathname(parsed.path))
            with source.open("rb") as stream:
                ET.parse(stream)
            log("CycloneDDS XML readable: " + str(source))
        elif uri.lstrip().startswith("<"):
            ET.fromstring(uri)


def resolve_topic_aliases(required_topics, helper=None):
    aliases = {topic: [topic] for topic in required_topics}
    if helper is None:
        from ament_index_python.packages import get_package_prefix
        helper = Path(get_package_prefix("nav2_test_recorder")) / "lib/nav2_test_recorder/privacy_topics.py"
    helper = Path(helper)
    if not helper.is_file():
        log("No privacy mapping helper; checking original topic names")
        return aliases
    for topic in required_topics:
        result = subprocess.run([sys.executable, str(helper), topic], capture_output=True, text=True, timeout=30)
        mapped = result.stdout.strip()
        if result.returncode != 0 or not re.fullmatch(r"/[A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z_][A-Za-z0-9_]*)*", mapped):
            detail = (result.stderr or result.stdout).strip()[-1000:]
            raise RuntimeError("Cannot resolve privacy mapping for " + topic + ": " + detail)
        aliases[topic] = list(dict.fromkeys([topic, mapped]))
        log("Required topic " + topic + ": " + ", ".join(aliases[topic]))
    return aliases


def graph_snapshot(node, required_nodes, required_topics, topic_aliases=None):
    names = sorted({namespace.rstrip("/") + "/" + name for name, namespace in node.get_node_names_and_namespaces()})
    missing_nodes = [name for name in required_nodes if not any(
        observed == name if name.startswith("/") else observed.rsplit("/", 1)[-1] == name for observed in names)]
    topic_aliases = topic_aliases or {}
    publishers = {topic: sum(node.count_publishers(name) for name in topic_aliases.get(topic, [topic])) for topic in required_topics}
    missing_topics = [topic for topic, count in publishers.items() if count <= 0]
    return names, publishers, missing_nodes, missing_topics


def wait_for_graph(rclpy, node, required_nodes, required_topics, timeout=10, topic_aliases=None, allow_pending_topics=False):
    deadline = time.monotonic() + timeout
    while True:
        names, publishers, missing_nodes, missing_topics = graph_snapshot(node, required_nodes, required_topics, topic_aliases)
        if not missing_nodes and not missing_topics:
            log("Direct ROS graph (no daemon): " + ", ".join(names))
            for topic, count in publishers.items():
                log("Publisher count " + topic + "=" + str(count))
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            log("Direct ROS graph (no daemon): " + (", ".join(names) or "(empty)"))
            if allow_pending_topics and not missing_nodes:
                log("等待导航数据：关键话题还没有发布者。录制器可以先启动，但目前不能确认有导航数据；请确认后台已进入导航/定位状态。")
                log("WARNING: Required topics currently without publishers: " + ", ".join(missing_topics) +
                    ". Recording may start before the navigation test; rosbag will discover later publishers. "
                    "Recorded messages must pass verification after stopping.")
                return
            raise RuntimeError("Recording NOT started. Missing navigation nodes: " + (", ".join(missing_nodes) or "none") +
                               "; topics without publishers: " + (", ".join(missing_topics) or "none") +
                               ". Start navigation and check DDS/domain/environment first.")
        rclpy.spin_once(node, timeout_sec=min(.2, remaining))


def session_names(root, label):
    if not root.exists():
        return []
    return sorted(item.name for item in root.iterdir() if item.is_dir() and item.name.startswith(label + "_"))


def preflight(args):
    check_environment(os.environ)
    import yaml  # Verify the post-check dependency before starting a recording.
    import rclpy
    from rclpy.utilities import get_rmw_implementation_identifier

    actual = get_rmw_implementation_identifier()
    log("Actual RMW=" + actual)
    configured = os.environ.get("RMW_IMPLEMENTATION")
    if configured and actual != configured:
        raise RuntimeError("Loaded RMW does not match RMW_IMPLEMENTATION")
    root = Path(args.output_dir).resolve()
    baseline = session_names(root, args.label)
    topic_aliases = resolve_topic_aliases(args.topic)
    rclpy.init(args=[])
    node = None
    try:
        node = rclpy.create_node("navdesk_recording_check_" + str(os.getpid()), enable_rosout=False)
        wait_for_graph(rclpy, node, args.node, args.topic, topic_aliases=topic_aliases, allow_pending_topics=True)
    finally:
        if node is not None:
            node.destroy_node()
        rclpy.try_shutdown()
    state = {"root": str(root), "label": args.label, "baseline": baseline, "topics": args.topic, "topic_aliases": topic_aliases}
    with Path(args.state).open("x", encoding="utf-8") as stream:
        json.dump(state, stream)
    log("Preflight passed. Starting recorder; pending publishers may appear during the test. Messages are verified after stopping.")


def bag_counts(metadata):
    information = metadata["rosbag2_bagfile_information"]
    total = information["message_count"]
    if type(total) is not int or total < 0:
        raise ValueError("Invalid bag message_count")
    counts = {}
    for entry in information["topics_with_message_count"]:
        name, count = entry["topic_metadata"]["name"], entry["message_count"]
        if not isinstance(name, str) or type(count) is not int or not 0 <= count <= total:
            raise ValueError("Invalid per-topic message_count")
        counts[name] = counts.get(name, 0) + count
    return total, counts, information["relative_file_paths"]


def verify_bag(bag, required_topics, topic_aliases=None):
    import yaml

    bag = Path(bag).resolve()
    topic_aliases = topic_aliases or {}
    with (bag / "metadata.yaml").open("r", encoding="utf-8") as stream:
        total, counts, files = bag_counts(yaml.safe_load(stream))
    if not isinstance(files, list) or not files:
        raise ValueError("Bag metadata has no data files")
    for name in files:
        path = (bag / name).resolve()
        if not path.is_relative_to(bag) or not path.is_file() or path.stat().st_size == 0:
            raise ValueError("Bag data file is missing, empty or outside the bag directory")
    log("Bag: " + str(bag) + "; total messages=" + str(total))
    missing = []
    for topic in required_topics:
        candidates = list(dict.fromkeys(topic_aliases.get(topic, [topic])))
        count = sum(counts.get(name, 0) for name in candidates)
        log("Recorded messages " + topic + "=" + str(count) + "; actual names: " + ", ".join(candidates))
        if count == 0:
            missing.append(topic)
    if total == 0 or missing:
        raise RuntimeError("Navigation data INCOMPLETE: required topics have no messages: " + ", ".join(missing) +
                           ". A completed recorder process does not mean valid navigation data. Keep bag/ and session.log.")
    zero = [topic for topic, count in counts.items() if count == 0]
    log("Required navigation message check PASSED; this is not a guarantee that every topic was fully recorded.")
    if zero:
        log("Other zero-message topics: " + ", ".join(zero))


def verify(state_path):
    state_path = Path(state_path)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    root = Path(state["root"]).resolve()
    candidates = [name for name in session_names(root, state["label"]) if name not in state["baseline"]]
    if len(candidates) != 1:
        raise RuntimeError("Cannot identify exactly one new recording directory; data NOT verified")
    session = (root / candidates[0]).resolve()
    if not session.is_relative_to(root) or session == root:
        raise ValueError("Recording directory is outside the configured output root")
    bag = (session / "bag").resolve()
    if not bag.is_relative_to(session):
        raise ValueError("Bag directory is outside the recording session")
    verify_bag(bag, state["topics"], state.get("topic_aliases"))
    state_path.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    before = commands.add_parser("preflight")
    before.add_argument("--state", required=True)
    before.add_argument("--output-dir", required=True)
    before.add_argument("--label", required=True)
    before.add_argument("--node", action="append", default=[])
    before.add_argument("--topic", action="append", required=True)
    after = commands.add_parser("verify")
    after.add_argument("--state", required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "preflight":
            preflight(args)
        else:
            verify(args.state)
        return 0
    except KeyboardInterrupt:
        log("Preflight cancelled; recorder not started" if args.action == "preflight" else "Bag verification cancelled; data NOT verified")
        return 130 if args.action == "preflight" else 75
    except Exception as error:
        log("FAILED: " + str(error))
        return 74 if args.action == "preflight" else 75


if __name__ == "__main__":
    sys.exit(main())
