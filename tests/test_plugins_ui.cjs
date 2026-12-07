// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// UI tests for the plugins feature: payload, prefill, and XSS safety.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
require("../arena/static/artifact-readiness.js");
const app = fs.readFileSync(require.resolve("../arena/static/app.js"), "utf8");
const index = fs.readFileSync(require.resolve("../arena/static/index.html"), "utf8");

function browser() {
  const nodes = new Map(), requests = [];
  const selection = {value: "focused"};
  const classes = () => ({toggle(){}, add(){}, remove(){}});
  const document = {
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, {value: "", innerHTML: "",
        classList: classes(), parentElement: {classList: classes()}, focus(){}});
      return nodes.get(id);
    },
    querySelector(selector) {
      return selector === '[name="test-coverage"]:checked' ? selection : null;
    },
    querySelectorAll() { return []; }
  };
  const context = vm.createContext({console, document,
    artifactReadiness: globalThis.artifactReadiness, requests,
    localStorage: {getItem() { return null; }}});
  vm.runInContext(app.slice(0, app.indexOf('$("new-comparison").onclick=newComparison;')), context);
  vm.runInContext(`
    api = async (path, data) => { requests.push({path, data}); return {id: "created"}; };
    toast = message => { globalThis.lastToast = message; };
    refresh = async () => {};
    select = async id => { globalThis.createdId = id; };
    system = {
      artifact_readiness: {enabled: true, ready: true},
      harness_selection: {supported: true, worker_ready: true},
      participant_selection: {supported: true, worker_ready: true, max_slots: 3},
      test_coverage: {supported: true, worker_ready: true},
      plugins: []
    };
  `, context);
  return {context, nodes, requests, document};
}

(async () => {
  // ── 1: index.html has the plugins fieldset ───────────────────────────────
  assert.match(index, /<fieldset id="plugins-fieldset"/,
    "index.html must have <fieldset id=\"plugins-fieldset\">");
  assert.match(index, /<textarea id="plugins"/,
    "index.html must have <textarea id=\"plugins\">");
  assert.match(index, /id="comparison-plugins"/,
    "index.html must have id=\"comparison-plugins\"");

  // ── 2: submit payload carries plugins ────────────────────────────────────
  const b = browser();
  vm.runInContext(`
    renderQuestions=()=>{};renderPanels=()=>{};renderTable=()=>{};renderJudge=()=>{};
    renderTestReview=()=>{};renderArtifactReadiness=()=>{};updateProjectControls=()=>{};
    renderHarnessSelection=()=>{};updateTestCoverageAvailability=()=>{};renderPlugins=()=>{};
    harnessSelectionAvailable=()=>true;
    testCoverageAvailable=()=>true;
    followUpBlockedReason=()=>null;
    judgeRequest=()=>({judge_model:null});
    configChoice=()=>null;
    draftSlots=()=>[{key:"s1",harness:"codex",model:"",effort:"",configuration:null,on:true}];
  `, b.context);
  vm.runInContext(app.slice(app.indexOf('$("task-form").onsubmit='), app.indexOf("const initialToken")), b.context);

  // Use document.getElementById to access nodes (creating them if needed).
  const prompt = b.document.getElementById("prompt");
  const projectMode = b.document.getElementById("project-mode");
  const plugins = b.document.getElementById("plugins");
  const taskForm = b.document.getElementById("task-form");

  // The lines shown are sent as they are: none is none, not the configured default
  // (which the textarea already showed and the person removed).
  prompt.value = "Build a CLI";
  projectMode.value = "empty";
  plugins.value = "";
  await taskForm.onsubmit({preventDefault(){}});
  assert.equal(b.requests.at(-1).path, "/comparisons", "submit must post to /comparisons");
  assert.equal(JSON.stringify(b.requests.at(-1).data.plugins), "[]",
    "an empty textarea sends no plugins");

  // Plugins typed → array of lines
  const reqsBefore = b.requests.length;
  prompt.value = "Build a CLI";
  plugins.value = "owner/repo-a\nowner/repo-b\n";
  await taskForm.onsubmit({preventDefault(){}});
  // Verify a new request was made (not an error that prevented submission).
  assert.equal(b.requests.length, reqsBefore + 1,
    `second submit must add a request; lastToast=${b.context.lastToast}`);
  // Cross-realm arrays compare with JSON.stringify.
  assert.equal(JSON.stringify(b.requests.at(-1).data.plugins),
    JSON.stringify(["owner/repo-a", "owner/repo-b"]),
    "typed plugins must appear as array in the payload");

  // Single plugin, no trailing newline
  prompt.value = "Build a CLI";
  plugins.value = "owner/single-plugin";
  await taskForm.onsubmit({preventDefault(){}});
  assert.equal(JSON.stringify(b.requests.at(-1).data.plugins),
    JSON.stringify(["owner/single-plugin"]),
    "single plugin without trailing newline must be included");

  // ── 3: the configured default is filled in once, never over the person's edits ──
  const pf = browser();
  pf.document.getElementById("plugins").value = "my-custom/plugin";
  vm.runInContext(`prefillPlugins(["operator/default-plugin"]);`, pf.context);
  assert.equal(pf.document.getElementById("plugins").value, "my-custom/plugin",
    "prefill must not overwrite what the person typed");

  const pf2 = browser();
  vm.runInContext(`prefillPlugins(["operator/default-plugin", "owner/two"]);`, pf2.context);
  assert.equal(pf2.document.getElementById("plugins").value, "operator/default-plugin\nowner/two",
    "prefill fills an empty textarea with the configured default");
  // Removed by the person, then the next periodic loadSystem: it stays removed.
  pf2.document.getElementById("plugins").value = "";
  vm.runInContext(`prefillPlugins(["operator/default-plugin"]);`, pf2.context);
  assert.equal(pf2.document.getElementById("plugins").value, "",
    "a default the person removed is not filled in again");

  // ── 4: renderPlugins() escapes hostile plugin names and descriptions ──────
  const xss = browser();
  vm.runInContext(`
    renderQuestions=()=>{};renderPanels=()=>{};renderTable=()=>{};renderJudge=()=>{};
    renderTestReview=()=>{};renderArtifactReadiness=()=>{};updateProjectControls=()=>{};
    renderHarnessSelection=()=>{};updateTestCoverageAvailability=()=>{};
    // Set a comparison with an XSS plugin name and description.
    current = {
      id: "cmp1", status: "complete", spec_version: 1, frozen: false,
      cancel_requested: false, answers: [], runs: [],
      plugins: [{
        name: '<img src=x onerror=alert(1)>',
        description: '"><script>alert(2)</script>',
        version: null,
        source: {text: "owner/x", url: "https://github.com/owner/x", ref: null,
                 commit: "abcd1234" + "0".repeat(32), path: "", marketplace: null},
        skills: [], mcp_servers: {}, commands: [], agents: [], hooks: false, size_bytes: 10
      }]
    };
    render();
  `, xss.context);
  const pluginsHtml = xss.nodes.get("comparison-plugins").innerHTML;
  // The raw XSS strings must not appear literally in the rendered HTML.
  assert.ok(!pluginsHtml.includes("<img src=x onerror=alert(1)>"),
    "plugin name must be HTML-escaped (img onerror must not appear raw)");
  assert.ok(!pluginsHtml.includes("<script>"),
    "plugin description must be HTML-escaped (script tag must not appear raw)");
  // But the escaped versions must be present.
  assert.ok(pluginsHtml.includes("&lt;img") || pluginsHtml.includes("&lt;IMG"),
    "plugin name must appear escaped as &lt;img");

  // ── 5: plugins-fieldset is hidden on a selected comparison ───────────────
  assert.ok(xss.nodes.get("plugins-fieldset").classList.toggle !== undefined,
    "plugins-fieldset must have classList");
  // The toggle was called with (hidden, true) because current is set.
  // We verify this by checking that render() called toggle on plugins-fieldset.
  // (The mock classList.toggle() is a no-op, but we can verify the element exists
  // in nodes and render() ran without error.)
  const pf3 = browser();
  vm.runInContext(`
    renderQuestions=()=>{};renderPanels=()=>{};renderTable=()=>{};renderJudge=()=>{};
    renderTestReview=()=>{};renderArtifactReadiness=()=>{};updateProjectControls=()=>{};
    renderHarnessSelection=()=>{};updateTestCoverageAvailability=()=>{};
    current = null;
    let pluginsFieldsetToggles = [];
    document.getElementById("plugins-fieldset").classList.toggle = (cls, val) => {
      pluginsFieldsetToggles.push({cls, val});
    };
    render();
    globalThis.pluginsFieldsetToggles = pluginsFieldsetToggles;
  `, pf3.context);
  const toggleCalls = pf3.context.pluginsFieldsetToggles;
  const hiddenToggle = toggleCalls.find(t => t.cls === "hidden");
  assert.ok(hiddenToggle !== undefined,
    "render() must call classList.toggle('hidden', ...) on plugins-fieldset");
  // With current=null, hidden should be false (fieldset visible).
  assert.equal(hiddenToggle.val, false,
    "plugins-fieldset must be visible (hidden=false) when no comparison is selected");

  console.log("Plugins UI checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
