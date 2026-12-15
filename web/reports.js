"use strict";
const reportStates = { queued: "准备脚本", running: "测试运行中", collecting: "下载结果中", completed: "已保存到本机", partial: "结果可能不完整", failed: "结果收集失败", cancelled: "已取消", stopped: "已停止", unknown: "远端状态未确认" };
let reportSignature = "";
function visibleReport(report) {
  return !!report.images?.length || ["queued", "running", "collecting", "exporting"].includes(report.status) || !(report.missing_images || (report.local_available === false && ["completed", "partial"].includes(report.status)));
}
const visibleReports = () => state.reports.filter(visibleReport);
function selectedReport() { return state.reports.find((report) => report.id === state.reportId); }
function reportImageIndex(report, page) { return report?.image_indexes?.[page] ?? page; }
function reportAvailabilityText(report) {
  if (report?.unsafe_images) return "部分图片路径不安全，未加载";
  if (report?.local_available === false && ["completed", "partial"].includes(report.status)) return "本地结果目录已删除或移动";
  return report?.missing_images ? `${report.missing_images} 张本地图片已删除或移动` : "";
}
function durationMode() {
  const timer = $("script-duration-mode").value === "timer";
  $("script-duration-field").hidden = !timer;
  if (timer && Number($("script_duration").value) <= 0) $("script_duration").value = 300;
}
function renderReportControls() {
  const report = selectedReport(); const count = report?.images?.length || 0;
  const online = state.connection.status === "connected";
  const script = selectedScript();
  const job = selectedScriptJob();
  $("run-script").disabled = !state.ready || !online || !script || script.available === false || !!job || state.jobs.some((item) => item.operation === "delete" && active(item)) || state.actions.has("run-script");
  $("stop-script").disabled = !canStop(job) || state.actions.has("stop-script");
  $("stop-script").title = job?.status === "stopping" ? job.execution_status ? "正在取消结果下载" : "等待脚本保存结果" : job?.status === "collecting" ? "取消结果下载" : "停止脚本并收集结果";
  $("report-run").disabled = !visibleReports().length;
  $("report-page").disabled = !count;
  $("report-prev").disabled = !count || state.reportPage <= 0;
  $("report-next").disabled = !count || state.reportPage >= count - 1;
  $("retry-report").disabled = !state.ready || !online || report?.local_only || (!report?.execution_status && !report?.recoverable) || state.jobs.some((job) => job.report_id === state.reportId && active(job)) || state.actions.has("retry-report");
  $("retry-report").title = report?.recoverable ? "核验已导出的结果并重新下载" : "重新下载结果";
  $("open-report-folder").disabled = !report || report.local_available === false || !["completed", "partial"].includes(report.status);
  $("open-report-image").disabled = !count || $("report-image").hidden;
  ["report-zoom-in", "report-zoom-out", "report-fit"].forEach((id) => { $(id).disabled = !count || $("report-image").hidden; });
  $("open-results-root").disabled = !state.ready;
}
function renderReports(force = false) {
  const signature = JSON.stringify([state.reports, state.reportId, state.reportPage]);
  if (!force && signature === reportSignature) return;
  reportSignature = signature;
  const reports = visibleReports();
  if (!state.reportId || !reports.some((report) => report.id === state.reportId)) { state.reportId = reports[0]?.id || null; state.reportPage = 0; }
  $("report-count").textContent = reports.length;
  $("report-run").innerHTML = reports.length ? reports.map((report) => `<option value="${esc(report.id)}">${esc(new Date(report.time).toLocaleString("zh-CN", { hour12: false }))} · ${esc(report.name)} · ${report.images?.length || 0} 张 · ${reportStates[report.status] || esc(report.status)}</option>`).join("") : '<option value="">暂无结果</option>';
  if (state.reportId) $("report-run").value = state.reportId;
  const report = selectedReport(); const images = report?.images || [];
  state.reportPage = Math.min(state.reportPage, Math.max(0, images.length - 1));
  $("report-page").innerHTML = images.length ? images.map((path, index) => `<option value="${index}">${index + 1} / ${images.length} · ${esc(path.split("/").pop())}</option>`).join("") : "<option>暂无图片</option>";
  if (images.length) $("report-page").value = state.reportPage;
  $("report-state").textContent = report ? `${report.status === "exporting" ? "正在本机生成资源报告" : reportStates[report.status] || report.status}${reportAvailabilityText(report) ? " · " + reportAvailabilityText(report) : ""}${report.error ? " · " + report.error : ""}` : "";
  $("report-state").classList.toggle("error", !!report?.error);
  if (images.length) {
    const key = `${report.id}:${report.local_dir}:${images[state.reportPage]}`;
    if (key !== state.reportImageKey) loadReportImage(key);
  } else {
    state.reportImageKey = ""; state.reportLoadToken += 1;
    $("report-image").hidden = true; $("report-empty").hidden = false;
    $("report-image-path").textContent = "";
    $("report-empty-text").textContent = reportAvailabilityText(report) || (!report ? "暂无图片结果" : ["queued", "running", "collecting"].includes(report.status) ? reportStates[report.status] : report.error ? "本次结果尚未下载完成" : "本次未生成图片");
  }
  renderReportControls();
}
async function loadReportImage(key) {
  const reportId = state.reportId; const page = state.reportPage; const token = ++state.reportLoadToken;
  state.reportImageKey = key;
  $("report-image").hidden = true; $("report-empty").hidden = false; $("report-empty-text").textContent = "正在读取本地图片…";
  $("report-image-path").textContent = "";
  try {
    const result = await api("report_image", reportId, reportImageIndex(selectedReport(), page));
    if (token !== state.reportLoadToken || reportId !== state.reportId || page !== state.reportPage) return;
    if (result.missing) { $("report-empty-text").textContent = "本地图片已删除或移动"; renderReportControls(); return; }
    $("report-image").src = result.data;
    $("report-image").hidden = false; $("report-empty").hidden = true;
    $("report-image-path").textContent = `${result.path} · ${result.dimensions[0]}×${result.dimensions[1]}`;
    zoomReport(100);
  } catch (error) {
    if (token !== state.reportLoadToken) return;
    $("report-empty-text").textContent = error.message;
    toast(error.message, true);
  }
  renderReportControls();
}
function zoomReport(zoom) {
  state.reportZoom = Math.max(25, Math.min(250, zoom));
  $("report-image").style.width = state.reportZoom + "%";
  $("report-zoom-label").textContent = state.reportZoom + "%";
}
function selectReportPage(page) { state.reportPage = page; renderReports(true); }
window.addEventListener("DOMContentLoaded", () => {
  $("script-duration-mode").addEventListener("change", durationMode);
  $("script-choice").addEventListener("change", () => { renderScriptSource(); renderReportControls(); });
  bind("run-script", async () => {
    const job = await api("run_script", $("script-choice").value, values());
    state.reportId = job.report_id; state.reportPage = 0;
    toast("脚本测试已发起"); await poll();
  });
  bind("stop-script", async () => {
    const job = selectedScriptJob();
    if (job) await stopJob(job.id);
  });
  $("report-run").addEventListener("change", () => { state.reportId = $("report-run").value; state.reportPage = 0; renderReports(true); });
  $("report-page").addEventListener("change", () => selectReportPage(Number($("report-page").value)));
  bind("report-prev", () => selectReportPage(state.reportPage - 1));
  bind("report-next", () => selectReportPage(state.reportPage + 1));
  bind("report-zoom-out", () => zoomReport(state.reportZoom - 25));
  bind("report-zoom-in", () => zoomReport(state.reportZoom + 25));
  bind("report-fit", () => zoomReport(100));
  bind("retry-report", async () => { await api("retry_report", state.reportId); await poll(); });
  bind("open-report-folder", () => api("open_report_folder", state.reportId));
  bind("open-report-image", async () => { const result = await api("open_report_image", state.reportId, reportImageIndex(selectedReport(), state.reportPage)); if (result?.missing) toast("本地图片已删除或移动"); });
  bind("open-results-root", () => api("open_local", "results"));
  bind("choose-results", async () => { const paths = await choose("folder"); if (paths.length) $("local_results").value = paths[0]; });
  $("report-image").addEventListener("error", () => { $("report-image").hidden = true; $("report-empty").hidden = false; $("report-empty-text").textContent = "图片加载失败"; renderReportControls(); });
});
