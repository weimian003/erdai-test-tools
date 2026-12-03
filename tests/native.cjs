const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

(async () => {
  let browser;
  const deadline = Date.now() + 30000;
  while (!browser && Date.now() < deadline) {
    try { browser = await chromium.connectOverCDP("http://127.0.0.1:9335", { timeout: 1500 }); }
    catch { await new Promise((resolve) => setTimeout(resolve, 500)); }
  }
  assert(browser, "Native WebView2 debugger became available");
  const page = browser.contexts().flatMap((context) => context.pages()).find((page) => !page.url().startsWith("devtools:"));
  assert(page, "Native WebView2 page found");
  const errors = []; page.on("pageerror", (error) => errors.push(error.message));
  const output = path.resolve(__dirname, "../qa-output");
  fs.mkdirSync(output, { recursive: true });
  let original;
  try {
    await page.waitForFunction(() => typeof state !== "undefined" && state.ready, { timeout: 30000 });
    assert.equal(await page.textContent(".version"), "V1.0.1");
    assert.equal(await page.title(), "二代测试工具");
    assert.equal(await page.textContent(".brand strong"), "二代测试工具");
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
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
