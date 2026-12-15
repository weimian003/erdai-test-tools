"use strict";
const $ = (id) => document.getElementById(id);
const state = { settings: {}, connection: { status: "disconnected" }, jobs: [], screen: { status: "idle" }, cursor: 0, logs: [], view: "overview", logFilters: {}, files: [], selected: null, filePath: "", editing: null, ready: false, polling: false, connecting: false, actions: new Set(), dialogBusy: false, reports: [], scripts: [], reportId: null, reportPage: 0, reportZoom: 100, reportImageKey: "", reportLoadToken: 0 };
const active = (job) => ["queued", "running", "stopping", "collecting", "exporting"].includes(job.status);
const statusNames = { queued: "准备中", running: "运行中", stopping: "停止中", collecting: "下载结果中", completed: "已完成", stopped: "已停止", cancelled: "已取消", failed: "失败", starting: "启动中", recording: "录制中", idle: "待机" };
const canStop = (job) => !!job && active(job) && !["stopping", "exporting"].includes(job.status) && !state.actions.has("job-" + job.id);
const jobStatus = (job) => job.status === "exporting" ? "生成报告中" : job.status === "stopping" && job.kind === "monitor" ? "结束采样中" : job.status === "stopping" && ["recorder", "script"].includes(job.kind) && !job.execution_status ? "收尾中" : statusNames[job.status] || job.status;
const esc = (text) => String(text ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
const icon = (name) => `<i data-lucide="${name}"></i>`;
function icons() { if (window.lucide) window.lucide.createIcons(); }
function duration(value) { const total = Math.max(0, Math.floor(value || 0)); return `${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`; }
function size(bytes) { if (!Number.isFinite(bytes)) return "—"; if (bytes < 1024) return `${bytes} B`; if (bytes < 1048576) return `${(bytes / 1024).toFixed(1)} KB`; if (bytes < 1073741824) return `${(bytes / 1048576).toFixed(1)} MB`; return `${(bytes / 1073741824).toFixed(2)} GB`; }
let toastTimer;
function toast(message, error = false) { $("toast").textContent = message; $("toast").classList.toggle("error", error); $("toast").hidden = false; clearTimeout(toastTimer); toastTimer = setTimeout(() => { $("toast").hidden = true; }, error ? 8500 : 3500); }
async function api(method, ...args) {
  if (!window.pywebview?.api) throw new Error("桌面连接不可用，请使用ROS测试工具打开");
  const response = await window.pywebview.api[method](...args);
  if (!response?.ok) throw new Error(response?.error || "操作失败");
  return response.data;
}
function action(key, callback) {
  return async () => {
    if (state.actions.has(key)) return;
    state.actions.add(key); renderControls();
    try { await callback(); } catch (error) { toast(error.message, true); }
    finally { state.actions.delete(key); renderControls(); }
  };
}
function bind(id, callback, key = id) { $(id).addEventListener("click", action(key, callback)); }
async function stopJob(jobId) {
  const job = state.jobs.find((item) => item.id === jobId);
  if (!canStop(job)) return;
  await action("job-" + jobId, async () => {
    const stopped = await api("stop_job", jobId);
    if (stopped) {
      state.jobs = state.jobs.map((item) => item.id === jobId ? stopped : item);
      renderJobs(); renderControls();
    }
    await poll();
  })();
}
function values() {
  const result = structuredClone(state.settings);
  document.querySelectorAll("[data-setting]").forEach((input) => { result[input.dataset.setting] = input.type === "checkbox" ? input.checked : input.type === "number" || ["fps"].includes(input.dataset.setting) ? Number(input.value) : input.value; });
  if ($("script-duration-mode").value === "manual") result.script_duration = 0;
  if ($("monitor-duration-mode").value === "manual") result.monitor_duration = 0;
  return result;
}
function populate(settings) {
  state.settings = settings;
  document.querySelectorAll("[data-setting]").forEach((input) => { if (input.type === "checkbox") input.checked = settings[input.dataset.setting]; else input.value = settings[input.dataset.setting] ?? ""; });
  $("screen_scope").value = settings.all_screens ? "all" : "primary";
  $("script-duration-mode").value = settings.script_duration ? "timer" : "manual";
  durationMode();
  $("monitor-duration-mode").value = settings.monitor_duration ? "timer" : "manual";
  monitorDurationMode();
  $("remote-path").value = settings.remote_output;
  authFields(); preview(); renderPresets();
}
function authFields() { $("key-field").hidden = $("auth").value !== "key"; $("password-field").hidden = $("auth").value === "agent"; $("remember-password-field").hidden = $("auth").value !== "password"; $("password-label").textContent = $("auth").value === "key" ? "私钥口令（如有）" : "密码"; refreshPasswordStatus(); }
let passwordStatusTimer, passwordStatusToken = 0;
function refreshPasswordStatus() {
  const token = ++passwordStatusToken;
  clearTimeout(passwordStatusTimer);
  $("password").placeholder = $("auth").value === "key" ? "本次连接使用" : "请输入密码";
  if (!state.ready || $("auth").value !== "password" || !$("remember_password").checked) return;
  passwordStatusTimer = setTimeout(async () => {
    try { const result = await api("password_status", values()); if (token === passwordStatusToken) $("password").placeholder = result.saved ? "已保存，留空使用" : "首次连接后保存"; }
    catch { /* Credential errors are reported when connecting. */ }
  }, 250);
}
function quote(text) { return /^[A-Za-z0-9_./-]+$/.test(text) ? text : `'${text.replace(/'/g, `'"'"'`)}'`; }
function preview() {
  const v = values();
  const custom = v.recording_mode === "custom";
  $("edit-recording-command").hidden = !custom; $("recording-verify-field").hidden = !custom;
  if (custom) {
    const replacements = { label: quote(v.label || "a2_nav"), output: quote(v.remote_output || "/home/langyi/nmpcc_test_runs"), scripts: quote(v.remote_scripts || "/home/langyi/nav_test_tools"), domain: quote(v.domain_id || ""), cloud: v.record_cloud ? "true" : "false", obfuscated: v.obfuscated ? "--obfuscated-topics" : "" };
    $("recorder-preview").textContent = (v.recording_command || "").replace(/(?<!\$)\{(label|output|scripts|domain|cloud|obfuscated)\}/g, (_, key) => replacements[key]);
  } else $("recorder-preview").textContent = `ros2 run nav2_test_recorder record_nav2_test.sh --label ${quote(v.label || "a2_nav")} --output-dir ${quote(v.remote_output || "/home/langyi/nmpcc_test_runs")}${v.obfuscated ? " --obfuscated-topics" : ""} --record-cloud ${v.record_cloud ? "true" : "false"}`;
}
function confirm(title, message, detail = "", accept = "确认", danger = false) {
  if (state.dialogBusy) return Promise.resolve(false);
  state.dialogBusy = true;
  $("confirm-title").textContent = title; $("confirm-message").textContent = message; $("confirm-detail").textContent = detail; $("confirm-detail").hidden = !detail; $("confirm-accept").textContent = accept;
  $("confirm-accept").className = "button " + (danger ? "danger" : "primary");
  $("confirm-dialog").returnValue = "cancel"; $("confirm-dialog").showModal();
  return new Promise((resolve) => { $("confirm-dialog").addEventListener("close", () => { state.dialogBusy = false; resolve($("confirm-dialog").returnValue === "accept"); }, { once: true }); });
}
async function save() { state.settings = await api("save_settings", values()); $("saved-status").textContent = "已保存"; toast("配置已保存"); renderPresets(); }
async function connect() {
  if (state.connection.status === "connected") {
    if (terminalState.status === "open" && !await confirm("断开 SSH 连接", "当前终端会话会关闭，终端内正在执行的程序可能中断。", "", "断开连接")) return;
    await api("disconnect"); await poll(); return;
  }
  state.connecting = true; renderControls();
  try {
    const settings = values(); const password = $("password").value;
    let result = await api("connect", settings, password);
    if (result.trust_required) {
      const accepted = await confirm("首次连接 · 核对 SSH 指纹", `主机 ${result.host}\n请与后台管理员提供的指纹核对。`, `${result.algorithm}\n${result.fingerprint}`, "信任并连接");
      if (!accepted) return;
      result = await api("connect", settings, password, result.fingerprint);
    }
    if (!result.trust_required) { $("password").value = ""; state.settings = settings; refreshPasswordStatus(); toast(result.warning || "后台连接成功", !!result.warning); }
    await poll();
  } finally { state.connecting = false; renderControls(); }
}
function renderControls() {
  const online = state.connection.status === "connected";
  const recorder = state.jobs.find((job) => job.kind === "recorder" && active(job));
  const deleting = state.jobs.some((job) => job.operation === "delete" && active(job));
  const recordingScreen = ["starting", "recording", "stopping"].includes(state.screen.status);
  document.querySelectorAll("[data-needs-connection]").forEach((button) => { button.disabled = !state.ready || !online; });
  document.querySelectorAll("[data-job-stop]").forEach((button) => { button.disabled = !canStop(state.jobs.find((job) => job.id === button.dataset.jobStop)); });
  $("start-recording").disabled = !state.ready || !online || !!recorder || deleting || state.actions.has("start-recording") || ($("sync_screen").checked && recordingScreen);
  $("stop-recording").disabled = !canStop(recorder) || state.actions.has("stop-recording");
  $("stop-recording").title = recorder?.status === "stopping" ? "等待远端收尾并保存数据" : "停止导航录制";
  $("start-screen").disabled = !state.ready || recordingScreen || state.actions.has("start-screen") || !!state.jobs.find((job) => job.owns_screen && active(job));
  $("stop-screen").disabled = !recordingScreen || state.screen.status === "stopping" || state.actions.has("stop-screen");
  $("open-last-recording").disabled = recordingScreen || !state.screen.path || !state.screen.size_bytes;
  const windowBusy = state.actions.has("minimize-window") || state.actions.has("quick-widget");
  $("minimize-window").disabled = !state.ready || windowBusy;
  $("quick-widget").disabled = !state.ready || windowBusy;
  ["fps", "screen_scope", "screen_resolution", "screen_encoder", "screen_quality", "screen_audio", "screen_cursor"].forEach((id) => { $(id).disabled = recordingScreen || state.actions.has("start-screen") || state.actions.has("start-recording"); });
  const isConnecting = state.connecting || state.connection.status === "connecting";
  $("connect-button").disabled = !state.ready || isConnecting || state.actions.has("connect-button");
  $("connect-button").classList.toggle("busy", isConnecting);
  $("connect-button").innerHTML = icon(isConnecting ? "loader-circle" : online ? "unplug" : "plug") + `<span>${isConnecting ? "正在连接…" : online ? "断开连接" : "连接后台"}</span>`;
  ["host", "port", "username", "auth", "private_key", "password", "choose-key"].forEach((id) => { $(id).disabled = online || isConnecting; });
  $("remember_password").disabled = isConnecting;
  const transferBusy = state.jobs.some((job) => job.kind === "transfer" && active(job));
  ["upload-files", "upload-folder", "download-runs", "download-selected", "delete-selected"].forEach((id) => { $(id).disabled = !state.ready || !online || transferBusy || state.actions.has("transfer") || (["download-selected", "delete-selected"].includes(id) && state.selected === null) || (id === "download-selected" && !!state.files[state.selected]?.symlink); });
  document.querySelectorAll("[data-file-download], [data-file-delete]").forEach((button) => { button.disabled = !state.ready || !online || transferBusy || state.actions.has("transfer"); });
  document.querySelectorAll("[data-run-preset]").forEach((button) => { button.disabled = !state.ready || !online || deleting; });
  ["recording_mode", "recording_command", "recording_verify", "edit-recording-command"].forEach((id) => { $(id).disabled = !!recorder || state.actions.has("start-recording"); });
  $("copy-recorder").disabled = state.actions.has("copy-recorder");
  $("save-settings").disabled = !state.ready || state.actions.has("save");
  $("save-settings-bottom").disabled = !state.ready || state.actions.has("save");
  renderTerminalControls();
  renderReportControls();
  renderScriptSource();
  renderMonitorControls();
  icons();
}
function renderStatus() {
  const c = state.connection; const online = c.status === "connected";
  $("sidebar-status").className = `status-dot ${online ? "online" : c.status === "connecting" ? "pending" : ""}`;
  $("connection-badge").className = `connection-badge ${online ? "online" : ""}`;
  $("connection-badge").innerHTML = `<span class="status-dot ${online ? "online" : ""}"></span>${online ? esc(c.host) : "后台未连接"}`;
  $("connection-badge").title = c.fingerprint || "";
  $("connection-endpoint").textContent = online ? `${c.username}@${c.host}` : "SSH · 未连接";
  $("footer-connection").innerHTML = `<span class="status-dot ${online ? "online" : ""}"></span>${online ? "SSH 已连接" : "SSH 离线"}`;
  const navJob = state.jobs.find((job) => job.kind === "recorder");
  $("nav-state").textContent = navJob ? `${jobStatus(navJob)} · ${duration(navJob.elapsed)}` : "待机";
  const s = state.screen; const recording = ["starting", "recording", "stopping"].includes(s.status);
  $("screen-state").textContent = statusNames[s.status] || "未录制";
  $("screen-state").title = s.error || s.path || "";
  $("screen-timer").textContent = duration(s.elapsed); $("capture-status").hidden = !recording;
  $("screen-size").textContent = s.size_bytes ? `${(s.size_bytes / 1048576).toFixed(1)} MB` : s.frames ? `${s.frames} 帧` : "";
  $("screen-dimensions").textContent = s.dimensions ? `${s.dimensions[0]}×${s.dimensions[1]} · ${s.fps} fps` : "";
  $("screen-engine").textContent = s.hardware === true ? "wcap · 硬件编码" : s.hardware === false ? "wcap · 软件编码" : "wcap";
  $("screen-format").textContent = (recording ? s.audio : $("screen_audio").checked) ? "H.264 · AAC" : "H.264 · MP4";
  $("footer-screen").textContent = recording ? `电脑录屏 ${duration(s.elapsed)}` : s.status === "failed" ? "录屏失败" : "屏幕录制已停止";
  if (s.preview) { if ($("screen-image").src !== s.preview) $("screen-image").src = s.preview; $("screen-image").hidden = false; $("screen-empty").hidden = true; }
  const count = state.jobs.filter(active).length;
  $("active-count").textContent = count; $("task-summary").textContent = count ? `${count} 个任务运行中` : "暂无运行中的任务";
  renderControls();
}
function jobsHTML(jobs) {
  if (!jobs.length) return `<div class="empty-row">${icon("workflow")}<span>暂无任务</span></div>`;
  return jobs.map((job) => {
    const transfer = job.kind === "transfer" || job.status === "collecting"; const percentage = job.total ? Math.min(100, job.done / job.total * 100) : job.status === "completed" ? 100 : 0;
    const detail = job.error || (transfer ? `${job.progress_unit === "items" ? `${job.done} / ${job.total} 项` : `${size(job.done)} / ${size(job.total)}`} · ${job.path || "准备文件"}` : job.command || job.path);
    const stopTitle = job.operation === "delete" ? job.status === "stopping" ? "正在停止删除" : "停止删除" : job.kind === "monitor" ? "结束采样并生成报告" : job.status === "stopping" ? job.execution_status || job.kind === "transfer" ? "正在取消传输" : "等待远端收尾" : transfer ? "取消传输" : "发送 Ctrl+C";
    return `<div class="job-row">${icon(job.operation === "delete" ? "trash-2" : transfer ? "folder-sync" : job.kind === "recorder" ? "radio-tower" : "terminal")}<div><div class="job-name">${esc(job.name)}</div><div class="job-detail ${job.error ? "error" : ""}" title="${esc(detail)}">${esc(detail)}</div>${transfer ? `<div class="progress-track"><span style="width:${percentage}%"></span></div>` : ""}</div><span class="job-state ${esc(job.status)}">${active(job) ? '<span class="status-dot online"></span>' : ""}${esc(jobStatus(job))}</span><span class="job-time">${duration(job.elapsed)}</span>${active(job) ? `<button class="icon-button stop-button" data-job-stop="${esc(job.id)}" ${canStop(job) ? "" : "disabled"} title="${stopTitle}" aria-label="停止 ${esc(job.name)}">${icon("square")}</button>` : `<span></span>`}</div>`;
  }).join("");
}
let jobsSignature = "";
function renderJobs() {
  const signature = JSON.stringify(state.jobs);
  if (signature === jobsSignature) return;
  jobsSignature = signature;
  const current = state.jobs.filter(active); const recent = state.jobs.filter((job) => !active(job)).slice(0, 3);
  $("overview-jobs").innerHTML = jobsHTML([...current, ...recent]);
  $("transfer-jobs").innerHTML = jobsHTML(state.jobs.filter((job) => job.kind === "transfer").slice(0, 8));
  $("command-jobs").innerHTML = jobsHTML(state.jobs.filter((job) => job.kind === "command").slice(0, 8));
  $("script-jobs").innerHTML = jobsHTML(state.jobs.filter((job) => job.kind === "script").slice(0, 4));
  $("monitor-jobs").innerHTML = jobsHTML(state.jobs.filter((job) => job.kind === "monitor").slice(0, 3));
  icons();
}
function showView(view) {
  state.logFilters[state.view] = $("log-filter").value; state.view = view;
  document.querySelectorAll(".view").forEach((element) => element.classList.toggle("active", element.id === "view-" + view));
  document.querySelectorAll(".nav-item").forEach((button) => button.classList.toggle("active", button.dataset.view === view));
  $("view-title").textContent = { overview: "测试工作台", scripts: "脚本测试", monitor: "CPU 与内存", files: "文件传输", commands: "快捷命令", settings: "环境与设置" }[view];
  configureLogs(); renderLogs();
  if (view === "monitor") requestAnimationFrame(renderMonitor);
  if (view === "commands") requestAnimationFrame(fitTerminal);
  if (view === "files" && state.connection.status === "connected" && !state.filePath) action("browse", () => browse())();
}
function renderPresets() {
  $("preset-list").innerHTML = (state.settings.presets || []).map((item) => `<div class="preset-row">${icon("terminal")}<div><strong>${esc(item.name)}</strong><div class="preset-code">${esc(item.command)}</div></div><button class="icon-button" data-edit-preset="${esc(item.id)}" title="编辑命令" aria-label="编辑 ${esc(item.name)}">${icon("pencil")}</button><button class="icon-button run-preset" data-run-preset="${esc(item.id)}" data-needs-connection title="执行命令" aria-label="执行 ${esc(item.name)}">${icon("play")}</button></div>`).join("");
  renderControls();
}
function editPreset(id = null) {
  const item = state.settings.presets.find((preset) => preset.id === id);
  state.editing = id; $("preset-dialog-title").textContent = item ? "编辑命令" : "新增命令";
  $("preset-name").value = item?.name || ""; $("preset-command").value = item?.command || ""; $("preset-environment").checked = item?.environment ?? true; $("delete-preset").hidden = !item;
  $("preset-dialog").showModal();
}
async function savePreset() {
  const v = values(); const item = { id: state.editing || crypto.randomUUID(), name: $("preset-name").value.trim(), command: $("preset-command").value.trim(), environment: $("preset-environment").checked };
  const index = v.presets.findIndex((preset) => preset.id === item.id);
  if (index < 0) v.presets.push(item); else v.presets[index] = item;
  state.settings = await api("save_settings", v); renderPresets(); $("preset-dialog").close(); toast("命令已保存");
}
function renderFiles() {
  $("file-count").textContent = `${state.files.length} 个项目${state.selected !== null ? " · 已选择 1 项" : ""}`;
  $("file-table").innerHTML = state.files.length ? state.files.map((file, index) => `<tr class="${state.selected === index ? "selected" : ""}"><td class="radio-cell"><input type="radio" name="remote-selection" data-file-select="${index}" ${state.selected === index ? "checked" : ""} aria-label="选择 ${esc(file.name)}"></td><td><div class="file-name">${icon(file.symlink ? "link" : file.directory ? "folder" : "file")}${file.directory && !file.symlink ? `<button data-file-open="${index}">${esc(file.name)}</button>` : `<span>${esc(file.name)}</span>`}</div></td><td>${file.directory ? "—" : size(file.size)}</td><td>${new Date(file.modified * 1000).toLocaleString("zh-CN", { hour12: false })}</td><td><div class="file-row-actions">${!file.symlink ? `<button class="icon-button" data-file-download="${index}" title="下载 ${esc(file.name)}" aria-label="下载 ${esc(file.name)}">${icon("download")}</button>` : ""}<button class="icon-button stop-button" data-file-delete="${index}" title="删除 ${esc(file.name)}" aria-label="删除 ${esc(file.name)}">${icon("trash-2")}</button></div></td></tr>`).join("") : '<tr><td colspan="5" class="file-empty">空目录</td></tr>';
  icons(); renderControls();
}
function joinRemote(base, name) { return (base === "/" ? "" : base.replace(/\/$/, "")) + "/" + name; }
async function browse(path = $("remote-path").value) {
  $("file-count").textContent = "正在读取…";
  try { const result = await api("list_remote", path); state.files = result.items; state.filePath = result.path; state.selected = null; $("remote-path").value = result.path; renderFiles(); }
  catch (error) { $("file-count").textContent = "目录读取失败"; throw error; }
}
async function choose(kind) { return await api("choose_path", kind); }
async function downloadPath(path) {
  const folder = await choose("folder"); if (!folder.length) return;
  await api("download_path", path, folder[0]); toast("下载任务已开始"); await poll();
}
async function uploadPath(kind) {
  const sources = await choose(kind); if (!sources.length) return;
  if (!await confirm("上传到导航后台", `${state.connection.username}@${state.connection.host}\n目标目录：${state.filePath || $("remote-path").value}`, sources.join("\n"), "开始上传")) return;
  await api("upload_paths", sources, state.filePath || $("remote-path").value); toast("上传任务已开始"); await poll();
}
async function deletePath(path) {
  const plan = await api("prepare_remote_delete", path);
  const message = `${state.connection.username}@${state.connection.host}\n永久删除，无法恢复。${plan.directories ? "目录及其全部内容将被删除。" : plan.links ? "仅删除符号链接本身，不删除链接目标。" : ""}`;
  const detail = `${plan.path}\n${plan.files} 个文件 · ${plan.directories} 个目录 · ${plan.links} 个链接`;
  if (!await confirm("删除远端文件", message, detail, "永久删除", true)) return;
  const job = await api("delete_remote", plan.token);
  state.jobs = [job, ...state.jobs.filter((item) => item.id !== job.id)]; renderJobs(); renderControls();
  toast("删除任务已发起"); await poll();
  if (!active(job) && state.filePath && state.connection.status === "connected") await browse(state.filePath);
}
function configureLogs() {
  const view = state.view;
  const options = { overview: [["all", "全部输出"], ["remote", "远端命令"], ["screen", "电脑录屏"], ["sftp", "文件传输"], ["error", "错误"]], scripts: [["all", "全部输出"], ["remote", "远端脚本"], ["sftp", "结果传输"], ["results", "本地结果"], ["error", "错误"]], monitor: [["all", "全部输出"], ["error", "错误"]], files: [["all", "全部输出"], ["sftp", "文件传输"], ["error", "错误"]], commands: [["all", "全部输出"], ["remote", "远端命令"], ["terminal", "终端会话"], ["error", "错误"]], settings: [["all", "全部输出"], ["error", "错误"]] };
  $("log-filter").innerHTML = options[view].map(([value, label]) => `<option value="${value}">${label}</option>`).join("");
  $("log-filter").value = state.logFilters[view] || "all";
  $("log-title").textContent = { overview: "运行日志", scripts: "脚本测试日志", monitor: "资源监控日志", files: "文件传输日志", commands: "快捷命令日志", settings: "设置日志" }[view];
}
function logMatches(event) {
  if (state.view !== "overview" && event.view !== state.view) return false;
  const filter = $("log-filter").value;
  if (filter === "all") return true;
  if (filter === "remote") return !["system", "ssh", "sftp", "screen", "error", "terminal", "results"].includes(event.source);
  return event.source === filter;
}
function renderLogs() {
  const container = $("log-output"); const oldScroll = container.scrollTop;
  container.innerHTML = state.logs.filter(logMatches).map((event) => `<div class="log-line ${event.source === "error" ? "error" : event.source === "screen" ? "screen" : ""}"><time>${esc(event.time)}</time><span class="log-source">${esc(event.source)}</span><span class="log-text">${esc(event.text)}</span></div>`).join("") || `<div class="log-placeholder">${state.view === "overview" ? "等待任务输出" : "暂无本页运行日志"}</div>`;
  container.scrollTop = $("log-follow").checked ? container.scrollHeight : oldScroll;
}
async function poll() {
  if (!state.ready || state.polling) return;
  state.polling = true;
  try {
    const result = await api("poll", state.cursor);
    const wasOnline = state.connection.status === "connected";
    const transferCompleted = result.jobs.some((job) => job.kind === "transfer" && (job.status === "completed" || (job.operation === "delete" && !active(job))) && state.jobs.find((old) => old.id === job.id && active(old)));
    state.connection = result.connection; state.jobs = result.jobs; state.screen = result.screen; state.cursor = result.cursor;
    state.reports = result.reports || [];
    state.monitor = result.monitor || { status: "idle", history: [] };
    $("closing-banner").hidden = !result.closing;
    if (result.events.length) { state.logs.push(...result.events); state.logs = state.logs.slice(-1200); renderLogs(); }
    renderJobs(); renderStatus(); renderReports(); renderMonitor();
    if (wasOnline && state.connection.status !== "connected") { state.filePath = ""; state.files = []; state.selected = null; $("file-table").innerHTML = '<tr><td colspan="5" class="file-empty">未连接后台</td></tr>'; $("file-count").textContent = "未连接后台"; }
    if (transferCompleted && state.filePath && state.connection.status === "connected") action("browse", () => browse(state.filePath))();
  } catch (error) { $("bridge-warning").hidden = false; $("bridge-warning").textContent = error.message; }
  finally { state.polling = false; }
}
async function initialize() {
  if (state.ready) return;
  try {
    const result = await api("bootstrap"); populateAbout(result.about); state.recordingDefault = result.recording_command_default || result.settings.recording_command; updateScripts(result.scripts); populate(result.settings); $("log-path").textContent = result.log_path; $("config-path").textContent = result.config_dir;
    state.ready = true; refreshPasswordStatus(); $("bridge-warning").hidden = true; renderControls(); await poll(); setInterval(poll, 800);
    if (result.warning) toast(result.warning, true);
  } catch (error) { toast(error.message, true); }
}
document.querySelectorAll(".nav-item").forEach((button) => button.addEventListener("click", () => showView(button.dataset.view)));
document.querySelectorAll("[data-setting]").forEach((input) => input.addEventListener("input", () => { preview(); renderControls(); $("saved-status").textContent = ""; }));
$("auth").addEventListener("change", authFields);
["host", "port", "username", "remember_password"].forEach((id) => $(id).addEventListener("input", refreshPasswordStatus));
$("screen_scope").addEventListener("change", () => { $("all_screens").checked = $("screen_scope").value === "all"; });
bind("connect-button", connect);
bind("save-settings", save, "save"); bind("save-settings-bottom", save, "save");
bind("start-recording", async () => { await api("start_recording", values()); toast("导航录制已发起"); await poll(); });
bind("stop-recording", async () => { const job = state.jobs.find((item) => item.kind === "recorder" && active(item)); if (job) await stopJob(job.id); });
bind("start-screen", async () => { await api("start_screen", values()); toast("电脑录屏已开始"); await poll(); });
bind("stop-screen", async () => { await api("stop_screen"); await poll(); });
bind("open-last-recording", () => api("open_recording"));
bind("minimize-window", () => api("minimize_window"));
bind("quick-widget", () => api("show_widget", values()));
bind("choose-output", async () => { const paths = await choose("folder"); if (paths.length) $("local_output").value = paths[0]; });
bind("choose-key", async () => { const paths = await choose("key"); if (paths.length) $("private_key").value = paths[0]; });
bind("open-recordings", () => api("open_local", "recordings"));
["open-logs-side", "open-log-settings", "open-log-main"].forEach((id) => bind(id, () => api("open_local", "logs")));
bind("open-config", () => api("open_local", "config"));
bind("copy-recorder", async () => { await navigator.clipboard.writeText($("recorder-preview").textContent); toast("录制命令已复制"); });
bind("remote-go", () => browse(), "browse"); bind("remote-refresh", () => browse(), "browse");
bind("remote-up", () => { const path = state.filePath || $("remote-path").value; return browse(path.replace(/\/[^/]+\/?$/, "") || "/"); }, "browse");
$("remote-path").addEventListener("keydown", (event) => { if (event.key === "Enter") action("browse", () => browse())(); });
bind("download-runs", () => downloadPath(values().remote_output), "transfer");
bind("download-selected", () => { const file = state.files[state.selected]; if (file) return downloadPath(joinRemote(state.filePath, file.name)); }, "transfer");
bind("delete-selected", () => { const file = state.files[state.selected]; if (file) return deletePath(joinRemote(state.filePath, file.name)); }, "transfer");
bind("upload-files", () => uploadPath("files"), "transfer"); bind("upload-folder", () => uploadPath("upload_folder"), "transfer");
$("file-table").addEventListener("click", (event) => {
  const select = event.target.closest("[data-file-select]"); if (select) { state.selected = Number(select.dataset.fileSelect); renderFiles(); }
  const open = event.target.closest("[data-file-open]"); if (open) action("browse", () => browse(joinRemote(state.filePath, state.files[Number(open.dataset.fileOpen)].name)))();
  const file = event.target.closest("[data-file-download]"); if (file) action("transfer", () => downloadPath(joinRemote(state.filePath, state.files[Number(file.dataset.fileDownload)].name)))();
  const remove = event.target.closest("[data-file-delete]"); if (remove) action("transfer", () => deletePath(joinRemote(state.filePath, state.files[Number(remove.dataset.fileDelete)].name)))();
});
document.addEventListener("click", (event) => { const button = event.target.closest("[data-job-stop]"); if (button) stopJob(button.dataset.jobStop); });
$("preset-list").addEventListener("click", (event) => {
  const edit = event.target.closest("[data-edit-preset]"); if (edit) editPreset(edit.dataset.editPreset);
  const run = event.target.closest("[data-run-preset]"); if (run) action("preset-" + run.dataset.runPreset, async () => { const job = await api("run_preset", run.dataset.runPreset, values()); if (job?.report_id) { state.reportId = job.report_id; state.reportPage = 0; $("script-choice").value = run.dataset.runPreset; showView("scripts"); } await poll(); })();
});
bind("add-preset", () => editPreset()); bind("close-preset", () => $("preset-dialog").close());
$("preset-form").addEventListener("submit", (event) => { event.preventDefault(); action("save-preset", savePreset)(); });
bind("delete-preset", async () => { const v = values(); v.presets = v.presets.filter((item) => item.id !== state.editing); state.settings = await api("save_settings", v); renderPresets(); $("preset-dialog").close(); toast("命令已删除"); });
$("log-filter").addEventListener("change", renderLogs);
$("log-follow").addEventListener("change", renderLogs);
bind("clear-logs", () => { state.logs = state.view === "overview" ? [] : state.logs.filter((event) => event.view !== state.view); renderLogs(); });
function clock() { $("clock").textContent = new Date().toLocaleString("zh-CN", { hour12: false }); }
initializeScripts(); initializeTerminal(); clock(); setInterval(clock, 1000); icons(); renderControls();
window.addEventListener("pywebviewready", initialize);
window.navdeskShowView = showView;
if (window.pywebview?.api) initialize();
setTimeout(() => { if (!state.ready) { $("bridge-warning").hidden = false; $("bridge-warning").textContent = "桌面连接不可用，请通过ROS测试工具或启动工具.cmd 打开"; } }, 4000);
