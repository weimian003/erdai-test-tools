"use strict";
const monitorUI = { reportId: null, imageKey: "", token: 0, zoom: 100, sort: "cpu_core_pct" };
const monitorReport = () => state.reports.find((report) => report.id === monitorUI.reportId);
const fixed = (value, suffix = "") => Number.isFinite(value) ? value.toFixed(1) + suffix : "--";
function monitorDurationMode() {
  const timer = $("monitor-duration-mode").value === "timer";
  $("monitor-duration-field").hidden = !timer;
  if (timer && Number($("monitor_duration").value) <= 0) $("monitor_duration").value = 300;
}
function renderMonitorControls() {
  const job = state.jobs.find((item) => item.kind === "monitor" && active(item));
  $("start-monitor").disabled = !state.ready || state.connection.status !== "connected" || !!job || state.actions.has("start-monitor");
  $("stop-monitor").disabled = !canStop(job) || state.actions.has("stop-monitor");
  ["monitor_interval", "monitor-duration-mode", "monitor_duration", "monitor_processes", "monitor_sudo_frequency", "monitor_cpu_high", "monitor_memory_high", "monitor_rss_jump"].forEach((id) => { $(id).disabled = !!job || state.actions.has("start-monitor"); });
  const report = monitorReport(); const image = !!report?.images?.length;
  $("monitor-report-run").disabled = !state.reports.some((item) => item.kind === "monitor" && visibleReport(item));
  $("monitor-report-view").disabled = !image;
  $("monitor-report-folder").disabled = !report || report.local_available === false || !["completed", "partial"].includes(report.status);
  ["monitor-report-zoom-in", "monitor-report-zoom-out", "monitor-report-fit"].forEach((id) => { $(id).disabled = !image || $("monitor-report-image").hidden; });
}
function plotMonitor(id, series, maximum = 100, unit = "%") {
  const canvas = $(id); const width = canvas.clientWidth;
  if (!width) return;
  const height = canvas.clientHeight; const dpr = Math.min(devicePixelRatio || 1, 2);
  canvas.width = Math.round(width * dpr); canvas.height = Math.round(height * dpr);
  const ctx = canvas.getContext("2d"); ctx.scale(dpr, dpr);
  const left = 38, top = 12, right = width - 12, bottom = height - 28;
  ctx.font = '10px "Segoe UI",sans-serif'; ctx.strokeStyle = "#e5ebe7"; ctx.fillStyle = "#8b9990";
  for (const value of [0, maximum / 2, maximum]) {
    const y = bottom - value / maximum * (bottom - top);
    ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(right, y); ctx.stroke(); ctx.fillText(value + unit, 0, y + 3);
  }
  const rows = state.monitor?.history || [];
  if (!rows.length) { ctx.fillText("等待有效样本", left + 8, top + 30); return; }
  const first = rows[0].elapsed_seconds, last = rows.at(-1).elapsed_seconds;
  ctx.fillText(duration(first), left, height - 7); ctx.textAlign = "right"; ctx.fillText(duration(last), right, height - 7); ctx.textAlign = "left";
  for (const { get, color } of series) {
    ctx.strokeStyle = color; ctx.fillStyle = color; ctx.lineWidth = 1.8; ctx.beginPath();
    let segment = null, drawing = false;
    for (const row of rows) {
      const value = get(row);
      if (!Number.isFinite(value)) { drawing = false; continue; }
      const x = left + (row.elapsed_seconds - first) / Math.max(1, last - first) * (right - left);
      const y = bottom - Math.max(0, Math.min(maximum, value)) / maximum * (bottom - top);
      if (!drawing || row.collection_segment !== segment) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      drawing = true; segment = row.collection_segment;
      if (rows.length === 1) { ctx.fillRect(x - 2, y - 2, 4, 4); }
    }
    ctx.stroke();
  }
}
function monitorZoom(value) {
  monitorUI.zoom = Math.max(25, Math.min(250, value));
  $("monitor-report-image").style.width = monitorUI.zoom + "%";
  $("monitor-report-zoom").textContent = monitorUI.zoom + "%";
}
async function loadMonitorReport(report, key) {
  const token = ++monitorUI.token; monitorUI.imageKey = key;
  $("monitor-report-image").hidden = true; $("monitor-report-empty").hidden = false;
  $("monitor-report-empty").querySelector("span").textContent = "正在读取本地报告";
  try {
    const image = await api("report_image", report.id, reportImageIndex(report, 0));
    if (token !== monitorUI.token) return;
    if (image.missing) { $("monitor-report-empty").querySelector("span").textContent = "本地报告图片已删除或移动"; renderMonitorControls(); return; }
    $("monitor-report-image").src = image.data;
    $("monitor-report-image").hidden = false; $("monitor-report-empty").hidden = true;
    monitorZoom(100);
  } catch (error) {
    if (token !== monitorUI.token) return;
    $("monitor-report-empty").querySelector("span").textContent = error.message;
  }
  renderMonitorControls();
}
function renderMonitor() {
  const monitor = state.monitor || {}; const row = monitor.latest; const metadata = monitor.metadata || {};
  const job = state.jobs.find((item) => item.kind === "monitor" && active(item));
  $("monitor-status").textContent = job ? `${jobStatus(job)} · ${duration(job.elapsed)}` : statusNames[monitor.status] || "待机";
  $("monitor-device").textContent = metadata.cpu_model ? `${metadata.hostname} · ${metadata.cpu_model} · ${metadata.cores.length} 核 · ${metadata.os} · ${monitor.host}` : state.connection.status === "connected" ? `${state.connection.username}@${state.connection.host}` : "后台未连接";
  $("monitor-cpu").textContent = fixed(row?.cpu_busy_pct, "%");
  $("monitor-iowait").textContent = "I/O wait " + fixed(row?.cpu_iowait_pct, "%");
  $("monitor-memory").textContent = fixed(row?.memory_used_pct, "%");
  $("monitor-memory-size").textContent = row ? `${fixed(row.memory_used_kib / 1048576)} / ${fixed(row.memory_total_kib / 1048576)} GiB` : "--";
  $("monitor-swap").textContent = row ? row.swap_total_kib ? fixed(row.swap_used_kib / row.swap_total_kib * 100, "%") : "未配置" : "--";
  $("monitor-swap-size").textContent = row ? `${fixed(row.swap_used_kib / 1048576)} / ${fixed(row.swap_total_kib / 1048576)} GiB` : "--";
  $("monitor-temperature").textContent = fixed(row?.temperature_c, " °C");
  $("monitor-temperature-source").textContent = Number.isFinite(row?.temperature_c) ? "CPU 传感器" : "无传感器数据";
  $("monitor-temperature-source").title = row?.temperature_source || "";
  $("monitor-frequency").textContent = fixed(row?.cpu_frequency_mhz, " MHz");
  let frequencies = [];
  try { frequencies = JSON.parse(row?.frequency_readings || "[]"); } catch { /* Legacy reports may not have frequency data. */ }
  if (!Array.isArray(frequencies)) frequencies = [];
  const hardware = frequencies.filter((item) => item?.source === "cpuinfo_cur_freq").length;
  $("monitor-frequency-source").textContent = frequencies.length ? `${frequencies.length} 核心组 · ${hardware === frequencies.length ? "硬件接口" : hardware ? "混合接口" : "驱动请求频率"}` : "无频率数据";
  $("monitor-frequency-source").title = frequencies.map((item) => `${item?.policy}: ${fixed(item?.mhz, " MHz")} · ${item?.source || ""}`).join("\n");
  $("monitor-samples").textContent = monitor.sample_count || 0;
  $("monitor-sample-time").textContent = row ? new Date(row.timestamp).toLocaleTimeString("zh-CN", { hour12: false }) : "等待首个有效样本";
  $("monitor-spikes").textContent = `${monitor.spikes || 0} 次事件`;
  const processes = [...(monitor.processes || [])].sort((a, b) => (b[monitorUI.sort] ?? -1) - (a[monitorUI.sort] ?? -1)).slice(0, 10);
  $("monitor-process-table").innerHTML = processes.length ? processes.map((process) => `<tr><td><span>${esc(process.name)}</span><small>PID ${esc(process.pid)}</small></td><td>${fixed(process.cpu_core_pct)}</td><td>${fixed(process.rss_mib)}</td><td>${esc(process.threads)}</td></tr>`).join("") : '<tr><td colspan="4" class="file-empty">暂无进程样本</td></tr>';
  plotMonitor("monitor-cpu-chart", [{ get: (item) => item.cpu_busy_pct, color: "#16805c" }, { get: (item) => item.cpu_iowait_pct, color: "#cb8b32" }]);
  plotMonitor("monitor-memory-chart", [{ get: (item) => item.memory_used_pct, color: "#397cb6" }, { get: (item) => item.swap_total_kib ? item.swap_used_kib / item.swap_total_kib * 100 : null, color: "#c85b68" }]);
  plotMonitor("monitor-temperature-chart", [{ get: (item) => item.temperature_c, color: "#c85b68" }], 100, "°C");
  const peakFrequency = (monitor.history || []).reduce((peak, item) => Number.isFinite(item.cpu_frequency_mhz) ? Math.max(peak, item.cpu_frequency_mhz) : peak, 0);
  plotMonitor("monitor-frequency-chart", [{ get: (item) => item.cpu_frequency_mhz, color: "#397cb6" }], Math.max(1000, Math.ceil(peakFrequency / 1000) * 1000), "");
  const reports = state.reports.filter((report) => report.kind === "monitor" && visibleReport(report));
  if (!reports.some((report) => report.id === monitorUI.reportId)) monitorUI.reportId = reports[0]?.id || null;
  const selector = $("monitor-report-run");
  const signature = JSON.stringify(reports.map((report) => [report.id, report.status]));
  if (selector.dataset.signature !== signature) {
    selector.dataset.signature = signature;
    selector.innerHTML = reports.length ? reports.map((report) => `<option value="${esc(report.id)}">${esc(new Date(report.time).toLocaleString("zh-CN", { hour12: false }))} · ${esc(report.host)} · ${report.status === "exporting" ? "生成报告中" : reportStates[report.status] || esc(report.status)}</option>`).join("") : '<option>暂无报告</option>';
  }
  if (monitorUI.reportId) selector.value = monitorUI.reportId;
  const report = monitorReport();
  $("monitor-report-state").textContent = report?.error || reportAvailabilityText(report) || (report?.images?.length ? "report.png · summary.md · data.zip" : report?.status === "exporting" ? "正在本机生成报告" : "");
  $("monitor-report-state").classList.toggle("error", !!report?.error);
  if (report?.images?.length) {
    const key = `${report.id}:${report.local_dir}:${report.images[0]}`;
    if (key !== monitorUI.imageKey) loadMonitorReport(report, key);
  } else {
    monitorUI.token++; monitorUI.imageKey = ""; $("monitor-report-image").hidden = true; $("monitor-report-empty").hidden = false;
    $("monitor-report-empty").querySelector("span").textContent = reportAvailabilityText(report) || (report?.error ? "报告尚未生成，原始数据保留在本机" : report ? "等待采样结束并生成报告" : "暂无已生成报告");
  }
  renderMonitorControls();
}
window.addEventListener("DOMContentLoaded", () => {
  $("monitor-duration-mode").addEventListener("change", monitorDurationMode);
  bind("start-monitor", async () => { const job = await api("start_monitor", values()); monitorUI.reportId = job.report_id; toast("资源监控已开始"); await poll(); });
  bind("stop-monitor", async () => { const job = state.jobs.find((item) => item.kind === "monitor" && active(item)); if (job) await stopJob(job.id); });
  $("monitor-report-run").addEventListener("change", () => { monitorUI.reportId = $("monitor-report-run").value; renderMonitor(); });
  bind("monitor-report-folder", () => api("open_report_folder", monitorUI.reportId));
  bind("monitor-report-view", async () => { const result = await api("open_report_image", monitorUI.reportId, reportImageIndex(monitorReport(), 0)); if (result?.missing) toast("本地报告图片已删除或移动"); });
  bind("monitor-report-zoom-in", () => monitorZoom(monitorUI.zoom + 25));
  bind("monitor-report-zoom-out", () => monitorZoom(monitorUI.zoom - 25));
  bind("monitor-report-fit", () => monitorZoom(100));
  for (const [id, key] of [["monitor-sort-cpu", "cpu_core_pct"], ["monitor-sort-memory", "rss_mib"]]) bind(id, () => {
    monitorUI.sort = key;
    $("monitor-sort-cpu").setAttribute("aria-pressed", key === "cpu_core_pct"); $("monitor-sort-memory").setAttribute("aria-pressed", key === "rss_mib"); renderMonitor();
  });
  $("monitor-report-image").addEventListener("error", () => { $("monitor-report-image").hidden = true; $("monitor-report-empty").hidden = false; $("monitor-report-empty").querySelector("span").textContent = "报告图片加载失败"; renderMonitorControls(); });
  window.addEventListener("resize", () => { if ($("view-monitor").classList.contains("active")) renderMonitor(); });
});
