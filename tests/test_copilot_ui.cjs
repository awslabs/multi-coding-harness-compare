// UI tests for GitHub Copilot as a harness: it is offered in every slot's harness list, a new
// comparison still starts with the three slots Claude Code, Codex and Kiro, and a Copilot slot
// submits like any other. Uses the vm stub of tests/test_slots_ui.cjs.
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
      harnesses:{claude:{model:"sonnet"},codex:{model:"gpt-a"},kiro:{model:null},copilot:{model:"us.anthropic.claude-sonnet-5-5"}}};
    modelCatalogue={checked_at:100, harnesses:{
      claude:{configured_default:"sonnet", source:"catalogue", models:[
        {id:"sonnet",name:"Sonnet",efforts:["low","high"]},{id:"opus",name:"Opus",efforts:["low","high","max"]}]},
      codex:{configured_default:"gpt-a", source:"catalogue", models:[
        {id:"gpt-a",name:"GPT A",efforts:["low","medium","high"]},{id:"gpt-b",name:"GPT B",efforts:["low","xhigh"]},
        {id:"<b>gpt-x</b>",name:"<b>gpt-x</b>"}]},
      kiro:{configured_default:null, source:"catalogue", models:[{id:"kiro-auto",name:"Auto"}]},
      copilot:{configured_default:"us.anthropic.claude-sonnet-5-5", source:"Copilot ACP session models", models:[
        {id:"us.anthropic.claude-sonnet-5-5",name:"us.anthropic.claude-sonnet-5-5",efforts:["low","medium","high","xhigh","max"]},
        {id:"us.anthropic.claude-opus-5",name:"US Opus 5",description:"Bedrock inference profile"}]}}};
    harnessConfigPlan={claude:{mode:"configured",sources:[{},{}]},codex:{mode:"configured",sources:[{},{}]},
      kiro:{mode:"empty private HOME",sources:[],effective_default_choice:"none"},
      copilot:{mode:"default",sources:[{}],effective_default_choice:"default"}};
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
const options = html => [...html.matchAll(/<option value="([^"]*)">([^<]*)<\/option>/g)].map(m => [m[1], m[2]]);

(async () => {
  assert.match(index, /Claude Code, Codex, Kiro or GitHub Copilot/);

  // ── 1. Still three default slots; every slot offers GitHub Copilot ──
  {
    const ui = browser();
    assert.deepEqual(ui.slots().map(s => s.harness), ["claude", "codex", "kiro"]);
    const composer = ui.html("harness-toggles");
    for(const n of [1, 2, 3])
      assert.match(composer, new RegExp(`id="slot-harness-s${n}"[^>]*>(?:(?!</select>).)*<option value="copilot">GitHub Copilot</option>`, "s"));
    assert.equal((composer.match(/<option value="copilot">GitHub Copilot<\/option>/g) || []).length, 3);
    console.log("1. Three default slots, each offering GitHub Copilot — passed");
  }

  // ── 2. A slot switched to GitHub Copilot lists its Bedrock models and submits them ──
  {
    const ui = browser();
    ui.change("slot-harness-s3", "copilot");
    assert.equal(ui.slots()[2].harness, "copilot");
    const models = options(ui.html("harness-toggles").split('id="slot-model-s3"')[1].split("</select>")[0]);
    assert.deepEqual(models.map(m => m[0]), ["", "us.anthropic.claude-sonnet-5-5", "us.anthropic.claude-opus-5"]);
    assert.match(models[0][1], /Configured default · us\.anthropic\.claude-sonnet-5-5/);
    ui.change("slot-model-s3", "us.anthropic.claude-opus-5");
    assert.match(ui.html("panels"), /<h3>Slot 3 · GitHub Copilot · us\.anthropic\.claude-opus-5<\/h3>/);
    assert.match(ui.html("panels"), /class="panel copilot/);
    ui.nodes.get("prompt").value = "Build a CLI";
    ui.nodes.get("project-mode").value = "empty";
    await ui.submit();
    const {data} = JSON.parse(JSON.stringify(ui.requests.at(-1)));
    assert.deepEqual(data.participants.map(p => [p.harness, p.model_id]),
      [["claude", null], ["codex", null], ["copilot", "us.anthropic.claude-opus-5"]]);
    console.log("2. A GitHub Copilot slot lists its models and submits them — passed");
  }

  // ── 3. Three Copilot slots compare models, still within the three-slot limit ──
  {
    const ui = browser();
    for(const n of [1, 2, 3]) ui.change(`slot-harness-s${n}`, "copilot");
    assert.deepEqual(ui.slots().map(s => s.harness), ["copilot", "copilot", "copilot"]);
    ui.click("add-slot");
    assert.equal(ui.slots().length, 3);
    assert.match(ui.nodes.get("harness-selection-status").textContent, /Maximum 3 comparison slots/);
    console.log("3. GitHub Copilot can fill every slot, within three — passed");
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
