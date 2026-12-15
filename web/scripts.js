"use strict";
const scriptEditor = { id: null, source: "", original: null };
const recordingEditor = { value: "", committed: false };
function selectedScript() { return state.scripts.find((script) => script.id === $("script-choice").value); }
function selectedScriptJob() {
  const script = selectedScript();
  return state.jobs.find((job) => job.kind === "script" && active(job) && (job.script_id === script?.id || (!job.script_id && job.name === script?.name)));
}
function updateScripts(scripts, selected = $("script-choice").value) {
  state.scripts = scripts || [];
  $("script-choice").innerHTML = state.scripts.map((script) => `<option value="${esc(script.id)}">${esc(script.name)}</option>`).join("");
  if (state.scripts.some((script) => script.id === selected)) $("script-choice").value = selected;
  renderScriptSource(); renderReportControls();
}
function renderScriptSource() {
  const script = selectedScript();
  $("script-source").textContent = script ? `${script.modified || !script.builtin ? "自定义" : "内置"} · ${script.source_name || script.name}${script.available === false ? " · 文件已删除或移动" : ""}` : "";
  $("add-test-script").disabled = !state.ready || state.actions.has("save-test-script");
  $("edit-test-script").disabled = !state.ready || !script || !!selectedScriptJob();
}
function editTestScript(add = false) {
  const script = add ? null : selectedScript();
  scriptEditor.id = script?.id || null; scriptEditor.source = ""; scriptEditor.original = script;
  $("test-script-title").textContent = add ? "添加测试脚本" : "编辑测试脚本";
  $("test-script-name").value = script?.name || "";
  $("test-script-file").value = script?.source_name || "";
  $("test-script-command").value = script?.command || "python3 -u {script} --duration {duration} --output-dir {output}";
  $("test-script-environment").checked = script?.environment ?? true;
  $("reset-test-script").hidden = !script || (script.builtin && !script.modified);
  $("reset-test-script").innerHTML = icon(script?.builtin ? "rotate-ccw" : "trash-2") + `<span>${script?.builtin ? "恢复内置" : "删除脚本"}</span>`;
  icons(); $("test-script-dialog").showModal();
}
function initializeScripts() {
  bind("add-test-script", () => editTestScript(true)); bind("edit-test-script", () => editTestScript());
  bind("close-test-script", () => $("test-script-dialog").close());
  bind("choose-test-script", async () => {
    const paths = await choose("script"); if (!paths.length) return;
    const previous = scriptEditor.source || $("test-script-file").value;
    scriptEditor.source = paths[0]; $("test-script-file").value = paths[0];
    const python = /\.py$/i.test(paths[0]);
    const command = $("test-script-command").value;
    if (!scriptEditor.id || command === "python3 -u {script} --duration {duration} --output-dir {output}" || command === "bash {script} --duration {duration} --output-dir {output}") {
      $("test-script-command").value = `${python ? "python3 -u" : "bash"} {script} --duration {duration} --output-dir {output}`;
    } else if (previous && /\.py$/i.test(previous) !== python) toast("脚本类型已更换，请核对执行命令");
    if (!$("test-script-name").value.trim()) $("test-script-name").value = paths[0].split(/[\\/]/).pop().replace(/\.(py|sh|bash)$/i, "");
  });
  $("test-script-form").addEventListener("submit", (event) => {
    event.preventDefault(); action("save-test-script", async () => {
      const definition = { id: scriptEditor.id, name: $("test-script-name").value.trim(), command: $("test-script-command").value.trim(), environment: $("test-script-environment").checked };
      const result = await api("save_test_script", definition, scriptEditor.source);
      updateScripts(result.scripts, result.selected); $("test-script-dialog").close(); toast("测试脚本已保存"); await poll();
    })();
  });
  bind("reset-test-script", async () => {
    const builtin = scriptEditor.original?.builtin;
    if (!await confirm(builtin ? "恢复内置脚本" : "删除测试脚本", builtin ? "移除当前自定义配置，恢复软件附带的脚本。历史测试结果会保留。" : "移除该脚本及其本地副本。历史测试结果会保留。", "", builtin ? "恢复" : "删除")) return;
    const result = await api("remove_test_script", scriptEditor.id); updateScripts(result.scripts, result.selected);
    $("test-script-dialog").close(); await poll();
  });
  bind("edit-recording-command", () => { recordingEditor.value = $("recording_command").value; recordingEditor.committed = false; $("recording-command-dialog").showModal(); });
  bind("close-recording-command", () => $("recording-command-dialog").close());
  $("recording-command-dialog").addEventListener("close", () => { if (!recordingEditor.committed) $("recording_command").value = recordingEditor.value; preview(); });
  bind("restore-recording-command", () => { $("recording_command").value = state.recordingDefault; preview(); });
  $("recording-command-form").addEventListener("submit", (event) => { event.preventDefault(); action("save-recording-command", async () => { await save(); recordingEditor.committed = true; $("recording-command-dialog").close(); preview(); })(); });
}
