const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { spawn, execFileSync } = require("node:child_process");
const { once } = require("node:events");
const pid = process.argv[2];
assert(pid && /^\d+$/.test(pid), "An explicit QA-owned process ID is required");
const root = path.resolve(__dirname, "..");
const output = path.join(root, "qa-output");

(async () => {
  let browser, fixture, page;
  const deadline = Date.now() + 30000;
  while (!browser && Date.now() < deadline) {
    try { browser = await chromium.connectOverCDP("http://127.0.0.1:9338", { timeout: 1500 }); }
    catch { await new Promise((resolve) => setTimeout(resolve, 500)); }
  }
  assert(browser, "Native WebView2 debugger became available");
  const errors = [];
  async function startFixture(port) {
    fixture = spawn("python", ["-B", path.join(__dirname, "monitor_ssh_fixture.py"), ...(port ? ["--port", String(port)] : [])], { cwd: root, windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("Loopback fixture startup timed out")), 10000); let text = "";
      fixture.stdout.on("data", (chunk) => { text += chunk; if (text.includes("\n")) { clearTimeout(timer); resolve(JSON.parse(text.trim())); } });
      fixture.on("error", (error) => { clearTimeout(timer); reject(error); });
    });
  }
  async function stopFixture() {
    if (!fixture) return;
    const process = fixture; fixture = null;
    const exit = once(process, "exit"); process.kill(); await exit;
  }
  try {
    let pages, widget;
    const pageDeadline = Date.now() + 15000;
    while (Date.now() < pageDeadline) {
      pages = browser.contexts().flatMap((context) => context.pages());
      page = pages.find((item) => item.url().includes("index.html"));
      widget = pages.find((item) => item.url().includes("widget.html"));
      if (page && widget) break;
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    assert(page && widget, `Both windows loaded: ${pages.map((item) => item.url()).join(", ")}`);
    page.on("pageerror", (error) => errors.push(error.message));
    await page.waitForFunction(() => state.ready);
    await widget.evaluate(() => pywebview.api.restore("scripts"));
    assert.equal(await page.textContent(".version"), "V1.2.5");
    await page.waitForTimeout(1200);
    assert.equal(await page.evaluate(() => state.logs.filter((event) => event.source === "error").length), 0, "Deleted reports do not cause startup errors");
    await page.selectOption("#report-run", "qa-deleted");
    assert(await page.locator("#open-report-image").isDisabled()); assert.match(await page.textContent("#report-empty-text"), /已删除或移动/);
    await page.selectOption("#report-run", "qa-surviving");
    await page.waitForFunction(() => document.getElementById("report-image-path").textContent.includes("second.png"));
    const kept = await page.evaluate(() => selectedReport());
    assert.deepEqual(kept.image_indexes, [1]);
    assert.equal(await page.locator("#report-page option").count(), 1);
    fs.unlinkSync(path.join(kept.local_dir, "second.png"));
    await page.waitForFunction(() => document.getElementById("report-empty-text").textContent.includes("已删除或移动"), null, { timeout: 10000 });
    assert.equal(await page.evaluate(() => state.logs.filter((event) => event.source === "error").length), 0);
    await page.screenshot({ path: path.join(output, "native-deleted-reports.png"), fullPage: true });
    const first = await startFixture();
    await page.evaluate((endpoint) => populate({ ...values(), host: "127.0.0.1", port: endpoint.port, username: "test", auth: "password", auto_update_host_key: true }), first);
    await page.fill("#password", "test-only"); await page.click("#connect-button");
    await page.waitForSelector("#confirm-dialog[open]"); assert((await page.textContent("#confirm-detail")).includes(first.fingerprint));
    await page.click("#confirm-accept"); await page.waitForFunction(() => state.connection.status === "connected");
    const bootstrap = await page.evaluate(async () => (await pywebview.api.bootstrap()).data);
    const known = path.join(bootstrap.config_dir, "known_hosts"); const before = fs.readFileSync(known);
    await page.click("#connect-button"); await page.waitForFunction(() => state.connection.status === "disconnected");
    await stopFixture(); const second = await startFixture(first.port);
    assert.notEqual(first.fingerprint, second.fingerprint);
    await page.fill("#password", "wrong"); await page.click("#connect-button");
    await page.waitForFunction(() => state.connection.status === "disconnected" && !state.connecting);
    assert.deepEqual(fs.readFileSync(known), before, "Failed authentication never persists the replacement key");
    await page.fill("#password", "test-only"); await page.click("#connect-button");
    await page.waitForFunction((fingerprint) => state.connection.status === "connected" && state.connection.fingerprint === fingerprint, second.fingerprint, { timeout: 20000 });
    assert.equal(await page.locator("#confirm-dialog[open]").count(), 0, "Known changed host is updated without a manual prompt");
    assert.notDeepEqual(fs.readFileSync(known), before);
    await page.waitForFunction(() => state.logs.some((event) => event.text.includes("已自动更新 SSH 主机指纹")));
    const update = await page.evaluate(() => state.logs.find((event) => event.text.includes("已自动更新 SSH 主机指纹")).text);
    assert(update.includes(first.fingerprint) && update.includes(second.fingerprint));
    await page.click('[data-view="settings"]'); assert(await page.locator("#auto_update_host_key").isChecked());
    await page.screenshot({ path: path.join(output, "native-auto-host-key-update.png"), fullPage: true });
    await page.click("#connect-button"); await page.waitForFunction(() => state.connection.status === "disconnected");
    await page.fill("#password", "test-only"); await page.click("#connect-button"); await page.waitForFunction(() => state.connection.status === "connected");
    assert.equal(await page.evaluate(() => state.logs.filter((event) => event.text.includes("已自动更新 SSH 主机指纹")).length), 1, "Saved key is reused without another update");
    await page.click("#connect-button"); await page.waitForFunction(() => state.connection.status === "disconnected");
    assert.deepEqual(errors, []);
    console.log("PASS: packaged EXE has quiet deleted-report startup, correct retained-image mapping, live deletion refresh, first-host confirmation, authenticated automatic key rotation, failed-auth rollback and persisted reconnection");
  } finally {
    if (page && !page.isClosed()) await page.evaluate(() => pywebview.api.disconnect()).catch(() => {});
    await stopFixture();
    if (browser) await browser.close();
    execFileSync("python", ["-B", path.join(__dirname, "window_probe.py"), pid, "--action", "close-main"], { windowsHide: true });
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
