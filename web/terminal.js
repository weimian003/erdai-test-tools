"use strict";
const terminalState = { term: null, fit: null, id: null, status: "idle", cursor: 0, pending: "", sending: false, reading: false, opening: false, expanded: false, size: "", timer: null };
function renderTerminalControls() {
  const online = state.ready && state.connection.status === "connected";
  const live = terminalState.status === "open";
  $("open-terminal").disabled = !online || terminalState.opening || live;
  $("terminal-environment").disabled = live || terminalState.opening;
  $("close-terminal").disabled = !live || state.actions.has("close-terminal");
  ["terminal-interrupt", "terminal-paste"].forEach((id) => { $(id).disabled = !live; });
  ["terminal-copy", "terminal-clear", "terminal-font", "terminal-expand"].forEach((id) => { $(id).disabled = !terminalState.term; });
  const labels = { idle: online ? "就绪" : "后台未连接", opening: "正在打开", open: "已连接", closed: "已关闭", exited: "会话已结束", failed: "连接中断" };
  $("terminal-status").textContent = labels[terminalState.status] || "就绪";
  $("terminal-status").classList.toggle("online", live);
  $("terminal-endpoint").textContent = live ? `${state.connection.username}@${state.connection.host}` : "SSH";
  if (terminalState.term) terminalState.term.options.disableStdin = !live;
}
function fitTerminal() {
  if (!terminalState.term || !$("terminal-host").getClientRects().length) return;
  const host = $("terminal-host");
  if (host.clientWidth < 80 || host.clientHeight < 40) return;
  const proposed = terminalState.fit.proposeDimensions();
  // Layout can be transiently unmeasurable while entering or leaving expanded mode.
  if (!proposed || !Number.isFinite(proposed.cols) || !Number.isFinite(proposed.rows) || proposed.cols < 10 || proposed.rows < 3) return;
  terminalState.term.resize(Math.max(2, Math.min(500, proposed.cols)), Math.max(2, Math.min(200, proposed.rows)));
  const { cols, rows } = terminalState.term;
  $("terminal-size").textContent = `${cols} × ${rows}`;
  const size = `${cols}:${rows}`;
  if (terminalState.status === "open" && terminalState.size !== size) {
    terminalState.size = size;
    const id = terminalState.id;
    api("resize_terminal", id, cols, rows).catch((error) => { if (terminalState.id === id && terminalState.status === "open") toast(error.message, true); });
  }
}
async function copyTerminal() {
  const text = terminalState.term?.getSelection();
  if (!text) { toast("请先选择要复制的终端内容"); return; }
  await navigator.clipboard.writeText(text);
  terminalState.term.focus();
}
async function pasteTerminal() {
  if (terminalState.status !== "open") return;
  const text = await navigator.clipboard.readText();
  if (!text) return;
  if (new TextEncoder().encode(text).length > 65536) throw new Error("单次粘贴不能超过 64 KiB");
  if (/[\r\n]/.test(text) && !await confirm("粘贴多行命令", "多行内容可能立即在远端执行，请核对。", text, "粘贴")) return;
  if (terminalState.status === "open") { terminalState.term.paste(text); terminalState.term.focus(); }
}
function ensureTerminal() {
  if (terminalState.term) return;
  if (!window.Terminal || !window.FitAddon) throw new Error("终端组件缺失，请重新打开完整版本");
  const term = new Terminal({ fontFamily: 'Consolas, "Microsoft YaHei", monospace', fontSize: 14, lineHeight: 1.2, cursorBlink: true,
    scrollback: 5000, allowProposedApi: false, disableStdin: true,
    theme: { background: "#191d21", foreground: "#e3e9e5", cursor: "#65d9ac", selectionBackground: "#405b67", black: "#252b30", red: "#ef797d", green: "#70d6a0", yellow: "#edce81", blue: "#83b5f0", magenta: "#d6a6e5", cyan: "#80d5dd", white: "#e3e9e5" } });
  const fit = new FitAddon.FitAddon(); term.loadAddon(fit);
  terminalState.term = term; terminalState.fit = fit;
  $("terminal-empty").hidden = true; $("terminal-host").hidden = false;
  term.open($("terminal-host"));
  term.onData(queueTerminalInput);
  term.attachCustomKeyEventHandler((event) => {
    if (event.type !== "keydown") return true;
    if (event.key === "Escape" && terminalState.expanded && !document.querySelector("dialog[open]")) {
      event.preventDefault(); $("terminal-expand").click(); return false;
    }
    if (!event.ctrlKey) return true;
    if (event.code === "KeyC" && (event.shiftKey || term.hasSelection())) {
      event.preventDefault(); action("terminal-copy", copyTerminal)(); return false;
    }
    if (event.code === "KeyV") { event.preventDefault(); action("terminal-paste", pasteTerminal)(); return false; }
    return true;
  });
  // Never grant remote OSC clipboard access or turn remote text into HTML.
  term.parser.registerOscHandler(52, () => true);
  new ResizeObserver(() => requestAnimationFrame(fitTerminal)).observe($("terminal-host"));
  fitTerminal();
}
function queueTerminalInput(text) {
  if (terminalState.status !== "open") return;
  if (new TextEncoder().encode(terminalState.pending + text).length > 65536) { toast("终端输入过快，请等待远端响应", true); return; }
  terminalState.pending += text;
  sendTerminalInput();
}
async function sendTerminalInput() {
  if (terminalState.sending) return;
  terminalState.sending = true;
  const id = terminalState.id;
  try {
    while (terminalState.pending && terminalState.id === id && terminalState.status === "open") {
      let length = Math.min(8192, terminalState.pending.length);
      if (length < terminalState.pending.length && /[\uD800-\uDBFF]/.test(terminalState.pending[length - 1])) length--;
      const text = terminalState.pending.slice(0, length);
      terminalState.pending = terminalState.pending.slice(length);
      await api("write_terminal", id, text);
    }
  } catch (error) { if (terminalState.id === id) { terminalState.pending = ""; toast(error.message, true); } }
  finally { terminalState.sending = false; if (terminalState.pending) sendTerminalInput(); }
}
async function applyTerminalOutput(result) {
  if (result.id !== terminalState.id) return;
  if (result.reset) { terminalState.term.reset(); terminalState.term.writeln("\x1b[33m[终端输出超过缓冲上限，显示最近内容]\x1b[0m"); }
  if (result.text) await new Promise((resolve) => terminalState.term.write(result.text, resolve));
  if (result.id !== terminalState.id) return;
  terminalState.cursor = result.cursor;
  const ended = !result.more && terminalState.status === "open" && result.status !== "open";
  terminalState.status = result.more ? "open" : result.status;
  if (ended) {
    terminalState.pending = "";
    terminalState.term.writeln(`\r\n\x1b[90m[${result.error || (result.status === "closed" ? "终端已关闭" : `会话已结束${result.exit_code != null ? `，退出码 ${result.exit_code}` : ""}`)}]\x1b[0m`);
  }
  renderTerminalControls();
}
async function readTerminal() {
  if (!terminalState.id || terminalState.reading || terminalState.status !== "open") return;
  terminalState.reading = true;
  const id = terminalState.id;
  try { await applyTerminalOutput(await api("read_terminal", id, terminalState.cursor)); }
  catch (error) {
    if (id === terminalState.id) { terminalState.status = "failed"; terminalState.pending = ""; renderTerminalControls(); toast(error.message, true); }
  } finally { terminalState.reading = false; }
}
async function openTerminal() {
  if (terminalState.opening || terminalState.status === "open") return;
  terminalState.opening = true; terminalState.status = "opening"; renderTerminalControls();
  try {
    ensureTerminal(); fitTerminal();
    const result = await api("open_terminal", values(), $("terminal-environment").checked, terminalState.term.cols, terminalState.term.rows);
    terminalState.term.reset(); terminalState.id = result.id; terminalState.cursor = 0; terminalState.pending = ""; terminalState.size = "";
    await applyTerminalOutput(result); fitTerminal(); terminalState.term.focus();
  } catch (error) { terminalState.status = "failed"; throw error; }
  finally { terminalState.opening = false; renderTerminalControls(); }
}
function initializeTerminal() {
  bind("open-terminal", openTerminal);
  bind("close-terminal", async () => {
    if (!await confirm("关闭 SSH 终端", "终端内正在执行的程序可能中断。软件发起的其它任务不受影响。", "", "关闭终端")) return;
    await api("close_terminal", terminalState.id); await readTerminal();
  });
  bind("terminal-interrupt", () => { queueTerminalInput("\x03"); terminalState.term.focus(); });
  bind("terminal-copy", copyTerminal); bind("terminal-paste", pasteTerminal);
  bind("terminal-clear", () => { terminalState.term.clear(); terminalState.term.focus(); });
  $("terminal-font").addEventListener("change", () => { terminalState.term.options.fontSize = Number($("terminal-font").value); fitTerminal(); terminalState.term.focus(); });
  bind("terminal-expand", () => {
    terminalState.expanded = !terminalState.expanded;
    $("terminal-panel").classList.toggle("expanded", terminalState.expanded);
    document.body.classList.toggle("terminal-expanded", terminalState.expanded);
    $("terminal-expand").innerHTML = icon(terminalState.expanded ? "minimize" : "maximize");
    $("terminal-expand").title = terminalState.expanded ? "还原终端" : "展开终端";
    $("terminal-expand").setAttribute("aria-label", $("terminal-expand").title);
    icons(); requestAnimationFrame(() => { fitTerminal(); terminalState.term.focus(); });
  });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape" && terminalState.expanded && !document.querySelector("dialog[open]")) $("terminal-expand").click(); });
  terminalState.timer = setInterval(readTerminal, 100);
}
function populateAbout(about) {
  if (!about) return;
  document.querySelectorAll("[data-app-version]").forEach((element) => { element.textContent = "V" + about.version; });
  $("about-name").textContent = about.name;
  $("about-edition").textContent = about.edition;
  $("about-platform").textContent = about.platform;
  $("about-runtime").textContent = `Python ${about.python} · pywebview ${about.webview} · Paramiko ${about.ssh}`;
}
