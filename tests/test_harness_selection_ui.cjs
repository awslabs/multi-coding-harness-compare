const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
require("../arena/static/artifact-readiness.js");
const app = fs.readFileSync(require.resolve("../arena/static/app.js"), "utf8");

function browser() {
  const nodes = new Map(), requests = [];
  const classes = () => ({toggle(){},add(){},remove(){}});
  const document = {
    getElementById(id) {
      if(!nodes.has(id)) nodes.set(id, {value:"",innerHTML:"",textContent:"",disabled:false,
        classList:classes(),parentElement:{classList:classes()},focus(){}});
      return nodes.get(id);
    },
    querySelector() { return {value:"focused"}; },
    querySelectorAll() { return []; }
  };
  const context = vm.createContext({console,document,requests,
    artifactReadiness:globalThis.artifactReadiness,
    localStorage:{getItem(){return null;}}});
  vm.runInContext(app.slice(0,app.indexOf('$("new-comparison").onclick=newComparison;')),context);
  vm.runInContext(`
    api=async(path,data)=>{requests.push({path,data});return {id:"created"};};
    toast=message=>{globalThis.lastToast=message;};
    refresh=async()=>{}; select=async()=>{};
    system={artifact_readiness:{enabled:false}, test_coverage:{supported:true,worker_ready:true},
      harness_selection:{supported:true,worker_ready:true},
      participant_selection:{supported:true,worker_ready:true,max_slots:3},
      harnesses:{claude:{},codex:{},kiro:{}}};
    harnessConfigPlan={claude:{sources:[{},{}],mode:"configured"},
      codex:{sources:[{},{}],mode:"configured"},kiro:{sources:[{},{}],mode:"configured"}};
    renderModels(); renderHarnessSelection();
  `,context);
  vm.runInContext(app.slice(app.indexOf('$("task-form").onsubmit='),app.indexOf("const initialToken")),context);
  const run = code => vm.runInContext(code,context);
  return {context,nodes,requests,document,run,
    // ON draft slots by harness, or the ON follow-up recipients by run ID.
    chosen:()=>JSON.parse(run("JSON.stringify(current ? followUpRecipients() : draftSlots().filter(s=>s.on).map(s=>s.harness))")),
    click:key=>nodes.get("slot-toggle-"+key).onclick(),
    change:(id,value)=>{nodes.get(id).value=value;nodes.get(id).onchange();},
    submit:()=>nodes.get("task-form").onsubmit({preventDefault(){}})};
}

(async()=>{
  const ui=browser();
  // The default draft: three ON slots, s1 Claude Code, s2 Codex, s3 Kiro.
  assert.deepEqual(ui.chosen(),["claude","codex","kiro"]);
  assert.equal((ui.nodes.get("harness-toggles").innerHTML.match(/role="switch"/g)||[]).length,3);
  ui.click("s1"); ui.click("s3");
  assert.deepEqual(ui.chosen(),["codex"]);
  assert.match(ui.nodes.get("harness-toggles").innerHTML,/id="slot-toggle-s1"[^>]+aria-checked="false"/);
  assert.match(ui.nodes.get("harness-toggles").innerHTML,/id="slot-toggle-s2"[^>]+aria-checked="true"/);
  assert.match(ui.nodes.get("harness-toggles").innerHTML,/id="slot-model-s1"[^>]+disabled/);
  assert.equal(ui.nodes.get("slot-effort-s1").disabled,true);
  assert.equal(ui.nodes.get("slot-config-s1").disabled,true);
  assert.doesNotMatch(ui.nodes.get("harness-toggles").innerHTML,/id="slot-model-s2"[^>]+disabled/);
  ui.click("s2");
  assert.deepEqual(ui.chosen(),["codex"],"The last enabled slot cannot be turned off");
  assert.match(ui.nodes.get("harness-selection-status").textContent,/Keep at least one comparison slot ON/);
  ui.run("renderHarnessSelection(); updateTestCoverageAvailability(); renderModels();");
  assert.deepEqual(ui.chosen(),["codex"],"Polling and model refresh preserve the draft selection");

  for(const [key,h] of [["s1","claude"],["s2","codex"],["s3","kiro"]]) {
    ui.change("slot-model-"+key,h+"-model");
    ui.change("slot-effort-"+key,"high");
    ui.change("slot-config-"+key,"none");
  }
  ui.document.getElementById("prompt").value="Build a CLI";
  ui.document.getElementById("project-mode").value="empty";
  await ui.submit();
  const create=JSON.parse(JSON.stringify(ui.requests.at(-1)));
  assert.equal(create.path,"/comparisons");
  assert.deepEqual(create.data.participants,
    [{harness:"codex",model_id:"codex-model",effort:"high",configuration_choice:"none"}]);
  for(const legacy of ["harnesses","models","efforts","configuration_choices"])
    assert.equal(legacy in create.data,false,`${legacy} is not sent with participants`);

  // Fail closed even if the submit handler is called without browser validation.
  ui.run('draftSlots().forEach(slot => { slot.on = false; });');
  ui.document.getElementById("prompt").value="Must not send";
  const count=ui.requests.length;
  await ui.submit();
  assert.equal(ui.requests.length,count);
  assert.equal(ui.nodes.get("submit-task").disabled,true);
  assert.match(ui.context.lastToast,/at least one/);
  for(const capability of ["undefined", "{supported:true,worker_ready:false}"]) {
    ui.run(`draftSlot("s2").on = true; system.participant_selection=${capability};`);
    await ui.submit();
    assert.equal(ui.requests.length,count,"An old API/worker must never ignore slot choices");
    assert.equal(ui.nodes.get("submit-task").disabled,true);
    assert.match(ui.context.lastToast,/Restart the API and idle worker/);
  }
  ui.run("system.participant_selection={supported:true,worker_ready:true,max_slots:3};");

  ui.run(`
    current={id:"existing",status:"complete",runs:[
      {id:"run-claude",harness:"claude",requested_model:"sonnet"},
      {id:"run-codex",harness:"codex",requested_model:"sol"}]};
    renderHarnessSelection(); updateTestCoverageAvailability();
  `);
  assert.deepEqual(ui.chosen(),["run-claude","run-codex"]);
  assert.equal((ui.nodes.get("harness-toggles").innerHTML.match(/role="switch"/g)||[]).length,2,
    "Follow-up switches list only this comparison's slots");
  assert.doesNotMatch(ui.nodes.get("harness-toggles").innerHTML,/Kiro/);
  assert.match(ui.nodes.get("harness-toggles").innerHTML,
    /id="slot-toggle-run-codex"[^>]+aria-checked="true"[^>]+aria-label="Slot 2 · Codex · sol receives this follow-up"/);
  ui.click("run-claude");
  assert.deepEqual(ui.chosen(),["run-codex"]);
  ui.run("renderHarnessSelection();");
  assert.equal(ui.nodes.get("follow-up-banner").textContent,"Follow-up to: Slot 2 · Codex · sol");
  ui.document.getElementById("prompt").value="Add JSON output";
  await ui.submit();
  const follow=JSON.parse(JSON.stringify(ui.requests.at(-1)));
  assert.deepEqual(follow,{path:"/comparisons/existing/revisions",data:{text:"Add JSON output",participant_ids:["run-codex"]}});
  assert.equal(ui.context.lastToast,"Follow-up sent to Slot 2 · Codex · sol.");
  assert.deepEqual(ui.chosen(),["run-codex"],"A sent follow-up retains its chosen recipients");
  const followCount=ui.requests.length;
  ui.run('harnessDrafts.set("existing", []);');
  ui.document.getElementById("prompt").value="Do not dispatch";
  await ui.submit();
  assert.equal(ui.requests.length,followCount,"An empty follow-up selection must not submit");
  ui.run('harnessDrafts.set("existing", ["run-codex"]); system.participant_selection.worker_ready=false;');
  await ui.submit();
  assert.equal(ui.requests.length,followCount,"A stale worker must not receive a follow-up selection");
  assert.match(ui.context.lastToast,/Restart the API and idle worker/);
  ui.run('system.participant_selection.worker_ready=true;');
  ui.run(`
    const existing=current;
    current={id:"another",status:"complete",runs:[{id:"run-kiro",harness:"kiro"}]};
    renderHarnessSelection();
    current=existing;
    renderHarnessSelection();
  `);
  assert.deepEqual(ui.chosen(),["run-codex"],"Switching comparisons restores each recipient draft");
  ui.click("run-codex");
  assert.deepEqual(ui.chosen(),["run-codex"],"Follow-ups also require at least one slot");
  assert.match(ui.nodes.get("harness-selection-status").textContent,/Keep at least one comparison slot ON/);

  // Edits during an in-flight request cannot silently change its recipients or duplicate it.
  ui.run(`api=(path,data)=>{requests.push({path,data});return new Promise(resolve=>{globalThis.finish=resolve;});};`);
  ui.document.getElementById("prompt").value="Add help";
  const pending=ui.submit(), sendingCount=ui.requests.length;
  ui.click("run-claude");
  assert.deepEqual(ui.chosen(),["run-codex"]);
  ui.run("renderHarnessSelection(); updateTestCoverageAvailability();");
  assert.equal(ui.nodes.get("submit-task").disabled,true);
  await ui.submit();
  assert.equal(ui.requests.length,sendingCount);
  ui.context.finish({});
  await pending;

  // Delivery indicators are scoped to recipients, including historical legacy follow-ups.
  ui.run(`current.follow_ups=[{id:"targeted",harnesses:["codex"]}];`);
  assert.equal(ui.run('followUpPanelStatus({harness:"claude",follow_ups_delivered:[]})'),"");
  assert.match(ui.run('followUpPanelStatus({harness:"codex",follow_ups_delivered:[]})'),/Follow-up pending/);
  ui.run(`current.follow_ups.push({id:"legacy"});`);
  assert.match(ui.run('followUpPanelStatus({harness:"claude",follow_ups_delivered:["legacy"]})'),/Follow-ups delivered \(1\)/);
  // Follow-ups sent to slots reach only the runs they name, even with another slot of that harness.
  ui.run(`current.follow_ups=[{id:"slot",participant_ids:["run-codex"],harnesses:["codex"]}];`);
  assert.match(ui.run('followUpPanelStatus({id:"run-codex",harness:"codex",follow_ups_delivered:[]})'),/Follow-up pending/);
  assert.equal(ui.run('followUpPanelStatus({id:"run-codex-2",harness:"codex",follow_ups_delivered:[]})'),"");

  // An excluded follow-up can invalidate shared evaluation without running this harness.
  ui.run(`
    current.spec_version=2; current.prompt="Build a CLI";
    current.runs=[{id:"retained",harness:"claude",status:"evaluated_incomplete",spec_version:1,
      evaluation:null,error:null,
      evaluation_scope_note:"Implementation saved for specification v1. A follow-up sent to other harnesses changed the shared evaluation; this harness was not sent that follow-up. <saved>"}];
  `);
  assert.match(ui.run("activity(current.runs[0])"),/this harness was not sent that follow-up/);
  ui.run(`logs=[{run_id:"retained",type:"text",at:1,data:{text:"Previous coding completed"}}];`);
  const activity=ui.run("activity(current.runs[0])");
  assert.match(activity,/Previous coding completed/);
  assert.match(activity,/evaluation-scope-note/);
  assert.match(activity,/this harness was not sent that follow-up/);
  assert.match(activity,/&lt;saved&gt;/);
  assert.doesNotMatch(activity,/<saved>/);
  assert.match(ui.run("verificationScope(current.runs[0])"),/Verification scope.*this harness was not sent that follow-up/s);
  ui.run("renderTable();");
  assert.match(ui.nodes.get("comparison-table").innerHTML,/Implementation saved · different follow-up requirements\./);
  assert.match(ui.nodes.get("comparison-table").innerHTML,/View verification scope for Slot 1 · Claude Code/);
  assert.match(ui.nodes.get("comparison-table").innerHTML,/this harness was not sent that follow-up/);
  await ui.run("reviewRun=current.runs[0]; reviewTab('evidence');");
  assert.match(ui.nodes.get("review-content").innerHTML,/Verification scope.*this harness was not sent that follow-up/s);
  ui.run(`
    renderQuestions=()=>{}; renderPanels=()=>{}; renderTable=()=>{}; renderJudge=()=>{};
    renderTestReview=()=>{}; renderArtifactReadiness=()=>{}; updateProjectControls=()=>{};
    current.runs=[...current.runs,{id:"run-codex",harness:"codex",requested_model:"sol"}];
    current.answers=[{kind:"follow_up",answer:"Add JSON output",harnesses:["codex"]}];
    current.prompt="Build a CLI";
    render();
  `);
  assert.match(ui.nodes.get("conversation").innerHTML,/Follow-up to Slot 2 · Codex · sol</);
  assert.doesNotMatch(ui.nodes.get("conversation").innerHTML,/Follow-up to Slot 1/);
  console.log("Harness selection UI: slot switches, validation, payload routing, draft persistence and delivery indicators passed.");
})().catch(error=>{console.error(error);process.exitCode=1;});
