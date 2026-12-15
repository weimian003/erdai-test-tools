const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const { pathToFileURL } = require("node:url");

async function mock() {
  window.__calls = [];
  window.__delay = false;
  window.__data = { visible: true, closing: false, connection: { status: "disconnected", host: "", username: "" }, jobs: [], screen: { status: "idle" }, monitor: { status: "idle" }, settings: { label: "a2_nav", sync_screen: true }, scripts: [{ id: "navigation", name: "导航到点精度" }, { id: "cruise_goal", name: "巡航到点精度" }, { id: "cruise_path", name: "巡航路线偏离" }] };
  window.pywebview = { api: {
    poll: async () => ({ ok: true, data: structuredClone(window.__data) }),
    restore: async (view) => { window.__calls.push({ method: "restore", view }); return { ok: true }; },
    execute: async (action, script) => {
      window.__calls.push({ method: "execute", action, script });
      if (window.__delay) await new Promise((resolve) => { window.__release = resolve; });
      if (action === "screen") window.__data.screen = { status: "recording", elapsed: 62 };
      if (action === "stop-screen") window.__data.screen.status = "stopping";
      if (["monitor", "navigation", "script"].includes(action)) {
        const job = { id: action + (script || ""), kind: action === "navigation" ? "recorder" : action, script_id: script, status: "running", elapsed: 62 };
        window.__data.jobs.unshift(job);
        if (action === "monitor") window.__data.monitor = { status: "running", sample_count: 45, latest: { cpu_busy_pct: 30.5, memory_used_pct: 50.2 } };
      }
      if (["stop-monitor", "stop-navigation", "stop-script"].includes(action)) {
        const kind = action === "stop-navigation" ? "recorder" : action.slice(5);
        const job = window.__data.jobs.find((job) => job.kind === kind && (kind !== "script" || job.script_id === script));
        job.status = kind === "monitor" ? "exporting" : "stopping";
      }
      return { ok: true };
    },
  } };
}

(async () => {
  const browser = await chromium.launch({ headless: true, channel: "msedge" });
  const page = await browser.newPage({ viewport: { width: 324, height: 404 }, deviceScaleFactor: 1 });
  const errors = []; page.on("pageerror", (error) => errors.push(error.message));
  const output = path.resolve(__dirname, "../qa-output"); fs.mkdirSync(output, { recursive: true });
  try {
    await page.addInitScript(mock);
    await page.goto(pathToFileURL(path.resolve(__dirname, "../web/widget.html")).href);
    await page.waitForFunction(() => widget.data);
    assert.equal(await page.title(), "ROS测试工具 · 快捷挂件");
    assert.equal(await page.textContent(".widget-brand strong"), "ROS测试工具");
    assert(await page.locator("#navigation").isDisabled());
    assert(await page.locator("#monitor").isDisabled());
    assert(await page.locator("#screen").isEnabled());
    assert(await page.locator("#stop-screen").isDisabled());
    assert.equal(await page.locator("#script-choice option").count(), 3);
    const layout = await page.evaluate(() => ({ width: document.documentElement.scrollWidth, height: document.documentElement.scrollHeight, icon: document.querySelector("header img").naturalWidth }));
    assert(layout.width <= 324 && layout.height <= 404, JSON.stringify(layout));
    assert(layout.icon > 0);
    await page.screenshot({ path: path.join(output, "widget-idle.png") });
    await page.click("#screen");
    assert(await page.locator("#screen").isDisabled());
    assert(await page.locator("#stop-screen").isEnabled());
    await page.evaluate(() => { __data.connection = { status: "connected", username: "langyi", host: "test-only" }; });
    await page.evaluate(() => refresh());
    assert(await page.locator("#navigation").isDisabled(), "sync navigation cannot start while screen is busy");
    await page.click("#monitor");
    assert.equal(await page.textContent("#cpu"), "30.5%"); assert.equal(await page.textContent("#memory"), "50.2%");
    await page.selectOption("#script-choice", "cruise_path"); await page.click("#script");
    assert(await page.locator("#stop-script").isEnabled());
    await page.selectOption("#script-choice", "navigation"); assert(await page.locator("#stop-script").isDisabled());
    await page.selectOption("#script-choice", "cruise_path"); assert(await page.locator("#script").isDisabled());
    await page.screenshot({ path: path.join(output, "widget-running.png") });
    await page.click("#stop-monitor");
    assert(await page.locator("#monitor").isDisabled()); assert(await page.locator("#stop-monitor").isDisabled());
    assert.match(await page.textContent("#monitor-state"), /生成报告中/);
    await page.evaluate(() => { __data.jobs.find((job) => job.kind === "monitor").status = "stopped"; });
    await page.evaluate(() => refresh()); assert(await page.locator("#monitor").isEnabled());
    assert.match(await page.textContent("#monitor-state"), /已停止/);
    await page.evaluate(() => { __delay = true; });
    await page.click("#monitor");
    await page.waitForFunction(() => typeof __release === "function");
    assert(await page.locator("#monitor").isDisabled()); assert(await page.locator("#screen").isDisabled());
    await page.locator("#monitor").dispatchEvent("click");
    assert.equal(await page.evaluate(() => __calls.filter((call) => call.action === "monitor").length), 2, "double click is suppressed");
    await page.evaluate(() => { __delay = false; __release(); });
    await page.waitForFunction(() => !widget.busy);
    await page.evaluate(() => { __data.settings.label = "a_very_long_test_label_".repeat(5); __data.connection.host = "a_very_long_host_name_".repeat(5); });
    await page.evaluate(() => refresh());
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth && document.documentElement.scrollHeight <= innerHeight));
    for (const [id, view] of [["files", "files"], ["commands", "commands"], ["settings", "settings"], ["restore", "overview"]]) {
      await page.click("#" + id); assert.deepEqual(await page.evaluate(() => __calls.at(-1)), { method: "restore", view });
    }
    await page.click("#results"); assert.equal(await page.evaluate(() => __calls.at(-1).action), "results");
    await page.evaluate(() => { __data.closing = true; }); await page.evaluate(() => refresh());
    assert(await page.locator("#screen").isDisabled()); assert(await page.locator("#monitor").isDisabled());
    assert.deepEqual(errors, []);
    console.log("PASS: widget layout, offline recording, live CPU/RAM, selected script stops, cleanup guards, repeated clicks and main-page shortcuts");
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exitCode = 1; });
