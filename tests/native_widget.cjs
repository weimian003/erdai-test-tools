const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { spawn, execFileSync } = require("node:child_process");

const pid = process.argv[2];
assert(pid && /^\d+$/.test(pid), "An explicit QA-owned process ID is required");
const root = path.resolve(__dirname, "..");
const output = path.join(root, "qa-output");
const probe = (action = "snapshot") => JSON.parse(execFileSync("python", ["-B", path.join(__dirname, "window_probe.py"), pid, "--action", action], { encoding: "utf8", windowsHide: true }));
const mainWindow = (windows) => windows.find((window) => window.title === "ROS测试工具");
const widgetWindow = (windows) => windows.find((window) => window.title.includes("快捷挂件"));

(async () => {
  let browser, fixture, page, panel;
  const deadline = Date.now() + 30000;
  while (!browser && Date.now() < deadline) {
    try { browser = await chromium.connectOverCDP("http://127.0.0.1:9337", { timeout: 1500 }); }
    catch { await new Promise((resolve) => setTimeout(resolve, 500)); }
  }
  assert(browser, "Native WebView2 debugger became available");
  const errors = [];
  try {
    let pages;
    const pageDeadline = Date.now() + 15000;
    while (Date.now() < pageDeadline) {
      pages = browser.contexts().flatMap((context) => context.pages());
      page = pages.find((item) => item.url().includes("index.html"));
      panel = pages.find((item) => item.url().includes("widget.html"));
      if (page && panel) break;
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    assert(page && panel, `Both windows loaded: ${pages.map((item) => item.url()).join(", ")}`);
    page.on("pageerror", (error) => errors.push(error.message)); panel.on("pageerror", (error) => errors.push(error.message));
    await page.waitForFunction(() => state.ready); await panel.waitForFunction(() => widget.ready);
    assert.equal(await page.textContent(".version"), "V" + require("../package.json").version);
    assert.equal(widgetWindow(probe()).visible, false, "Widget starts hidden");
    await panel.evaluate(() => pywebview.api.restore("overview"));
    await page.evaluate((output) => { const next = { ...values(), label: "qa_widget", local_output: output, local_results: output + "/widget-resources", screen_resolution: "1080p", fps: 30, sync_screen: false }; populate(next); }, output);
    assert.equal(await page.inputValue("#environment"), "source /opt/ros/jazzy/setup.bash\nsource /opt/nerva_nav/install/setup.bash");
    assert.equal(await page.inputValue("#domain_id"), "10");
    assert.equal(await page.evaluate(() => values().recording_nodes), "", "Legacy standard-node requirements are migrated for product builds");
    assert.equal(await page.locator("#recording_nodes, #recording_topics").count(), 0);
    probe("minimize");
    await page.waitForTimeout(1000);
    let windows = probe();
    assert.equal(mainWindow(windows).minimized, true);
    assert.equal(widgetWindow(windows).visible, false, "Native minimize does not open widget");
    probe("restore"); await page.waitForTimeout(500);
    await page.click("#minimize-window"); await page.waitForTimeout(1000);
    windows = probe();
    assert.equal(mainWindow(windows).minimized, true);
    assert.equal(widgetWindow(windows).visible, false, "Normal minimize button does not open widget");
    probe("restore"); await page.waitForTimeout(500);
    await page.click("#quick-widget");
    await panel.waitForFunction(() => widget.data?.settings.label === "qa_widget");
    assert.equal(await panel.evaluate(() => widget.data.settings.domain_id), "10");
    windows = probe();
    assert.equal(mainWindow(windows).minimized, true); assert.equal(widgetWindow(windows).visible, true);
    assert.equal(widgetWindow(windows).topmost, true); assert.equal(widgetWindow(windows).toolwindow, true);
    assert.equal(await panel.locator("#navigation").isDisabled(), true);
    assert.equal(await panel.locator("#screen").isEnabled(), true);
    const beforeDrag = widgetWindow(probe()).rect;
    await panel.mouse.move(80, 24); await panel.mouse.down(); await panel.mouse.move(120, 54, { steps: 4 }); await panel.mouse.up();
    await panel.waitForTimeout(500);
    assert.notDeepEqual(widgetWindow(probe()).rect, beforeDrag, "Header moves the native widget");
    await panel.click("#screen"); await panel.waitForFunction(() => widget.data?.screen.status === "recording");
    await panel.waitForTimeout(3500);
    const screen = await panel.evaluate(() => widget.data.screen);
    assert(screen.frames >= 30); assert.equal(screen.dimensions[0], 1920); assert.equal(screen.dimensions[1], 1080);
    await panel.screenshot({ path: path.join(output, "native-widget-recording.png") });
    await panel.click("#stop-screen"); await panel.waitForFunction(() => widget.data?.screen.status === "completed", null, { timeout: 20000 });
    const saved = await panel.evaluate(() => widget.data.screen);
    assert(fs.statSync(saved.path).size > 1000); assert(!fs.existsSync(saved.path.replace(/\.mp4$/, ".json")));
    await panel.click("#settings"); await page.waitForFunction(() => document.getElementById("view-settings").classList.contains("active"));
    windows = probe(); assert.equal(mainWindow(windows).minimized, false); assert.equal(mainWindow(windows).visible, true); assert.equal(widgetWindow(windows).visible, false);
    await page.click("#quick-widget"); await panel.waitForFunction(() => widget.data?.visible);
    probe("restore"); await page.waitForTimeout(500); assert.equal(widgetWindow(probe()).visible, false, "Native taskbar restore hides widget");
    await page.click('[data-view="overview"]');
    await page.click("#start-screen"); await page.waitForFunction(() => state.screen.status === "recording");
    await page.click("#minimize-window"); await page.waitForTimeout(1500);
    windows = probe();
    assert.equal(mainWindow(windows).minimized, true);
    assert.equal(widgetWindow(windows).visible, false, "Normal minimize preserves background recording without widget");
    assert.equal(await page.evaluate(() => state.screen.status), "recording");
    probe("restore"); await page.waitForTimeout(500);
    await page.click("#stop-screen"); await page.waitForFunction(() => state.screen.status === "completed", null, { timeout: 20000 });
    fixture = spawn("python", ["-B", path.join(__dirname, "monitor_ssh_fixture.py")], { cwd: root, windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
    const endpoint = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("Loopback fixture did not start")), 10000); let text = "";
      fixture.stdout.on("data", (chunk) => { text += chunk; if (text.includes("\n")) { clearTimeout(timer); resolve(JSON.parse(text.trim())); } });
      fixture.on("error", (error) => { clearTimeout(timer); reject(error); });
    });
    await page.evaluate(({ endpoint, output }) => populate({ ...values(), host: "127.0.0.1", port: endpoint.port, username: "test", auth: "password", local_results: output + "/widget-resources", monitor_interval: .2, monitor_duration: 0 }), { endpoint, output });
    await page.fill("#password", "test-only"); await page.click("#connect-button");
    await page.waitForSelector("#confirm-dialog[open]"); assert((await page.textContent("#confirm-detail")).includes(endpoint.fingerprint));
    await page.click("#confirm-accept"); await page.waitForFunction(() => state.connection.status === "connected");
    await page.click("#quick-widget"); await panel.waitForFunction(() => widget.data?.connection.status === "connected");
    await panel.click("#monitor"); await panel.waitForFunction(() => widget.data?.monitor.sample_count >= 3, null, { timeout: 20000 });
    assert.equal(await panel.textContent("#cpu"), "30.0%"); assert.equal(await panel.textContent("#memory"), "50.0%");
    await panel.screenshot({ path: path.join(output, "native-widget-monitor.png") });
    await panel.click("#stop-monitor");
    await panel.waitForFunction(() => widget.data?.monitor.status === "stopped", null, { timeout: 40000 });
    await panel.evaluate(() => pywebview.api.restore("monitor"));
    await page.waitForFunction(() => document.getElementById("monitor-report-image").naturalWidth > 0, null, { timeout: 15000 });
    await page.click("#connect-button"); await page.waitForFunction(() => state.connection.status === "disconnected");
    await page.click("#quick-widget"); await panel.waitForFunction(() => widget.data?.connection.status === "disconnected");
    await panel.click("#screen"); await panel.waitForFunction(() => widget.data?.screen.status === "recording");
    probe("close-widget"); await page.waitForTimeout(700);
    windows = probe(); assert.equal(mainWindow(windows).minimized, false); assert.equal(widgetWindow(windows).visible, false);
    await page.waitForFunction(() => state.screen.status === "recording", null, { timeout: 10000 });
    assert.equal(await page.evaluate(() => state.closing), undefined);
    await page.click("#stop-screen"); await page.waitForFunction(() => state.screen.status === "completed", null, { timeout: 20000 });
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({ result: "PASS", nativeWindows: windows, mp4: saved.path, checks: "normal/native minimize without widget, explicit widget action, requested command prelude, topmost tool window, restore, drag, offline/background 1080p recording, loopback CPU/RAM monitor and reports, widget close preserves recording", browserErrors: errors }));
  } finally {
    if (page && !page.isClosed()) {
      await page.evaluate(async () => { await pywebview.api.stop_screen(); const result = await pywebview.api.poll(0); for (const job of result.data.jobs.filter(active)) await pywebview.api.stop_job(job.id); }).catch(() => {});
      await page.waitForFunction(() => !state.jobs.some(active) && !["starting", "recording", "stopping"].includes(state.screen.status), null, { timeout: 40000 }).catch(() => {});
    }
    if (fixture) fixture.kill();
    if (browser) await browser.close();
    probe("close-main");
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
