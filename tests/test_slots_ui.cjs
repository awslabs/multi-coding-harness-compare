// UI tests for comparison slots: the slot composer on the new-comparison form and the
// per-slot panels, results rows and follow-up switches of a saved comparison.
// Follows the vm-stub pattern of tests/test_harness_selection_ui.cjs.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
require("../arena/static/artifact-readiness.js");
const app = fs.readFileSync(require.resolve("../arena/static/app.js"), "utf8");
const index = fs.readFileSync(require.resolve("../arena/static/index.html"), "utf8");

function browser() {
  const nodes = new Map(), requests = [], focused = [];
  function makeNode(id) {
    const classes = new Set();
    return {id, value: "", innerHTML: "", textContent: "", disabled: false, placeholder: "",
      parentElement: {classList: {toggle(){}, add(){}, remove(){}}},
      classList: {
        toggle(cls, force) { (force === undefined ? !classes.has(cls) : force) ? classes.add(cls) : classes.delete(cls); },
        add(cls) { classes.add(cls); }, remove(cls) { classes.delete(cls); }, has(cls) { return classes.has(cls); }
      },
      appendChild(child) { child.parentElement = this; },
      focus() { focused.push(id); }};
  }
  const document = {
    getElementById(id) { if(!nodes.has(id)) nodes.set(id, makeNode(id)); return nodes.get(id); },
    querySelector() { return {value: "focused"}; },
    querySelectorAll() { return []; }
  };
  const context = vm.createContext({console, document, requests,
    artifactReadiness: globalThis.artifactReadiness, localStorage: {getItem() { return null; }}});
  vm.runInContext(app.slice(0, app.indexOf('$("new-comparison").onclick=newComparison;')), context);
  ["prompt", "project-mode", "validation-plan", "planning-model", "judge-model"].forEach(id => document.getElementById(id));
  vm.runInContext(`
    api=async(path,data)=>{requests.push({path,data});return {id:"created"};};
    toast=message=>{globalThis.lastToast=message;};
    refresh=async()=>{}; select=async()=>{};
    system={artifact_readiness:{enabled:false}, test_coverage:{supported:true,worker_ready:true},
      harness_selection:{supported:true,worker_ready:true},
      participant_selection:{supported:true,worker_ready:true,max_slots:3},
      harnesses:{claude:{model:"sonnet"},codex:{model:"gpt-a"},kiro:{model:null}}};
    modelCatalogue={checked_at:100, harnesses:{
      claude:{configured_default:"sonnet", source:"catalogue", models:[
        {id:"sonnet",name:"Sonnet",efforts:["low","high"]},{id:"opus",name:"Opus",efforts:["low","high","max"]}]},
      codex:{configured_default:"gpt-a", source:"catalogue", models:[
        {id:"gpt-a",name:"GPT A",efforts:["low","medium","high"]},{id:"gpt-b",name:"GPT B",efforts:["low","xhigh"]},
        {id:"<b>gpt-x</b>",name:"<b>gpt-x</b>"}]},
      kiro:{configured_default:null, source:"catalogue", models:[{id:"kiro-auto",name:"Auto"}]}}};
    harnessConfigPlan={claude:{mode:"configured",sources:[{},{}]},codex:{mode:"configured",sources:[{},{}]},
      kiro:{mode:"empty private HOME",sources:[],effective_default_choice:"none"}};
    judgeCatalogue={checked_at:100,models:[],warnings:[]};
    renderModels(); renderHarnessSelection(); renderPanels(); renderTable();
  `, context);
  vm.runInContext(app.slice(app.indexOf('$("task-form").onsubmit='), app.indexOf("const initialToken")), context);
  const run = code => vm.runInContext(code, context);
  return {context, nodes, requests, focused, run,
    html: id => nodes.get(id).innerHTML,
    slots: () => JSON.parse(run("JSON.stringify(draftSlots())")),
    click: id => nodes.get(id).onclick(),
    change: (id, value) => { nodes.get(id).value = value; nodes.get(id).onchange(); },
    submit: () => nodes.get("task-form").onsubmit({preventDefault() {}})};
}
const count = (text, pattern) => (text.match(pattern) || []).length;

(async () => {
  assert.match(index, /<legend>Comparison slots<\/legend>/);
  assert.match(index, /id="add-slot"/);
  assert.match(index, /codex-2\//, "The folder note names the folder of a harness's second slot");

  // ── 1. Three ON slots by default: Claude Code, Codex, Kiro ──
  {
    const ui = browser();
    assert.deepEqual(ui.slots().map(s => [s.key, s.harness, s.on]),
      [["s1","claude",true], ["s2","codex",true], ["s3","kiro",true]]);
    const composer = ui.html("harness-toggles");
    assert.equal(count(composer, /role="switch"/g), 3);
    for(const n of [1, 2, 3]) {
      assert.match(composer, new RegExp(`role="switch" aria-checked="true" aria-label="Slot ${n} receives this prompt"`));
      assert.match(composer, new RegExp(`</span>Slot ${n}</span>`), "Each slot shows its number");
    }
    assert.equal(count(composer, /aria-hidden="true">ON</g), 3, "Each switch shows ON");
    assert.equal(count(composer, /Remove slot/g), 3);
    assert.equal(ui.nodes.get("slot-harness-s2").value, "codex");
    assert.match(composer, /<option value="">Configured default · gpt-a<\/option><option value="gpt-a">gpt-a · GPT A<\/option>/,
      "Model IDs are shown exactly, after main's default-model option");
    assert.match(composer, /&lt;b&gt;gpt-x&lt;\/b&gt;/, "Catalogue values are escaped");
    assert.doesNotMatch(composer, /<b>gpt-x/);
    assert.equal(ui.nodes.get("harness-selection-status").textContent, "3 of 3 slots · 3 ON");
    assert.equal(ui.nodes.get("add-slot").disabled, true);
    assert.equal(ui.nodes.get("slot-limit").classList.has("hidden"), false, "Maximum 3 comparison slots. is shown");
    assert.equal(count(ui.html("panels"), /<article class="panel /g), 3);
    assert.match(ui.html("panels"), /<h3>Slot 2 · Codex · Default model<\/h3>/);
    assert.equal(count(ui.html("comparison-table"), /<tr>/g), 3);
    console.log("1. Three default ON slots with exact model IDs and the 3-slot counter — passed");
  }

  // ── 2. Two Codex slots with different models submit one participants array in slot order ──
  {
    const ui = browser();
    ui.change("slot-harness-s1", "codex");
    ui.change("slot-model-s1", "gpt-a");
    ui.change("slot-effort-s1", "high");
    ui.change("slot-model-s2", "gpt-b");
    ui.change("slot-effort-s2", "xhigh");
    ui.change("slot-config-s2", "none");
    ui.change("slot-model-s3", "kiro-auto");
    assert.deepEqual([...ui.html("slot-effort-s2").matchAll(/value="([^"]*)"/g)].map(m => m[1]), ["", "low", "xhigh"],
      "Each slot's effort list follows its own model");
    assert.match(ui.html("panels"), /<h3>Slot 1 · Codex · gpt-a<\/h3>.*<h3>Slot 2 · Codex · gpt-b<\/h3>.*<h3>Slot 3 · Kiro · kiro-auto<\/h3>/s);
    ui.nodes.get("prompt").value = "Build a CLI";
    ui.nodes.get("project-mode").value = "empty";
    await ui.submit();
    assert.equal(ui.requests.length, 1);
    const {path, data} = JSON.parse(JSON.stringify(ui.requests[0]));
    assert.equal(path, "/comparisons");
    assert.deepEqual(data.participants, [
      {harness:"codex", model_id:"gpt-a", effort:"high", configuration_choice:"default"},
      {harness:"codex", model_id:"gpt-b", effort:"xhigh", configuration_choice:"none"},
      {harness:"kiro", model_id:"kiro-auto", effort:null, configuration_choice:"none"}]);
    for(const legacy of ["harnesses", "models", "efforts", "configuration_choices"])
      assert.equal(legacy in data, false, `${legacy} is not sent with participants`);
    assert.equal(data.prompt, "Build a CLI");
    assert.equal(data.test_coverage, "focused");
    console.log("2. Two Codex slots with different models submit participants in slot order — passed");
  }

  // ── 3. Add and remove slots; the 3-slot maximum ──
  {
    const ui = browser();
    ui.change("slot-model-s1", "opus");
    ui.change("slot-model-s3", "kiro-auto");
    ui.click("slot-remove-s2");
    assert.deepEqual(ui.slots().map(s => [s.key, s.harness, s.model]), [["s1","claude","opus"], ["s3","kiro","kiro-auto"]],
      "Removing a slot keeps the other slots' settings and keys");
    assert.match(ui.html("harness-toggles"), /id="slot-toggle-s3"[^>]+aria-label="Slot 2 receives this prompt"/,
      "Control IDs use slot keys; the displayed numbers close the gap");
    assert.equal(ui.nodes.get("harness-selection-status").textContent, "2 of 3 slots · 2 ON");
    assert.equal(ui.nodes.get("add-slot").disabled, false);
    assert.equal(ui.nodes.get("slot-limit").classList.has("hidden"), true);
    assert.equal(ui.focused.at(-1), "slot-toggle-s3", "Focus moves to the nearest remaining slot");
    assert.equal(count(ui.html("panels"), /<article class="panel /g), 2);

    ui.click("add-slot");
    assert.deepEqual(ui.slots().map(s => [s.key, s.harness, s.model, s.on]),
      [["s1","claude","opus",true], ["s3","kiro","kiro-auto",true], ["s4","codex","",true]]);
    assert.equal(ui.focused.at(-1), "slot-harness-s4", "A new slot focuses its harness");
    assert.equal(ui.nodes.get("harness-selection-status").textContent, "3 of 3 slots · 3 ON");
    assert.equal(ui.nodes.get("add-slot").disabled, true);
    assert.equal(ui.nodes.get("slot-limit").classList.has("hidden"), false);
    assert.match(index, /id="slot-limit"[^>]*>Maximum 3 comparison slots\.</);
    ui.run("addSlot();");
    assert.equal(ui.slots().length, 3, "Repeated adds cannot create a fourth slot");
    assert.equal(ui.nodes.get("harness-selection-status").textContent, "Maximum 3 comparison slots.");
    console.log("3. Add slot, Remove slot and the 3-slot maximum — passed");
  }

  // ── 4. The last ON slot cannot be switched OFF or removed ──
  {
    const ui = browser();
    ui.click("slot-toggle-s1");
    ui.click("slot-toggle-s2");
    assert.equal(ui.nodes.get("harness-selection-status").textContent, "3 of 3 slots · 1 ON");
    assert.match(ui.html("harness-toggles"), /id="slot-remove-s3"[^>]*disabled/, "The only ON slot cannot be removed");
    ui.click("slot-toggle-s3");
    assert.deepEqual(ui.slots().map(s => s.on), [false, false, true]);
    assert.equal(ui.nodes.get("harness-selection-status").textContent, "Keep at least one comparison slot ON.");
    ui.run('removeSlot("s3");');
    assert.equal(ui.slots().length, 3);
    assert.equal(ui.nodes.get("harness-selection-status").textContent, "Keep at least one comparison slot ON.");
    assert.equal(ui.nodes.get("submit-task").disabled, false);
    console.log("4. Last-ON guard on switches and removal — passed");
  }

  // ── 5. An OFF slot keeps its settings and is not submitted ──
  {
    const ui = browser();
    ui.change("slot-model-s2", "gpt-b");
    ui.change("slot-effort-s2", "xhigh");
    ui.change("slot-config-s2", "overrides");
    ui.click("slot-toggle-s2");
    const off = ui.slots()[1];
    assert.deepEqual([off.on, off.harness, off.model, off.effort, off.configuration], [false, "codex", "gpt-b", "xhigh", "overrides"]);
    assert.match(ui.html("harness-toggles"), /id="slot-toggle-s2"[^>]+aria-checked="false"/);
    assert.match(ui.html("harness-toggles"), /id="slot-harness-s2"[^>]+disabled/);
    assert.match(ui.html("harness-toggles"), /id="slot-model-s2"[^>]+disabled/);
    assert.equal(ui.nodes.get("slot-model-s2").value, "gpt-b", "The OFF slot still shows its model");
    assert.equal(ui.nodes.get("slot-effort-s2").disabled, true);
    assert.equal(ui.nodes.get("slot-effort-s2").value, "xhigh");
    assert.equal(ui.nodes.get("slot-config-s2").disabled, true);
    assert.equal(ui.nodes.get("slot-config-s2").value, "overrides");
    assert.match(ui.html("panels"), /panel codex panel-off.*Slot 2 · Codex · gpt-b.*No prompt will be sent/s);
    assert.match(ui.html("comparison-table"), /<tr class="harness-off"><td>Slot 2 · Codex · gpt-b<\/td><td colspan="14">OFF · Not selected/);
    ui.nodes.get("prompt").value = "Build a CLI";
    await ui.submit();
    assert.deepEqual(JSON.parse(JSON.stringify(ui.requests.at(-1).data.participants)).map(p => p.harness), ["claude", "kiro"]);
    assert.deepEqual(JSON.parse(JSON.stringify(ui.requests.at(-1).data.participants)), [
      {harness:"claude", model_id:null, effort:null, configuration_choice:"default"},
      {harness:"kiro", model_id:null, effort:null, configuration_choice:"none"}],
      "Untouched slots submit their defaults as null");
    ui.click("slot-toggle-s2");
    ui.nodes.get("prompt").value = "Build a CLI";
    await ui.submit();
    assert.deepEqual(JSON.parse(JSON.stringify(ui.requests.at(-1).data.participants))[1],
      {harness:"codex", model_id:"gpt-b", effort:"xhigh", configuration_choice:"overrides"},
      "Switching the slot ON again restores its settings");
    console.log("5. OFF slot keeps its settings and is not submitted — passed");
  }

  // ── 6. Changing a slot's harness resets only that slot ──
  {
    const ui = browser();
    ui.change("slot-model-s1", "opus");
    ui.change("slot-effort-s1", "max");
    ui.change("slot-model-s2", "gpt-b");
    ui.change("slot-effort-s2", "xhigh");
    ui.change("slot-model-s3", "kiro-auto");
    ui.change("slot-harness-s2", "claude");
    assert.deepEqual(ui.slots().map(s => [s.harness, s.model, s.effort]),
      [["claude","opus","max"], ["claude","",""], ["kiro","kiro-auto",""]]);
    assert.equal(ui.nodes.get("slot-model-s2").value, "");
    assert.match(ui.html("harness-toggles"), /id="slot-model-s2"[^>]*><option value="">Configured default · sonnet<\/option><option value="sonnet">/,
      "The slot lists the new harness's models");
    assert.equal(ui.nodes.get("slot-model-s1").value, "opus");
    assert.equal(ui.nodes.get("slot-effort-s1").value, "max");
    assert.equal(ui.focused.at(-1), "slot-harness-s2");
    console.log("6. Changing a slot's harness resets only that slot's model and effort — passed");
  }

  // ── 7. A saved comparison with two Codex slots: two panels and two rows labelled by slot ──
  const ui = browser();
  ui.run(`
    current={id:"cmp-slots",status:"developing",prompt:"Build a CLI",spec_version:1,frozen:true,
      answers:[],follow_ups:[],test_review:null,artifact_storage:null,artifact_readiness:{enabled:false},
      questions:[{id:"q1",question:"Which output format?",answer:null,withdrawn:false,kind:"requirement",
        choices:[],schema:null,participant_ids:["run-b"],mappings:[{run_id:"run-b",harness:"codex"}]}],
      runs:[
        {id:"run-b",slot:2,harness:"codex",status:"developing",spec_version:1,model:"gpt-b",requested_model:"gpt-b",
         requested_effort:"xhigh",follow_ups_delivered:[],project_output:{status:"pending",folder:"codex-2",path:"/projects/app/codex-2"}},
        {id:"run-a",slot:1,harness:"codex",status:"developing",spec_version:1,model:"gpt-a",requested_model:"gpt-a",
         requested_effort:null,follow_ups_delivered:[],project_output:{status:"pending",folder:"codex",path:"/projects/app/codex"}}]};
    renderHarnessSelection(); updateTestCoverageAvailability(); renderPanels(); renderTable(); renderQuestions();
  `);
  {
    const panels = ui.html("panels"), table = ui.html("comparison-table");
    assert.equal(count(panels, /<article class="panel /g), 2, "One panel per slot");
    assert.match(panels, /<h3>Slot 1 · Codex · gpt-a<\/h3>.*<h3>Slot 2 · Codex · gpt-b<\/h3>/s, "Panels follow slot order");
    assert.match(panels, /data-review="run-a" title="\/projects\/app\/codex">Output folder: codex\/ ↗.*data-review="run-b" title="\/projects\/app\/codex-2">Output folder: codex-2\/ ↗/s,
      "Each slot names its own output folder");
    assert.match(ui.run('projectOutputSummary({id:"r",harness:"kiro",project_output:{status:"published",path:"/projects/app/kiro"}})'),
      />Code saved to kiro\/ ↗/, "Outputs saved before slots name no folder and use the harness name");
    assert.equal(count(table, /<tr>/g), 2, "One results row per slot");
    assert.match(table, /<tr><td>Slot 1 · Codex · gpt-a<small>gpt-a<\/small>.*<tr><td>Slot 2 · Codex · gpt-b<small>gpt-b<\/small>/s);
    assert.match(ui.html("questions"), /<div class="origin">Slot 2 · Codex · gpt-b · SHARED CLARIFICATION/,
      "Question cards name the asking slot");
    assert.equal(ui.run("slotLabel(current.runs[0])"), "Slot 2 · Codex · gpt-b");
    console.log("7. Saved comparison with two Codex slots: two panels and two rows labelled by slot — passed");
  }

  // ── 8. Follow-up switches send participant_ids and keep at least one ON ──
  {
    const toggles = ui.html("harness-toggles");
    assert.equal(count(toggles, /role="switch"/g), 2);
    assert.match(toggles, /id="slot-toggle-run-a"[^>]+aria-checked="true"[^>]+aria-label="Slot 1 · Codex · gpt-a receives this follow-up"/);
    assert.match(toggles, /id="slot-toggle-run-b"[^>]+aria-checked="true"[^>]+aria-label="Slot 2 · Codex · gpt-b receives this follow-up"/);
    assert.equal(ui.nodes.get("follow-up-banner").textContent, "Follow-up to: Slot 1 · Codex · gpt-a, Slot 2 · Codex · gpt-b");
    assert.equal(ui.nodes.get("slot-actions").classList.has("hidden"), true, "Saved comparisons cannot add slots");
    ui.click("slot-toggle-run-a");
    assert.equal(ui.nodes.get("follow-up-banner").textContent, "Follow-up to: Slot 2 · Codex · gpt-b");
    assert.equal(ui.nodes.get("harness-selection-status").textContent, "1 slot ON · Keep at least one ON.");
    ui.click("slot-toggle-run-b");
    assert.match(ui.html("harness-toggles"), /id="slot-toggle-run-b"[^>]+aria-checked="true"/);
    assert.equal(ui.nodes.get("harness-selection-status").textContent, "Keep at least one comparison slot ON.");
    ui.nodes.get("prompt").value = "Add JSON output";
    await ui.submit();
    assert.deepEqual(JSON.parse(JSON.stringify(ui.requests.at(-1))),
      {path:"/comparisons/cmp-slots/revisions", data:{text:"Add JSON output", participant_ids:["run-b"]}});
    assert.equal(ui.context.lastToast, "Follow-up sent to Slot 2 · Codex · gpt-b.");
    // The follow-up reaches only the slot it names, though both slots are Codex.
    ui.run(`current.follow_ups=[{id:"fu1",text:"Add JSON output",participant_ids:["run-b"]}];
      current.answers=[{kind:"follow_up",question:"User specification revision",answer:"Add JSON output",participant_ids:["run-b"]}];
      renderPanels();`);
    assert.equal(ui.run('followUpPanelStatus(current.runs.find(r=>r.id==="run-a"))'), "");
    assert.match(ui.run('followUpPanelStatus(current.runs.find(r=>r.id==="run-b"))'), /Follow-up pending/);
    ui.run(`renderQuestions=()=>{}; renderJudge=()=>{}; renderTestReview=()=>{}; renderArtifactReadiness=()=>{};
      updateProjectControls=()=>{}; render();`);
    assert.match(ui.html("conversation"), /Follow-up to Slot 2 · Codex · gpt-b</);
    assert.doesNotMatch(ui.html("conversation"), /Slot 1 · Codex · gpt-a/);
    console.log("8. Follow-up switches send participant_ids and keep at least one ON — passed");
  }

  // ── 9. Saved slot labels are escaped ──
  {
    ui.run(`current.runs[1].requested_model="<img src=x onerror=alert(1)>"; harnessSelectionSignature="";
      renderHarnessSelection(); renderPanels(); renderTable();`);
    for(const id of ["harness-toggles", "panels", "comparison-table"]) {
      assert.match(ui.html(id), /Slot 1 · Codex · &lt;img src=x onerror=alert\(1\)&gt;/, `${id} escapes the slot label`);
      assert.doesNotMatch(ui.html(id), /<img\b/);
    }
    console.log("9. Slot labels are escaped in switches, panels and rows — passed");
  }

  // ── 10. A comparison saved before slots keeps its slot numbers in a dialog opened before a refresh ──
  {
    const legacy = browser();
    legacy.run(`
      current={id:"cmp-legacy",status:"complete",prompt:"Build a CLI",spec_version:1,frozen:true,harnesses:["claude","kiro"],
        answers:[],follow_ups:[],questions:[],test_review:null,artifact_storage:null,artifact_readiness:{enabled:false},
        runs:[{id:"run-k",harness:"kiro",status:"verified_complete",spec_version:1,requested_model:"k1",artifacts:{case:"/k"}},
              {id:"run-c",harness:"claude",status:"verified_complete",spec_version:1,requested_model:null,artifacts:{case:"/c"}}]};
      document.getElementById("review-dialog").showModal=()=>{}; document.getElementById("review-dialog").close=()=>{};
    `);
    await legacy.run('openReview("run-k")');
    assert.equal(legacy.nodes.get("review-title").textContent, "Slot 2 · Kiro · k1 · implementation & evidence");
    legacy.run("current=JSON.parse(JSON.stringify(current));"); // refresh() replaces the report's run objects
    await legacy.nodes.get("reevaluate-run").onclick();
    assert.equal(legacy.context.lastToast, "Slot 2 · Kiro · k1: saved evidence queued for evaluation.",
      "The run the dialog holds keeps its slot number after a refresh");
    console.log("10. A comparison saved before slots keeps its slot numbers after a refresh — passed");
  }

  console.log("All comparison slot UI tests passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
