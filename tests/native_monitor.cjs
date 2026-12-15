const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const net = require("node:net");
const { spawn, execFileSync } = require("node:child_process");
const root = path.resolve(__dirname, "..");
const output = path.join(root, "qa-output");
const version = require("../package.json").version;
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function freePort() {
  const server = net.createServer();
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = server.address().port;
  await new Promise((resolve) => server.close(resolve));
  return port;
}

async function waitExit(child) {
  if (child.exitCode !== null) return;
  await Promise.race([new Promise((resolve) => child.once("exit", resolve)), wait(5000)]);
}

(async () => {
  fs.mkdirSync(output, { recursive: true });
  const profile = path.join(output, `native-monitor-${Date.now()}`);
  fs.mkdirSync(profile);
  const debugPort = await freePort();
  const fixture = spawn("python", ["-B", path.join(__dirname, "monitor_ssh_fixture.py"), "--frequency-source", "scaling_cur_freq"],
    { cwd: root, windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
  let application, browser, page;
  const errors = [];
  try {
    const endpoint = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("SSH fixture start timeout")), 10000);
      let text = "";
      fixture.stdout.on("data", (chunk) => { text += chunk; if (text.includes("\n")) { clearTimeout(timer); resolve(JSON.parse(text.trim())); } });
      fixture.on("error", (error) => { clearTimeout(timer); reject(error); });
    });
    application = spawn(path.join(root, `dist/v${version}/ROS测试工具.exe`), [], { cwd: root, windowsHide: true,
      env: { ...process.env, LOCALAPPDATA: profile, WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS: `--remote-debugging-port=${debugPort}` } });
    const deadline = Date.now() + 45000;
    while (!browser && Date.now() < deadline) {
      try { browser = await chromium.connectOverCDP(`http://127.0.0.1:${debugPort}`, { timeout: 1500 }); }
      catch { await wait(500); }
    }
    assert(browser, "Portable WebView2 started");
    while (!page && Date.now() < deadline) {
      page = browser.contexts().flatMap((context) => context.pages()).find((item) => item.url().includes("index.html"));
      if (!page) await wait(100);
    }
    assert(page, "Main page loaded");
    page.on("pageerror", (error) => errors.push(error.message));
    await page.waitForFunction(() => state.ready);
    assert.equal(await page.textContent(".version"), "V" + version);
    await page.evaluate(({ endpoint, profile }) => populate({ ...values(), host: "127.0.0.1", port: endpoint.port,
      username: "test", auth: "password", remember_password: false, local_results: profile + "/reports",
      monitor_interval: .2, monitor_duration: 0, monitor_sudo_frequency: true }), { endpoint, profile });
    await page.fill("#password", "test-only"); await page.click("#connect-button");
    await page.waitForSelector("#confirm-dialog[open]"); await page.click("#confirm-accept");
    await page.waitForFunction(() => state.connection.status === "connected");
    await page.click('[data-view="monitor"]'); await page.click("#start-monitor");
    await page.waitForFunction(() => state.monitor?.sample_count >= 3);
    assert.match(await page.textContent("#monitor-temperature"), /°C/);
    assert.match(await page.textContent("#monitor-frequency"), /1700.0 MHz/);
    assert.match(await page.textContent("#monitor-frequency-source"), /硬件接口/);
    const count = await page.evaluate(() => state.monitor.sample_count);
    execFileSync("python", ["-B", path.join(__dirname, "window_probe.py"), String(application.pid), "--action", "minimize"], { windowsHide: true });
    await page.waitForFunction((count) => state.monitor.sample_count >= count + 3, count);
    execFileSync("python", ["-B", path.join(__dirname, "window_probe.py"), String(application.pid), "--action", "restore"], { windowsHide: true });
    await page.screenshot({ path: path.join(output, "native-monitor-running.png"), fullPage: true });
    await page.click("#stop-monitor");
    await page.waitForFunction(() => state.monitor.status === "stopped", null, { timeout: 45000 });
    await page.waitForFunction(() => document.getElementById("monitor-report-image").naturalWidth > 0);
    const report = await page.evaluate(() => monitorReport());
    assert.equal(report.status, "completed", report.error);
    assert.deepEqual(fs.readdirSync(report.local_dir).sort(), ["data.zip", "report.png", "summary.md"]);
    assert(fs.readFileSync(path.join(report.local_dir, "summary.md"), "utf8").includes("CPU 核心组频率"));
    assert.equal(report.summary.frequency.average, 1700);
    assert(report.summary.temperature.average > 45);
    const zipped = execFileSync("python", ["-B", "-c",
      "import json,sys,zipfile; z=zipfile.ZipFile(sys.argv[1]); assert z.testzip() is None; s=json.loads(z.read('summary.json')); assert s['metrics']['cpu_frequency_mhz']['average']==1700; print('PASS: report data archive')",
      path.join(report.local_dir, "data.zip")], { encoding: "utf8", windowsHide: true });
    assert(zipped.includes("PASS"));
    await page.screenshot({ path: path.join(output, "native-monitor-report.png"), fullPage: true });
    await page.uncheck("#monitor_sudo_frequency");
    await page.selectOption("#monitor-duration-mode", "timer"); await page.fill("#monitor_duration", "1");
    await page.click("#start-monitor");
    await page.waitForFunction(() => state.monitor.status === "completed", null, { timeout: 45000 });
    assert.equal(await page.evaluate(() => monitorReport().status), "completed");
    assert.match(await page.textContent("#monitor-frequency"), /1800.0 MHz/);
    assert.match(await page.textContent("#monitor-frequency-source"), /驱动请求频率/);
    assert.equal(await page.evaluate(() => state.connection.status), "connected");
    const logs = fs.readdirSync(path.join(profile, "NavTestDesk/logs"))
      .map((name) => fs.readFileSync(path.join(profile, "NavTestDesk/logs", name), "utf8")).join("\n");
    assert(!logs.includes("test-only"));
    assert(!fs.readFileSync(path.join(profile, "NavTestDesk/settings.json"), "utf8").includes("test-only"));
    assert.deepEqual(errors, []);
    console.log("PASS: actual portable EXE, loopback SSH, session-password hardware frequency, disabled-sudo fallback, temperature, minimized monitoring, manual/timed stop, local PNG/summary/verified ZIP and no browser errors");
  } finally {
    if (page && !page.isClosed()) {
      await page.evaluate(async () => {
        for (const job of state.jobs.filter(active)) await pywebview.api.stop_job(job.id);
      }).catch(() => {});
      await page.waitForFunction(() => !state.jobs.some(active), null, { timeout: 45000 }).catch(() => {});
      await page.evaluate(() => pywebview.api.disconnect()).catch(() => {});
    }
    if (browser) await browser.close();
    if (application && application.exitCode === null) {
      try { execFileSync("python", ["-B", path.join(__dirname, "window_probe.py"), String(application.pid), "--action", "close-main"], { windowsHide: true, timeout: 5000 }); } catch {}
      await waitExit(application);
      if (application.exitCode === null) application.kill();
      await waitExit(application);
    }
    fixture.kill(); await waitExit(fixture);
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
