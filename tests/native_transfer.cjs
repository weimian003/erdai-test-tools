const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const net = require("node:net");
const { createHash } = require("node:crypto");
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

function hashes(directory) {
  return Object.fromEntries(fs.readdirSync(directory).filter((name) => fs.statSync(path.join(directory, name)).isFile())
    .map((name) => [name, createHash("sha256").update(fs.readFileSync(path.join(directory, name))).digest("hex")]));
}

(async () => {
  fs.mkdirSync(output, { recursive: true });
  const profile = path.join(output, `native-transfer-${Date.now()}`);
  const remote = path.join(profile, "remote");
  const seed = path.join(remote, "runs/test_run");
  const downloads = path.join(profile, "downloads");
  fs.mkdirSync(path.join(seed, "empty"), { recursive: true });
  fs.mkdirSync(downloads);
  for (let index = 0; index < 64; index++) fs.writeFileSync(path.join(seed, `${index}.bin`), Buffer.alloc(65536, index));
  fs.writeFileSync(path.join(seed, "large.bag"), Buffer.alloc(4 * 1024 * 1024, 37));
  const expected = hashes(seed);
  const debugPort = await freePort();
  const fixture = spawn("python", ["-B", path.join(__dirname, "transfer_ssh_fixture.py"), remote],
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
    assert.equal(await page.title(), "ROS测试工具");
    assert.equal(await page.textContent(".brand strong"), "ROS测试工具");
    assert.equal(await page.evaluate(() => getComputedStyle(document.querySelector(".log-output")).backgroundColor), "rgb(36, 41, 47)");
    assert.equal(await page.textContent(".version"), "V" + version);
    await page.evaluate((endpoint) => populate({ ...values(), host: "127.0.0.1", port: endpoint.port,
      username: "test", auth: "password", remember_password: false }), endpoint);
    await page.fill("#password", "test-only"); await page.click("#connect-button");
    await page.waitForSelector("#confirm-dialog[open]"); await page.click("#confirm-accept");
    await page.waitForFunction(() => state.connection.status === "connected");
    await page.evaluate(() => { document.getElementById("remote-path").value = "/runs"; });
    await page.click('[data-view="files"]');
    await page.waitForFunction(() => state.filePath === "/runs");
    const download = await page.evaluate((downloads) => api("download_path", "/runs/test_run", downloads), downloads);
    await page.waitForFunction((id) => state.jobs.find((job) => job.id === id)?.status === "completed", download.id, { timeout: 45000 });
    const downloaded = path.join(downloads, "test_run");
    assert.deepEqual(hashes(downloaded), expected);
    assert(fs.statSync(path.join(downloaded, "empty")).isDirectory());
    const upload = await page.evaluate((source) => api("upload_paths", [source], "/uploads"), downloaded);
    await page.waitForFunction((id) => state.jobs.find((job) => job.id === id)?.status === "completed", upload.id, { timeout: 45000 });
    assert.deepEqual(hashes(path.join(remote, "uploads/test_run")), expected);
    assert(fs.statSync(path.join(remote, "uploads/test_run/empty")).isDirectory());
    const duplicate = await page.evaluate((source) => api("upload_paths", [source], "/uploads"), downloaded);
    await page.waitForFunction((id) => state.jobs.find((job) => job.id === id)?.status === "failed", duplicate.id);
    assert.match(await page.evaluate((id) => state.jobs.find((job) => job.id === id).error, duplicate.id), /已存在/);
    assert.deepEqual(hashes(path.join(remote, "uploads/test_run")), expected);
    const jobs = await page.evaluate(() => state.jobs.filter((job) => job.kind === "transfer"));
    assert(jobs.filter((job) => job.status === "completed").every((job) => job.done === job.total && job.total > 0));
    assert.equal(await page.evaluate(() => state.connection.status), "connected");
    await page.screenshot({ path: path.join(output, "native-transfer-completed.png"), fullPage: true });
    assert.deepEqual(errors, []);
    console.log("PASS: actual portable EXE, loopback SSH, parallel upload/download of large bag plus 64 files, SHA256 equality, empty directories, no overwrite, completed progress and no browser errors");
  } finally {
    if (page && !page.isClosed()) {
      await page.evaluate(async () => { for (const job of state.jobs.filter(active)) await pywebview.api.stop_job(job.id); }).catch(() => {});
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
