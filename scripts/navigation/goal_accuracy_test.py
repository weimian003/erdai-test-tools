#!/usr/bin/env python3
import argparse
import datetime
import hashlib
import json
import math
import signal
import sys
import tempfile
import time
from pathlib import Path

import rclpy
from action_msgs.msg import GoalStatusArray
from geometry_msgs.msg import PoseStamped
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from rclpy.signals import SignalHandlerOptions
from rclpy.time import Time
from tf2_ros import Buffer, TransformListener, TransformException


def yaw(q):
    values = (q.x, q.y, q.z, q.w)
    norm = math.sqrt(sum(v * v for v in values))
    if not all(math.isfinite(v) for v in values) or not math.isfinite(norm) or norm < 1e-8:
        raise ValueError('无效姿态')
    x, y, z, w = (v / norm for v in values)
    return math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z))


def stamp(value):
    return value.sec + value.nanosec * 1e-9


def topic_names(topic):
    private = '/_t' + hashlib.sha256(
        ('nerva-nav-graph-v1:t:' + topic).encode()).hexdigest()[:16]
    return topic, private


def notify(message):
    try:
        print(message, file=sys.stderr, flush=True)
    except BrokenPipeError:
        pass


class GoalAccuracy(Node):
    def __init__(self):
        super().__init__('goal_accuracy_test')
        self.goal = None
        self.number = 0
        self.records = []
        self.current = None
        self.active_actions = {}
        self.terminal_actions = set()
        self.warnings = []
        self.started = self.now()
        self.tf = Buffer()
        self.listener = TransformListener(self.tf, self)
        for name in topic_names('/navigate_to_pose/task_goal'):
            self.create_subscription(PoseStamped, name, self.on_goal, 10)
        qos = QoSProfile(depth=10, reliability=ReliabilityPolicy.RELIABLE,
                         durability=DurabilityPolicy.TRANSIENT_LOCAL)
        for name in topic_names('/navigate_to_pose/_action/status'):
            self.create_subscription(GoalStatusArray, name, self.on_status, qos)
        self.create_timer(0.2, self.output)

    def now(self):
        return self.get_clock().now().nanoseconds / 1e9

    def warn(self, message):
        if message not in self.warnings:
            self.warnings.append(message)
            notify('提示：' + message)

    def on_goal(self, message):
        p, q = message.pose.position, message.pose.orientation
        try:
            target_yaw = yaw(q)
            if not message.header.frame_id or not all(math.isfinite(v) for v in (p.x, p.y, p.z)):
                raise ValueError('无效目标位置或坐标系')
        except ValueError as ex:
            self.warn(str(ex))
            return
        now = self.now()
        key = (message.header.frame_id, message.header.stamp.sec, message.header.stamp.nanosec,
               p.x, p.y, p.z, q.x, q.y, q.z, q.w)
        if self.current and key == self.current['key']:
            positive_stamp = stamp(message.header.stamp) > 0
            if positive_stamp or 0 <= now - self.current['received_t'] <= 0.5:
                return
        if self.current and self.current['status'] == '进行中':
            self.current['status'] = '目标已更新'
        self.goal = message
        self.number += 1
        record = dict(index=self.number, key=key, frame=message.header.frame_id,
                      target=dict(x=p.x, y=p.y, z=p.z, yaw_deg=math.degrees(target_yaw)),
                      received_t=now, goal_stamp=stamp(message.header.stamp),
                      status='进行中', action_uuid=None, partial=False, association_ambiguous=False,
                      complete_t=None, pending_deadline=None, final=None, samples=[], notes=[])
        self.records.append(record)
        self.current = record
        self.bind_action(record)

    def bind_action(self, record):
        if record['status'] != '进行中':
            return
        if len(self.active_actions) > 1:
            record['association_ambiguous'] = True
            record['action_uuid'] = None
            if '动作关联不明确，仅保存过程观测' not in record['notes']:
                record['notes'].append('动作关联不明确，仅保存过程观测')
            self.warn('同时存在多个导航动作，无法确定目标对应动作；仅保存过程观测')
            return
        if record['action_uuid'] is not None or record['association_ambiguous'] or not self.active_actions:
            return
        uuid, started = next(iter(self.active_actions.items()))
        # PoseStamped has no UUID; only infer a binding for a single active action.
        if started > record['received_t'] + 2.0:
            return
        record['action_uuid'] = uuid
        record['partial'] = started < self.started - 0.5
        record['notes'].append('按单个活动导航动作关联（目标消息无UUID）')
        if record['partial']:
            record['notes'].append('中途加入')

    def on_status(self, message):
        statuses = []
        for item in message.status_list:
            uuid = bytes(item.goal_info.goal_id.uuid).hex()
            started = stamp(item.goal_info.stamp)
            if not uuid or not any(item.goal_info.goal_id.uuid) or not math.isfinite(started) or started <= 0:
                continue
            statuses.append((uuid, started, item.status))
        self.active_actions = {uuid: started for uuid, started, state in statuses if state in (1, 2, 3)}
        if self.current:
            self.bind_action(self.current)
        for uuid, _, state in statuses:
            if state not in (4, 5, 6) or uuid in self.terminal_actions:
                continue
            self.terminal_actions.add(uuid)
            for record in self.records:
                if record['action_uuid'] != uuid or record['status'] != '进行中':
                    continue
                record['status'] = {4: '成功', 5: '取消', 6: '失败'}[state]
                if state == 4:
                    record['complete_t'] = self.now()
                    record['pending_deadline'] = time.monotonic() + 0.6
                    record['notes'].append('完成时刻取成功状态接收时间')

    def sample(self, record, at=None):
        requested = Time() if at is None else Time(nanoseconds=round(at * 1e9))
        transform = self.tf.lookup_transform(record['frame'], 'base_link', requested)
        actual = transform.transform
        pose_t = stamp(transform.header.stamp)
        now = self.now()
        if at is None and (pose_t <= 0 or not -0.05 <= now - pose_t <= 0.5):
            raise ValueError('TF定位过旧或时间无效，相关观测已跳过')
        if at is not None and abs(pose_t - at) > 0.05:
            raise ValueError('完成时刻TF时间不匹配')
        if pose_t < record['received_t'] - 0.05:
            raise ValueError('定位时间早于目标接收时间')
        p = actual.translation
        if not all(math.isfinite(v) for v in (p.x, p.y, p.z)):
            raise ValueError('定位位置无效')
        heading = math.degrees(yaw(actual.rotation))
        difference = math.radians(heading - record['target']['yaw_deg'])
        result = dict(t=pose_t, elapsed_s=max(0., pose_t - record['received_t']),
                      xy_cm=100 * math.hypot(p.x - record['target']['x'], p.y - record['target']['y']),
                      yaw_error_deg=math.degrees(math.atan2(math.sin(difference), math.cos(difference))),
                      actual_yaw_deg=heading)
        if not all(math.isfinite(v) for v in result.values()):
            raise ValueError('误差计算结果无效')
        return result

    def finish_pending(self, force=False):
        for record in self.records:
            if record['pending_deadline'] is None:
                continue
            try:
                record['final'] = self.sample(record, record['complete_t'])
                record['pending_deadline'] = None
                notify(f'目标 {record["index"]} 已完成，取得同步到点定位。')
            except (TransformException, ValueError):
                if force or time.monotonic() >= record['pending_deadline']:
                    record['pending_deadline'] = None
                    record['notes'].append('完成时缺少有效同步TF定位')

    def output(self):
        self.finish_pending()
        record = self.current
        if record is None or record['status'] != '进行中':
            return
        try:
            value = self.sample(record)
        except TransformException:
            return
        except ValueError as ex:
            self.warn(str(ex))
            return
        if record['samples'] and value['t'] <= record['samples'][-1]['t']:
            return
        record['samples'].append(value)
        print(f'目标 {record["index"]} | 距离 {value["xy_cm"] / 100:.3f} m | '
              f'角度偏差 {value["yaw_error_deg"]:+.2f}°', flush=True)


def prepare_reports(output_dir):
    root = Path(output_dir).expanduser().resolve()
    try:
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=root):
            pass
    except OSError as ex:
        raise RuntimeError(f'结果目录不可写：{root}；请使用 --output-dir 指定可写目录') from ex
    try:
        import matplotlib
        from matplotlib import font_manager
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure
    except ImportError as ex:
        raise RuntimeError('缺少绘图库，请安装：sudo apt install python3-matplotlib fonts-noto-cjk') from ex
    available = {font.name for font in font_manager.fontManager.ttflist}
    preferred = ('Noto Sans CJK SC', 'Noto Sans CJK JP', 'WenQuanYi Micro Hei', 'Microsoft YaHei', 'SimHei')
    font = next((name for name in preferred if name in available), None)
    if font:
        matplotlib.rcParams['font.family'] = [font]
    matplotlib.rcParams['axes.unicode_minus'] = False
    return root, (Figure, FigureCanvasAgg, font is not None)


def wrap_table_text(value, max_width, font, renderer):
    lines = []
    for paragraph in str(value).split('\n'):
        remaining = paragraph.strip()
        if not remaining:
            lines.append('')
        while remaining:
            low, high = 1, len(remaining)
            while low <= high:
                middle = (low + high) // 2
                width = renderer.get_text_width_height_descent(remaining[:middle], font, False)[0]
                if width <= max_width:
                    low = middle + 1
                else:
                    high = middle - 1
            length = max(1, high)
            if length < len(remaining):
                space = remaining.rfind(' ', 0, length + 1)
                if space > 0:
                    length = space
            lines.append(remaining[:length].rstrip())
            remaining = remaining[length:].lstrip()
    return '\n'.join(lines)


def render_table_report(title, period, counts, headers, widths, data, directory,
                        plot, numeric_columns, footer_lines, status_column=2):
    from matplotlib.font_manager import FontProperties
    from matplotlib.lines import Line2D

    Figure, Canvas, chinese = plot
    dpi, page_width = 220, 14.6
    top_height, footer_height = 1.1, .64
    body_font = FontProperties(size=11)
    number_font = FontProperties(family='DejaVu Sans Mono', size=11)
    header_font = FontProperties(size=10.5, weight='bold')
    measuring = Figure(figsize=(page_width, 3), dpi=dpi)
    Canvas(measuring)
    renderer = measuring.canvas.get_renderer()
    available = [page_width * .93 * width * dpi * .84 for width in widths]
    wrapped_headers = [wrap_table_text(text, width, header_font, renderer)
                       for text, width in zip(headers, available)]
    header_height = max(.56, .18 * max(text.count('\n') + 1 for text in wrapped_headers) + .18)
    prepared = []
    for values in data:
        wrapped = [str(text) if col in numeric_columns else
                   wrap_table_text(text, available[col], body_font, renderer)
                   for col, text in enumerate(values)]
        height = max(.45, .18 * max(text.count('\n') + 1 for text in wrapped) + .23)
        prepared.append((wrapped, height))
    measuring.clear()
    pages, page, used = [], [], 0.
    max_body = 12. - top_height - footer_height - header_height
    for row in prepared:
        if page and (len(page) >= 20 or used + row[1] > max_body):
            pages.append(page)
            page, used = [], 0.
        page.append(row)
        used += row[1]
    if page:
        pages.append(page)
    files = []
    for page_number, page in enumerate(pages, 1):
        heights = [header_height] + [height for _, height in page]
        table_height = sum(heights)
        page_height = top_height + table_height + footer_height
        figure = Figure(figsize=(page_width, page_height), dpi=dpi)
        Canvas(figure)
        figure.text(.035, 1 - .25 / page_height, title, fontsize=17,
                    color='#1e292f', va='center')
        page_label = f'第 {page_number} / {len(pages)} 页' if chinese else f'Page {page_number} / {len(pages)}'
        figure.text(.965, 1 - .25 / page_height, page_label, fontsize=10,
                    color='#52616a', ha='right', va='center')
        figure.text(.035, 1 - .56 / page_height, period, fontsize=10,
                    color='#52616a', va='center')
        figure.text(.035, 1 - .83 / page_height, counts, fontsize=10,
                    color='#26343d', va='center')
        divider = 1 - 1.02 / page_height
        figure.add_artist(Line2D([.035, .965], [divider, divider],
                                transform=figure.transFigure, color='#cbd4da', linewidth=.8))
        ax = figure.add_axes([.035, footer_height / page_height, .93, table_height / page_height])
        ax.axis('off')
        table = ax.table(cellText=[values for values, _ in page],
                         colLabels=wrapped_headers, colWidths=widths,
                         cellLoc='center', bbox=[0, 0, 1, 1])
        table.auto_set_font_size(False)
        table.set_fontsize(11)
        for (row, col), cell in table.get_celld().items():
            cell.set_height(heights[row] / table_height)
            cell.set_edgecolor('#cbd4da')
            cell.set_linewidth(.6)
            cell.PAD = .08
            text = cell.get_text()
            text.set_color('#243039')
            if row == 0:
                cell.set_facecolor('#e9eff3')
                text.set_fontproperties(header_font)
            else:
                cell.set_facecolor('#ffffff' if row % 2 else '#f5f7f9')
                font = number_font if col in numeric_columns else body_font
                text.set_fontproperties(font)
                text.set_ha('right' if col in numeric_columns else 'left' if col == len(headers) - 1 else 'center')
                if text.get_text() in ('—', '--'):
                    text.set_ha('center')
                    text.set_color('#71808a')
                if col == status_column:
                    state = text.get_text().replace('\n', ' ')
                    if state in ('成功', '完成(控制器)', 'Succeeded', 'Controller complete'):
                        text.set_color('#246851')
                    elif state in ('进行中', 'In progress'):
                        text.set_color('#89600e')
                if col in numeric_columns:
                    fitted = font.copy()
                    while fitted.get_size_in_points() > 8 and renderer.get_text_width_height_descent(
                            text.get_text(), fitted, False)[0] > available[col]:
                        fitted.set_size(fitted.get_size_in_points() - .5)
                    text.set_fontproperties(fitted)
        figure.text(.035, .28 / page_height, '\n'.join(footer_lines), fontsize=9.5,
                    color='#52616a', va='center', linespacing=1.4)
        # Measure the final canvas so captions cannot run past the page edge.
        figure.canvas.draw()
        final_renderer = figure.canvas.get_renderer()
        for text in figure.texts:
            font = text.get_fontproperties().copy()
            while font.get_size_in_points() > 8 and text.get_window_extent(final_renderer).width > page_width * dpi * .93:
                font.set_size(font.get_size_in_points() - .5)
                text.set_fontproperties(font)
        filename = f'details_{page_number:03d}.png'
        figure.savefig(directory / filename, dpi=dpi, facecolor='white')
        figure.clear()
        files.append(filename)
    return files


def render_reports(report, directory, plot):
    chinese = plot[2]
    def label(cn, en):
        return cn if chinese else en
    start = datetime.datetime.fromisoformat(report['start_time'])
    end = datetime.datetime.fromisoformat(report['end_time'])
    period = label('运行时间：', 'Run: ') + start.strftime('%Y-%m-%d %H:%M:%S') + label(' 至 ', ' to ') + end.strftime('%Y-%m-%d %H:%M:%S %z')
    rows = report['results']
    counts = label(f'有效结果 {len(rows)} 条  |  观测目标 {report["observed_goals"]} 个  |  已排除 {report["observed_goals"] - len(rows)} 个',
                   f'Valid results: {len(rows)}  |  Observed goals: {report["observed_goals"]}  |  Excluded: {report["observed_goals"] - len(rows)}')
    headers = [label('序号', 'No.'), label('坐标系', 'Frame'), label('状态', 'Status'),
               label('位置误差\n(cm)', 'Position error\n(cm)'), label('实际航向\n(°)', 'Actual heading\n(deg)'),
               label('角度偏差\n(°)', 'Heading error\n(deg)'), label('过程样本', 'Samples'), label('说明', 'Notes')]
    data = []
    shared_notes = {'按单个活动导航动作关联（目标消息无UUID）', '完成时刻取成功状态接收时间'}
    for row in rows:
        notes = [note for note in row['notes'] if note not in shared_notes]
        note_text = '；'.join(notes) if chinese else '; '.join('Joined mid-task' if note == '中途加入' else 'See results.json' for note in notes)
        data.append([str(row['index']), row['frame'], label('成功', 'Succeeded'),
                     f'{row["xy_cm"]:.2f}', f'{row["actual_yaw_deg"]:.2f}',
                     f'{row["yaw_error_deg"]:+.2f}', str(row['sample_count']),
                     note_text or ('—' if chinese else '--')])
    if not data:
        missing = '—' if chinese else '--'
        message = label(f'没有满足成功状态和同步 TF 条件的最终结果；{report["observed_sample_count"]} 个过程样本保留在 JSON 中，不作为最终精度。',
                        f'No final results meet success and synchronized TF criteria. {report["observed_sample_count"]} observation samples remain in JSON, not as final accuracy.')
        data = [[missing, missing, label('无有效结果', 'No valid results'), missing, missing, missing, missing, message]]
    footer = [label('按单个活动导航动作推断关联；完成时刻取成功状态接收时间，而非真实动作完成时间。',
                    'Binding is inferred from a single active action. Completion uses success receipt time, not the actual action finish time.'),
              label('角度偏差保留正负号；基于机器人自身定位。过程数据保留在 JSON，不生成额外曲线图片。',
                    'Heading error is signed; metrics use robot localization. Observations remain in JSON without extra curve images.')]
    return render_table_report(label('导航 · 到点精度结果', 'Navigation | Goal accuracy'),
                               period, counts, headers, [.055, .065, .115, .12, .11, .115, .10, .32],
                               data, directory, plot, {3, 4, 5, 6}, footer)


def save_results(records, warnings, root, plot, start, end):
    observations, results, excluded = [], [], []
    for record in records:
        observed = {key: value for key, value in record.items() if key not in ('key', 'pending_deadline')}
        observations.append(observed)
        value = record['final']
        if record['status'] == '成功' and value is not None:
            results.append(dict(value, index=len(results) + 1, original_index=record['index'], frame=record['frame'], target=record['target'],
                                complete_t=record['complete_t'], action_uuid=record['action_uuid'],
                                partial=record['partial'], sample_count=len(record['samples']), notes=record['notes']))
        else:
            reason = '成功但缺少同步定位' if record['status'] == '成功' else \
                     '目标未确认成功完成' if record['status'] == '进行中' else record['status']
            excluded.append(dict(index=record['index'], reason=reason))
    parent = root / 'goal_accuracy' / start.strftime('%Y-%m-%d')
    parent.mkdir(parents=True, exist_ok=True)
    run_name = start.strftime('%Y%m%d_%H%M%S_%f')
    suffix = 0
    while True:
        directory = parent / (run_name + (f'_{suffix}' if suffix else ''))
        try:
            directory.mkdir()
            break
        except FileExistsError:
            suffix += 1
    report = dict(schema=1, start_time=start.isoformat(), end_time=end.isoformat(),
                  valid_count=len(results), observed_goals=len(records),
                  observed_sample_count=sum(len(record['samples']) for record in records),
                  validity_rule='单活动动作关联成功状态，且取得成功状态接收时刻的同步TF；仅过程观测不作为最终结果',
                  warnings=warnings, results=results, observations=observations, excluded=excluded)
    data_file = directory / 'results.json'
    def write_data():
        with data_file.open('w', encoding='utf-8') as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
    write_data()
    try:
        report['images'] = render_reports(report, directory, plot)
    except Exception as ex:
        report['image_error'] = str(ex)
        write_data()
        raise RuntimeError(f'图片生成失败，数据已保存到 {data_file}：{ex}') from ex
    write_data()
    return directory, report


def main(argv=None):
    parser = argparse.ArgumentParser(description='到点精度监控；退出时自动保存PNG图片和JSON数据。')
    parser.add_argument('--output-dir', default=str(Path(__file__).resolve().parent / 'results'), help='结果根目录')
    parser.add_argument('--duration', type=float, default=0., help='监控秒数，0表示持续运行')
    args, ros_args = parser.parse_known_args(argv)
    if not math.isfinite(args.duration) or args.duration < 0:
        parser.error('--duration 应为非负有限秒数')
    if not args.output_dir.strip():
        parser.error('--output-dir 不能为空')
    if ros_args and ros_args[0] != '--ros-args':
        parser.error('不支持的参数：' + ' '.join(ros_args))
    root, plot = prepare_reports(args.output_dir)
    start = datetime.datetime.now().astimezone()
    node = None
    initialized = False
    stopped = [False]
    handlers = {}
    def stop(*_):
        stopped[0] = True
    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, 'SIGHUP', signal.SIGTERM)):
        if sig not in handlers:
            handlers[sig] = signal.signal(sig, stop)
    exit_code = 0
    try:
        rclpy.init(args=ros_args, signal_handler_options=SignalHandlerOptions.NO)
        initialized = True
        node = GoalAccuracy()
        started = time.monotonic()
        while rclpy.ok() and not stopped[0] and (not args.duration or time.monotonic() - started < args.duration):
            rclpy.spin_once(node, timeout_sec=.05)
    except KeyboardInterrupt:
        pass
    except Exception as ex:
        notify('监控失败：' + str(ex))
        exit_code = 1
    finally:
        try:
            if node is not None:
                node.finish_pending(force=True)
            directory, report = save_results(node.records if node else [], node.warnings if node else [],
                                             root, plot, start, datetime.datetime.now().astimezone())
            notify(f'已保存 {report["valid_count"]} 条最终结果、{report["observed_sample_count"]} 个过程样本：{directory}')
        except Exception as ex:
            notify('结果保存失败：' + str(ex))
            exit_code = 1
        finally:
            try:
                if node is not None:
                    node.destroy_node()
            finally:
                try:
                    if initialized:
                        rclpy.try_shutdown()
                finally:
                    for sig, handler in handlers.items():
                        signal.signal(sig, handler)
    return exit_code


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError) as ex:
        raise SystemExit(str(ex))
