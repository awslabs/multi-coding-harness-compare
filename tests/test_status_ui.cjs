// Tests for the status box and live test-progress UI:
//   testProgressLabel helper,
//   test_progress events in the activity feed,
//   live progress line for a testing run,
//   Status box rendering (GET snapshot),
//   Summarize button (POST).
"use strict";
const assert = require("node:assert/strict");
const fs     = require("node:fs");
const vm     = require("node:vm");

require("../arena/static/artifact-readiness.js");
const app = fs.readFileSync(require.resolve("../arena/static/app.js"), "utf8");

// ── minimal DOM stub ───────────────────────────────────────────────────────────
const nodes = new Map();
function makeNode(id) {
  const classes = new Set();
  return {
    id, value: "", innerHTML: "", disabled: false, textContent: "",
    placeholder: "", checked: false,
    parentElement: {classList:{toggle(){},add(){},remove(){},has(){return false;}}},
    classList: {
      toggle(cls, force) {
        const add = force === undefined ? !classes.has(cls) : !!force;
        if(add) classes.add(cls); else classes.delete(cls);
      },
      add(cls){ classes.add(cls); },
      remove(cls){ classes.delete(cls); },
      has(cls){ return classes.has(cls); }
    },
    appendChild(child){ child.parentElement = this; }
  };
}
const document = {
  getElementById(id) {
    if(!nodes.has(id)) nodes.set(id, makeNode(id));
    return nodes.get(id);
  },
  querySelector()    { return null; },
  querySelectorAll() { return [];   }
};

const context = vm.createContext({console, document,
  artifactReadiness: globalThis.artifactReadiness,
  localStorage: {getItem(){ return null; }}});

// Run everything before click-handler registrations.
vm.runInContext(app.slice(0, app.indexOf('$("new-comparison").onclick=newComparison;')), context);

// Pre-create nodes that render functions touch.
["judge-controls","new-judge-slot","comparison-judge-slot","panels","comparison-table",
 "test-review","status-content","status-title","status-summarize","status-explanation",
 "status-dialog"].forEach(id => document.getElementById(id));

vm.runInContext(`
  system = {
    judge_model: null, evaluation_planner: null, planning_requires_claude: false,
    harnesses: {claude:{model:"sonnet"}, codex:{model:"sol"}, kiro:{model:"kiro"}},
    test_coverage: {supported: true, worker_ready: true},
    artifact_readiness: {enabled: false}
  };
  modelCatalogue = {harnesses: {
    claude: {configured_default:"sonnet", models:[], source:""},
    codex:  {configured_default:"sol",    models:[], source:""},
    kiro:   {configured_default:"kiro",   models:[], source:""}
  }};
  judgeCatalogue = {checked_at: 100, models: [], warnings: [], profile:"default", region:"us-east-1"};
  renderQuestions=()=>{}; renderJudge=()=>{}; renderArtifactReadiness=()=>{}; updateProjectControls=()=>{};
`, context);

// ── helpers ────────────────────────────────────────────────────────────────────
function makeRun(overrides) {
  return Object.assign({
    id: "r1", harness: "claude", status: "testing", spec_version: 1,
    slot: 0,
    model: "sonnet", requested_model: "sonnet", requested_effort: null,
    follow_ups_delivered: [], model_mismatch: null,
    evaluation: null, evidence: null, usage: null, duration: null,
    artifacts: null, error: null, project_output: null,
    test_stop_reason: null, test_lock: [], attempts: [],
    test_stages: []
  }, overrides);
}

function makeComparison(runOverrides) {
  const run = makeRun(runOverrides || {});
  return {
    id: "aabbccdd11223344aabbccdd11223344",
    status: "testing",
    spec_version: 1, frozen: true, cancel_requested: false,
    prompt: "Build a CLI tool",
    answers: [], follow_ups: [], artifact_storage: null, artifact_readiness: null,
    limits: {},
    runs: [
      run,
      Object.assign(makeRun({id:"r2",harness:"codex",model:"sol",requested_model:"sol",slot:1}), runOverrides || {}),
      Object.assign(makeRun({id:"r3",harness:"kiro",model:"kiro",requested_model:"kiro",slot:2}), runOverrides || {})
    ],
    test_review: {
      id:"rev1", status:"approved", revision:1, spec_version:1,
      proposal:{summary:"Suite",test_cases:[],questions:[],assumptions:[],limitations:[]},
      answers:{}, history:[], feedback:[],
      error:null, generation_status:null, plan_sha256:null, approved_at:1700000000,
      test_coverage:"focused", mode:null, supplied_plan_sha256:null, failure:null
    }
  };
}

// ── 1. testProgressLabel: turn step ───────────────────────────────────────────
{
  const label = vm.runInContext(`testProgressLabel({step:"turn", round:1, spec_version:1, kind:"write"})`, context);
  assert.match(label, /round 1/);
  assert.match(label, /write turn/);
}
console.log("1. testProgressLabel: turn step shows round and kind — passed");

// ── 2. testProgressLabel: check step ─────────────────────────────────────────
{
  const label = vm.runInContext(
    `testProgressLabel({step:"check", round:2, spec_version:1, index:3, total:8, check_id:"test_cli", status:"passed", seconds:1.5})`,
    context
  );
  assert.match(label, /round 2/);
  assert.match(label, /check 3\/8/);
  assert.match(label, /test_cli/);
  assert.match(label, /passed/);
}
console.log("2. testProgressLabel: check step shows round, index/total, check_id, status — passed");

// ── 3. testProgressLabel: verified step ──────────────────────────────────────
{
  const label = vm.runInContext(
    `testProgressLabel({step:"verified", round:1, spec_version:1, passed:5, failed:2, errors:1})`,
    context
  );
  assert.match(label, /5 passed/);
  assert.match(label, /2 failed/);
  assert.match(label, /1 errors/);
}
console.log("3. testProgressLabel: verified step shows pass/fail/error counts — passed");

// ── 4. testProgressLabel: stopped step ───────────────────────────────────────
{
  const label = vm.runInContext(
    `testProgressLabel({step:"stopped", round:2, spec_version:1, code:"all_passed", message:"All tests passed."})`,
    context
  );
  assert.match(label, /stopped/);
  assert.match(label, /all passed/);
}
console.log("4. testProgressLabel: stopped step shows stop code — passed");

// ── 5. testProgressLabel: escapes harness-supplied strings ───────────────────
{
  const label = vm.runInContext(
    `testProgressLabel({step:"check", round:1, spec_version:1, index:1, total:1, check_id:"<evil>", status:"<b>passed</b>", seconds:0})`,
    context
  );
  assert.doesNotMatch(label, /<evil>/);
  assert.doesNotMatch(label, /<b>passed<\/b>/);
  assert.match(label, /&lt;evil&gt;/);
}
console.log("5. testProgressLabel: escapes check_id and status — passed");

// ── 6. activity(): test_progress events appear as labelled rows ───────────────
{
  const run = makeRun({id: "r-tp"});
  const cmp = makeComparison({id:"r-tp"});
  cmp.runs[0] = run;
  // Add test_progress events to logs alongside a text event.
  vm.runInContext(`
    current = ${JSON.stringify(cmp)};
    logs = [
      {seq:1, run_id:"r-tp", at:1700000010, type:"text",         data:{text:"Coding…"}},
      {seq:2, run_id:"r-tp", at:1700000020, type:"test_progress", data:{step:"turn", round:1, spec_version:1, kind:"repair"}},
      {seq:3, run_id:"r-tp", at:1700000030, type:"test_progress", data:{step:"check", round:1, spec_version:1, index:2, total:5, check_id:"check_foo", status:"failed", seconds:0.8}},
      {seq:4, run_id:"other",at:1700000040, type:"test_progress", data:{step:"turn", round:1, spec_version:1, kind:"write"}}
    ];
  `, context);
  const html = vm.runInContext(`activity(${JSON.stringify(run)})`, context);
  // test_progress events for this run should appear
  assert.match(html, /test-progress-label/);
  assert.match(html, /repair turn/);
  assert.match(html, /check_foo/);
  // Event for a different run must not appear
  assert.doesNotMatch(html, /round 1 write turn/);
  // Regular text event should also appear
  assert.match(html, /Coding/);
}
console.log("6. activity(): test_progress events appear as labelled rows — passed");

// ── 7. activity(): test_progress events do not appear for the wrong run ───────
{
  const run = makeRun({id: "r-mine"});
  vm.runInContext(`
    current = ${JSON.stringify(makeComparison())};
    logs = [
      {seq:1, run_id:"r-other", at:1700000010, type:"test_progress", data:{step:"turn", round:1, spec_version:1, kind:"fix"}}
    ];
  `, context);
  const html = vm.runInContext(`activity(${JSON.stringify(run)})`, context);
  assert.doesNotMatch(html, /test-progress-label/);
}
console.log("7. activity(): test_progress events filtered to the correct run — passed");

// ── 8. liveTestProgress: returns empty string when no test_stages ─────────────
{
  const run = makeRun({test_stages: []});
  const html = vm.runInContext(`liveTestProgress(${JSON.stringify(run)})`, context);
  assert.strictEqual(html, "");
}
console.log("8. liveTestProgress: empty string when no test_stages — passed");

// ── 9. liveTestProgress: returns empty string when current is null ────────────
{
  const run = makeRun({test_stages: [{spec_version:1, current: null}]});
  const html = vm.runInContext(`liveTestProgress(${JSON.stringify(run)})`, context);
  assert.strictEqual(html, "");
}
console.log("9. liveTestProgress: empty string when test_stages[-1].current is null — passed");

// ── 10. liveTestProgress: shows progress line for a testing run ───────────────
{
  const run = makeRun({
    status: "testing",
    test_stages: [{
      spec_version: 1,
      current: {step:"verify", round:2, spec_version:1, total:8, at: Date.now()/1000 - 5}
    }]
  });
  const html = vm.runInContext(`liveTestProgress(${JSON.stringify(run)})`, context);
  assert.match(html, /test-progress-line/);
  assert.match(html, /Testing/);
  assert.match(html, /round 2/);
  assert.match(html, /verifying 8 checks/);
  // Shows seconds-ago (should be around 5)
  assert.match(html, /\ds ago/);
}
console.log("10. liveTestProgress: progress line with Testing label and round info — passed");

// ── 10b. liveTestProgress: a run that left the test stage shows no stale step ─────
{
  const run = makeRun({
    status: "failed",
    test_stages: [{spec_version: 1, current: {step:"turn", kind:"fix", round:1, at: Date.now()/1000}}]
  });
  assert.strictEqual(vm.runInContext(`liveTestProgress(${JSON.stringify(run)})`, context), "");
}
console.log("10b. liveTestProgress: nothing for a run that is no longer testing — passed");

// ── 11. renderPanels: live progress line rendered for testing run ─────────────
{
  const run = makeRun({
    id:"r-live", status:"testing", slot:0,
    test_stages: [{
      spec_version: 1,
      current: {step:"turn", round:1, spec_version:1, kind:"write", at: Date.now()/1000 - 3}
    }]
  });
  const cmp = makeComparison();
  cmp.runs[0] = run;
  vm.runInContext(`current = ${JSON.stringify(cmp)}; logs = []; renderPanels();`, context);
  const html = nodes.get("panels").innerHTML;
  assert.match(html, /test-progress-line/);
  assert.match(html, /write turn/);
}
console.log("11. renderPanels: live progress line rendered for testing run — passed");

// ── 12. renderPanels: no progress line when test_stages is empty ──────────────
{
  const run = makeRun({id:"r-noprog", status:"testing", slot:0, test_stages:[]});
  const cmp = makeComparison();
  cmp.runs[0] = run;
  vm.runInContext(`current = ${JSON.stringify(cmp)}; logs = []; renderPanels();`, context);
  const html = nodes.get("panels").innerHTML;
  assert.doesNotMatch(html, /test-progress-line/);
}
console.log("12. renderPanels: no progress line when test_stages is empty — passed");

// ── 13. renderPanels: Status button rendered for each run ─────────────────────
{
  const cmp = makeComparison();
  vm.runInContext(`current = ${JSON.stringify(cmp)}; logs = []; renderPanels();`, context);
  const html = nodes.get("panels").innerHTML;
  // Three runs → three Status buttons (one per slot)
  const statusButtons = (html.match(/data-status="/g) || []).length;
  assert.strictEqual(statusButtons, 3);
  assert.match(html, /data-status="r1"/);
  assert.match(html, /data-status="r2"/);
  assert.match(html, /data-status="r3"/);
}
console.log("13. renderPanels: Status button rendered for each run — passed");

// ── 14. renderStatusBox: headline and no-turn snapshot ───────────────────────
{
  const snap = {
    run_id: "r1", comparison_id: "cmp1", slot: 0,
    harness: "claude", model: "sonnet", status: "testing",
    note: null, error: null,
    headline: "Testing, round 1 (write turn): Claude Code is writing tests.",
    turn: null,
    stage: null,
    recent: [],
    last_activity_at: null
  };
  vm.runInContext(`renderStatusBox(${JSON.stringify(snap)}, "r1");`, context);
  const html = nodes.get("status-content").innerHTML;
  assert.match(html, /status-headline/);
  assert.match(html, /Testing, round 1/);
  assert.match(html, /Claude Code is writing tests/);
  // No turn or stage sections
  assert.doesNotMatch(html, /Turn:/);
  assert.doesNotMatch(html, /Stage:/);
}
console.log("14. renderStatusBox: headline rendered, no turn/stage when null — passed");

// ── 15. renderStatusBox: turn and stage lines ─────────────────────────────────
{
  const snap = {
    run_id: "r1", comparison_id: "cmp1", slot: 0,
    harness: "claude", model: "sonnet", status: "testing",
    note: null, error: null,
    headline: "Testing, round 2 (repair turn).",
    turn: {phase:"test", started_at:1700000000, elapsed_seconds:250, active_seconds_so_far:230},
    stage: {
      spec_version:1, status:"running", round:2, kind:"repair", step:"check",
      checks:{total:8, done:3, passed:2, failed:1, errors:0},
      current_check:"check_b",
      started_at:1700000000, elapsed_seconds:250, used_seconds:230
    },
    recent: [
      {at:1700000010, kind:"tool", text:"Ran pytest -q"},
      {at:1700000020, kind:"text", text:"2 tests passed"}
    ],
    last_activity_at: 1700000020
  };
  vm.runInContext(`renderStatusBox(${JSON.stringify(snap)}, "r1");`, context);
  const html = nodes.get("status-content").innerHTML;
  // Turn line
  assert.match(html, /Turn:/);
  assert.match(html, /test/);
  assert.match(html, /4m 10s/);  // 250s elapsed
  // Stage line
  assert.match(html, /Stage:/);
  assert.match(html, /round 2/);
  assert.match(html, /repair/);
  assert.match(html, /3\/8 checks/);
  // Recent activity rows
  assert.match(html, /status-recent/);
  assert.match(html, /Ran pytest -q/);
  assert.match(html, /2 tests passed/);
  // Last activity
  assert.match(html, /Last activity/);
  assert.match(html, /s ago/);
  // Summarize button
  assert.match(html, /status-summarize/);
}
console.log("15. renderStatusBox: turn, stage, recent activity, last-activity-ago, Summarize button — passed");

// ── 16. renderStatusBox: escapes headline XSS attempt ────────────────────────
{
  const snap = {
    run_id:"r1", comparison_id:"cmp1", slot:0, harness:"claude", model:"sonnet",
    status:"testing", note:null, error:null,
    headline:"<script>alert(1)</script>",
    turn:null, stage:null, recent:[], last_activity_at:null
  };
  vm.runInContext(`renderStatusBox(${JSON.stringify(snap)}, "r1");`, context);
  const html = nodes.get("status-content").innerHTML;
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /&lt;script&gt;/);
}
console.log("16. renderStatusBox: escapes headline XSS — passed");

// ── 17. renderStatusBox: escapes recent activity text ────────────────────────
{
  const snap = {
    run_id:"r1", comparison_id:"cmp1", slot:0, harness:"claude", model:"sonnet",
    status:"testing", note:null, error:null,
    headline:"Idle.",
    turn:null, stage:null,
    recent: [{at:1700000010, kind:"text", text:'<img src=x onerror="alert(1)">'}],
    last_activity_at: 1700000010
  };
  vm.runInContext(`renderStatusBox(${JSON.stringify(snap)}, "r1");`, context);
  const html = nodes.get("status-content").innerHTML;
  assert.doesNotMatch(html, /<img/);
  assert.match(html, /&lt;img/);
}
console.log("17. renderStatusBox: escapes recent activity text — passed");

// ── 18. Summarize button: POSTs to /runs/{id}/status and shows explanation ────
(async () => {
  // Set up api mock in vm context.
  vm.runInContext(`
    var _statusApiCalls = [];
    var _origApi = api;
    api = async function(path, data) {
      _statusApiCalls.push({path, data});
      if(data !== undefined) return {explanation: "Claude Code is in a repair turn."};
      return {explanation_error: "not called"};
    };
  `, context);

  const snap = {
    run_id:"r-summ", comparison_id:"cmp1", slot:0, harness:"claude", model:"sonnet",
    status:"testing", note:null, error:null,
    headline:"Testing.",
    turn:null, stage:null, recent:[], last_activity_at:null
  };
  vm.runInContext(`renderStatusBox(${JSON.stringify(snap)}, "r-summ");`, context);

  // Trigger click on the Summarize button.
  const btn = nodes.get("status-summarize");
  assert.ok(typeof btn.onclick === "function", "Summarize button has onclick handler");
  await btn.onclick();

  // Verify api was called with POST (data !== undefined)
  const calls = vm.runInContext("_statusApiCalls", context);
  assert.strictEqual(calls.length, 1, "api called once");
  assert.strictEqual(calls[0].path, "/runs/r-summ/status");
  // POST sends an empty body object (not undefined)
  assert.ok(calls[0].data !== undefined && typeof calls[0].data === "object");

  // Explanation text should be shown
  const expl = nodes.get("status-explanation");
  assert.strictEqual(expl.textContent, "Claude Code is in a repair turn.");

  // Restore api
  vm.runInContext("api = _origApi;", context);

  console.log("18. Summarize button: POSTs to /runs/{id}/status and shows explanation — passed");

// ── 19. Summarize button: shows explanation_error when present ────────────────
  vm.runInContext(`
    _statusApiCalls = [];
    api = async function(path, data) {
      _statusApiCalls.push({path, data});
      if(data !== undefined) return {explanation_error: "Judge unavailable."};
      return {};
    };
  `, context);

  vm.runInContext(`renderStatusBox(${JSON.stringify(snap)}, "r-summ");`, context);
  await nodes.get("status-summarize").onclick();

  const expl2 = nodes.get("status-explanation");
  assert.strictEqual(expl2.textContent, "Judge unavailable.");

  vm.runInContext("api = _origApi;", context);
  console.log("19. Summarize button: shows explanation_error when explanation absent — passed");

// ── 19b. renderStatusBox: a finished stage reads as time spent, never "round null" ──
  vm.runInContext(`renderStatusBox(${JSON.stringify({run_id:"r1", headline:"Finished: evaluated failed",
    turn:null, recent:[], last_activity_at:null,
    stage:{spec_version:2, status:"complete", round:null, kind:null, step:null, checks:null,
           elapsed_seconds:null, used_seconds:900}})}, "r1");`, context);
  const finished = nodes.get("status-content").innerHTML;
  assert.match(finished, /Test stage \(spec v2\): complete · time spent/);
  assert.doesNotMatch(finished, /null/);
  console.log("19b. renderStatusBox: finished stage shows time spent, no null — passed");

// ── 20. index.html contains status-dialog ────────────────────────────────────
  const index = fs.readFileSync(require.resolve("../arena/static/index.html"), "utf8");
  assert.match(index, /id="status-dialog"/);
  assert.match(index, /id="status-title"/);
  assert.match(index, /id="status-content"/);
  console.log("20. index.html: status-dialog, status-title, status-content present — passed");

  console.log("\nAll status UI tests passed.");
})().catch(err => { console.error(err); process.exitCode = 1; });
