#!/usr/bin/env bash
# Robot-local passive monitor; this file contains its own ROS reader.
set -euo pipefail
task_domain="auto"
task_duration="0"
task_output_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/results"
usage() {
  cat <<'USAGE'
路线偏离监控（终端实时显示，结束时保存结果图片）
在机器人上运行：bash path_deviation.sh
先启动定位和导航；Ctrl+C结束监控。
可选：--domain-id 通信域；--duration 秒（到时结束）；--output-dir 结果根目录。
默认保存到脚本所在目录的 results/path_deviation/日期/运行时间/。
需要 python3-matplotlib；建议安装 fonts-noto-cjk 以显示中文图片。
不录包、不控制运动；退出时保存有效结果 PNG 和 JSON 数据。
USAGE
}
while [[ $# -gt 0 ]]; do
 case "$1" in
  --domain-id|--duration|--output-dir)
    [[ $# -ge 2 ]] || { printf '参数 %s 后缺少值\n' "$1" >&2; exit 2; }
    case "$1" in
      --domain-id) task_domain="$2" ;;
      --duration) task_duration="$2" ;;
      --output-dir) task_output_dir="$2" ;;
    esac
    shift 2 ;;
  -h|--help) usage; exit 0 ;;
  *) printf '不支持参数：%s；请直接在机器人上运行本脚本。\n' "$1" >&2; exit 2 ;;
 esac
done
[[ "$task_domain" == auto || "$task_domain" =~ ^[0-9]{1,3}$ ]] || { echo '通信域应为0～232的整数' >&2; exit 2; }
[[ "$task_domain" == auto ]] || (( 10#$task_domain <= 232 )) || { echo '通信域应为0～232的整数' >&2; exit 2; }
[[ "$task_duration" =~ ^[0-9]+([.][0-9]+)?$ ]] || { echo '时长应为非负秒数' >&2; exit 2; }
[[ -n "$task_output_dir" ]] || { echo '结果根目录不能为空' >&2; exit 2; }
if [[ ! -f /opt/ros/jazzy/setup.bash || ! -f /opt/topo_graph_ws/install/setup.bash ]]; then
 echo '未找到ROS或导航安装，请把脚本复制到导航机器人上运行。' >&2
 exit 1
fi
set +u
source /opt/ros/jazzy/setup.bash
source /opt/topo_graph_ws/install/setup.bash
set -u
export PYTHONDONTWRITEBYTECODE=1
exec python3 -u - path "$task_domain" "$task_duration" "$task_output_dir" <<'NAV_MONITOR_PY'
# Embedded passive observer; only local result reports are written.
import argparse,bisect,collections,datetime,json,math,os,re,signal,sys,tempfile,time,unicodedata
from pathlib import Path
def angle(a):return math.atan2(math.sin(a),math.cos(a))
def stamp(msg):return float(msg.sec)+float(msg.nanosec)*1e-9
def yaw(q):
    x,y,z,w=q
    n=math.sqrt(x*x+y*y+z*z+w*w)
    if not math.isfinite(n) or n<1e-8:raise ValueError('无效姿态')
    x,y,z,w=(v/n for v in (x,y,z,w))
    return math.atan2(2*(w*z+x*y),1-2*(y*y+z*z))
def rotate(q,p):
    x,y,z,w=q;n=sum(v*v for v in q)
    if n<1e-12:raise ValueError('无效TF姿态')
    x,y,z,w=(v/math.sqrt(n) for v in q)
    a,b,c=p;u=2*(y*c-z*b);v=2*(z*a-x*c);t=2*(x*b-y*a)
    return [a+w*u+y*t-z*v,b+w*v+z*u-x*t,c+w*t+x*v-y*u]
def multiply(a,b):
    x,y,z,w=a;X,Y,Z,W=b
    return [w*X+x*W+y*Z-z*Y,w*Y-x*Z+y*W+z*X,w*Z+x*Y-y*X+z*W,w*W-x*X-y*Y-z*Z]
def project(x,y,points):
    best=(float('inf'),0.,0.)
    for a,b in zip(points,points[1:]):
        dx,dy=b[0]-a[0],b[1]-a[1];sq=dx*dx+dy*dy
        if sq<1e-12:continue
        u=max(0.,min(1.,((x-a[0])*dx+(y-a[1])*dy)/sq));px=a[0]+u*dx;py=a[1]+u*dy
        d=math.hypot(x-px,y-py);signed=math.copysign(d,dx*(y-py)-dy*(x-px))
        if d<best[0]:best=(d,signed,u)
    return best

def line_info(points):
    length=sum(math.hypot(b[0]-a[0],b[1]-a[1]) for a,b in zip(points,points[1:]))
    if len(points)<2:return length,'无路线'
    a,b=points[0],points[-1];chord=math.hypot(b[0]-a[0],b[1]-a[1])
    if length<2:return length,'过短'
    if chord<2:return length,'非直线'
    distance=max(abs((b[0]-a[0])*(p[1]-a[1])-(b[1]-a[1])*(p[0]-a[0]))/chord for p in points)
    return length,'直线' if distance<=.05 and length<=chord*1.02 else '非直线'

def pose_at(poses,t,gap):
    if not poses:return None
    times=[p['t'] for p in poses];i=bisect.bisect_left(times,t)
    if i<len(poses) and abs(times[i]-t)<1e-7:return poses[i]
    if i==0 or i==len(poses):return None
    a,b=poses[i-1],poses[i]
    if b['t']-a['t']>gap or a['frame']!=b['frame']:return None
    u=(t-a['t'])/(b['t']-a['t'])
    return dict(t=t,frame=a['frame'],x=a['x']+(b['x']-a['x'])*u,y=a['y']+(b['y']-a['y'])*u,
                yaw=angle(a['yaw']+angle(b['yaw']-a['yaw'])*u),
                z=a.get('z',0)+(b.get('z',0)-a.get('z',0))*u)

class Metrics:
    def __init__(self,near=.5,gap=.2):
        self.near=near;self.gap=gap;self.goals=[];self.current=None;self.plans=[];self.poses=[]
        self.routes={};self.actions={};self.meta={};self.warnings=[];self.start=None;self.counter=0;self.archived=[]
    def warn(self,s):
        if s not in self.warnings:self.warnings.append(s)
    def create(self,key,t,partial=False):
        g=dict(id=key,start=t,status='进行中',plan=None,routes=[],action=None,partial=partial,complete=None,
               near_start=None,task=None,deviations=[],pose_previous=None,flags=[],reference_changes=0)
        self.counter+=1;g.update(number=self.counter,n=0,weight=0.,weighted=0.,maximum=None,current_cm=None)
        self.goals.append(g);self.current=g
        if len(self.goals)>50:
            self.archived.extend(self.result_row(old) for old in self.goals[:-50])
            self.goals=self.goals[-50:];live={id(x) for x in self.goals};self.routes={k:v for k,v in self.routes.items() if id(v) in live};self.actions={k:v for k,v in self.actions.items() if id(v) in live}
        return g
    def bind(self,g,plan):
        if g['plan'] is None:g['plan']=plan;return
        if plan['points']!=g['plan']['points'] and plan['points']!=g.get('last_changed_points'):
            g['last_changed_points']=plan['points']
            g['reference_changes']+=1
            if '参考路线变化' not in g['flags']:g['flags'].append('参考路线变化')
    def match(self,g):
        if 'vertices' not in g:
            for plan in reversed(self.plans):
                if g.get('goal_stamp') is not None and plan['t']>=g['goal_stamp']-.2:
                    g['vertices']=(plan['start_id'],plan['goal_id']);g['task_count']=plan['task_count'];self.bind(g,plan);return
            return
        a,b=g['vertices']
        for plan in reversed(self.plans):
            if plan['start_id']==a and plan['goal_id']==b and plan['recv']>=g['start']-2:
                self.bind(g,plan);return
    def feed(self,e):
        typ=e['type'];t=float(e.get('t',e.get('recv',0)));recv=float(e.get('recv',t))
        if typ=='meta':self.meta.update(e);self.start=recv if self.start is None else self.start
        elif typ=='warning':self.warn(e['message'])
        elif typ=='plan':
            self.plans.append(e);self.plans=self.plans[-30:]
            if self.current and self.current['status']=='进行中':self.match(self.current)
        elif typ=='action':
            key=e['action']+':'+e['uuid'];code=e['status'];g=self.actions.get(key)
            if code in (1,2) and g is None:
                candidate=self.current
                if candidate and candidate['status']=='进行中' and candidate['action'] is None and abs(candidate['start']-t)<2:g=candidate
                else:
                    if candidate and candidate['status']=='进行中':candidate['status']='被新目标替换'
                    g=self.create(key,t,partial=self.start is not None and e.get('goal_stamp',t)<self.start-.5)
                g['action']=key;g['goal_stamp']=e.get('goal_stamp',t);self.actions[key]=g;self.match(g)
            if g and code in (4,5,6):
                g['status']={4:'成功',5:'取消',6:'失败'}[code]
                if code==4 and g['complete'] is None:g['complete']=t;g['flags'].append('完成时间取导航状态')
        elif typ=='log':
            text=e.get('text','')
            m=re.search(r'CONTROL_PLAN_ACCEPTED route=(\d+) start_vertex=(-?\d+) goal_vertex=(-?\d+) tasks=(\d+)',text)
            if m:
                route=m[1];g=self.current
                if not g or g['status']!='进行中' or g['complete'] is not None:g=self.create('route:'+route,t)
                g['routes'].append(route);self.routes[route]=g;g['vertices']=(int(m[2]),int(m[3]));g['task_count']=int(m[4]);g['task']=None
                self.match(g)
            m=re.search(r'TASK_START route=(\d+) task=(\d+)/(\d+)',text)
            if m and m[1] in self.routes:
                g=self.routes[m[1]];g['task']=int(m[2]);g['task_count']=int(m[3])
            m=re.search(r'ROUTE_COMPLETE route=(\d+)',text)
            if m and m[1] in self.routes:
                g=self.routes[m[1]];g['complete']=t;g.pop('accuracy',None)
                if '完成时间取导航状态' in g['flags']:g['flags'].remove('完成时间取导航状态')
                if g['action'] is None:g['status']='完成(控制器)'
        elif typ=='profile':
            g=self.routes.get(str(e['route']))
            if g is None and e.get('phase')==1 and self.plans:
                g=self.current
                if g is None or g['status']!='进行中':
                    plan=self.plans[-1];g=self.create('joined:'+str(e['route']),t,True);g['vertices']=(plan['start_id'],plan['goal_id']);g['task_count']=plan['task_count'];self.bind(g,plan)
                if g.get('partial') and g.get('plan'):
                    self.routes[str(e['route'])]=g;g['routes'].append(str(e['route']))
                else:g=None
            if g:g['task']=e['task']
        elif typ=='pose':
            if not all(math.isfinite(e[k]) for k in ['t','x','y','yaw']):self.warn('存在无效定位数据');return
            if self.poses and t<=self.poses[-1]['t']:
                self.warn('定位时间戳重复或倒退，相关采样已跳过');return
            self.poses.append(e)
            if len(self.poses)>300:self.poses=self.poses[-300:]
            g=self.current
            if g and g['status']=='进行中' and g['complete'] is None:self.measure(g,e)
        self.finalize(recv)
    def measure(self,g,p):
        plan=g['plan']
        if not plan:return
        if p['frame']!=plan['frame']:
            self.warn('定位与路线坐标系不一致，已跳过');return
        d,_,_=project(p['x'],p['y'],plan['points']);g['current_cm']=100*d if math.isfinite(d) else None
        previous=g['pose_previous'];g['pose_previous']=p
        end=plan['points'][-1]
        if g.get('task')==g.get('task_count',0)-1 and math.hypot(p['x']-end[0],p['y']-end[1])<=self.near and g['near_start'] is None:g['near_start']=p['t']
        if previous is None:return
        dt=p['t']-previous['t'];step=math.hypot(p['x']-previous['x'],p['y']-previous['y'])
        if dt>self.gap:
            if '定位有间断' not in g['flags']:g['flags'].append('定位有间断')
            return
        if step>.3 and step/dt>3:
            if '定位跳变' not in g['flags']:g['flags'].append('定位跳变')
            return
        if step/dt<.03:return
        d,signed,_=project(p['x'],p['y'],plan['points'])
        if math.isfinite(d):
            g['n']+=1;g['weight']+=dt;g['weighted']+=d*dt;g['maximum']=d if g['maximum'] is None else max(g['maximum'],d)
    def finalize(self,now,force=False):
        for g in self.goals:
            if g['complete'] is None or 'accuracy' in g or not (force or now>=g['complete']+.3):continue
            plan=g['plan'];pose=pose_at(self.poses,g['complete'],self.gap)
            if plan is None:g['accuracy']=None;g['flags'].append('缺少对应规划目标');continue
            if pose is None or pose['frame']!=plan['frame']:
                g['accuracy']=None;g['flags'].append('完成时缺少同步定位');continue
            end=plan['points'][-1];heading=plan.get('goal_yaw')
            height=self.meta.get('base_ground_height_m')
            if height is not None and 'z' in pose and abs(pose['z']-end[2]-height)>.6:
                g['accuracy']=None;g['flags'].append('完成时高度不匹配');continue
            g['accuracy']={'xy_cm':100*math.hypot(pose['x']-end[0],pose['y']-end[1]),
                           'actual_yaw_deg':math.degrees(pose['yaw']),
                           'goal_yaw_deg':None if heading is None else math.degrees(heading),
                           'yaw_error_deg':None if heading is None else abs(math.degrees(angle(pose['yaw']-heading))),
                           'adjust_s':None if g['near_start'] is None or g['partial'] else max(0,g['complete']-g['near_start'])}
    def result_row(self,g):
        p=g['plan'];a=g.get('accuracy') or {};flags=list(g['flags'])
        if g['partial']:flags.append('中途加入')
        if not p:flags.append('缺路线')
        length,shape=line_info(p['points']) if p else (0,'无路线')
        row=dict(index=g['number'],goal=str(g.get('vertices',('?', '?'))[1]),status=g['status'],xy_cm=a.get('xy_cm'),actual_yaw_deg=a.get('actual_yaw_deg'),goal_yaw_deg=a.get('goal_yaw_deg'),yaw_error_deg=a.get('yaw_error_deg'),adjust_s=a.get('adjust_s'),current_cm=g['current_cm'] if g['status']=='进行中' else None,mean_cm=100*g['weighted']/g['weight'] if g['weight'] else None,max_cm=100*g['maximum'] if g['maximum'] is not None else None,n=g['n'],shape=shape,length_m=length,note='；'.join(dict.fromkeys(flags)) or '—',partial=g['partial'],complete_t=g['complete'],reference=p.get('reference','未注明') if p else None,reference_changes=g['reference_changes'])
        return {k:None if isinstance(v,float) and not math.isfinite(v) else v for k,v in row.items()}
    def rows(self):return [self.result_row(g) for g in self.goals[-10:]]
    def result_rows(self):return self.archived+[self.result_row(g) for g in self.goals]


def prepare_reports(output_dir):
    root=Path(output_dir).expanduser().resolve()
    try:
        root.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryFile(dir=root):pass
    except OSError as ex:raise RuntimeError('结果目录不可写：'+str(root)+'；请用 --output-dir 指定可写目录') from ex
    try:
        import matplotlib
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib import font_manager
    except ImportError as ex:
        raise RuntimeError('缺少绘图库，请先安装：sudo apt install python3-matplotlib（中文字体：fonts-noto-cjk）') from ex
    fonts={font.name for font in font_manager.fontManager.ttflist}
    preferred=['Noto Sans CJK SC','Noto Sans CJK JP','WenQuanYi Micro Hei','Microsoft YaHei','SimHei']
    font=next((name for name in preferred if name in fonts),None)
    if font:matplotlib.rcParams['font.family']=[font]
    matplotlib.rcParams['axes.unicode_minus']=False
    return root,(Figure,FigureCanvasAgg,font is not None)

def valid_result(row,kind):
    if kind=='goal':
        if row['status'] not in ('成功','完成(控制器)') or row['complete_t'] is None:return False,'任务未成功完成'
        if row['xy_cm'] is None:return False,'缺少有效的完成时同步定位'
    else:
        if row['n']<=0 or row['mean_cm'] is None or row['max_cm'] is None:return False,'没有有效运动样本'
    return True,None

def report_text(value,chinese):
    if chinese:return str(value)
    translations={'进行中':'In progress','成功':'Succeeded','完成(控制器)':'Controller complete',
        '取消':'Canceled','失败':'Failed','被新目标替换':'Replaced','中途加入':'Joined mid-task',
        '缺路线':'No route','直线':'Straight','非直线':'Non-straight','过短':'Short','无路线':'No route',
        '参考路线变化':'Reference changed','定位有间断':'Pose gaps','定位跳变':'Pose jumps',
        '完成时间取导航状态':'Action completion time','缺少对应规划目标':'No matching goal',
        '完成时缺少同步定位':'No synchronized final pose','完成时高度不匹配':'Height mismatch',
        '完整任务':'Full task','已观测片段':'Observed segment','到点测量':'Goal measurement','—':'--'}
    return '; '.join(translations.get(part,'See results.json') for part in str(value).split('；'))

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


def render_results(rows, kind, directory, plot, start, end, total):
    chinese = plot[2]
    def label(cn, en):
        return cn if chinese else en
    title = label('巡航 · 到点精度结果', 'Cruise | Goal accuracy') if kind == 'goal' else label('巡航 · 路线偏离结果', 'Cruise | Path deviation')
    period = label('运行时间：', 'Run: ') + start.strftime('%Y-%m-%d %H:%M:%S') + label(' 至 ', ' to ') + end.strftime('%Y-%m-%d %H:%M:%S %z')
    counts = label(f'有效结果 {len(rows)} 条  |  观测任务 {total} 条  |  已排除 {total - len(rows)} 条',
                   f'Valid results: {len(rows)}  |  Observed tasks: {total}  |  Excluded: {total - len(rows)}')
    columns = [('index', label('序号', 'No.')), ('goal', label('目标点', 'Goal ID')), ('status', label('状态', 'Status'))]
    if kind == 'goal':
        columns += [('xy_cm', label('位置误差\n(cm)', 'Position error\n(cm)')),
                    ('actual_yaw_deg', label('实际航向\n(°)', 'Actual heading\n(deg)')),
                    ('yaw_error_deg', label('航向误差\n(°)', 'Heading error\n(deg)')),
                    ('adjust_s', label('近点耗时\n(s)', 'Near-goal time\n(s)'))]
    else:
        columns += [('mean_cm', label('平均偏离\n(cm)', 'Mean deviation\n(cm)')),
                    ('n', label('运动样本', 'Motion samples')), ('shape', label('路线类型', 'Route type'))]
    columns += [('note', label('说明', 'Notes'))]
    data = []
    for row in rows:
        notes = row['note'] if kind == 'goal' else row['result_scope'] + ('；' + row['note'] if row['note'] != '—' else '')
        values = []
        for field, _ in columns:
            value = notes if field == 'note' else pretty(row[field])
            if field in ('status', 'shape', 'note'):
                value = report_text(value, chinese)
            elif value == '—' and not chinese:
                value = '--'
            values.append(str(value))
        data.append(values)
    if not data:
        missing = '—' if chinese else '--'
        empty_row = [missing] * len(columns)
        empty_row[2] = label('无有效结果', 'No valid results')
        empty_row[-1] = label('本次运行没有符合筛选条件的结果；排除原因保存在 results.json。',
                             'No results meet the validity criteria. Exclusion reasons are saved in results.json.')
        data = [empty_row]
    footer = [label('“—”表示缺失，不代表 0；序号按有效结果连续排列，目标点 ID 保持不变。',
                    '-- means unavailable, not zero. Result numbers are contiguous; goal IDs are unchanged.')]
    footer.append(label('指标基于机器人自身定位；近点耗时从最后一段任务进入目标 0.5 m 范围起计。',
                        'Metrics use robot localization. Near-goal time begins within 0.5 m of the final task goal.')
                  if kind == 'goal' else label('平均偏离为运动样本的时间加权均值；“已观测片段”不代表完整任务。',
                                              'Mean deviation is time-weighted over motion samples. Observed segments are not full tasks.'))
    widths = [.055, .065, .115, .12, .11, .115, .10, .32] if kind == 'goal' else [.06, .07, .13, .16, .13, .13, .32]
    return render_table_report(title, period, counts, [text for _, text in columns], widths, data,
                               directory, plot, {3, 4, 5, 6} if kind == 'goal' else {3, 4}, footer)


def save_results(engine,kind,output_root,plot,start,end):
    rows=[];excluded=[]
    for row in engine.result_rows():
        valid,reason=valid_result(row,kind)
        if valid:
            row=dict(row,original_index=row['index'],index=len(rows)+1)
            row['result_scope']='到点测量' if kind=='goal' else '完整任务' if row['status'] in ('成功','完成(控制器)') and not row['partial'] else '已观测片段'
            rows.append(row)
        else:excluded.append(dict(row,exclusion_reason=reason))
    name='goal_accuracy' if kind=='goal' else 'path_deviation'
    parent=output_root/name/start.strftime('%Y-%m-%d');parent.mkdir(parents=True,exist_ok=True)
    run_name=start.strftime('%Y%m%d_%H%M%S_%f');suffix=0
    while True:
        directory=parent/(run_name+(f'_{suffix}' if suffix else ''))
        try:directory.mkdir();break
        except FileExistsError:suffix+=1
    report=dict(schema=1,kind=kind,start_time=start.isoformat(),end_time=end.isoformat(),
        observed_tasks=len(rows)+len(excluded),valid_count=len(rows),excluded_count=len(excluded),
        validity_rule='成功完成且有有效同步定位' if kind=='goal' else '至少一个有效运动样本；未完整观测的任务标为已观测片段',
        metadata=engine.meta,warnings=engine.warnings,results=rows,excluded=excluded)
    data_file=directory/'results.json'
    def write_data():
        with data_file.open('w',encoding='utf-8') as f:json.dump(report,f,ensure_ascii=False,indent=2,allow_nan=False)
    write_data()
    try:
        report['images']=render_results(rows,kind,directory,plot,start,end,len(rows)+len(excluded))
    except Exception as ex:
        report['image_error']=str(ex);write_data()
        raise RuntimeError('图片生成失败；有效数据已保存到 '+str(data_file)+'：'+str(ex)) from ex
    write_data()
    return directory,len(rows)

# Export outside the ROS loop so graceful stops and callback errors keep results.
def observe(kind,domain,duration,output_dir):
    start=datetime.datetime.now().astimezone();engine=Metrics()
    output_root,plot=prepare_reports(output_dir)
    try:_observe(kind,domain,duration,engine)
    finally:
        original_error=sys.exc_info()[1]
        try:
            engine.finalize(0.,True)
            directory,count=save_results(engine,kind,output_root,plot,start,datetime.datetime.now().astimezone())
            try:print(f'已保存 {count} 条有效结果（PNG/JSON）：{directory}',file=sys.stderr,flush=True)
            except BrokenPipeError:pass
        except Exception as ex:
            if original_error is None:raise
            try:print('结果保存失败：'+str(ex),file=sys.stderr,flush=True)
            except BrokenPipeError:pass


DDS_KEYS=['RMW_IMPLEMENTATION','CYCLONEDDS_URI','ROS_LOCALHOST_ONLY','ROS_AUTOMATIC_DISCOVERY_RANGE','ROS_STATIC_PEERS','ROS_DISCOVERY_SERVER','FASTRTPS_DEFAULT_PROFILES_FILE','FASTDDS_DEFAULT_PROFILES_FILE']

def runtime_environment(domain=None,proc_root=Path('/proc')):
    candidates=[]
    for proc in proc_root.glob('[0-9]*'):
        try:
            if int(proc.name)==os.getpid():continue
            argv=[x.decode(errors='replace') for x in (proc/'cmdline').read_bytes().split(bytes([0])) if x]
            nav=any(x.startswith('/opt/topo_graph_ws/install/') for x in argv)
            if not nav and not any(x.startswith('/opt/mapping_ws/') for x in argv):continue
            env=dict(x.split(b'=',1) for x in (proc/'environ').read_bytes().split(bytes([0])) if b'=' in x)
            actual=env.get(b'ROS_DOMAIN_ID',b'0').decode()
            if domain is not None and actual!=str(domain) or not env.get(b'RMW_IMPLEMENTATION'):continue
            rank=0 if any(x.endswith('/controller_server') for x in argv) else 1 if nav else 2
            candidates.append((rank,int(proc.name),actual,env))
        except OSError:pass
    if not candidates:return None
    priority=min(x[0] for x in candidates);preferred=[x for x in candidates if x[0]==priority]
    if domain is None and len({x[2] for x in preferred})>1:raise ValueError('发现多个导航通信域，请用 --domain-id 指定本次导航的域')
    _,_,actual,env=min(preferred,key=lambda x:x[1])
    return {'ROS_DOMAIN_ID':actual,**{k:env.get(k.encode(),b'').decode() for k in DDS_KEYS}}


def pretty(v):return '—' if v is None else f'{v:.2f}' if isinstance(v,float) else str(v)
def cell_width(s):return sum(2 if unicodedata.east_asian_width(c) in 'WF' else 1 for c in s)
def print_snapshot(engine,kind):
    cols=[('index','序号'),('goal','目标'),('status','状态')]
    if kind=='goal':cols += [('xy_cm','位置误差cm'),('actual_yaw_deg','实际航向°'),('yaw_error_deg','航向误差°'),('adjust_s','近点耗时s')]
    else:cols += [('current_cm','当前偏离cm'),('mean_cm','平均偏离cm'),('n','运动样本'),('shape','路线')]
    cols += [('note','说明')]
    rows=engine.rows();data=[[label for _,label in cols]]+[[pretty(r[k]) for k,_ in cols] for r in rows]
    widths=[max(cell_width(row[i]) for row in data) for i in range(len(cols))]
    print('\n'+time.strftime('%H:%M:%S')+'  '+('到点精度' if kind=='goal' else '路线偏离')+'（定位坐标）')
    for row in data:print(' | '.join(s+' '*(w-cell_width(s)) for s,w in zip(row,widths)))
    if not rows:print('等待导航任务及有效定位…')
    print('Ctrl+C结束监控；结束时保存有效结果 PNG/JSON。',flush=True)

def _observe(kind,domain,duration,engine):
    args=type('Options',(),dict(sample_hz=20.,duration=duration,odom_topic='/route3d/base_odom_hf',base_frame='base_link',near=.5,gap=.2,require_runtime=domain is None,auto_domain=domain is None))()
    if args.sample_hz<=0 or args.duration<0:raise ValueError('监控参数不正确')
    # Inherit only DDS settings from existing navigation; never alter its processes.
    requested=domain
    environment=runtime_environment(requested);deadline=time.monotonic()+12
    while environment is None and args.require_runtime and time.monotonic()<deadline:
        time.sleep(.5);environment=runtime_environment(requested)
    if environment is None and args.require_runtime:raise RuntimeError('未找到可读取的导航通信配置，请先启动定位及导航，再运行测试脚本')
    if environment:
        for k,value in environment.items():
            if value:os.environ[k]=value
            else:os.environ.pop(k,None)
    if domain is not None:os.environ['ROS_DOMAIN_ID']=str(domain)
    keys=DDS_KEYS
    import rclpy
    from rclpy.qos import QoSProfile,ReliabilityPolicy,DurabilityPolicy
    from rclpy.time import Time
    from rosidl_runtime_py.utilities import get_message
    import tf2_ros
    from rclpy.signals import SignalHandlerOptions
    rclpy.init(args=['--ros-args','--disable-external-lib-logs'],signal_handler_options=SignalHandlerOptions.NO);node=rclpy.create_node('navigation_test_observer_'+str(os.getpid()),enable_rosout=False,start_parameter_services=False)
    stop=[False]
    def signal_stop(*_):stop[0]=True
    signal.signal(signal.SIGINT,signal_stop);signal.signal(signal.SIGTERM,signal_stop);signal.signal(signal.SIGHUP,signal_stop)
    buffer=tf2_ros.Buffer();listener=tf2_ros.TransformListener(buffer,node);last_show=[-100.];last_valid=[time.monotonic()]
    subscriptions={};plans={};paths={};frame=[''];last_pose=[-float('inf')];odom_seen=[0];last_odom_recv=[time.monotonic()];ready_sent=[False];warned={};started=time.monotonic()
    def now():return node.get_clock().now().nanoseconds/1e9
    def display(force=False):
        if not force and time.monotonic()-last_show[0]<2:return
        last_show[0]=time.monotonic();engine.finalize(now())
        if engine.current and engine.current['status']=='进行中' and time.monotonic()-last_valid[0]>3:engine.current['current_cm']=None
        print_snapshot(engine,kind)
    def emit(e):
        e.setdefault('recv',now());e.setdefault('t',e['recv']);engine.feed(e)
        if e['type']=='warning':print('提示：'+e['message'],flush=True)
        elif e['type']=='meta':print('当前机器：'+str(e['robot'])+' / '+e['machine_id'][:8]+'；通信域 '+os.environ.get('ROS_DOMAIN_ID','0'),flush=True)
        elif e['type']=='ready':print('监控已就绪；当前任务或下一次导航的数据会显示在下面。',flush=True)
    def warning(s):
        if time.monotonic()-warned.get(s,-100)>10:emit({'type':'warning','message':s});warned[s]=time.monotonic()
    version={}
    p=Path('/opt/topo_graph_ws/VERSION')
    if p.is_file():version=dict(x.split('=',1) for x in p.read_text().splitlines() if '=' in x)
    identity=Path('/etc/machine-id').read_text().strip()
    height=None
    try:
        import yaml
        cfg=yaml.safe_load(Path('/opt/topo_graph_ws/config/route3d_nav2_plugins/robot_profiles.yaml').read_text());height=cfg[version['robot_type']]['body']['height_m']
    except (ImportError,OSError,KeyError,ValueError):pass
    emit(dict(type='meta',schema=1,machine_id=identity,robot=version.get('robot_type','unknown'),version=version,
              record_start=now(),dds_environment={k:os.environ.get(k,'') for k in ['ROS_DOMAIN_ID',*keys]},base_ground_height_m=height,settings={'near_m':args.near,'max_pose_gap_s':args.gap,'sample_hz':args.sample_hz}))
    try:
        from nav_privacy_navigation.navigation_launch import runtime_name
        def topic(s):return runtime_name(s,'topic')
    except ImportError:
        if version.get('privacy_mode')=='product':raise RuntimeError('当前为混淆包，缺少实际话题解析模块')
        def topic(s):return s
    def key(msg):return (msg.header.frame_id,msg.header.stamp.sec,msg.header.stamp.nanosec)
    def publish_plan(k,fallback=False):
        if k not in plans or (k not in paths and not fallback):return
        item=plans.pop(k);event=item['event'];matched=paths.get(k)
        if matched:event['points']=matched;event['reference']='全局规划路线'
        else:event['reference']='拓扑点连线';warning('未取得配对全局路线，本次使用拓扑点连线')
        if not all(math.isfinite(v) for p in event['points'] for v in p):warning('路线含无效位置，已跳过');return
        frame[0]=event['frame'];emit(event)
    def tasks(msg):
        if not msg.tasks:return
        final=msg.tasks[-1];points=[]
        for task in msg.tasks:
            for w in task.waypoints:
                p=[w.position.x,w.position.y,w.position.z]
                if not points or p!=points[-1]:points.append(p)
        if not points:return
        goal_yaw=None;heading_source='未要求'
        if final.align_goal_yaw and final.waypoints:goal_yaw=final.waypoints[-1].rpy.z;heading_source='目标点朝向'
        elif final.resolved_controller_mode=='pid' and final.obstacle_mode==0 and final.edge_ids:
            try:
                graph=json.loads(Path(msg.source_graph).read_text());edge=graph['edges'][str(final.edge_ids[0])]
                if edge.get('meta',{}).get('dir',0)!=0:
                    a,b=final.waypoints[0].position,final.waypoints[-1].position
                    if math.hypot(b.x-a.x,b.y-a.y)>=.1:
                        goal_yaw=math.atan2(b.y-a.y,b.x-a.x)+(math.pi if final.reverse_motion else 0);heading_source='定向边机身朝向'
            except (OSError,ValueError,KeyError):warning('未能读取定向边朝向，航向误差暂不统计')
        k=key(msg);plans[k]={'created':time.monotonic(),'event':dict(type='plan',t=stamp(msg.header.stamp),recv=now(),frame=msg.header.frame_id,
            start_id=msg.route_start_id,goal_id=msg.route_goal_id,planning_sequence=msg.route_sequence,points=points,
            goal_yaw=goal_yaw,heading_source=heading_source,task_count=len(msg.tasks))};publish_plan(k)
    def path(msg):
        if not msg.poses:return
        k=key(msg);paths[k]=[[p.pose.position.x,p.pose.position.y,p.pose.position.z] for p in msg.poses]
        while len(paths)>40:paths.pop(next(iter(paths)))
        publish_plan(k)
    def odom(msg):
        odom_seen[0]+=1;last_odom_recv[0]=time.monotonic()
        t=stamp(msg.header.stamp)
        if not frame[0]:return
        if t<=0:warning('定位时间戳为零');return
        if t<last_pose[0]:warning('定位时间戳倒退，暂停当前时间段采样');return
        if t-last_pose[0]<1/args.sample_hz-1e-6:return
        if msg.child_frame_id!=args.base_frame:warning('定位子坐标系不是'+args.base_frame+'，请使用标准机体里程计');return
        p=msg.pose.pose.position;q=msg.pose.pose.orientation;xyz=[p.x,p.y,p.z];quat=[q.x,q.y,q.z,q.w]
        if msg.header.frame_id!=frame[0]:
            try:
                tf=buffer.lookup_transform(frame[0],msg.header.frame_id,Time.from_msg(msg.header.stamp)).transform
                rot=[tf.rotation.x,tf.rotation.y,tf.rotation.z,tf.rotation.w]
                xyz=rotate(rot,xyz);xyz=[v+s for v,s in zip(xyz,[tf.translation.x,tf.translation.y,tf.translation.z])];quat=multiply(rot,quat)
            except Exception:warning('缺少定位时刻到路线坐标系的TF，相关采样已跳过');return
        try:heading=yaw(quat)
        except ValueError:warning('定位姿态无效');return
        if not all(math.isfinite(x) for x in xyz):warning('定位位置无效');return
        last_pose[0]=t;last_valid[0]=time.monotonic();emit(dict(type='pose',t=t,frame=frame[0],x=xyz[0],y=xyz[1],z=xyz[2],yaw=heading))
    def logs(msg):
        if any(k in msg.msg for k in ['CONTROL_PLAN_ACCEPTED route=','TASK_START route=','ROUTE_COMPLETE route=']):
            emit(dict(type='log',t=stamp(msg.stamp),text=msg.msg))
    def status(msg,action):
        for s in msg.status_list:
            emit(dict(type='action',t=now(),action=action,uuid=bytes(s.goal_info.goal_id.uuid).hex(),goal_stamp=stamp(s.goal_info.stamp),status=s.status))
    def profile(msg):emit(dict(type='profile',t=stamp(msg.header.stamp),route=msg.route_sequence,task=msg.task_index,phase=msg.phase))
    desired=[(args.odom_topic,odom,False),('/rosout',logs,False),('/route3d/topology_path',path,True),
        ('/route3d/nav2/sliced_tasks',tasks,True),('/route3d/motion_profile_state',profile,False),
        ('/navigate_to_pose/_action/status',lambda m:status(m,'navigate_to_pose'),True),
        ('/navigate_through_poses/_action/status',lambda m:status(m,'navigate_through_poses'),True)]
    def discover():
        available=dict(node.get_topic_names_and_types())
        for canonical,callback,latched in desired:
            name=topic(canonical)
            if name in subscriptions or name not in available:continue
            try:
                typ=get_message(available[name][0]);durability=DurabilityPolicy.VOLATILE;reliability=ReliabilityPolicy.BEST_EFFORT
                retained=[i for i in node.get_publishers_info_by_topic(name) if i.qos_profile.durability==DurabilityPolicy.TRANSIENT_LOCAL]
                if latched and retained:
                    durability=DurabilityPolicy.TRANSIENT_LOCAL
                    # Reliable retained topics need reliable readers for historical delivery in Fast DDS.
                    if all(i.qos_profile.reliability==ReliabilityPolicy.RELIABLE for i in retained):reliability=ReliabilityPolicy.RELIABLE
                qos=QoSProfile(depth=100,reliability=reliability,durability=durability)
                subscriptions[name]=node.create_subscription(typ,name,callback,qos)
                emit(dict(type='subscription',topic=name,message_type=available[name][0]))
            except Exception as ex:warning('无法订阅 '+name+'：'+str(ex))
    try:
        last_discover=-10
        while rclpy.ok() and not stop[0] and (not args.duration or time.monotonic()-started<args.duration):
            rclpy.spin_once(node,timeout_sec=.05);display()
            if time.monotonic()-last_discover>1:
                discover();last_discover=time.monotonic()
                required=[args.odom_topic,'/rosout','/route3d/topology_path','/route3d/nav2/sliced_tasks']
                if not ready_sent[0] and odom_seen[0]>=2 and all(topic(t) in subscriptions for t in required):
                    emit(dict(type='ready'));ready_sent[0]=True
                for k,item in list(plans.items()):
                    if time.monotonic()-item['created']>1:publish_plan(k,True)
            if ready_sent[0] and time.monotonic()-last_odom_recv[0]>3:warning('定位输入中断；如刚重启导航，请重新运行测试脚本')
            if time.monotonic()-started>15 and topic(args.odom_topic) not in subscriptions:warning('未发现标准机体定位输入，请先启动定位和导航')
        engine.finalize(now(),True);display(True);print('监控已结束。',flush=True)
    finally:
        node.destroy_node()
        if rclpy.ok():rclpy.shutdown()

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('kind',choices=['goal','path']);p.add_argument('domain');p.add_argument('duration',type=float);p.add_argument('output_dir');a=p.parse_args();domain=None if a.domain=='auto' else int(a.domain)
    if not math.isfinite(a.duration) or a.duration<0 or (domain is not None and not 0<=domain<=232):raise SystemExit('参数不正确')
    try:observe(a.kind,domain,a.duration,a.output_dir)
    except KeyboardInterrupt:pass
    except BrokenPipeError:pass
    except Exception as e:raise SystemExit('监控失败：'+str(e))

NAV_MONITOR_PY
