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
async function waitExit(process, timeout = 5000) {
  if (process.exitCode !== null) return;
  await Promise.race([new Promise((resolve) => process.once("exit", resolve)), wait(timeout)]);
}
async function shellText(page) {
  return page.evaluate(() => {
    const buffer = terminalState.term.buffer.active;
    return Array.from({ length: buffer.length }, (_, index) => buffer.getLine(index).translateToString()).join("\n");
  });
}

function seedReportChecks(profile, port) {
  const directory = path.join(profile, "NavTestDesk");
  const live = path.join(profile, "visible-report");
  fs.mkdirSync(directory, { recursive: true }); fs.mkdirSync(live, { recursive: true });
  fs.copyFileSync(path.join(output, "sample-report/details_001.png"), path.join(live, "report.png"));
  fs.writeFileSync(path.join(directory, "reports.json"), JSON.stringify([
    { id: "native-live-report", name: "Live fixture report", kind: "monitor", local_only: true, status: "completed", time: "2026-12-08T09:00:00+08:00", local_dir: live, images: ["report.png"] },
    { id: "native-deleted-report", name: "Deleted fixture report", kind: "monitor", local_only: true, status: "completed", time: "2026-12-08T09:01:00+08:00", local_dir: path.join(profile, "deleted-report"), images: ["missing.png"] },
    { id: "native-recover-report", name: "Saved cruise fixture", script_id: "cruise_goal", status: "failed", time: "2026-12-14T10:48:31+08:00",
      local_dir: path.join(profile, "recovered-results"), local_root: path.join(profile, "recovered-results"), remote_dir: "/reports/cruise",
      host: "127.0.0.1", port, username: "test", images: [], error: "远端未返回退出状态，不能确认数据已保存", execution_status: null },
  ]));
  return path.join(live, "report.png");
}

async function deletedReportChecks(page, image) {
  await page.click('[data-view="scripts"]');
  assert.equal(await page.locator('#report-run option[value="native-deleted-report"]').count(), 0);
  assert.equal(await page.locator('#report-run option[value="native-live-report"]').count(), 1);
  await page.click('[data-view="monitor"]');
  assert.equal(await page.locator('#monitor-report-run option[value="native-deleted-report"]').count(), 0);
  assert.equal(await page.locator('#monitor-report-run option[value="native-live-report"]').count(), 1);
  fs.unlinkSync(image);
  await page.waitForFunction(() => !document.querySelector('#report-run option[value="native-live-report"]') && !document.querySelector('#monitor-report-run option[value="native-live-report"]'), null, { timeout: 12000 });
  assert.equal(await page.evaluate(() => state.logs.some((event) => event.source === "error")), false);
  await page.screenshot({ path: path.join(output, "native-hidden-deleted-reports.png"), fullPage: true });
  await page.click('[data-view="overview"]');
}

async function remoteDeletionChecks(page) {
  await page.evaluate(() => { document.getElementById("remote-path").value = "/data/navdesk_delete_fixture"; });
  await page.click('[data-view="files"]');
  await page.waitForFunction(() => state.files.length === 3);
  await page.locator("#file-table tr").filter({ hasText: "result.txt" }).locator('input[type="radio"]').check();
  await page.click("#delete-selected"); await page.waitForSelector("#confirm-dialog[open]");
  assert.match(await page.textContent("#confirm-detail"), /\/data\/navdesk_delete_fixture\/result.txt/);
  await page.click('#confirm-dialog button[value="cancel"]');
  assert.equal(await page.evaluate(() => state.files.length), 3);
  await page.click("#delete-selected"); await page.waitForSelector("#confirm-dialog[open]");
  await page.screenshot({ path: path.join(output, "native-delete-confirm.png"), fullPage: true });
  await page.click("#confirm-accept");
  await page.waitForFunction(() => state.files.length === 2 && !state.files.some((file) => file.name === "result.txt"));
  assert.equal(await page.evaluate(() => state.files.some((file) => file.name === "keep.txt")), true);
  assert(await page.evaluate(() => state.jobs.some((job) => job.operation === "delete" && job.status === "completed" && job.progress_unit === "items")));
  await page.click("#remote-up"); await page.waitForFunction(() => state.filePath === "/data");
  await page.click('[data-file-delete="0"]'); await page.waitForSelector("#confirm-dialog[open]");
  assert.match(await page.textContent("#confirm-message"), /目录及其全部内容/);
  await page.click("#confirm-accept"); await page.waitForFunction(() => state.files.length === 0);
  assert.match(await page.textContent("#file-table"), /空目录/);
  assert.equal(await page.evaluate(async () => (await pywebview.api.prepare_remote_delete("/")).ok), false);
  await page.click('[data-view="overview"]');
}

async function cruiseRecoveryChecks(page) {
  await page.click('[data-view="scripts"]');
  await page.selectOption("#report-run", "native-recover-report");
  assert.equal(await page.locator("#retry-report").isEnabled(), true);
  await page.click("#retry-report");
  await page.waitForFunction(() => state.reports.some((report) => report.id === "native-recover-report" && report.status === "partial" && report.images.length === 1));
  await page.waitForSelector("#report-image:not([hidden])");
  const report = await page.evaluate(() => state.reports.find((report) => report.id === "native-recover-report"));
  assert(fs.existsSync(path.join(report.local_dir, report.images[0])));
  assert.match(report.error, /退出状态未确认/);
  await page.screenshot({ path: path.join(output, "native-cruise-recovered.png"), fullPage: true });
  await page.click('[data-view="overview"]');
}

async function customWorkflowChecks(page, profile) {
  assert.equal(await page.locator("#deploy-scripts, #deploy-scripts-files").count(), 0);
  await page.uncheck("#sync_screen"); await page.selectOption("#recording_mode", "custom");
  await page.click("#edit-recording-command");
  await page.fill("#recording_command", "echo custom-recording-fixture --label {label} --domain {domain}");
  await page.click('#recording-command-form button[type="submit"]');
  await page.waitForFunction(() => !document.getElementById("recording-command-dialog").open);
  await page.click("#start-recording");
  await page.waitForFunction(() => state.jobs.some((job) => job.kind === "recorder" && job.status === "completed"));
  assert(await page.evaluate(() => state.logs.some((event) => event.source === "导航数据录制" && event.view === "overview" && event.text.includes("fixture command completed"))));
  assert(!await page.evaluate(() => state.logs.some((event) => event.text.includes("正在上传本次导航录制核验脚本"))), "Custom unchecked recorder does not require SFTP or default helper");

  const source = path.join(profile, "custom plot.py");
  fs.writeFileSync(source, "# portable script import fixture\n", "utf8");
  const imported = await page.evaluate(async (source) => {
    const result = await api("save_test_script", { name: "Portable custom plot", command: "python3 -u {script} --output-dir {output}", environment: false }, source);
    updateScripts(result.scripts, result.selected); return result;
  }, source);
  assert.equal(imported.scripts.length, 4);
  assert.equal(imported.scripts.at(-1).available, true);
  const ownedRoot = path.join(profile, "NavTestDesk/test_scripts");
  const copies = fs.readdirSync(ownedRoot).flatMap((folder) => fs.readdirSync(path.join(ownedRoot, folder)).map((file) => path.join(ownedRoot, folder, file)));
  assert.equal(copies.length, 1);
  assert.equal(fs.readFileSync(copies[0], "utf8"), fs.readFileSync(source, "utf8"));
  fs.unlinkSync(source);
  assert.equal((await page.evaluate(() => api("list_test_scripts"))).at(-1).available, true, "Imported copy survives original deletion");
  await page.click('[data-view="scripts"]');
  assert.equal(await page.locator("#run-script").isEnabled(), true);
  await page.click("#edit-test-script");
  await page.fill("#test-script-name", "Portable edited plot");
  await page.fill("#test-script-command", "python3 -u {script} --output-dir {output} --duration {duration}");
  await page.click('#test-script-form button[type="submit"]');
  await page.waitForFunction(() => !document.getElementById("test-script-dialog").open);
  await page.waitForFunction(() => state.logs.some((event) => event.text.includes("Portable edited plot")));
  const persisted = JSON.parse(fs.readFileSync(path.join(profile, "NavTestDesk/test_scripts.json"), "utf8"));
  assert.equal(persisted[0].name, "Portable edited plot");
  assert(persisted[0].command.includes("{duration}"));
  await page.screenshot({ path: path.join(output, "native-custom-scripts.png"), fullPage: true });
  assert.match(await page.textContent("#log-output"), /Portable custom plot/);
  assert(!await page.textContent("#log-output").then((text) => text.includes("fixture command completed")), "Script page excludes recorder output");
  await page.click("#edit-test-script"); await page.click("#reset-test-script");
  await page.waitForSelector("#confirm-dialog[open]"); await page.click("#confirm-accept");
  await page.waitForFunction(() => state.scripts.length === 3 && !document.getElementById("test-script-dialog").open);
  assert(!fs.existsSync(copies[0]), "Deleting a custom script removes only its owned copy");
  await page.click('[data-view="overview"]');
  assert.match(await page.textContent("#log-output"), /fixture command completed/);
  assert.match(await page.textContent("#log-output"), /Portable edited plot/);
}

(async () => {
  fs.mkdirSync(output, { recursive: true });
  const fixture = spawn("python", ["-B", path.join(__dirname, "terminal_ssh_fixture.py")], { cwd: root, windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
  let application, browser, original, page;
  try {
    const endpoint = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("SSH fixture start timeout")), 10000);
      let text = "";
      fixture.stdout.on("data", (chunk) => { text += chunk; if (text.includes("\n")) { clearTimeout(timer); resolve(JSON.parse(text.trim())); } });
      fixture.once("error", (error) => { clearTimeout(timer); reject(error); });
    });
    const port = await freePort();
    const profile = path.join(output, "terminal-profile-" + Date.now());
    const reportImage = seedReportChecks(profile, endpoint.port);
    application = spawn(path.join(root, `dist/v${version}/ROS测试工具.exe`), [], {
      cwd: root, windowsHide: true, env: { ...process.env, LOCALAPPDATA: profile, WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS: `--remote-debugging-port=${port}` }, stdio: "ignore",
    });
    const deadline = Date.now() + 45000;
    while (!browser && Date.now() < deadline) {
      try { browser = await chromium.connectOverCDP(`http://127.0.0.1:${port}`, { timeout: 1000 }); }
      catch { await wait(500); }
    }
    assert(browser, "Packaged WebView2 became available");
    while (!page && Date.now() < deadline) {
      page = browser.contexts().flatMap((context) => context.pages()).find((item) => item.url().includes("index.html"));
      if (!page) await wait(200);
    }
    assert(page, "Packaged main page found");
    const errors = []; page.on("pageerror", (error) => errors.push(error.message));
    await page.waitForFunction(() => typeof state !== "undefined" && state.ready, null, { timeout: 30000 });
    assert.equal(await page.textContent(".version"), "V" + version);
    assert.deepEqual(await page.evaluate(() => state.settings.presets.filter((item) => ["topics", "nodes"].includes(item.id)).map((item) => item.command)), ["ros2 topic list", "ros2 node list"]);
    await deletedReportChecks(page, reportImage);
    original = await page.evaluate(() => values());
    await page.evaluate((settings) => populate(settings), { ...original, host: "127.0.0.1", port: endpoint.port, username: "test", auth: "password", remember_password: true, environment: "export ROS_DOMAIN_ID=10" });
    await page.fill("#password", "test-only"); await page.click("#connect-button");
    await page.waitForSelector("#confirm-dialog[open]"); await page.click("#confirm-accept");
    await page.waitForFunction(() => state.connection.status === "connected");
    await page.waitForFunction(() => document.getElementById("password").placeholder === "已保存，留空使用");
    assert.equal(await page.inputValue("#password"), "");
    await page.click("#connect-button"); await page.waitForFunction(() => state.connection.status === "disconnected");
    await page.click("#connect-button"); await page.waitForFunction(() => state.connection.status === "connected");
    assert.equal(await page.inputValue("#password"), "", "Saved password reconnect needs no input");
    await cruiseRecoveryChecks(page);
    await customWorkflowChecks(page, profile);
    await remoteDeletionChecks(page);
    await page.click('[data-view="commands"]'); await page.click("#open-terminal");
    await page.waitForFunction(() => terminalState.status === "open");
    await page.waitForFunction(() => document.querySelector(".xterm-rows").textContent.includes("中文终端"));
    await page.keyboard.type("echo terminal-native-ok"); await page.keyboard.press("Enter");
    await page.waitForFunction(() => document.querySelector(".xterm-rows").textContent.includes("terminal-native-ok"));
    await page.keyboard.type("echo $ROS_DOMAIN_ID"); await page.keyboard.press("Enter");
    await wait(400); assert.match(await shellText(page), /\n10\s*\n/);
    await page.keyboard.type("echo tab"); await page.keyboard.press("Tab"); await page.keyboard.press("Enter");
    await wait(400); assert.match(await shellText(page), /tab-completion/);
    await page.keyboard.type("sleep 60"); await page.keyboard.press("Enter"); await page.click("#terminal-interrupt");
    await page.waitForFunction(() => document.querySelector(".xterm-rows").textContent.includes("^C"));
    await page.click('[data-run-preset="disk"]');
    await page.waitForFunction(() => state.jobs.some((job) => job.kind === "command" && job.status === "completed"));
    assert(!await page.textContent("#log-output").then((text) => text.includes("Portable custom plot")), "Command page excludes script management logs");
    assert.equal(await page.evaluate(() => state.logs.filter((event) => event.source === "terminal").every((event) => event.view === "commands")), true);
    assert.equal(await page.evaluate(() => terminalState.status), "open", "A separate command channel does not close terminal");
    await page.selectOption("#terminal-font", "16");
    await page.click("#terminal-expand"); await wait(500);
    await page.screenshot({ path: path.join(output, "native-terminal-expanded.png") });
    await page.keyboard.press("Escape");
    await page.screenshot({ path: path.join(output, "native-terminal.png"), fullPage: true });
    await page.click('[data-view="settings"]');
    assert.equal(await page.textContent("#about-edition"), "便携版");
    assert.equal(await page.locator("#recording_nodes, #recording_topics").count(), 0);
    await page.screenshot({ path: path.join(output, "native-about.png"), fullPage: true });
    await page.click('[data-view="commands"]'); await page.evaluate(() => terminalState.term.focus());
    await page.keyboard.type("exit"); await page.keyboard.press("Enter");
    await page.waitForFunction(() => terminalState.status === "exited");
    assert.equal(await page.evaluate(() => state.connection.status), "connected");
    await page.click("#open-terminal"); await page.waitForFunction(() => terminalState.status === "open");
    await page.click("#connect-button"); await page.waitForSelector("#confirm-dialog[open]");
    await page.click("#confirm-accept"); await page.waitForFunction(() => state.connection.status === "disconnected" && terminalState.status === "closed");
    await page.uncheck("#remember_password"); await page.click("#save-settings");
    await page.waitForFunction(() => !state.settings.remember_password);
    const logs = fs.readdirSync(path.join(profile, "NavTestDesk/logs")).map((name) => fs.readFileSync(path.join(profile, "NavTestDesk/logs", name), "utf8")).join("\n");
    assert(!logs.includes("test-only")); assert(!logs.includes("terminal-native-ok"));
    const settings = fs.readFileSync(path.join(profile, "NavTestDesk/settings.json"), "utf8");
    assert(!settings.includes("test-only"));
    assert.deepEqual(errors, []);
    console.log("PASS: portable EXE recovers old cruise images through actual loopback SFTP without rerunning tests, hides deleted results, deletes remote files/directories, terminal, ROS domain, version and saved-password reconnect; no browser errors");
  } finally {
    if (page && original) {
      try {
        const settings = await page.evaluate(() => values());
        await page.evaluate(async () => {
          if (terminalState.id && terminalState.status === "open") await api("close_terminal", terminalState.id);
          if (state.connection.status === "connected") await api("disconnect");
        });
        await page.evaluate(async (settings) => { await api("save_settings", { ...settings, remember_password: false }); }, settings);
      } catch {}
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
