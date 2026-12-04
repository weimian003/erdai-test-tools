"use strict";
const $ = (id) => document.getElementById(id);
const widget = { ready: false, polling: false, busy: false, data: null, scripts: "" };
const active = (job) => ["queued", "running", "stopping", "collecting", "exporting"].includes(job.status);
const names = { idle: "待机", queued: "准备中", running: "运行中", starting: "启动中", recording: "录制中", stopping: "收尾中", exporting: "生成报告中", collecting: "收集结果中", failed: "失败", completed: "已完成", stopped: "已停止", cancelled: "已取消" };
const duration = (seconds) => { const n = Math.max(0, Math.floor(seconds || 0)); return `${String(Math.floor(n / 60)).padStart(2, "0")}:${String(n % 60).padStart(2, "0")}`; };
let messageTimer;
function message(text, error = false) { $("message").textContent = text; $("message").classList.toggle("error", error); $("message").hidden = false; clearTimeout(messageTimer); messageTimer = setTimeout(() => { $("message").hidden = true; }, error ? 6500 : 2500); }
async function api(method, ...args) { const result = await window.pywebview.api[method](...args); if (!result?.ok) throw new Error(result?.error || "操作失败"); return result.data; }
function selectedJob(kind, onlyActive = true) {
  const jobs = widget.data?.jobs || [];
  return jobs.find((job) => job.kind === kind && (!onlyActive || active(job)) && (kind !== "script" || job.script_id === $("script-choice").value));
}
function render() {
  const data = widget.data;
  const disabled = !widget.ready || widget.busy || !data || data.closing;
  const online = data?.connection.status === "connected";
  const screen = data?.screen || { status: "idle" };
  const screenActive = ["starting", "recording", "stopping"].includes(screen.status);
  const recorder = selectedJob("recorder"), monitor = selectedJob("monitor"), script = selectedJob("script");
  document.querySelectorAll("button").forEach((button) => { button.disabled = disabled; });
  for (const [id, job] of [["navigation", recorder], ["monitor", monitor], ["script", script]]) {
    $(id).disabled = disabled || !online || !!job || (id === "script" && !$("script-choice").value) || (id === "navigation" && data?.settings.sync_screen && screenActive);
    $("stop-" + id).disabled = disabled || !job || ["stopping", "exporting"].includes(job.status);
  }
  $("screen").disabled = disabled || screenActive || !!data?.jobs.some((job) => job.owns_screen && active(job));
  $("stop-screen").disabled = disabled || !screenActive || screen.status === "stopping";
  $("script-choice").disabled = disabled;
  if (!data) return;
  $("endpoint").textContent = online ? `${data.connection.username}@${data.connection.host}` : "后台未连接";
  $("endpoint").title = $("endpoint").textContent;
  document.querySelector(".connection").classList.toggle("online", online);
  $("label").textContent = data.settings.label || "未设置标签"; $("label").title = $("label").textContent;
  for (const [id, job] of [["navigation", recorder], ["monitor", monitor], ["script", script]]) {
    const node = $(id + "-state");
    const latestJob = job || selectedJob(id === "navigation" ? "recorder" : id, false);
    node.textContent = latestJob ? `${names[latestJob.status] || latestJob.status} · ${duration(latestJob.elapsed)}` : "待机";
    node.title = latestJob?.error || node.textContent;
    node.classList.toggle("running", !!job);
    node.classList.toggle("failed", latestJob?.status === "failed");
  }
  $("screen-state").textContent = `${names[screen.status] || screen.status}${screenActive ? " · " + duration(screen.elapsed) : ""}`;
  $("screen-state").classList.toggle("running", screenActive); $("screen-state").classList.toggle("failed", screen.status === "failed");
  const latest = data.monitor?.latest;
  const percent = (value) => Number.isFinite(value) ? `${value.toFixed(1)}%` : "--";
  $("cpu").textContent = percent(latest?.cpu_busy_pct); $("memory").textContent = percent(latest?.memory_used_pct);
  $("sample-state").textContent = monitor ? `${data.monitor.sample_count || 0} 样本` : latest ? "上次采样" : "未监控";
}
async function refresh() {
  if (!widget.ready || widget.polling) return;
  widget.polling = true;
  try {
    const data = await api("poll");
    if (!data.visible) return;
    widget.data = data;
    const signature = JSON.stringify(data.scripts);
    if (signature !== widget.scripts) {
      const selection = $("script-choice").value;
      $("script-choice").replaceChildren(...data.scripts.map((script) => new Option(script.name, script.id)));
      if (data.scripts.some((script) => script.id === selection)) $("script-choice").value = selection;
      widget.scripts = signature;
    }
    render();
  } catch (error) { message(error.message, true); }
  finally { widget.polling = false; }
}
async function perform(callback) {
  if (widget.busy) return;
  widget.busy = true; render();
  try { await callback(); await refresh(); } catch (error) { message(error.message, true); }
  finally { widget.busy = false; render(); }
}
for (const id of ["navigation", "screen", "monitor", "script", "stop-navigation", "stop-screen", "stop-monitor", "stop-script", "results"]) {
  $(id).addEventListener("click", () => perform(() => api("execute", id, id.includes("script") ? $("script-choice").value : null)));
}
for (const [id, view] of [["restore", "overview"], ["settings", "settings"], ["files", "files"], ["commands", "commands"]]) {
  $(id).addEventListener("click", () => perform(() => api("restore", view)));
}
$("script-choice").addEventListener("change", render);
function initialize() { if (widget.ready) return; widget.ready = true; refresh(); setInterval(refresh, 800); }
window.refreshWidget = refresh;
window.addEventListener("pywebviewready", initialize);
if (window.pywebview?.api) initialize();
if (window.lucide) window.lucide.createIcons();
render();
