// The store as a tree: a limb per project, a branch per page, a leaf per entry. Branches lead in; leaves open.
import {clamp, mix, upward, within} from "./graph-layout.js";
import {plant} from "./graph-paint.js";
import {LENS, look, namer} from "./graph-view.js";

const TYPES = {rule: "Rules", decision: "Decisions", gotcha: "Gotchas", section: "Sections", status: "Status",
               reference: "References", open_question: "Open questions", general: "Notes", artifact: "Artifacts"};
const BINS = 64;
const TICKS = 1000;  // of the timeline
const REPLAY = 9;  // seconds, whatever the store's size
const GROW = 1.6;  // seconds
const DAY = 86_400_000;

const graph = document.querySelector(".graph");
const $ = (selector) => graph.querySelector(selector);
const canvas = $("canvas");
const search = $("input[type=search]");
const slider = $(".graph-bars input");
const calm = matchMedia("(prefers-reduced-motion: reduce)");
const alone = Boolean(graph.closest("main.wide"));  // on a page with more on it, the wheel scrolls the page
const count = (n, one, many) => `${n.toLocaleString()} ${n === 1 ? one : many}`;

let store = null;  // {nodes, trunk, by, timed}
let tree = null;
let here = null;  // the node the tree is opened to
let over = null;
let found = null;  // what matches the search box
let on = null;  // the nodes that stand out, when not all do
let route = null;  // those, and everything between them and the trunk
let near = new Map();  // what the node pointed at, or opened to, is linked to, and why
const off = new Set();  // types hidden
let until = Infinity;  // the replay's place, as an index into store.timed
let playing = false;
let drag = null;
let view = null;
let visible = false;
let furthest = history.state?.step || 0;
const camera = {x: 0, y: 0, z: 0, dist: 1, yaw: 0, pitch: 0};
const aim = {...camera};
const mood = {any: 0, reach: 0};
let [frame, last] = [0, 0];

const alive = (n) => n.grown > 0.95 && !off.has(n.type);
const drawNames = namer($(".graph-names"), $(".graph-lines"), {follow, hover});
const say = (text) => { $(".graph-note").textContent = text; };

function read({nodes: drawn, edges}) {
  const trunk = {ref: "", title: "Everything", type: "root", entries: 0};
  const nodes = [trunk, ...drawn];
  const by = new Map(nodes.map((n) => [n.ref, n]));
  nodes.forEach((n, id) => {
    const stone = ["root", "project", "page"].includes(n.type);
    Object.assign(n, {id, stone, kids: [], near: [], href: n.ref ? `/ui/r/${n.ref}` : "#", grown: 0, glow: 1, route: 1,
                      point: 0});
  });
  for (const n of drawn) {
    n.up = by.get(n.parent) || trunk;
    n.up.kids.push(n);
  }
  for (const e of edges) {
    const [a, b] = [by.get(e.source), by.get(e.target)];
    const why = e.kind === "link" ? e.reasons.join("; ") : `Both mention ${e.reasons.join(", ")}`;
    a.near.push([b, why]);
    b.near.push([a, why]);
  }
  const timed = drawn.filter((n) => !n.stone).sort((a, b) => a.at.localeCompare(b.at));
  timed.forEach((n, i) => Object.assign(n, {rank: i, time: Date.parse(`${n.at.replace(" ", "T")}Z`)}));
  (function tally(n) {  // a page appears with the first thing on it, or when it was made
    const stones = n.kids.filter((k) => k.stone);
    stones.forEach(tally);
    n.total = stones.reduce((sum, k) => sum + k.total, n.entries);
    const made = timed.findIndex((e) => e.at >= n.at);
    n.rank = Math.min(n.kids.length || made < 0 ? timed.length - 1 : made, ...n.kids.map((k) => k.rank));
  })(trunk);
  store = {nodes, trunk, by, timed};
}

// The stylesheet's colours, in linear light.
function tint() {
  const linear = (name) => {
    canvas.style.color = `var(${name})`;
    return getComputedStyle(canvas).color.match(/[\d.]+/g).slice(0, 3).map((v) => (v / 255) ** 2.2);
  };
  tree.tint({
    bg: linear("--sf"), ink: linear("--ink"), link: linear("--ac"), core: linear("--n-core"),
    type: Object.fromEntries([...Object.keys(TYPES), "page", "project"].map((t) => [t, linear(`--n-${t}`)])),
  });
  wake();
}

function open() {
  tree = plant(canvas, store.trunk, store.nodes);
  if (!tree) throw new Error("The tree needs WebGL 2, which this browser doesn't offer.");
  tint();
  settle();
}

/* moving around */

// The address holds the place, so the browser's Back works too, and comes back here from a note.
function settle() {
  const {by, trunk, nodes, timed} = store;
  here = by.get(location.hash.slice(1)) || trunk;
  over = found = null;
  search.value = "";
  const path = upward(here).reverse();
  $(".crumbs").replaceChildren(...path.flatMap((n, i) => {
    const link = document.createElement(n === here ? "span" : "a");
    link.textContent = n.title;
    if (n !== here) Object.assign(link, {href: n.href, onclick: (e) => follow(n, e)});
    else link.className = "here";
    const slash = document.createElement("span");
    slash.className = "sep";
    slash.textContent = "/";
    return i ? [slash, link] : [link];
  }));
  $("[data-open]").hidden = here === trunk;
  $("[data-open]").href = here.href;
  const step = history.state?.step || 0;
  $('[data-go="-1"]').disabled = step === 0;
  $('[data-go="1"]').disabled = step >= furthest;
  const pages = nodes.filter((n) => n.type === "page").length;
  const cut = timed.length < trunk.total ? `, the newest ${timed.length.toLocaleString()} drawn` : "";
  const held = `${count(trunk.total, "entry", "entries")} on ${count(pages, "page", "pages")}${cut}`;
  say(trunk.total ? held : "The tree grows as notes are saved.");
  light();
  point();
}

function go(n) {
  if (!n || n === here) return;
  furthest = (history.state?.step || 0) + 1;
  history.pushState({step: furthest}, "", n === store.trunk ? location.pathname + location.search : `#${n.ref}`);
  settle();
}

function follow(n, e) {
  if (e.metaKey || e.ctrlKey || e.shiftKey || !n.stone || n === here) return;  // a link like any other
  e.preventDefault();
  go(n);
}

function light() {
  const {trunk} = store;
  const focus = over || here;
  near = new Map(focus.near);
  mood.reach = 0;
  tree.link(focus, [...near.keys()]);
  const open = here === trunk ? focus : here;
  on = found || (focus === trunk ? null : new Set([...within(open), ...within(focus), ...near.keys()]));
  route = on && new Set([...on].flatMap(upward));
  wake();
}

function hover(n) {
  if (n === over) return;
  over = n;
  canvas.style.cursor = n ? "pointer" : "";
  light();
}

// Points the camera at a node and everything beneath it, with space beside it for names.
function point(jump) {
  const {trunk} = store;
  const [w, h] = [canvas.clientWidth, canvas.clientHeight];
  const focus = found ? trunk : here.stone ? here : here.up;
  const points = within(focus).map((n) => n.p);
  if (focus === trunk) points.push(tree.plan.ground.p);
  else if (focus.kids.length < 3) points.push(mix(focus.p, focus.up.p, 0.35));
  const [xs, ys] = [0, 1].map((k) => points.map((p) => p[k]).sort((a, b) => a - b));
  const [wide, tall] = [Math.max(1.5, xs.at(-1) - xs[0]), Math.max(4, ys.at(-1) - ys[0])];
  const [left, right] = focus === trunk ? [75, 75] : [Math.min(70, w * 0.1), Math.min(290, w * 0.58)];
  const unit = h / 2 / LENS;
  aim.dist = Math.max(tall * unit / (h - 60), wide * unit / (w - left - right));
  aim.x = (xs.at(-1) + xs[0]) / 2 + (right - left) / 2 * aim.dist / unit;
  aim.y = (ys.at(-1) + ys[0]) / 2;
  aim.z = focus === trunk ? 0 : focus.p[2];
  if (jump) Object.assign(camera, aim, {dist: aim.dist * 1.18});
  wake();
}

/* drawing */

function wake() {
  if (frame || !visible || !tree) return;
  last = performance.now();
  frame = requestAnimationFrame(tick);
}

// Draws until nothing is left to move, then stops until something wakes it.
function tick(now) {
  frame = 0;
  const passed = clamp((now - last) / 1000, 0, 0.1);
  last = now;
  let moving = false;
  const ease = (from, to, rate = 4.2) => {
    if (calm.matches || Math.abs(to - from) < 5e-4) return to;
    moving = true;
    return from + (to - from) * (1 - Math.exp(-passed * rate));
  };
  const step = (from, to, seconds) => {
    if (calm.matches || from === to) return to;
    moving = true;
    return clamp(to, from - passed / seconds, from + passed / seconds);
  };
  for (const key of Object.keys(camera)) camera[key] = ease(camera[key], aim[key], drag ? 30 : 4.2);
  mood.any = ease(mood.any, on ? 1 : 0);
  mood.reach = step(mood.reach, 1, 0.8);
  if (playing) {
    moving = true;
    until += passed * store.timed.length / REPLAY;
    if (until >= store.timed.length - 1) [until, playing] = [Infinity, false];
    clock();
  }
  for (const n of store.nodes) {
    n.grown = step(n.grown, n.rank <= until && !off.has(n.type) ? 1 : 0, GROW);
    n.glow = ease(n.glow, !on || on.has(n) ? 1 : 0);
    n.route = ease(n.route, !on || route.has(n) ? 1 : 0);
    n.point = ease(n.point, n === over || (n === here && !n.stone) ? 1 : 0, 12);
  }
  const [w, h] = [canvas.clientWidth, canvas.clientHeight];
  view = look(camera, w, h);
  tree.draw(view, mood);
  drawNames(view, {...store, plan: tree.plan, here: found ? store.trunk : here, over, found, near, alive});
  if (moving && visible) frame = requestAnimationFrame(tick);
}

/* the store over time */

function clock() {
  const {timed} = store;
  const [first, final] = [timed[0].time, timed.at(-1).time];
  const at = Math.min(timed.length - 1, Math.max(0, Math.floor(until)));
  const part = until === Infinity ? 1 : (timed[at].time - first) / (final - first || 1);
  const time = final - first < 2 * DAY ? {hour: "numeric", minute: "2-digit"} : {year: "numeric"};
  const day = new Date(timed[at].time).toLocaleString([], {day: "numeric", month: "short", ...time});
  slider.value = part * TICKS;
  $(".graph-time output").textContent = `${count(at + 1, "entry", "entries")} by ${day}`;
  slider.setAttribute("aria-valuetext", $(".graph-time output").textContent);
  $(".graph-bars i").style.left = `${part * 100}%`;
  graph.querySelectorAll(".graph-bars span").forEach((bar, i) => bar.classList.toggle("later", i / BINS > part));
  $("[data-replay]").textContent = playing ? "Stop" : "Replay";
}

function timeline() {
  const {timed} = store;
  if (timed.length < 2) return;
  const [first, final] = [timed[0].time, timed.at(-1).time];
  const bins = Array(BINS).fill(0);
  for (const n of timed) bins[Math.min(BINS - 1, Math.floor((n.time - first) / (final - first || 1) * BINS))]++;
  const most = Math.max(...bins);
  slider.max = TICKS;
  slider.before(...bins.map((held) => {
    const bar = document.createElement("span");
    bar.style.height = `${held ? 14 + 86 * Math.sqrt(held / most) : 0}%`;
    return bar;
  }), document.createElement("i"));
  $(".graph-time").hidden = false;
  clock();
  $("[data-replay]").onclick = () => {
    playing = !playing;
    until = playing ? 0 : Infinity;
    clock();
    wake();
  };
  slider.oninput = () => {
    const at = first + slider.value / TICKS * (final - first);
    playing = false;
    until = +slider.value === TICKS ? Infinity : timed.findLastIndex((n) => n.time <= at);
    clock();
    wake();
  };
}

function types() {
  $(".graph-types").replaceChildren(...Object.entries(TYPES).flatMap(([type, label]) => {
    const held = store.nodes.filter((n) => n.type === type).length;
    if (!held) return [];
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = `${label} ${held.toLocaleString()}`;
    button.style.setProperty("--tone", `var(--n-${type})`);
    button.setAttribute("aria-pressed", "true");
    button.onclick = () => {
      if (!off.delete(type)) off.add(type);
      button.setAttribute("aria-pressed", String(!off.has(type)));
      wake();
    };
    return [button];
  }));
}

/* the pointer, the keyboard and the search box */

function hit({offsetX, offsetY}) {
  let [best, closest] = [null, 1];
  for (const n of store.nodes) {
    if (n === store.trunk || !alive(n)) continue;
    const q = view.spot(n.p);
    const far = Math.hypot(q.x - offsetX, q.y - offsetY) / (n.stone ? 20 : 14);
    if (far < closest) [best, closest] = [n, far];
  }
  return best;
}

function handle() {
  const pick = (n, e) => {
    if (e.metaKey || e.ctrlKey) window.open(n.href);
    else if (n.stone && n !== here) go(n);
    else location.assign(n.href);
  };
  canvas.onpointerdown = (e) => {
    drag = {x: e.clientX, y: e.clientY, far: 0};
    canvas.setPointerCapture(e.pointerId);
  };
  canvas.onpointermove = (e) => {
    if (drag) {
      const [dx, dy] = [e.clientX - drag.x, e.clientY - drag.y];
      const unit = 2 * LENS * camera.dist / canvas.clientHeight;
      drag = {x: e.clientX, y: e.clientY, far: drag.far + Math.hypot(dx, dy)};
      aim.x -= dx * unit;
      aim.y += dy * unit;
    } else if (view) hover(hit(e));
    wake();
  };
  canvas.onpointerup = (e) => {
    const picked = drag?.far < 5 && view && hit(e);
    drag = null;
    if (picked) pick(picked, e);
  };
  canvas.onpointercancel = () => { drag = null; };
  canvas.onpointerleave = () => hover(null);
  $(".graph-stage").onpointermove = (e) => {  // turns a little with the pointer, which shows the tree's depth
    if (calm.matches || e.pointerType === "touch") return;
    const box = canvas.getBoundingClientRect();
    aim.yaw = ((e.clientX - box.x) / box.width - 0.5) * 0.32;
    aim.pitch = ((e.clientY - box.y) / box.height - 0.5) * 0.2;
    wake();
  };
  canvas.addEventListener("wheel", (e) => {
    if (!alone && !e.ctrlKey) return;  // a pinch arrives as a wheel with ctrl
    e.preventDefault();
    const dist = clamp(aim.dist * Math.exp(e.deltaY * (e.ctrlKey ? 0.01 : 0.0014)), 2, 400);
    const unit = 2 * LENS / canvas.clientHeight * (aim.dist - dist);
    aim.x += (e.offsetX - canvas.clientWidth / 2) * unit;
    aim.y -= (e.offsetY - canvas.clientHeight / 2) * unit;
    aim.dist = dist;
    wake();
  }, {passive: false});
  canvas.onkeydown = (e) => {
    const beside = (by) => {
      const row = here.up ? here.up.kids.filter((n) => n.stone === here.stone).sort((a, b) => b.p[1] - a.p[1]) : [];
      return row[row.indexOf(here) + by];
    };
    const to = {ArrowRight: () => here.kids[0], ArrowLeft: () => here.up, Escape: () => here.up,
                ArrowUp: () => beside(-1), ArrowDown: () => beside(1)}[e.key];
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "Enter" && here !== store.trunk) location.assign(here.href);
    if (!to) return;
    e.preventDefault();
    go(to());
  };
  search.oninput = () => {
    const words = search.value.toLowerCase().split(/\s+/).filter(Boolean);
    if (!words.length) return settle();
    found = new Set(store.nodes.filter((n) => n.ref && words.every((w) => n.title.toLowerCase().includes(w))));
    say(count(found.size, "title matches", "titles match"));
    light();
    point();
  };
  search.onkeydown = (e) => {  // to the smallest branch that holds every match
    if (e.key !== "Enter" || !found?.size) return;
    go([...found].map(upward).reduce((line, other) => line.filter((n) => other.includes(n)))[0]);
  };
  graph.querySelectorAll("[data-go]").forEach((b) => { b.onclick = () => history.go(+b.dataset.go); });
  addEventListener("popstate", settle);
}

async function start() {
  const response = await fetch("/ui/graph.json");
  if (!response.ok || response.redirected) throw new Error("Couldn't load the tree; reload the page.");
  read(await response.json());
  types();
  open();
  point(true);
  timeline();
  handle();
  new MutationObserver(tint).observe(document.documentElement, {attributeFilter: ["class"]});
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", tint);
  new ResizeObserver(() => point()).observe(canvas);
  canvas.addEventListener("webglcontextlost", (e) => e.preventDefault());
  canvas.addEventListener("webglcontextrestored", open);
}

if (graph) {
  let started = false;
  new IntersectionObserver(([seen]) => {  // it grows when first seen, and rests when out of sight
    visible = seen.isIntersecting;
    wake();
    if (!visible || started) return;
    started = true;
    start().catch((err) => {
      console.error(err);
      say(err.message);
    });
  }).observe(canvas);
}
