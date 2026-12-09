// Coordinates are measured along and across the chosen direction of flow.
const CHILD_HIDDEN = new Set(["snapshot", "publish", "release"]);
const PREFIX = ["snapshot", "preflight", "planner", "plan_evaluator", "delegate"];

export function topologyFor(scope, topology, child = false) {
  const definition = topology[scope.kind];
  const nodes = Object.fromEntries(Object.entries(definition.nodes).filter(([id]) => !child || !CHILD_HIDDEN.has(id)));
  if (child) nodes.end = "Candidate ready";
  const edges = definition.edges.filter(([from, to]) => nodes[from] && nodes[to]);
  const observed = scope.edges.map(([from, to]) => [from, to]);
  for (const id of [...Object.keys(scope.nodes), ...observed.flat()]) {
    if (id !== "__end__" && !nodes[id] && (!child || !CHILD_HIDDEN.has(id))) {
      nodes[id] = id.replaceAll("_", " ");
    }
  }
  const known = new Set(edges.map(([from, to]) => from + "/" + to));
  for (const [from, to] of observed) {
    if (nodes[from] && nodes[to] && !known.has(from + "/" + to)) edges.push([from, to]);
  }
  return {nodes, edges};
}

function trackFor(tracks, start, end) {
  let lane = tracks.findIndex(intervals => intervals.every(([left, right]) => right < start || left > end));
  if (lane < 0) {
    lane = tracks.length;
    tracks.push([]);
  }
  tracks[lane].push([start, end]);
  return lane;
}

export function layout(root, branches, expanded, definitions, direction) {
  const horizontal = direction === "LR";
  const flow = horizontal ? 184 : 112;
  const across = horizontal ? 234 : 336;
  const uHalf = horizontal ? 78 : 34;
  const vHalf = horizontal ? 34 : 78;
  const base = 26 + uHalf;
  const firstLane = vHalf + 124;
  const center = firstLane + (Math.max(1, branches.length) - 1) * across / 2;
  const nodes = new Map();
  const edges = [];
  const point = (u, v) => horizontal ? [u, v] : [v, u];
  const key = (scope, step) => scope + "/" + step;
  const measure = (box) => {
    const [x, y] = point(box.u, box.v);
    box.width = horizontal ? box.uHalf * 2 : box.vHalf * 2;
    box.height = horizontal ? box.vHalf * 2 : box.uHalf * 2;
    box.x = x - box.width / 2;
    box.y = y - box.height / 2;
  };
  function put(scope, step, name, index, v, branch = false) {
    const box = {
      key: key(scope, step), scope, step, name, u: base + index * flow, v,
      uHalf, vHalf, branch,
    };
    measure(box);
    nodes.set(box.key, box);
  }
  const product = root.kind === "product";
  const rootSpec = definitions.get(root.id);
  const childSpecs = branches.map(branch => definitions.get(branch.id));
  const longest = branches.reduce((count, branch, index) =>
    Math.max(count, expanded.has(branch.id) ? Object.keys(childSpecs[index].nodes).length : 0), 0);
  let rootIndex = 0;
  for (const [step, name] of Object.entries(rootSpec.nodes)) {
    if (product && step === "integrate" && branches.length) rootIndex += longest + 1;
    put(root.id, step, name, rootIndex++, center);
  }

  function route(scope, spec, rail) {
    const tracks = [];
    for (const [from, to, label] of spec.edges) {
      const start = nodes.get(key(scope, from));
      const end = nodes.get(key(scope, to));
      const returns = end.u <= start.u;
      const along = end.u - start.u === flow;
      let coordinates;
      let labelAt;
      if (along) {
        coordinates = [[start.u + start.uHalf, start.v], [end.u - end.uHalf, end.v]];
      } else {
        const out = start.u + (returns ? 16 : 9);
        const input = end.u - (returns ? 16 : 9);
        const index = trackFor(tracks, Math.min(out, input), Math.max(out, input));
        const v = rail - index * 10;
        coordinates = [[out, start.v - start.vHalf], [out, v], [input, v], [input, end.v - end.vHalf]];
        if (label === "Revise plan" || label === "Revise contract") {
          labelAt = point((out + input) / 2, v - 4);
        }
      }
      edges.push({scope, from, to, label, labelAt, returns, points: coordinates.map(([u, v]) => point(u, v))});
    }
  }
  route(root.id, rootSpec, product && branches.length ? 106 : center - vHalf - 16);

  function connect(scope, from, to, a, b, bridge, offset = 0) {
    const start = a.u + a.uHalf;
    const end = b.u - b.uHalf;
    const elbow = start + (end - start) * .5;
    const coordinates = [point(start, a.v + offset), point(elbow, a.v + offset),
      point(elbow, b.v + offset), point(end, b.v + offset)];
    edges.push({scope, from, to, bridge, points: coordinates});
  }

  for (const [index, branch] of branches.entries()) {
    const v = firstLane + index * across;
    const spec = childSpecs[index];
    const childStart = PREFIX.length;
    put(branch.id, "branch", branch.name, childStart, v, true);
    const assignment = nodes.get(key(branch.id, "branch"));
    let tail = assignment;
    if (expanded.has(branch.id)) {
      let position = childStart + 1;
      for (const [step, name] of Object.entries(spec.nodes)) {
        put(branch.id, step, name, position++, v);
      }
      route(branch.id, spec, v - vHalf - 16);
      connect(branch.id, "branch", "preflight", assignment, nodes.get(key(branch.id, "preflight")), "entry");
      tail = nodes.get(key(branch.id, "end"));
    }
    const delegate = nodes.get(key(root.id, "delegate"));
    const join = nodes.get(key(root.id, "integrate"));
    const offset = (index - (branches.length - 1) / 2) * Math.min(12, 38 / Math.max(1, branches.length - 1));
    connect(branch.id, "delegate", "branch", delegate, assignment, "dispatch", offset);
    connect(branch.id, tail.step, "integrate", tail, join, "join", offset);
  }

  const bounds = {
    width: Math.max(...[...nodes.values()].map(box => box.x + box.width)) + 30,
    height: Math.max(...[...nodes.values()].map(box => box.y + box.height)) + 30,
  };
  return {nodes, edges, ...bounds};
}
