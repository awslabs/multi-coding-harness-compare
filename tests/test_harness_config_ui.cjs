// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// UI tests: per-slot configuration choice selectors.
// Verifies: (a) selectors render with correct options, (b) each slot's
// configuration_choice is included in the submitted participants, (c)
// /api/harness-configuration populates the descriptor text.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

// Stub artifact-readiness.js (required by app.js indirectly via some paths)
try { require("../arena/static/artifact-readiness.js"); } catch(_) {}

const app = fs.readFileSync(require.resolve("../arena/static/app.js"), "utf8");

// ── Minimal DOM stub ──────────────────────────────────────────────────────────
const nodes = new Map();
function makeNode(id) {
  return {
    id,
    value: "",
    innerHTML: "",
    disabled: false,
    textContent: "",
    checked: false,
    parentElement: null,
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    appendChild(child) { child.parentElement = this; },
    closest() { return null; }
  };
}
const document = {
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, makeNode(id));
    return nodes.get(id);
  },
  querySelector(sel) {
    // Return a checked radio for test-coverage
    if (sel && sel.includes("test-coverage")) return { value: "focused" };
    return null;
  },
  querySelectorAll() { return []; }
};

// Minimal fetch/api stubs
const fetchLog = [];
function api(path, body) {
  fetchLog.push({ path, body });
  if (path === "/harness-configuration") {
    return Promise.resolve({
      claude: { mode: "harness configuration directory", sources: [{ type: "defaults" }, { type: "s3_prefix" }] },
      codex: { mode: "harness configuration directory", sources: [{ type: "defaults" }] },
      kiro: { mode: "empty private HOME", sources: [] }
    });
  }
  return Promise.resolve({ id: "cmp-1", runs: [] });
}

const context = vm.createContext({
  console,
  document,
  artifactReadiness: globalThis.artifactReadiness || { state: "ready" },
  localStorage: { getItem() { return null; }, setItem() {} },
  location: { hash: "", pathname: "/", search: "" },
  history: { replaceState() {} },
  WebSocket: class { constructor() {} },
  URLSearchParams: class { get() { return null; } },
  clearInterval() {},
  setInterval() {},
});

// Inject the api() stub before evaluating app.js
vm.runInContext("function api(p,b){return " +
  "p==='/harness-configuration'?Promise.resolve({" +
    "claude:{mode:'harness configuration directory',sources:[{type:'defaults'},{type:'s3_prefix'}]}," +
    "codex:{mode:'harness configuration directory',sources:[{type:'defaults'}]}," +
    "kiro:{mode:'empty private HOME',sources:[]}}):" +
  "Promise.resolve({id:'cmp-1',runs:[]});}", context);

// Run enough of app.js to define the functions (up to the event-binding section)
const stopMarker = 'connectWorkspace(initialToken || undefined);';
const stopIdx = app.indexOf(stopMarker);
const snippet = stopIdx > -1 ? app.slice(0, stopIdx) : app;
try {
  vm.runInContext(snippet, context);
} catch (e) {
  // Some DOM-binding errors are expected (e.g. missing elements)
  if (!String(e).includes("Cannot read prop") && !String(e).includes("null")) {
    console.error("app.js snippet error:", e.message);
  }
}

// ── Tests ─────────────────────────────────────────────────────────────────────

let passed = 0, failed = 0;
function test(name, fn) {
  try { fn(); console.log("  PASS", name); passed++; }
  catch(e) { console.error("  FAIL", name, "-", e.message); failed++; }
}

// The default draft has three slots: s1 Claude Code, s2 Codex, s3 Kiro.
const slotKeys = ["s1", "s2", "s3"];

// (a) The slot composer renders one configuration selector per slot
test("renderModels injects a config-choice selector for each slot", () => {
  vm.runInContext("renderModels();", context);
  const html = document.getElementById("harness-toggles").innerHTML || "";
  for (const key of slotKeys) {
    assert.ok(html.includes(`id="slot-config-${key}"`),
      `the slot composer must contain the slot-config-${key} select`);
  }
});

// (b) Each config-choice select must have the three required options
test("config-choice selectors have default/overrides/none options", () => {
  vm.runInContext("renderModels();", context);
  const html = document.getElementById("harness-toggles").innerHTML || "";
  for (const opt of ["default", "overrides", "none"]) {
    assert.ok(html.includes(`value="${opt}"`),
      `config-choice select must include option value="${opt}"`);
  }
});

// (c) Each slot's configuration choice is included in the submitted participants
test("submission payload includes each slot's configuration_choice", () => {
  vm.runInContext(`
    function api(path, body) {
      if(path === '/comparisons') { __lastBody = body; }
      return Promise.resolve({id:'cmp-1', runs:[]});
    }
    select = async () => {};
    system = {participant_selection:{supported:true,worker_ready:true},
      test_coverage:{supported:true,worker_ready:true}, artifact_readiness:{enabled:false}};
    harnessConfigPlan = {
      claude: { mode: 'harness configuration directory', sources: [{type:'defaults'},{type:'s3_prefix'}] },
      codex: { mode: 'harness configuration directory', sources: [{type:'defaults'},{type:'s3_prefix'}] },
      kiro: { mode: 'empty private HOME', sources: [] }
    };
    __lastBody = null;
    renderHarnessSelection();
  `, context);
  // The user chooses "none" for the Codex slot; the other slots keep their default.
  const codex = document.getElementById("slot-config-s2");
  codex.value = "none";
  codex.onchange();
  document.getElementById("prompt").value = "Build a CLI";
  document.getElementById("task-form").onsubmit({ preventDefault() {} });
  const lastBody = vm.runInContext("__lastBody", context);
  assert.ok(lastBody && lastBody.participants,
    "submission payload must include participants");
  const choices = Object.fromEntries(lastBody.participants.map(p => [p.harness, p.configuration_choice]));
  assert.equal(choices.claude, "default",
    "claude configuration_choice must be 'default'");
  assert.equal(choices.codex, "none",
    "codex must carry the configuration chosen in its slot");
  assert.equal(choices.kiro, "default",
    "kiro must appear with its configuration_choice");
  assert.equal("configuration_choices" in lastBody, false,
    "the harness-keyed map is not sent with participants");
});

// (d) loadHarnessConfig function is defined
test("loadHarnessConfig is defined", () => {
  const defined = vm.runInContext("typeof loadHarnessConfig", context);
  assert.equal(defined, "function", "loadHarnessConfig must be defined in app.js");
});

// (e) renderConfigChoices is defined
test("renderConfigChoices is defined", () => {
  const defined = vm.runInContext("typeof renderConfigChoices", context);
  assert.equal(defined, "function", "renderConfigChoices must be defined in app.js");
});

// (f) renderConfigChoices preselects effective_default_choice from the plan
test("renderConfigChoices preselects effective_default_choice", () => {
  // Inject a plan that returns effective_default_choice = 'overrides' for claude
  vm.runInContext(`
    harnessConfigPlan = {
      claude: { mode: 'harness configuration directory', sources: [{type:'defaults'}],
                effective_default_choice: 'overrides', reads_workstation_folder: false },
      codex:  { mode: 'harness configuration directory', sources: [{type:'defaults'}],
                effective_default_choice: 'default', reads_workstation_folder: true },
      kiro:   { mode: 'empty private HOME', sources: [],
                effective_default_choice: 'none', reads_workstation_folder: false },
    };
    renderConfigChoices();
  `, context);
  const claudeSel = document.getElementById("slot-config-s1");
  assert.equal(claudeSel.value, "overrides",
    "the Claude Code slot must be preselected to 'overrides' from effective_default_choice");
  const codexSel = document.getElementById("slot-config-s2");
  assert.equal(codexSel.value, "default",
    "the Codex slot must be preselected to 'default' from effective_default_choice");
});

// (g) renderConfigChoices descriptor includes reads_workstation_folder
test("renderConfigChoices descriptor mentions workstation folder status", () => {
  vm.runInContext(`
    harnessConfigPlan = {
      claude: { mode: 'harness configuration directory', sources: [{type:'defaults'}],
                effective_default_choice: 'overrides', reads_workstation_folder: false },
      codex:  { mode: 'harness configuration directory', sources: [{type:'defaults'}],
                effective_default_choice: 'default', reads_workstation_folder: true },
      kiro:   { mode: 'empty private HOME', sources: [],
                effective_default_choice: 'none', reads_workstation_folder: false },
    };
    renderConfigChoices();
  `, context);
  const claudeDesc = document.getElementById("slot-config-desc-s1");
  assert.ok(claudeDesc.textContent.includes("not read"),
    "claude descriptor must say workstation folder is NOT read (overrides)");
  const codexDesc = document.getElementById("slot-config-desc-s2");
  assert.ok(codexDesc.textContent.includes("read") && !codexDesc.textContent.includes("not read"),
    "codex descriptor must say workstation folder is read (default)");
});

// ── Summary ────────────────────────────────────────────────────────────────────
console.log(`\n${passed} passed, ${failed} failed`);
if (failed) process.exit(1);
