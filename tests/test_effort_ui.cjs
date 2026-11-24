const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
require("../arena/static/artifact-readiness.js");
const app = fs.readFileSync(require.resolve("../arena/static/app.js"), "utf8");

const nodes = new Map();
const document = {getElementById(id) {
  if(!nodes.has(id)) nodes.set(id, {value:"", innerHTML:"", disabled:false, classList:{toggle(){},add(){},remove(){}}});
  return nodes.get(id);
}, querySelector(){return null;}, querySelectorAll(){return [];}};
const context = vm.createContext({console, document, artifactReadiness:globalThis.artifactReadiness,
  localStorage:{getItem(){return null;}}});
vm.runInContext(app.slice(0, app.indexOf('$("new-comparison").onclick=newComparison;')), context);
vm.runInContext(`
  system = {harnesses: {claude: {model: "sonnet", effort: null}, codex: {model: "sol", effort: null}}};
  modelCatalogue = {harnesses: {
    claude: {configured_default: "sonnet", models: [
      {id: "opus-4-6", efforts: ["low", "medium", "high", "max"]}, {id: "haiku", efforts: []}, {id: "bedrock-only"}]},
    codex: {configured_default: "sol", models: [{id: "sol", efforts: ["low", "xhigh"], default_effort: "low"}]}}};
`, context);
const options = id => [...nodes.get(id).innerHTML.matchAll(/value="([^"]*)"/g)].map(m => m[1]);
// The default draft's slots: s1 is Claude Code and s2 is Codex.
const pick = (key, model) => vm.runInContext(`draftSlot(${JSON.stringify(key)}).model = ${JSON.stringify(model)}`, context);

// A picked model offers exactly its advertised levels; an unsupported level is cleared.
pick("s1", "opus-4-6");
context.renderEffort("s1", "xhigh");
assert.deepEqual(options("slot-effort-s1"), ["", "low", "medium", "high", "max"]);
assert.equal(nodes.get("slot-effort-s1").value, "");
context.renderEffort("s1", "max");
assert.equal(nodes.get("slot-effort-s1").value, "max");
assert.equal(vm.runInContext('draftSlot("s1").effort', context), "max", "The slot keeps the chosen effort");

// A model without effort support disables the selector.
pick("s1", "haiku");
context.renderEffort("s1", "max");
assert.equal(nodes.get("slot-effort-s1").disabled, true);
assert.match(nodes.get("slot-effort-s1").innerHTML, /not supported/);

// Unknown support (no catalogue metadata) offers every level.
pick("s1", "bedrock-only");
context.renderEffort("s1", "");
assert.deepEqual(options("slot-effort-s1"), ["", "low", "medium", "high", "xhigh", "max"]);
assert.equal(nodes.get("slot-effort-s1").disabled, false);

// No model picked: the configured default model decides, and its default effort is shown.
pick("s2", "");
context.renderEffort("s2", "");
assert.deepEqual(options("slot-effort-s2"), ["", "low", "xhigh"]);
assert.match(nodes.get("slot-effort-s2").innerHTML, /Model&#39;s default effort · low/);
console.log("effort UI tests passed");

// Startup probes once: a cold cache already ran discovery on the first read, so no refresh follows.
(async () => {
  const calls = [];
  context.calls = calls;
  vm.runInContext(`
    document.getElementById("refresh-models"); document.getElementById("model-status");
    renderModels = () => {}; toast = () => {};
    api = async (path) => { calls.push(path); return {checked_at: path.endsWith("refresh") ? 300 : catalogueAge, harnesses: {}}; };
  `, context);
  context.catalogueAge = 200;          // discovered after the page opened at 100
  await context.loadModelsAtStartup(100);
  assert.deepEqual(calls, ["/models"]);
  calls.length = 0;
  context.catalogueAge = 50;           // an older cache: refresh it
  await context.loadModelsAtStartup(100);
  assert.deepEqual(calls, ["/models", "/models/refresh"]);
  console.log("startup catalogue tests passed");
})().catch(e => { console.error(e); process.exit(1); });
