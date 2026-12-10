import {layout, topologyFor} from "./layout.js";

const $ = (id) => document.getElementById(id);
const viewport = $("viewport");
const scrollArea = $("scroll-area");
const world = $("world");
const nodeLayer = $("nodes");
const edgeLayer = $("edges");
const NS = "http://www.w3.org/2000/svg";
const legend = {
  active: "● Active", done: "✓ Done", wait: "◇ Waiting", starting: "◇ Starting",
  paused: "Ⅱ Paused", alarm: "! Failed", unknown: "? Unobserved",
};
const healthyExits = new Set(["completed", "exited", "returned", "passed", "accepted", "success"]);
const lost = new Set(["observation_lost", "result_unobserved", "unknown"]);
const expansions = new Set();
const operations = new Map();
const nodeElements = new Map();
const edgeElements = [];
let topology;
let data;
let scopes;
let graph;
let shape;
let revision = -1;
let connected = false;
let selected = null;
let direction = "LR";
let scale = 1;
let origin = {x: 0, y: 0};
let drag;

function scopeTone(scope) {
  if (scope.status === "running" || scope.status === "preparing") return "active";
  if (scope.status === "starting") return "starting";
  if (scope.status === "done" || scope.status === "ready") return "done";
  if (scope.status === "paused") return scope.nodes[scope.current] === "alarm" ? "alarm" : "paused";
  if (scope.status === "frozen") return "paused";
  if (["interrupted", "preparation_failed", "launch_failed"].includes(scope.status)) return "alarm";
  return "wait";
}

function formatTime(ms, running = false) {
  const seconds = Math.floor(ms / 1000);
  if (!running && seconds === 0) return ms + "ms";
  const fields = [Math.floor(seconds / 60) % 60, seconds % 60];
  if (seconds >= 3600) fields.unshift(Math.floor(seconds / 3600));
  return fields.map(field => String(field).padStart(2, "0")).join(":");
}

function renderTime(element, now) {
  const {durationMs, startedMs} = element.dataset;
  const running = startedMs !== undefined;
  const elapsed = running ? Math.max(0, now - Number(startedMs)) : 0;
  const prefix = element.hasAttribute("data-incomplete") ? "≥ " : "";
  element.textContent = prefix + formatTime(Number(durationMs) + elapsed, running);
}

function showTiming(element, timing, label) {
  const running = Number.isFinite(timing?.started_ms);
  const measured = Number.isFinite(timing?.duration_ms);
  element.hidden = !running && !measured;
  if (running) element.dataset.startedMs = timing.started_ms;
  else delete element.dataset.startedMs;
  element.dataset.durationMs = measured ? timing.duration_ms : 0;
  element.toggleAttribute("data-incomplete", Boolean(timing?.incomplete));
  if (element.hidden) {
    element.textContent = "";
    element.title = "";
    return;
  }
  const description = label || (running ? "Time since this operation started" : "Recorded duration");
  element.title = timing?.incomplete ? description + " (observed time only)" : description;
  renderTime(element, Date.now());
}

function tickTimers() {
  if (!connected) return;
  const now = Date.now();
  for (const element of document.querySelectorAll(".elapsed[data-started-ms]")) {
    renderTime(element, now);
  }
}

function makeNode(box) {
  const node = document.createElement("button");
  node.type = "button";
  node.className = "node";
  node.dataset.node = box.step;
  node.dataset.scope = box.scope;
  Object.assign(node.style, {
    left: box.x + "px", top: box.y + "px", width: box.width + "px", height: box.height + "px",
  });
  const title = document.createElement("span");
  title.className = "label";
  const progress = document.createElement("span");
  progress.className = "progress";
  const status = document.createElement("span");
  status.className = "state";
  const elapsed = document.createElement("span");
  elapsed.className = "elapsed";
  elapsed.id = "elapsed-" + box.key;
  elapsed.setAttribute("role", "timer");
  const current = document.createElement("span");
  current.className = "current";
  progress.append(status, elapsed);
  node.append(title, progress, current);
  node.addEventListener("click", () => selectNode(box));
  nodeElements.set(box.key, {node, title, status, elapsed, current});
  return node;
}

function makeEdge(edge) {
  const group = document.createElementNS(NS, "g");
  group.setAttribute("class", "edge");
  group.setAttribute("role", "button");
  group.setAttribute("tabindex", "0");
  group.dataset.edge = edge.from + "/" + edge.to;
  group.dataset.scope = edge.scope;
  const line = document.createElementNS(NS, "path");
  const hit = document.createElementNS(NS, "path");
  const arrow = document.createElementNS(NS, "polyline");
  const d = edge.points.map((point, index) => (index ? "L" : "M") + point.join(" ")).join(" ");
  line.setAttribute("d", d);
  line.setAttribute("class", "edge-line");
  hit.setAttribute("d", d);
  hit.setAttribute("class", "hit");
  const [x, y] = edge.points.at(-1);
  const [px, py] = edge.points.at(-2);
  const angle = Math.atan2(y - py, x - px);
  const wing = (bend) => [x - 7 * Math.cos(angle + bend), y - 7 * Math.sin(angle + bend)];
  arrow.setAttribute("points", [wing(.55), [x, y], wing(-.55)].map(point => point.join(",")).join(" "));
  group.append(hit, line, arrow);
  if (edge.labelAt) {
    const text = document.createElementNS(NS, "text");
    const [xLabel, yLabel] = edge.labelAt;
    text.setAttribute("transform", "translate(" + xLabel + " " + yLabel + ")" + (direction === "TB" ? " rotate(-90)" : ""));
    text.textContent = edge.label;
    group.append(text);
  }
  group.toggleAttribute("data-return", Boolean(edge.returns));
  const choose = () => {
    selected = {edge};
    showSelection();
    showProcesses();
  };
  group.addEventListener("click", choose);
  group.addEventListener("keydown", event => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      choose();
    }
  });
  edgeElements.push({edge, group});
  return group;
}

function definitions() {
  const result = new Map([[data.root.id, topologyFor(data.root, topology)]]);
  for (const branch of data.branches) result.set(branch.id, topologyFor(branch, topology, true));
  return result;
}

function drawGraph() {
  const definitionsByScope = definitions();
  const signature = JSON.stringify([direction, [...expansions], [...definitionsByScope]]);
  if (signature !== shape) {
    const center = graph && atCenter();
    shape = signature;
    graph = layout(data.root, data.branches, expansions, definitionsByScope, direction);
    world.style.width = graph.width + "px";
    world.style.height = graph.height + "px";
    nodeElements.clear();
    edgeElements.length = 0;
    nodeLayer.replaceChildren(...[...graph.nodes.values()].map(makeNode));
    edgeLayer.replaceChildren(...graph.edges.map(makeEdge));
    if (center) centerOn(center);
    else fit();
  }
  for (const box of graph.nodes.values()) {
    const scope = scopes.get(box.scope);
    const elements = nodeElements.get(box.key);
    const tone = box.branch ? scopeTone(scope) : scope.nodes[box.step] || "wait";
    const current = scope.current || (scope.status === "starting" ? scope.next : null);
    const awaiting = box.branch && scope.status === "waiting"
      ? scope.requires.filter(name => data.branches.find(branch => branch.name === name)?.status !== "ready") : [];
    const description = awaiting.length ? "Waiting for " + awaiting.join(", ")
      : box.branch && current ? definitionsByScope.get(scope.id).nodes[current] : "";
    const expandable = box.branch || (box.step === "delegate" && data.branches.length);
    const isExpanded = box.branch ? expansions.has(box.scope) : data.branches.every(branch => expansions.has(branch.id));
    if (expandable) elements.node.setAttribute("aria-expanded", String(isExpanded));
    else elements.node.removeAttribute("aria-expanded");
    elements.node.toggleAttribute("data-branch", box.branch);
    elements.node.dataset.tone = tone;
    elements.title.textContent = box.name + (expandable ? (isExpanded ? " ▴" : " ▾") : "");
    elements.status.textContent = legend[tone];
    elements.current.textContent = description || "";
    if (box.branch) showTiming(elements.elapsed, scope.work_time, "Total repository work time");
    else showTiming(elements.elapsed, scope.timings?.[box.step]);
    if (elements.elapsed.hidden) elements.node.removeAttribute("aria-describedby");
    else elements.node.setAttribute("aria-describedby", elements.elapsed.id);
    elements.node.setAttribute("aria-label", [box.name, legend[tone], description].filter(Boolean).join(", "));
    elements.node.title = [box.name, description].filter(Boolean).join(" · ");
  }
  for (const {edge, group} of edgeElements) {
    const scope = scopes.get(edge.scope);
    const visual = edgeStyle(edge, scope);
    group.dataset.tone = visual.tone;
    group.toggleAttribute("data-current", visual.current);
    group.toggleAttribute("data-wait", visual.tone === "wait");
    group.setAttribute("aria-label", edgeTitle(edge) + ", " + (legend[visual.tone] || "Available"));
  }
  showSelection();
}

function edgeTitle(edge) {
  const local = scopes.get(edge.scope);
  const labels = topology[local.kind].nodes;
  const from = edge.bridge === "dispatch" ? "Delegate" : edge.from === "branch" ? local.name : labels[edge.from] || edge.from;
  const to = edge.bridge === "join" ? "Integration" : edge.to === "branch" ? local.name : labels[edge.to] || edge.to;
  return from + " → " + to;
}

function edgeStyle(edge, scope) {
  const {from, to, bridge} = edge;
  if (bridge) {
    const status = scopeTone(scope);
    if (bridge === "join") {
      const joining = data.root.current === "integrate" && data.root.nodes.integrate === "active";
      const tone = status === "done" ? (joining ? "active" : "done") : "wait";
      return {tone, current: tone === "active"};
    }
    return {tone: status, current: status === "active"};
  }
  const current = scope.incoming?.[0] === from && scope.incoming?.[1] === to;
  const completed = scope.edges.some(([a, b]) => a === from && b === to);
  return {current, tone: current ? "active" : completed ? "done" : "available"};
}

function selectNode(box) {
  selected = {scope: box.scope, step: box.step, title: box.name};
  if (box.step === "delegate") {
    const allOpen = data.branches.every(branch => expansions.has(branch.id));
    for (const branch of data.branches) {
      if (allOpen) expansions.delete(branch.id);
      else expansions.add(branch.id);
    }
  }
  if (box.branch) {
    if (expansions.has(box.scope)) expansions.delete(box.scope);
    else expansions.add(box.scope);
  }
  drawGraph();
  nodeElements.get(box.key)?.node.focus({preventScroll: true});
  showProcesses();
}

function showSelection() {
  for (const [key, element] of nodeElements) {
    element.node.setAttribute("aria-pressed", String(key === selected?.scope + "/" + selected?.step));
  }
}

function showStatus(disconnected = false) {
  const status = $("status");
  if (disconnected) {
    status.dataset.tone = "paused";
    status.firstElementChild.textContent = "DISCONNECTED";
    status.lastElementChild.textContent = "Reconnecting to the local run data";
    return;
  }
  const root = data.root;
  const failed = [root, ...data.branches].find(scope => scopeTone(scope) === "alarm");
  const tone = failed ? "alarm" : scopeTone(root);
  status.dataset.tone = tone;
  status.firstElementChild.textContent = failed ? "! ALARM" : legend[tone].toUpperCase();
  const visible = failed || root;
  const current = visible.current || visible.next;
  const label = topology[visible.kind].nodes[current] || "";
  const activeCount = data.branches.filter(branch => scopeTone(branch) === "active").length;
  status.lastElementChild.textContent = [
    visible.name, label, visible.reason?.replaceAll("_", " "),
    activeCount ? activeCount + (activeCount === 1 ? " active repository" : " active repositories") : null,
  ].filter(Boolean).join(" · ") || (tone === "wait" ? "Waiting for run registration" : root.status);
  $("identity").textContent = [data.issue, root.id].filter(Boolean).join(" · ");
}

function expose(operation) {
  const scope = scopes.get(operation.attempt);
  if (operation.outcome === "running") {
    return ["active", "starting"].includes(scope && scopeTone(scope)) ? "active" : "unknown";
  }
  if (lost.has(operation.outcome)) return "unknown";
  if (operation.exit) return "alarm";
  const completedStep = operation.kind === "step" && topology[scope?.kind]?.nodes[operation.outcome];
  if (healthyExits.has(operation.outcome) || completedStep || operation.outcome === "__end__") return "done";
  if (scope?.status === "paused" && scope.reason === operation.outcome) return scopeTone(scope);
  return operation.kind === "step" ? "unknown" : "alarm";
}

function lineage(row) {
  const ancestors = [];
  let parent = operations.get(row.parent);
  while (parent && parent.id < row.id) {
    ancestors.push(parent);
    const next = operations.get(parent.parent);
    parent = next?.id < parent.id ? next : null;
  }
  return ancestors;
}

function showProcesses() {
  const selectedScope = selected?.edge?.scope || selected?.scope;
  if (selectedScope && !scopes.has(selectedScope)) selected = null;
  const note = $("detail-note");
  note.hidden = true;
  $("detail-title").textContent = selected?.title || "Run processes";
  const list = $("processes");
  if (selected?.edge) {
    const edge = selected.edge;
    const scope = scopes.get(edge.scope);
    const traversals = scope?.edges.find(([from, to]) => edge.from === from && edge.to === to)?.[2] || 0;
    const state = scope ? edgeStyle(edge, scope) : {tone: "available"};
    $("detail-title").textContent = edgeTitle(edge);
    note.textContent = [
      edge.label, legend[state.tone] || "Available",
      edge.bridge ? "Repository assignment" : traversals + " recorded transitions",
    ].filter(Boolean).join(" · ");
    note.hidden = false;
    list.replaceChildren();
    return;
  }
  const scope = scopes.get(selected?.scope);
  if (selected?.step === "branch" && scope?.requires.length) {
    note.textContent = "Depends on " + scope.requires.join(", ");
    note.hidden = false;
  }
  const rows = [];
  for (const entry of [...operations.values()].sort((a, b) => a.id - b.id)) {
    const parents = lineage(entry);
    const containsStep = [entry, ...parents].some(row =>
      row.attempt === selected?.scope && row.kind === "step" && row.name === selected?.step);
    const include = !selected || (selected.step === "branch" ? entry.attempt === selected.scope
      : containsStep || selected.step === "snapshot" && entry.attempt === selected.scope
        && (entry.name === "snapshot" || parents.some(parent => parent.name === "snapshot")));
    if (!include) continue;
    const row = document.createElement("li");
    row.dataset.tone = expose(entry);
    const name = document.createElement("span");
    name.className = "operation";
    name.style.paddingInlineStart = Math.min(5, parents.length) * 13 + "px";
    name.textContent = (parents.length ? "↳ " : "") + [entry.kind, entry.name, scopes.get(entry.attempt)?.name].filter(Boolean).join(" · ");
    const state = document.createElement("span");
    state.className = "state";
    state.textContent = legend[row.dataset.tone];
    const detail = document.createElement("small");
    const elapsed = document.createElement("span");
    elapsed.className = "elapsed";
    elapsed.setAttribute("role", "timer");
    const timing = entry.duration_ms != null ? {duration_ms: entry.duration_ms}
      : row.dataset.tone === "active" ? {started_ms: entry.started_ms} : null;
    showTiming(elapsed, timing);
    detail.append(elapsed, [
      entry.pid || entry.kind === "controller" && entry.controller_pid
        ? "PID " + (entry.pid || entry.controller_pid) : "",
      entry.exit != null ? "exit " + entry.exit : "",
      entry.tool_coverage === "unreported" ? "tools unreported" : "",
    ].filter(Boolean).join(" · "));
    row.append(name, state, detail);
    rows.push(row);
  }
  list.replaceChildren(...rows);
  if (!rows.length && note.hidden) {
    note.textContent = "No recorded processes for this selection yet.";
    note.hidden = false;
  }
}

function pointAt(x, y) {
  return {
    x: (viewport.scrollLeft + x - origin.x) / scale,
    y: (viewport.scrollTop + y - origin.y) / scale,
  };
}

function atCenter() {
  return pointAt(origin.x, origin.y);
}

function setView(nextScale, point, x = viewport.clientWidth / 2, y = viewport.clientHeight / 2) {
  scale = nextScale;
  // Half a viewport of space on each side lets every graph point be centered.
  origin = {x: viewport.clientWidth / 2, y: viewport.clientHeight / 2};
  scrollArea.style.width = Math.ceil(origin.x * 2 + graph.width * scale) + "px";
  scrollArea.style.height = Math.ceil(origin.y * 2 + graph.height * scale) + "px";
  world.style.left = origin.x + "px";
  world.style.top = origin.y + "px";
  world.style.transform = "scale(" + scale + ")";
  viewport.scrollTo(origin.x + point.x * scale - x, origin.y + point.y * scale - y);
  $("scale").value = Math.round(scale * 100) + "%";
}

function centerOn(point) {
  setView(scale, point);
}

function frame(bounds, maximum = 1) {
  const fitted = Math.min(maximum, (viewport.clientWidth - 28) / bounds.width, (viewport.clientHeight - 22) / bounds.height);
  setView(fitted, {x: bounds.x + bounds.width / 2, y: bounds.y + bounds.height / 2});
}

function fit() {
  if (graph) frame({x: 0, y: 0, width: graph.width, height: graph.height});
}

function focusActive() {
  if (!graph) return;
  const active = [...graph.nodes.values()].filter(box => {
    const tone = nodeElements.get(box.key).node.dataset.tone;
    return tone === "active" || tone === "alarm";
  });
  if (!active.length) return fit();
  const x = Math.min(...active.map(box => box.x)) - 24;
  const y = Math.min(...active.map(box => box.y)) - 24;
  const width = Math.max(...active.map(box => box.x + box.width)) - x + 24;
  const height = Math.max(...active.map(box => box.y + box.height)) - y + 24;
  frame({x, y, width, height}, 1.3);
}

function zoom(factor, x, y) {
  if (!graph) return;
  const next = Math.min(3, Math.max(Math.min(scale, .08), scale * factor));
  setView(next, pointAt(x, y), x, y);
}

function centerZoom(factor) {
  zoom(factor, viewport.clientWidth / 2, viewport.clientHeight / 2);
}

for (const button of document.querySelectorAll("[data-direction]")) {
  button.addEventListener("click", () => {
    direction = button.dataset.direction;
    for (const choice of document.querySelectorAll("[data-direction]")) {
      choice.setAttribute("aria-pressed", String(choice === button));
    }
    if (data) drawGraph();
    fit();
  });
}
for (const field of ["theme", "accent"]) {
  $(field).addEventListener("change", event => { document.documentElement.dataset[field] = event.target.value; });
}
$("fit").addEventListener("click", fit);
$("active").addEventListener("click", focusActive);
$("out").addEventListener("click", () => centerZoom(.8));
$("in").addEventListener("click", () => centerZoom(1.25));
$("all").addEventListener("click", () => {
  selected = null;
  if (data) {
    showSelection();
    showProcesses();
  }
});
viewport.addEventListener("wheel", event => {
  const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? viewport.clientHeight : 1;
  if (!event.ctrlKey) {
    if (event.shiftKey && !event.deltaX && event.deltaY) {
      event.preventDefault();
      viewport.scrollLeft += event.deltaY * unit;
    }
    return;
  }
  event.preventDefault();
  const box = viewport.getBoundingClientRect();
  const delta = Math.max(-180, Math.min(180, event.deltaY * unit));
  zoom(Math.exp(-delta / 420), event.clientX - box.left - viewport.clientLeft,
    event.clientY - box.top - viewport.clientTop);
}, {passive: false});
viewport.addEventListener("pointerdown", event => {
  if (event.pointerType === "touch" || event.button !== 0 || event.target.closest("button, [role=button]")) return;
  const box = viewport.getBoundingClientRect();
  const x = event.clientX - box.left - viewport.clientLeft;
  const y = event.clientY - box.top - viewport.clientTop;
  if (x >= viewport.clientWidth || y >= viewport.clientHeight) return;
  drag = {id: event.pointerId, x: event.clientX, y: event.clientY,
    left: viewport.scrollLeft, top: viewport.scrollTop};
  viewport.setPointerCapture(event.pointerId);
  viewport.setAttribute("data-dragging", "");
});
viewport.addEventListener("pointermove", event => {
  if (drag?.id !== event.pointerId) return;
  viewport.scrollTo(drag.left + drag.x - event.clientX, drag.top + drag.y - event.clientY);
});
viewport.addEventListener("lostpointercapture", () => {
  drag = null;
  viewport.removeAttribute("data-dragging");
});
new ResizeObserver(() => {
  if (graph && (origin.x * 2 !== viewport.clientWidth || origin.y * 2 !== viewport.clientHeight)) {
    centerOn(atCenter());
  }
}).observe(viewport);

async function poll() {
  let interval = 3_000;
  try {
    if (!topology) {
      const response = await fetch("topology.json", {signal: AbortSignal.timeout(4_000)});
      if (!response.ok) throw new Error("Topology unavailable");
      topology = await response.json();
    }
    const response = await fetch("state?since=" + revision, {signal: AbortSignal.timeout(4_000)});
    if (!response.ok) throw new Error("Run unavailable");
    const changed = response.status !== 204;
    if (changed) {
      data = await response.json();
      scopes = new Map([data.root, ...data.branches].map(scope => [scope.id, scope]));
      if (data.reset) operations.clear();
      for (const entry of data.operations) operations.set(entry.id, entry);
      revision = data.revision;
      drawGraph();
      showProcesses();
    }
    if (data) {
      if (changed || !connected) showStatus();
      connected = true;
      if (["preparing", "running", "starting"].includes(data.root.status)) interval = 1_000;
    }
  } catch {
    if (connected || !data) showStatus(true);
    connected = false;
  }
  window.setTimeout(poll, document.hidden ? 6_000 : interval);
}

window.setInterval(tickTimers, 1000);
poll();
