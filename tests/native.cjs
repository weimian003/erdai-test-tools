const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");

(async () => {
  let browser;
  const deadline = Date.now() + 30000;
  while (!browser && Date.now() < deadline) {
    try { browser = await chromium.connectOverCDP("http://127.0.0.1:9335", { timeout: 1500 }); }
    catch { await new Promise((resolve) => setTimeout(resolve, 500)); }
  }
  assert(browser, "Native WebView2 debugger became available");
  const page = browser.contexts().flatMap((context) => context.pages()).find((page) => page.url().includes("index.html"));
  assert(page, "Native WebView2 page found");
  const errors = []; page.on("pageerror", (error) => errors.push(error.message));
  const output = path.resolve(__dirname, "../qa-output");
  fs.mkdirSync(output, { recursive: true });
  let original;
  let fixture;
  try {
    await page.waitForFunction(() => typeof state !== "undefined" && state.ready, { timeout: 30000 });
    assert.equal(await page.textContent(".version"), "V" + require("../package.json").version);
    assert.equal(await page.title(), "ROS测试工具");
    assert.equal(await page.textContent(".brand strong"), "ROS测试工具");
    await page.waitForFunction(() => {
      const image = document.querySelector(".brand-mark img");
      return image?.complete && image.naturalWidth > 0;
    }, null, { timeout: 10000 });
    original = await page.evaluate(() => values());
    assert.equal(await page.locator("#start-recording").isDisabled(), true);
    await page.screenshot({ path: path.join(output, "native-exe-idle.png"), fullPage: true });
    await page.click('[data-view="scripts"]');
    await page.waitForFunction(() => state.reports.some((report) => report.id === "qa-sample-report") && document.getElementById("report-image").naturalWidth > 0);
    assert.equal(await page.locator("#report-page option").count(), 2);
    await page.click("#report-next"); await page.waitForFunction(() => state.reportPage === 1);
    await page.click("#report-zoom-in"); assert.equal(await page.textContent("#report-zoom-label"), "125%");
    await page.click("#report-fit");
    await page.screenshot({ path: path.join(output, "native-exe-reports.png"), fullPage: true });
    fixture = spawn("python", ["-B", path.join(__dirname, "monitor_ssh_fixture.py")], { cwd: path.resolve(__dirname, ".."), windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
    const endpoint = await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error("SSH fixture did not start")), 10000);
      let data = "";
      fixture.stdout.on("data", (chunk) => { data += chunk.toString(); if (data.includes("\n")) { clearTimeout(timeout); resolve(JSON.parse(data.trim())); } });
      fixture.on("error", (error) => { clearTimeout(timeout); reject(error); });
    });
    await page.evaluate((settings) => populate(settings), { ...original, host: "127.0.0.1", port: endpoint.port, username: "test", auth: "password", local_results: path.join(output, "native-monitor-results"), monitor_interval: .2, monitor_duration: 0, monitor_processes: true });
    await page.fill("#password", "test-only"); await page.click("#connect-button");
    await page.waitForSelector("#confirm-dialog[open]");
    assert((await page.textContent("#confirm-detail")).includes(endpoint.fingerprint));
    await page.click("#confirm-accept"); await page.waitForFunction(() => state.connection.status === "connected");
    await page.click('[data-view="monitor"]'); await page.click("#start-monitor");
    await page.waitForFunction(() => state.monitor?.sample_count >= 3, null, { timeout: 20000 });
    assert.match(await page.textContent("#monitor-cpu"), /30\.0%/);
    assert.match(await page.textContent("#monitor-memory"), /50\.0%/);
    assert.match(await page.textContent("#monitor-process-table"), /nav-worker/);
    await page.screenshot({ path: path.join(output, "native-exe-monitor-running.png"), fullPage: true });
    await page.click("#stop-monitor");
    await page.waitForFunction(() => state.monitor?.status === "stopped" && document.getElementById("monitor-report-image").naturalWidth > 0, null, { timeout: 40000 });
    const monitorReport = await page.evaluate(() => state.reports.find((report) => report.id === state.monitor.report_id));
    assert.equal(monitorReport.status, "completed");
    assert.deepEqual(fs.readdirSync(monitorReport.local_dir).sort(), ["data.zip", "report.png"]);
    assert.equal(await page.locator("#monitor-report-folder").isEnabled(), true);
    await page.screenshot({ path: path.join(output, "native-exe-monitor-report.png"), fullPage: true });
    await page.click("#connect-button"); await page.waitForFunction(() => state.connection.status === "disconnected");
    assert.equal(await page.locator("#monitor-report-view").isEnabled(), true);
    await page.click('[data-view="settings"]');
    await page.fill("#local_output", output); await page.fill("#environment", original.environment);
    await page.click('[data-view="overview"]'); await page.fill("#label", "qa_screen");
    const recordings = [];
    for (const resolution of ["original", "1080p"]) {
      await page.selectOption("#fps", "30"); await page.selectOption("#screen_resolution", resolution);
      await page.selectOption("#screen_encoder", "auto"); await page.selectOption("#screen_quality", "balanced");
      await page.uncheck("#screen_audio"); await page.check("#screen_cursor");
      await page.click("#start-screen");
      await page.waitForFunction(() => state.screen.status === "recording", { timeout: 20000 });
      await page.click("#minimize-window");
      await page.waitForTimeout(resolution === "original" ? 20000 : 3000);
      const live = await page.evaluate(() => state.screen);
      assert.equal(live.status, "recording", `still recording ${resolution} in background beyond startup timeout`);
      assert(live.frames >= 30);
      assert.equal(live.engine, "wcap"); assert(live.preview.startsWith("data:image/jpeg;base64,"));
      assert.equal(await page.locator("#screen_encoder").isDisabled(), true);
      assert.equal(await page.locator("#screen_audio").isDisabled(), true);
      await page.screenshot({ path: path.join(output, `native-exe-recording-${resolution}.png`), fullPage: true });
      await page.click("#stop-screen"); await page.waitForFunction(() => state.screen.status === "completed", { timeout: 20000 });
      const screen = await page.evaluate(() => state.screen);
      assert(fs.existsSync(screen.path)); assert(fs.statSync(screen.path).size > 1000);
      assert(!fs.existsSync(screen.path.replace(/\.mp4$/, ".json")), "recording produces only MP4");
      assert.equal(screen.error, "");
      assert.equal(screen.engine, "wcap");
      assert.equal(screen.size_bytes, fs.statSync(screen.path).size);
      assert(Math.abs(screen.video_seconds - screen.elapsed) < 1, "video follows wall-clock time");
      assert.equal(await page.locator("#open-last-recording").isDisabled(), false);
      if (resolution === "1080p") { assert(screen.dimensions[0] <= 1920); assert(screen.dimensions[1] <= 1080); }
      recordings.push({ path: screen.path, frames: screen.frames, elapsed: screen.elapsed, videoSeconds: screen.video_seconds,
        hardware: screen.hardware, dimensions: screen.dimensions, resolution });
    }
    for (const view of ["scripts", "files", "commands", "settings"]) {
      await page.click(`[data-view="${view}"]`);
      await page.screenshot({ path: path.join(output, `native-exe-${view}.png`), fullPage: true });
    }
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({ result: "PASS", bridge: "real packaged WebView2 app", recordings, consoleErrors: errors }));
  } finally {
    if (original) {
      await page.evaluate(async (settings) => { await pywebview.api.stop_screen(); await pywebview.api.save_settings(settings); populate(settings); }, original);
    }
    if (fixture) fixture.kill();
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
