const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const output = path.resolve(__dirname, "../qa-output");
fs.mkdirSync(output, { recursive: true });

async function mockBridge(reportImage) {
  const defaults = {
    host: "", port: 22, username: "langyi", auth: "password", private_key: "", auto_update_host_key: true, remember_password: false, environment: "source /opt/ros/jazzy/setup.bash\nsource /opt/nerva_nav/install/setup.bash",
    recording_nodes: "", recording_topics: "/FollowPath/refiner_timing\n/controller_server/FollowPath/nmpcc_diagnostics",
    recording_mode: "builtin", recording_command: "ros2 run nav2_test_recorder record_nav2_test.sh --label {label} --output-dir {output} {obfuscated} --record-cloud {cloud}", recording_verify: false,
    domain_id: "10", label: "a2_nav", remote_output: "/home/langyi/nmpcc_test_runs", remote_scripts: "/home/langyi/nav_test_tools", obfuscated: true, record_cloud: true,
    local_output: "C:\\Users\\Tester\\Videos\\NavTestDesk", fps: 30, all_screens: false, sync_screen: true, screen_resolution: "1080p",
    screen_encoder: "auto", screen_quality: "balanced", screen_audio: false, screen_cursor: true,
    local_results: "C:\\Users\\Tester\\Documents\\NavTestDesk\\Reports", script_duration: 0,
    monitor_interval: 1, monitor_duration: 0, monitor_processes: true, monitor_sudo_frequency: true, monitor_cpu_high: 80, monitor_memory_high: 85, monitor_rss_jump: 128,
    presets: [
      { id: "topics", name: "查看 ROS 话题", command: "ros2 topic list", environment: true },
      { id: "nodes", name: "查看 ROS 节点", command: "ros2 node list", environment: true },
      { id: "disk", name: "磁盘使用情况", command: "df -h", environment: false },
      { id: "navigation", name: "导航到点精度", command: "python3 -u {scripts}/navigation/goal_accuracy_test.py --output-dir {output}/metrics", environment: true },
      { id: "cruise_goal", name: "巡航到点精度", command: "bash {scripts}/cruise/goal_accuracy.sh --output-dir {output}/metrics", environment: true },
      { id: "cruise_path", name: "巡航路线偏离", command: "bash {scripts}/cruise/path_deviation.sh --output-dir {output}/metrics", environment: true },
    ],
  };
  window.__calls = []; window.__settings = defaults;
  window.__connection = { status: "disconnected", host: "", username: "" };
  window.__screen = { status: "idle", path: "", elapsed: 0, frames: 0, preview: "" };
  window.__jobs = [];
  window.__reports = [];
  window.__monitor = { status: "idle", sample_count: 0, history: [], processes: [], metadata: {} };
  window.__holdStops = false;
  window.__stopDelay = false;
  window.__terminal = null;
  window.__savedPassword = false;
  window.__events = [];
  window.__builtinScripts = [
    { id: "navigation", name: "导航到点精度", source_name: "goal_accuracy_test.py", command: "python3 -u {script} --duration {duration} --output-dir {output}", environment: true, builtin: true, modified: false, available: true },
    { id: "cruise_goal", name: "巡航到点精度", source_name: "goal_accuracy.sh", command: "bash {script} --duration {duration} --output-dir {output} {domain_option}", environment: true, builtin: true, modified: false, available: true },
    { id: "cruise_path", name: "巡航路线偏离", source_name: "path_deviation.sh", command: "bash {script} --duration {duration} --output-dir {output} {domain_option}", environment: true, builtin: true, modified: false, available: true },
  ];
  window.__scripts = structuredClone(window.__builtinScripts);
  window.__scriptPath = "C:\\test scripts\\custom_test.py";
  window.__remoteFiles = [ { name: "20261203_101200_a2_nav", directory: true, size: 0, modified: 1796271120 }, { name: "metrics", directory: true, size: 0, modified: 1796271120 }, { name: "very_long_navigation_test_result_20261203_中文.json", directory: false, size: 102400, modified: 1796271120 }, { name: '<script>alert("unsafe")</script>.txt', directory: false, size: 4, modified: 1796271120 } ];
  const ok = (data) => ({ ok: true, data });
  window.pywebview = { api: new Proxy({}, { get: (_, method) => async (...args) => {
    window.__calls.push({ method, args });
    if (method === "bootstrap") return ok({ settings: window.__settings, recording_command_default: defaults.recording_command, about: { name: "ROS测试工具", version: "1.5.0", edition: "便携版", platform: "Windows x64", python: "3.13.0", webview: "6.2.1", ssh: "5.0.0" }, log_path: "C:\\Users\\Tester\\AppData\\Local\\NavTestDesk\\logs\\20261203.log", config_dir: "C:\\Users\\Tester\\AppData\\Local\\NavTestDesk", scripts: window.__scripts });
    if (method === "poll") return ok({ connection: window.__connection, jobs: window.__jobs, screen: window.__screen, reports: window.__reports, monitor: window.__monitor, events: window.__events.filter((event) => event.id > (args[0] || 0)), cursor: window.__events.at(-1)?.id || 0, closing: false });
    if (method === "choose_path") return ok(args[0] === "script" ? [window.__scriptPath] : []);
    if (method === "save_test_script") {
      const definition = args[0];
      if (!/(?<!\$)\{script\}/.test(definition.command)) return { ok: false, error: "执行命令需要包含 {script}" };
      const id = definition.id || "custom-script";
      const existing = window.__scripts.find((script) => script.id === id);
      if (!existing && !args[1]) return { ok: false, error: "请选择测试脚本文件" };
      const script = { ...existing, ...definition, id, source_name: args[1] ? args[1].split(/[\\/]/).pop() : existing.source_name, builtin: !!existing?.builtin, modified: true, available: true };
      window.__scripts = [...window.__scripts.filter((item) => item.id !== id), script];
      return ok({ scripts: window.__scripts, selected: id });
    }
    if (method === "remove_test_script") {
      const original = window.__builtinScripts.find((script) => script.id === args[0]);
      window.__scripts = window.__scripts.filter((script) => script.id !== args[0]);
      if (original) window.__scripts.unshift(structuredClone(original));
      return ok({ scripts: window.__scripts, selected: original?.id || "navigation" });
    }
    if (method === "start_monitor") {
      const job = { id: "monitor-job", report_id: "monitor-report", name: "CPU 与内存监控", kind: "monitor", status: "running", elapsed: 90 };
      window.__jobs.unshift(job);
      window.__reports.unshift({ id: job.report_id, kind: "monitor", local_only: true, name: job.name, time: "2026-12-03T19:00:00+08:00", host: "test-only", status: "running", images: [], local_dir: "C:\\reports\\monitor", error: "" });
      const history = Array.from({ length: 60 }, (_, index) => ({ elapsed_seconds: index, collection_segment: index > 30 ? 1 : 0, cpu_busy_pct: 30 + Math.sin(index / 4) * 10, cpu_iowait_pct: 2, memory_used_pct: 50 + index / 10, memory_used_kib: 4194304, memory_total_kib: 8388608, swap_used_kib: 0, swap_total_kib: 1048576, timestamp: "2026-12-03T19:00:00+08:00" }));
      for (const row of history) Object.assign(row, { temperature_c: 45 + row.elapsed_seconds / 10, temperature_source: "coretemp/Package id 0", cpu_frequency_mhz: 1800 + row.elapsed_seconds, frequency_readings: JSON.stringify([{ policy: "policy0", cores: [0, 1], mhz: 1800 + row.elapsed_seconds, source: "cpuinfo_cur_freq" }]) });
      window.__monitor = { status: "running", job_id: job.id, report_id: job.report_id, host: "test-only", sample_count: 60, metadata: { hostname: "nav-device", cpu_model: "Fixture CPU", cores: ["cpu0", "cpu1"], os: "Linux Fixture" }, history, latest: history.at(-1), spikes: 2,
        processes: [{ pid: 42, name: "nav2-controller", cpu_core_pct: 120, rss_mib: 100, threads: 8 }, { pid: 43, name: '<script>alert("unsafe")</script>', cpu_core_pct: 20, rss_mib: 500, threads: 4 }] };
      return ok(job);
    }
    if (method === "save_settings") { window.__settings = args[0]; return ok(args[0]); }
    if (method === "connect") { window.__connection = { status: "connected", host: args[0].host, username: args[0].username }; window.__savedPassword = args[0].remember_password; return ok({ trust_required: false }); }
    if (method === "password_status") return ok({ saved: window.__savedPassword });
    if (method === "open_terminal") { window.__terminal = { id: "terminal-1", status: "open", output: "\x1b[32m中文 SSH 终端\x1b[0m\r\ntest@fixture:~$ " }; return ok({ id: "terminal-1", status: "open", text: window.__terminal.output, cursor: window.__terminal.output.length }); }
    if (method === "write_terminal") { window.__terminal.output += args[1] === "\x03" ? "^C\r\ntest@fixture:~$ " : args[1].replace(/\r/g, "\r\n"); return ok(); }
    if (method === "read_terminal") { const t = window.__terminal; return ok({ id: t.id, status: t.status, text: t.output.slice(args[1]), cursor: t.output.length, more: false, reset: false }); }
    if (method === "close_terminal") { window.__terminal.status = "closed"; return ok(); }
    if (method === "disconnect") { window.__connection.status = "disconnected"; return ok(); }
    if (method === "list_remote") return ok({ path: args[0], items: window.__remoteFiles });
    if (method === "prepare_remote_delete") { window.__deletePath = args[0]; const item = window.__remoteFiles.find((item) => args[0].endsWith("/" + item.name)); return ok({ token: "delete-token", path: args[0], files: item.directory ? 2 : 1, directories: item.directory ? 1 : 0, links: 0 }); }
    if (method === "delete_remote") {
      if (window.__deleteDelay) await new Promise((resolve) => { window.__releaseDelete = resolve; });
      window.__remoteFiles = window.__remoteFiles.filter((item) => !window.__deletePath.endsWith("/" + item.name));
      const job = { id: "delete-job", kind: "transfer", name: "删除", status: "completed", operation: "delete", progress_unit: "items", path: window.__deletePath, done: 1, total: 1, elapsed: 1 }; window.__jobs.unshift(job); return ok(job);
    }
    if (method === "start_recording") { window.__jobs.unshift({ id: "recorder-test", name: "导航数据录制", kind: "recorder", status: "running", command: "ros2 run nav2_test_recorder record_nav2_test.sh --label a2_nav", elapsed: 65 }); window.__screen = { status: "recording", frames: 975, elapsed: 65, path: "C:\\record.mp4" }; return ok(window.__jobs[0]); }
    if (method === "stop_job") {
      if (window.__stopDelay) await new Promise((resolve) => { window.__releaseStop = resolve; });
      const job = window.__jobs.find((item) => item.id === args[0]);
      if (job) {
        const collecting = job.status === "collecting";
        job.status = window.__holdStops ? "stopping" : collecting ? "cancelled" : "stopped";
        if (job.kind === "monitor") {
          job.status = "exporting"; window.__monitor.status = "exporting";
          window.__reports.find((report) => report.id === job.report_id).status = "exporting";
        }
        if (job.kind === "script" && !window.__holdStops) {
          const report = window.__reports.find((report) => report.id === job.report_id);
          if (report) { report.status = collecting ? "cancelled" : "completed"; report.execution_status = "stopped"; if (!collecting) report.images = ["details_001.png", "details_002.png"]; }
        }
        if (job.kind === "recorder" && !window.__holdStops) window.__screen.status = "completed";
      }
      return ok(job);
    }
    if (method === "run_script") { const script = window.__scripts.find((item) => item.id === args[0]); const job = { id: "script-job", script_id: script.id, report_id: "report-1", name: script.name, kind: "script", status: "running", command: "python3 goal_accuracy_test.py --duration 0", elapsed: 5 }; window.__jobs.unshift(job); window.__reports.unshift({ id: "report-1", name: script.name, time: "2026-12-03T11:40:00+08:00", status: "running", local_dir: "C:\\reports\\run_1", images: [], error: "" }); return ok(job); }
    if (method === "report_image") return window.__imageMissing ? ok({ missing: true }) : ok({ name: `details_00${args[1] + 1}.png`, path: `C:\\reports\\run_1\\details_00${args[1] + 1}.png`, dimensions: [1000, 620], data: reportImage });
    if (method === "start_screen") { window.__screen = { status: "recording", frames: 20, elapsed: 1, dimensions: args[0].screen_resolution === "1080p" ? [1920, 1080] : [3840, 2160], fps: args[0].fps, path: "C:\\record.mp4" }; return ok(); }
    if (method === "stop_screen") { window.__screen.status = "completed"; return ok(); }
    if (method === "run_preset") { window.__jobs.unshift({ id: "preset-job", name: "查看 ROS 话题", kind: "command", status: "completed", command: "ros2 topic list", elapsed: 1 }); return ok(); }
    return ok();
  } }) };
}

async function layoutChecks(page) {
  return await page.evaluate(() => {
    const problems = [];
    if (document.documentElement.scrollWidth > innerWidth + 1) problems.push("page horizontal overflow");
    for (const element of document.querySelectorAll("button,input,select,textarea,h1,h2,label")) {
      if (!element.getClientRects().length || element.closest("[hidden]")) continue;
      const rect = element.getBoundingClientRect();
      if (rect.width < 1 || rect.height < 1) problems.push("zero size: " + element.id);
      if (rect.right > innerWidth + 2 || rect.left < -2) problems.push("outside viewport: " + (element.id || element.textContent));
      if (element.tagName === "BUTTON" && element.scrollWidth > element.clientWidth + 2) problems.push("button overflow: " + (element.id || element.textContent));
    }
    return problems;
  });
}

async function recordingCommandChecks(page) {
  const original = await page.inputValue("#recording_command");
  await page.selectOption("#recording_mode", "custom");
  assert.equal(await page.locator("#recording_verify").isChecked(), false);
  await page.click("#edit-recording-command"); await page.fill("#recording_command", "echo discard-edit");
  await page.click("#close-recording-command");
  await page.waitForFunction((value) => document.getElementById("recording_command").value === value, original);
  assert.equal(await page.inputValue("#recording_command"), original);
  await page.click("#edit-recording-command"); await page.fill("#recording_command", "echo discard-escape"); await page.keyboard.press("Escape");
  await page.waitForFunction((value) => document.getElementById("recording_command").value === value, original);
  assert.equal(await page.inputValue("#recording_command"), original);
  await page.fill("#remote_output", "/tmp/test results");
  await page.click("#edit-recording-command");
  const command = "bash {scripts}/record.sh --label {label} --output-dir {output} --domain {domain} --cloud {cloud} {obfuscated}\necho ${domain} {a,b}";
  await page.fill("#recording_command", command);
  await page.click('#recording-command-form button[type="submit"]');
  await page.waitForFunction(() => !document.getElementById("recording-command-dialog").open);
  assert.equal(await page.evaluate(() => state.settings.recording_command), command);
  assert.equal(await page.evaluate(() => state.settings.recording_mode), "custom");
  assert.match(await page.textContent("#recorder-preview"), /--output-dir '\/tmp\/test results'/);
  assert.match(await page.textContent("#recorder-preview"), /--domain 10 --cloud true --obfuscated-topics/);
  assert.match(await page.textContent("#recorder-preview"), /echo \$\{domain\} \{a,b\}/);
  await page.check("#recording_verify");
  assert.equal(await page.evaluate(() => values().recording_verify), true);
  await page.click("#edit-recording-command"); await page.click("#restore-recording-command"); await page.keyboard.press("Escape");
  await page.waitForFunction((value) => document.getElementById("recording_command").value === value, command);
  assert.equal(await page.inputValue("#recording_command"), command, "Discarded restore does not change saved command");
  await page.click("#edit-recording-command"); await page.click("#restore-recording-command"); await page.click('#recording-command-form button[type="submit"]');
  await page.waitForFunction(() => !document.getElementById("recording-command-dialog").open);
  assert.equal(await page.inputValue("#recording_command"), original);
  await page.uncheck("#recording_verify"); await page.selectOption("#recording_mode", "builtin");
  await page.fill("#remote_output", "/home/langyi/nmpcc_test_runs");
  assert.equal(await page.locator("#edit-recording-command").isVisible(), false);
}

async function scriptManagementChecks(page) {
  await page.click("#edit-test-script");
  assert.equal(await page.inputValue("#test-script-file"), "goal_accuracy_test.py");
  assert.equal(await page.locator("#reset-test-script").isVisible(), false);
  await page.fill("#test-script-command", "python3 -u {script} --output-dir {output} --domain {domain}");
  await page.click('#test-script-form button[type="submit"]');
  await page.waitForFunction(() => !document.getElementById("test-script-dialog").open);
  assert.equal(await page.evaluate(() => selectedScript().modified), true);
  await page.evaluate(() => { window.__scriptPath = "C:\\test scripts\\replacement.sh"; });
  await page.click("#edit-test-script"); await page.click("#choose-test-script");
  await page.waitForFunction(() => document.getElementById("test-script-file").value.endsWith("replacement.sh"));
  await page.fill("#test-script-command", "bash {script} --output-dir {output}");
  await page.click('#test-script-form button[type="submit"]');
  await page.waitForFunction(() => !document.getElementById("test-script-dialog").open);
  assert.match(await page.textContent("#script-source"), /replacement.sh/);
  await page.click("#edit-test-script"); await page.click("#reset-test-script");
  await page.waitForSelector("#confirm-dialog[open]"); await page.click("#confirm-accept");
  await page.waitForFunction(() => !document.getElementById("test-script-dialog").open);
  assert.equal(await page.evaluate(() => selectedScript().modified), false);
  assert.equal(await page.evaluate(() => selectedScript().source_name), "goal_accuracy_test.py");
  await page.evaluate(() => { window.__scriptPath = "C:\\test scripts\\custom_test.py"; });
  await page.click("#add-test-script"); await page.fill("#test-script-name", "自定义测试");
  await page.click('#test-script-form button[type="submit"]');
  await page.waitForFunction(() => document.getElementById("toast").textContent === "请选择测试脚本文件");
  assert.equal(await page.locator("#test-script-dialog").getAttribute("open"), "");
  await page.click("#choose-test-script");
  await page.waitForFunction(() => document.getElementById("test-script-file").value.endsWith("custom_test.py"));
  await page.uncheck("#test-script-environment");
  await page.click('#test-script-form button[type="submit"]');
  await page.waitForFunction(() => state.scripts.length === 4 && !document.getElementById("test-script-dialog").open);
  assert.equal(await page.inputValue("#script-choice"), "custom-script");
  assert.equal(await page.evaluate(() => selectedScript().environment), false);
  await page.evaluate(() => { window.__scripts.find((item) => item.id === "custom-script").available = false; updateScripts(window.__scripts); });
  assert.equal(await page.locator("#run-script").isDisabled(), true);
  assert.match(await page.textContent("#script-source"), /文件已删除或移动/);
  await page.evaluate(() => { window.__scriptPath = "C:\\test scripts\\custom_test.bash"; });
  await page.click("#edit-test-script"); await page.click("#choose-test-script");
  await page.waitForFunction(() => document.getElementById("test-script-file").value.endsWith("custom_test.bash"));
  assert.match(await page.inputValue("#test-script-command"), /^bash \{script\}/);
  await page.click('#test-script-form button[type="submit"]');
  await page.waitForFunction(() => !document.getElementById("test-script-dialog").open);
  assert.equal(await page.locator("#run-script").isEnabled(), true);
  await page.click("#edit-test-script"); await page.click("#reset-test-script");
  await page.waitForSelector("#confirm-dialog[open]"); await page.click('#confirm-dialog button[value="cancel"]');
  assert.equal(await page.locator("#test-script-dialog").getAttribute("open"), "");
  await page.click("#reset-test-script"); await page.waitForSelector("#confirm-dialog[open]"); await page.click("#confirm-accept");
  await page.waitForFunction(() => state.scripts.length === 3 && !document.getElementById("test-script-dialog").open);
  assert.equal(await page.inputValue("#script-choice"), "navigation");
}

async function pageLogChecks(page) {
  const events = [
    { view: "overview", source: "screen", text: "log-fixture-screen" },
    { view: "overview", source: "导航数据录制", text: "log-fixture-recording" },
    { view: "scripts", source: "sftp", text: "log-fixture-script-upload" },
    { view: "scripts", source: "results", text: "log-fixture-script-image" },
    { view: "scripts", source: "error", text: "log-fixture-script-error" },
    { view: "monitor", source: "CPU 与内存监控", text: "log-fixture-monitor" },
    { view: "files", source: "sftp", text: "log-fixture-file-download" },
    { view: "commands", source: "terminal", text: "log-fixture-terminal" },
    { view: "commands", source: "查看 ROS 话题", text: "log-fixture-command" },
    { view: "settings", source: "system", text: "log-fixture-settings" },
  ];
  await page.evaluate((events) => { state.logs = []; window.__events = events.map((event, index) => ({ ...event, id: index + 1, time: "12:00:00" })); }, events);
  await page.waitForFunction(() => state.logs.length === 10);
  for (const view of ["overview", "scripts", "monitor", "files", "commands", "settings"]) {
    await page.click(`[data-view="${view}"]`);
    const visible = await page.locator("#log-output .log-text").allTextContents();
    assert.deepEqual(visible, events.filter((event) => view === "overview" || event.view === view).map((event) => event.text), view + " log isolation");
  }
  await page.click('[data-view="scripts"]'); await page.selectOption("#log-filter", "sftp");
  assert.deepEqual(await page.locator("#log-output .log-text").allTextContents(), ["log-fixture-script-upload"]);
  await page.click('[data-view="files"]');
  assert.equal(await page.inputValue("#log-filter"), "all");
  await page.click('[data-view="scripts"]'); assert.equal(await page.inputValue("#log-filter"), "sftp");
  await page.click("#clear-logs");
  assert.equal(await page.locator("#log-output .log-line").count(), 0);
  await page.click('[data-view="overview"]');
  assert.equal(await page.locator("#log-output .log-line").count(), 7, "Clearing a page preserves other pages' logs");
  assert.equal(await page.evaluate(() => state.reports.length), 2, "Clearing logs does not delete reports");
  await page.click("#clear-logs");
  assert.equal(await page.evaluate(() => state.logs.length), 0);
}

async function remoteDeleteChecks(page) {
  assert.equal(await page.locator("#delete-selected").isEnabled(), true);
  await page.click("#delete-selected"); await page.waitForSelector("#confirm-dialog[open]");
  assert.match(await page.textContent("#confirm-message"), /永久删除，无法恢复/);
  assert.match(await page.textContent("#confirm-detail"), /very_long_navigation_test_result/);
  await page.click('#confirm-dialog button[value="cancel"]');
  assert.equal(await page.evaluate(() => window.__calls.filter((call) => call.method === "delete_remote").length), 0);
  assert.equal(await page.evaluate(() => state.files.length), 4);
  await page.click("#delete-selected"); await page.waitForSelector("#confirm-dialog[open]");
  await page.screenshot({ path: path.join(output, "delete-confirm-1280.png"), fullPage: true });
  await page.evaluate(() => { window.__deleteDelay = true; }); await page.click("#confirm-accept");
  await page.waitForFunction(() => typeof window.__releaseDelete === "function");
  assert.equal(await page.locator("#delete-selected").isDisabled(), true);
  assert.equal(await page.locator('[data-file-delete="2"]').isDisabled(), true);
  await page.evaluate(() => {
    document.getElementById("delete-selected").dispatchEvent(new MouseEvent("click", { bubbles: true }));
    document.querySelector('[data-file-delete="2"]').dispatchEvent(new MouseEvent("click", { bubbles: true }));
  });
  assert.equal(await page.evaluate(() => window.__calls.filter((call) => call.method === "delete_remote").length), 1);
  await page.evaluate(() => { window.__deleteDelay = false; window.__releaseDelete(); });
  await page.waitForFunction(() => state.files.length === 3);
  assert.equal(await page.evaluate(() => state.files.some((file) => file.name.includes("very_long_navigation_test_result"))), false);
  assert.equal(await page.locator("#delete-selected").isDisabled(), true);
  await page.click('[data-file-delete="0"]'); await page.waitForSelector("#confirm-dialog[open]");
  assert.match(await page.textContent("#confirm-message"), /目录及其全部内容/);
  assert.match(await page.textContent("#confirm-detail"), /1 个目录/);
  await page.click("#confirm-accept"); await page.waitForFunction(() => state.files.length === 2);
}

(async () => {
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const errors = [];
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 860 } });
    await context.addInitScript(mockBridge, "data:image/png;base64," + fs.readFileSync(path.join(output, "sample-report/details_001.png")).toString("base64"));
    const page = await context.newPage(); page.on("pageerror", (error) => errors.push(error.message));
    await page.goto(pathToFileURL(path.resolve(__dirname, "../web/index.html")).href);
    await page.waitForFunction(() => state.ready);
    assert.equal(await page.inputValue("#environment"), await page.evaluate(() => window.__settings.environment));
    assert.equal(await page.inputValue("#environment"), "source /opt/ros/jazzy/setup.bash\nsource /opt/nerva_nav/install/setup.bash");
    assert.equal(await page.locator("#recording_nodes, #recording_topics, #custom-command").count(), 0);
    assert.equal(await page.textContent(".version"), "V1.5.0");
    assert.equal(await page.title(), "ROS测试工具");
    assert.equal(await page.textContent(".brand strong"), "ROS测试工具");
    assert.equal(await page.textContent("#about-name"), "ROS测试工具");
    assert.equal(await page.evaluate(() => getComputedStyle(document.querySelector(".log-output")).backgroundColor), "rgb(36, 41, 47)");
    assert.equal(await page.locator("#deploy-scripts, #deploy-scripts-files").count(), 0);
    assert.equal(await page.locator("#remember_password").isChecked(), false);
    assert.equal(await page.inputValue("#domain_id"), "10");
    await page.screenshot({ path: path.join(output, "overview-1280.png"), fullPage: true });
    assert.deepEqual(await layoutChecks(page), []);
    assert.equal(await page.locator("#start-recording").isDisabled(), true);
    await recordingCommandChecks(page);
    await page.selectOption("#screen_resolution", "1080p");
    await page.click("#start-screen"); await page.waitForFunction(() => state.screen.status === "recording");
    assert.equal(await page.locator("#screen_resolution").isDisabled(), true);
    assert.match(await page.textContent("#screen-dimensions"), /1920×1080/);
    await page.click("#minimize-window");
    assert.equal(await page.evaluate(() => state.screen.status), "recording");
    assert.equal(await page.evaluate(() => window.__calls.filter((call) => call.method === "minimize_window").length), 1);
    assert.deepEqual(await page.evaluate(() => window.__calls.find((call) => call.method === "minimize_window").args), []);
    assert.equal(await page.evaluate(() => window.__calls.filter((call) => call.method === "show_widget").length), 0);
    await page.fill("#label", "draft_widget");
    await page.click("#quick-widget");
    await page.waitForFunction(() => !state.actions.has("quick-widget"));
    assert.equal(await page.evaluate(() => state.screen.status), "recording");
    assert.equal(await page.evaluate(() => window.__calls.filter((call) => call.method === "minimize_window").length), 1);
    assert.equal(await page.evaluate(() => window.__calls.filter((call) => call.method === "show_widget").length), 1);
    assert.equal(await page.evaluate(() => window.__calls.find((call) => call.method === "show_widget").args[0].label), "draft_widget");
    assert.equal(await page.evaluate(() => window.__calls.find((call) => call.method === "show_widget").args[0].domain_id), "10");
    await page.fill("#label", "a2_nav");
    await page.click("#stop-screen"); await page.waitForFunction(() => state.screen.status === "completed");
    await page.fill("#host", "192.168.1.100"); await page.check("#remember_password"); await page.fill("#password", "test-only"); await page.click("#connect-button");
    await page.waitForFunction(() => state.connection.status === "connected");
    assert.equal(await page.inputValue("#password"), "");
    await page.waitForFunction(() => document.getElementById("password").placeholder === "已保存，留空使用");
    await page.click("#start-recording"); await page.waitForFunction(() => state.jobs.some((job) => job.status === "running"));
    assert.equal(await page.locator("#start-recording").isDisabled(), true);
    await page.evaluate(() => { window.__holdStops = true; window.__stopDelay = true; });
    await page.click("#stop-recording"); await page.waitForFunction(() => typeof window.__releaseStop === "function");
    assert.equal(await page.locator("#stop-recording").isDisabled(), true);
    assert.equal(await page.locator('[data-job-stop="recorder-test"]').isDisabled(), true);
    await page.evaluate(() => {
      for (let count = 0; count < 3; count++) {
        document.getElementById("stop-recording").dispatchEvent(new MouseEvent("click", { bubbles: true }));
        document.querySelector('[data-job-stop="recorder-test"]').dispatchEvent(new MouseEvent("click", { bubbles: true }));
      }
    });
    assert.equal(await page.evaluate(() => window.__calls.filter((call) => call.method === "stop_job").length), 1);
    await page.evaluate(() => { window.__stopDelay = false; window.__releaseStop(); });
    await page.waitForFunction(() => state.jobs[0].status === "stopping");
    assert.equal(await page.locator("#stop-recording").isDisabled(), true);
    assert.equal(await page.locator('[data-job-stop="recorder-test"]').isDisabled(), true);
    assert.match(await page.textContent("#nav-state"), /收尾中/);
    assert.equal(await page.evaluate(() => state.screen.status), "recording");
    await page.screenshot({ path: path.join(output, "cleanup-waiting-1280.png"), fullPage: true });
    assert.deepEqual(await layoutChecks(page), []);
    await page.evaluate(async () => { window.__holdStops = false; window.__jobs[0].status = "stopped"; window.__screen.status = "completed"; await poll(); });
    await page.click('[data-view="monitor"]');
    await page.click("#start-monitor"); await page.waitForFunction(() => state.monitor?.sample_count === 60);
    assert.equal(await page.locator("#start-monitor").isDisabled(), true);
    assert.equal(await page.locator("#monitor_interval").isDisabled(), true);
    assert.match(await page.textContent("#monitor-cpu"), /%/);
    assert.match(await page.textContent("#monitor-temperature"), /50.9 °C/);
    assert.match(await page.textContent("#monitor-frequency"), /1859.0 MHz/);
    assert.match(await page.textContent("#monitor-frequency-source"), /硬件接口/);
    assert.equal(await page.locator("#monitor_sudo_frequency").isChecked(), true);
    assert.equal(await page.locator("#monitor_sudo_frequency").isDisabled(), true);
    assert.equal(await page.locator("#monitor-process-table script").count(), 0);
    assert.match(await page.locator("#monitor-process-table tr").first().textContent(), /nav2-controller/);
    await page.click("#monitor-sort-memory");
    assert.match(await page.locator("#monitor-process-table tr").first().textContent(), /unsafe/);
    assert.deepEqual(await layoutChecks(page), []);
    const canvasColors = await page.evaluate(() => {
      const canvas = document.getElementById("monitor-cpu-chart"); const pixels = canvas.getContext("2d").getImageData(0, 0, canvas.width, canvas.height).data;
      let colored = 0; for (let index = 0; index < pixels.length; index += 4) if (pixels[index + 3] > 0 && pixels[index + 1] > pixels[index] + 20) colored++;
      return colored;
    });
    assert(canvasColors > 50, "CPU curve is rendered");
    for (const id of ["monitor-temperature-chart", "monitor-frequency-chart"]) {
      assert(await page.evaluate((id) => {
        const canvas = document.getElementById(id); const data = canvas.getContext("2d").getImageData(0, 0, canvas.width, canvas.height).data;
        let count = 0; for (let i = 0; i < data.length; i += 4) if (data[i + 3] && Math.max(data[i], data[i + 1], data[i + 2]) - Math.min(data[i], data[i + 1], data[i + 2]) > 40) count++;
        return count > 50;
      }, id), `${id} curve is rendered`);
    }
    await page.setViewportSize({ width: 800, height: 900 });
    assert.deepEqual(await layoutChecks(page), []);
    await page.screenshot({ path: path.join(output, "monitor-running-800.png"), fullPage: true });
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.screenshot({ path: path.join(output, "monitor-running-1280.png"), fullPage: true });
    await page.click("#stop-monitor"); await page.waitForFunction(() => state.jobs[0].status === "exporting");
    assert.equal(await page.locator("#stop-monitor").isDisabled(), true);
    assert.equal(await page.locator("#start-monitor").isDisabled(), true);
    assert.equal(await page.locator('[data-job-stop="monitor-job"]').first().isDisabled(), true);
    await page.evaluate(async () => { const job = window.__jobs.find((item) => item.id === "monitor-job"); job.status = "stopped"; window.__monitor.status = "stopped"; Object.assign(window.__reports.find((item) => item.id === "monitor-report"), { status: "completed", execution_status: "stopped", images: ["report.png"] }); await poll(); });
    await page.waitForFunction(() => document.getElementById("monitor-report-image").naturalWidth > 0);
    assert.equal(await page.locator("#monitor-report-folder").isEnabled(), true);
    await page.click("#monitor-report-zoom-in"); assert.equal(await page.textContent("#monitor-report-zoom"), "125%");
    await page.click("#monitor-report-fit");
    await page.evaluate(async () => { Object.assign(window.__monitor.latest, { temperature_c: "", cpu_frequency_mhz: "", frequency_readings: "not-json" }); await poll(); });
    assert.equal(await page.textContent("#monitor-temperature"), "--");
    assert.equal(await page.textContent("#monitor-frequency"), "--");
    assert.equal(await page.textContent("#monitor-frequency-source"), "无频率数据");
    await page.click('[data-view="files"]'); await page.waitForFunction(() => state.files.length === 4);
    assert.equal(await page.locator("#file-table script").count(), 0);
    await page.locator('[data-file-select="2"]').check(); assert.equal(await page.locator("#download-selected").isDisabled(), false);
    await remoteDeleteChecks(page);
    await page.screenshot({ path: path.join(output, "files-1280.png"), fullPage: true });
    assert.deepEqual(await layoutChecks(page), []);
    await page.click('[data-view="commands"]'); await page.click('[data-run-preset="topics"]');
    await page.waitForFunction(() => window.__calls.some((call) => call.method === "run_preset"));
    await page.click("#add-preset"); await page.fill("#preset-name", "测试新增命令"); await page.fill("#preset-command", "echo test"); await page.click('#preset-form button[type="submit"]');
    await page.waitForFunction(() => state.settings.presets.length === 7);
    await page.screenshot({ path: path.join(output, "commands-1280.png"), fullPage: true });
    await page.click("#open-terminal"); await page.waitForFunction(() => terminalState.status === "open");
    await page.waitForFunction(() => document.querySelector(".xterm-rows").textContent.includes("中文 SSH 终端"));
    assert.equal(await page.locator("#open-terminal").isDisabled(), true);
    await page.keyboard.type("echo terminal-test"); await page.keyboard.press("Enter");
    await page.waitForFunction(() => window.__calls.filter((call) => call.method === "write_terminal").map((call) => call.args[1]).join("").includes("terminal-test"));
    await page.click("#terminal-interrupt");
    await page.waitForFunction(() => window.__calls.some((call) => call.method === "write_terminal" && call.args[1] === "\x03"));
    await page.evaluate(() => {
      Object.defineProperty(navigator, "clipboard", { configurable: true, value: { readText: async () => "echo paste-one\necho paste-two", writeText: async (text) => { window.__copiedTerminal = text; } } });
    });
    const inputsBeforePaste = await page.evaluate(() => window.__calls.filter((call) => call.method === "write_terminal").length);
    await page.click("#terminal-paste"); await page.waitForSelector("#confirm-dialog[open]"); await page.click('#confirm-dialog button[value="cancel"]');
    assert.equal(await page.evaluate(() => window.__calls.filter((call) => call.method === "write_terminal").length), inputsBeforePaste);
    await page.click("#terminal-paste"); await page.waitForSelector("#confirm-dialog[open]"); await page.click("#confirm-accept");
    await page.waitForFunction(() => window.__calls.filter((call) => call.method === "write_terminal").map((call) => call.args[1]).join("").includes("paste-two"));
    await page.evaluate(() => terminalState.term.selectAll()); await page.click("#terminal-copy");
    await page.waitForFunction(() => window.__copiedTerminal?.includes("中文 SSH 终端"));
    await page.evaluate(() => {
      const resize = terminalState.term.resize.bind(terminalState.term);
      window.__resizeSizes = [];
      terminalState.term.resize = (cols, rows) => { window.__resizeSizes.push([cols, rows]); resize(cols, rows); };
    });
    await page.selectOption("#terminal-font", "16");
    await page.waitForFunction(() => window.__calls.some((call) => call.method === "resize_terminal"));
    await page.click("#terminal-expand");
    assert.equal(await page.locator("#terminal-panel").getAttribute("class"), "terminal-panel expanded");
    await page.screenshot({ path: path.join(output, "terminal-expanded.png"), fullPage: true });
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !terminalState.expanded);
    await page.waitForFunction(() => document.querySelector(".xterm-rows").textContent.includes("paste-two"));
    assert(await page.evaluate(() => window.__resizeSizes.every(([cols, rows]) => cols >= 10 && rows >= 3)), "Transient zero/NaN dimensions never shrink terminal and truncate the input line");
    await page.screenshot({ path: path.join(output, "terminal-1280.png"), fullPage: true });
    await page.click("#close-terminal"); await page.waitForSelector("#confirm-dialog[open]"); await page.click("#confirm-accept");
    await page.waitForFunction(() => terminalState.status === "closed");
    assert.equal(await page.evaluate(() => window.__calls.filter((call) => call.method === "run_command").length), 0);
    await page.click('[data-view="settings"]'); await page.screenshot({ path: path.join(output, "settings-1280.png"), fullPage: true });
    assert.equal(await page.textContent("#about-edition"), "便携版");
    assert.match(await page.textContent("#about-runtime"), /Python .*Paramiko/);
    assert.deepEqual(await layoutChecks(page), []);
    await page.click('[data-view="scripts"]');
    assert.equal(await page.locator("#script-choice option").count(), 3);
    await scriptManagementChecks(page);
    await page.click("#run-script"); await page.waitForFunction(() => state.reports.some((report) => report.id === "report-1"));
    assert.equal(await page.locator("#run-script").isDisabled(), true);
    assert.equal(await page.locator("#edit-test-script").isDisabled(), true);
    await page.evaluate(() => { window.__holdStops = true; });
    await page.click("#stop-script");
    await page.waitForFunction(() => state.jobs[0].status === "stopping");
    assert.equal(await page.locator("#stop-script").isDisabled(), true);
    assert.equal(await page.locator('#script-jobs [data-job-stop="script-job"]').isDisabled(), true);
    assert.equal(await page.locator('#overview-jobs [data-job-stop="script-job"]').isDisabled(), true);
    await page.evaluate(() => {
      document.getElementById("stop-script").dispatchEvent(new MouseEvent("click", { bubbles: true }));
      document.querySelectorAll('[data-job-stop="script-job"]').forEach((button) => button.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    });
    assert.equal(await page.evaluate(() => window.__calls.filter((call) => call.method === "stop_job" && call.args[0] === "script-job").length), 1);
    await page.evaluate(async () => {
      window.__holdStops = false;
      window.__jobs[0].status = "stopped";
      Object.assign(window.__reports[0], { status: "completed", execution_status: "stopped", images: ["details_001.png", "details_002.png"] });
      await poll();
    });
    await page.waitForFunction(() => state.reports[0].status === "completed" && document.getElementById("report-image").naturalWidth > 0);
    assert.equal(await page.locator("#report-page option").count(), 2);
    await page.click("#report-next"); await page.waitForFunction(() => state.reportPage === 1 && document.getElementById("report-image-path").textContent.includes("details_002"));
    await page.click("#report-zoom-in"); assert.equal(await page.textContent("#report-zoom-label"), "125%");
    await page.click("#report-fit"); assert.equal(await page.textContent("#report-zoom-label"), "100%");
    await page.screenshot({ path: path.join(output, "scripts-1280.png"), fullPage: true });
    assert.deepEqual(await layoutChecks(page), []);
    await page.evaluate(async () => { window.__jobs.unshift({ id: "collection-job", name: "导航到点精度", kind: "script", status: "collecting", execution_status: "stopped", done: 10, total: 100 }); await poll(); });
    assert.equal(await page.locator("#stop-script").isEnabled(), true);
    assert.equal(await page.locator('#script-jobs [data-job-stop="collection-job"]').isEnabled(), true);
    assert.equal(await page.locator("#stop-script").getAttribute("title"), "取消结果下载");
    await page.click("#stop-script"); await page.waitForFunction(() => state.jobs[0].status === "cancelled");
    await page.click("#connect-button"); await page.waitForFunction(() => state.connection.status === "disconnected");
    assert.equal(await page.locator("#report-image").isVisible(), true);
    assert.equal(await page.locator("#open-report-image").isEnabled(), true);
    assert.equal(await page.locator("#retry-report").isDisabled(), true);
    await page.click('[data-view="monitor"]');
    assert.equal(await page.locator("#monitor-report-image").isVisible(), true);
    assert.equal(await page.locator("#monitor-report-view").isEnabled(), true);
    await page.click('[data-view="settings"]');
    assert(await page.locator("#auto_update_host_key").isChecked());
    await page.uncheck("#auto_update_host_key");
    assert.equal(await page.evaluate(() => values().auto_update_host_key), false);
    await page.check("#auto_update_host_key");
    await page.evaluate(async () => {
      const report = window.__reports.find((item) => item.id === "report-1");
      Object.assign(report, { images: ["details_002.png"], image_indexes: [1], missing_images: 1, local_available: true });
      state.reportId = report.id; state.reportPage = 0; state.reportImageKey = ""; await poll();
    });
    await page.click('[data-view="scripts"]');
    await page.waitForFunction(() => document.getElementById("report-image-path").textContent.includes("details_002"));
    assert.match(await page.textContent("#report-state"), /已删除或移动/);
    assert.equal(await page.locator('#report-run option[value="report-1"]').count(), 1, "Partially surviving images remain selectable");
    await page.evaluate(async () => {
      window.__imageMissing = true;
      Object.assign(window.__reports.find((item) => item.id === "report-1"), { local_dir: "C:\\reports\\deleted_during_open" });
      await poll();
    });
    await page.waitForFunction(() => document.getElementById("report-empty-text").textContent.includes("已删除或移动"));
    const callsBeforeDeletedReports = await page.evaluate(() => window.__calls.filter((call) => call.method === "report_image").length);
    await page.evaluate(async () => {
      for (const report of window.__reports) Object.assign(report, { images: [], image_indexes: [], missing_images: 2, local_available: false });
      window.__imageMissing = false; await poll();
    });
    await page.waitForTimeout(1700);
    assert.equal(await page.evaluate(() => window.__calls.filter((call) => call.method === "report_image").length), callsBeforeDeletedReports);
    assert(await page.locator("#open-report-image").isDisabled());
    assert(await page.locator("#open-report-folder").isDisabled());
    assert.equal(await page.locator('#report-run option[value="report-1"], #report-run option[value="monitor-report"]').count(), 0);
    assert.equal(await page.textContent("#report-count"), "0");
    await page.click('[data-view="monitor"]');
    assert(await page.locator("#monitor-report-view").isDisabled());
    assert(await page.locator("#monitor-report-folder").isDisabled());
    assert.match(await page.textContent("#monitor-report-empty"), /暂无已生成报告/);
    assert.equal(await page.locator('#monitor-report-run option[value="monitor-report"]').count(), 0);
    assert.equal(await page.evaluate(() => visibleReport({ status: "running", images: [], missing_images: 2, local_available: false })), true);
    assert.equal(await page.evaluate(() => visibleReport({ status: "failed", images: [], missing_images: 0, local_available: false })), true);
    await pageLogChecks(page);
    await page.evaluate(async () => { window.__connection.status = "connected"; await poll(); });
    await page.evaluate(async () => {
      window.__reports.unshift({ id: "recover-cruise", name: "巡航到点精度", status: "failed", time: "2026-12-14T10:48:31+08:00", images: [], recoverable: true });
      state.reportId = "recover-cruise"; await poll();
    });
    await page.click('[data-view="scripts"]');
    assert.equal(await page.locator("#retry-report").isEnabled(), true);
    assert.equal(await page.locator("#retry-report").getAttribute("title"), "核验已导出的结果并重新下载");
    await page.evaluate(async () => { window.__jobs.unshift({ id: "busy-recovery", kind: "script", name: "巡航到点精度", report_id: "recover-cruise", status: "running" }); await poll(); });
    assert.equal(await page.locator("#retry-report").isDisabled(), true);
    await page.evaluate(async () => {
      window.__jobs = window.__jobs.filter((job) => job.id !== "busy-recovery");
      window.__reports = window.__reports.filter((report) => report.id !== "recover-cruise"); await poll();
    });
    for (const width of [920, 1440, 390]) {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 860 });
      for (const view of ["overview", "scripts", "monitor", "files", "commands", "settings"]) {
        await page.click(`[data-view="${view}"]`); await page.waitForTimeout(100);
        assert.deepEqual(await layoutChecks(page), [], `${view} at ${width}`);
        await page.screenshot({ path: path.join(output, `${view}-${width}.png`), fullPage: true });
      }
      await page.click('[data-view="scripts"]'); await page.click("#edit-test-script");
      assert.deepEqual(await layoutChecks(page), [], `script editor at ${width}`);
      await page.screenshot({ path: path.join(output, `script-editor-${width}.png`), fullPage: true });
      await page.keyboard.press("Escape");
      await page.click('[data-view="overview"]'); await page.selectOption("#recording_mode", "custom"); await page.click("#edit-recording-command");
      assert.deepEqual(await layoutChecks(page), [], `recording editor at ${width}`);
      await page.screenshot({ path: path.join(output, `recording-editor-${width}.png`), fullPage: true });
      await page.keyboard.press("Escape");
      await page.click('[data-view="files"]'); await page.click('[data-file-delete="0"]'); await page.waitForSelector("#confirm-dialog[open]");
      assert.deepEqual(await layoutChecks(page), [], `delete confirmation at ${width}`);
      await page.screenshot({ path: path.join(output, `delete-confirm-${width}.png`), fullPage: true });
      await page.click('#confirm-dialog button[value="cancel"]');
    }
    assert.deepEqual(errors, []);
    console.log("PASS: remote file/directory deletion, cancel and duplicate-click guards, deleted image results hidden, simplified ROS presets, custom scripts, per-page logs, monitor, terminal and desktop/mobile layouts; no browser errors");
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exitCode = 1; });
