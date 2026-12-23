// The camera, and the names it keeps beside what they name.
import {add, dot, within} from "./graph-layout.js";

export const LENS = Math.tan(0.17);  // half the field of view, narrow so distance barely changes size
const SVG = "http://www.w3.org/2000/svg";
const BAND = 16;  // the height of a name

export function look({x, y, z, dist, yaw, pitch}, w, h) {
  const [cy, sy, cp, sp] = [Math.cos(yaw), Math.sin(yaw), Math.cos(pitch), Math.sin(pitch)];
  const back = [sy * cp, sp, cy * cp];
  const eye = add([x, y, z], back, dist);
  const [near, far] = [dist * 0.25, dist * 2.2 + 12];
  const right = [cy, 0, -sy].map((v) => v * h / w / LENS);
  const up = [-sy * sp, cp, -cy * sp].map((v) => v / LENS);
  const [a, b] = [(far + near) / (far - near), 2 * far * near / (far - near)];
  const rows = [[...right, -dot(right, eye)], [...up, -dot(up, eye)],
                [...back.map((v) => -v * a), dot(back, eye) * a - b], [...back.map((v) => -v), dot(back, eye)]];
  return {
    w, h, mvp: new Float32Array([0, 1, 2, 3].flatMap((k) => rows.map((r) => r[k]))),
    spot(p) {  // in pixels, with how many of them one unit takes there
      const [cx, cy_, , cw] = rows.map((r) => dot(r, p) + r[3]);
      return {x: (cx / cw + 1) / 2 * w, y: (1 - cy_ / cw) / 2 * h, scale: h / 2 / LENS / cw};
    },
  };
}

// Returns what draws the names for a view.
export function namer(box, lines, {follow, hover}) {
  const tags = new Map();
  let shown = new Set();

  function tag(n, here) {
    let t = tags.get(n);
    if (!t) {
      const link = document.createElement("a");
      Object.assign(link, {href: n.href, tabIndex: -1, onclick: (e) => follow(n, e), onpointerenter: () => hover(n),
                           onpointerleave: () => hover(null)});
      link.textContent = n.title.length > 32 ? `${n.title.slice(0, 31).trimEnd()}…` : n.title;
      if (n.stone || n.draft) {
        const note = document.createElement("small");
        note.textContent = n.draft ? "draft" : n.total.toLocaleString() + (n.inject ? ", every session" : "");
        note.className = n.draft ? "draft" : "";
        link.append(note);
      }
      box.append(link);
      tags.set(n, t = {link});
    }
    const kind = n === here ? "here" : n.type;
    if (t.link.dataset.kind !== kind) {
      t.link.dataset.kind = kind;
      t.wide = t.link.offsetWidth;
    }
    return t;
  }

  function draw(view, {nodes, trunk, plan, here, over, found, near, alive}) {
    const now = new Set();
    const taken = Array.from({length: Math.ceil(view.h / BAND) + 1}, () => []);  // boxes, by the bands they cross
    const take = (left, top, right, bottom) => {
      const end = Math.min(taken.length - 1, Math.floor(bottom / BAND));
      for (let band = Math.max(0, Math.floor(top / BAND)); band <= end; band++) {
        taken[band].push([left, top, right, bottom]);
      }
    };
    const block = (q, r) => take(q.x - r, q.y - r, q.x + r, q.y + r);
    const put = (n, x, y, opacity = 1) => {
      const {link, wide} = tag(n, here);
      link.style.transform = `translate(${x.toFixed(1)}px, ${(y - 10).toFixed(1)}px)`;
      link.style.opacity = opacity;
      link.title = near.get(n) || (n.title.length > 32 ? n.title : "");
      link.classList.add("shown");
      now.add(n);
      take(x - 4, y - 8, x + wide + 4, y + 8);
    };
    const clear = (x, y, w) => x > 4 && x + w < view.w - 4 && y > 12 && y < view.h - 12
      && [y - 8, y + 8].every((edge) => !taken[Math.floor(edge / BAND)].some(
        ([left, top, right, bottom]) => x - 4 < right && x + w + 4 > left && y - 8 < bottom && y + 8 > top));
    const beside = (n, opacity) => {  // the closest place free of other names, limbs and dots
      if (now.has(n) || !alive(n)) return;
      const {wide} = tag(n, here);
      const last = n.stone && n.ends;
      const q = view.spot(last && n.total ? n.tip : n.p);
      const places = [];
      if (last && n.total) places.push(...[0, -7, 7].map((dy) => [q.x + 10, q.y + dy]));
      else {
        for (const gap of last ? [14] : [14, 24, 36, 50]) {
          for (const dy of last ? [0, -7, 7] : [0, -12, 12, -24, 24, -36, 36, -48, 48]) {
            places.push([q.x + gap, q.y + dy], [q.x - wide - gap, q.y + dy]);
          }
        }
        for (const dy of last ? [] : [24, -24, 34, -34, 46, -46]) {
          places.push(...[0.5, 0.8, 0.2].map((part) => [q.x - wide * part, q.y + dy]));
        }
      }
      const free = places.find(([x, y]) => clear(x, y, wide));
      if (free) put(n, ...free, opacity);
      else if (n.type === "project" || n === over) put(n, q.x + 14, q.y, opacity);
    };

    const paths = [];
    const focus = here.stone ? here : here.up;
    if (nodes.length < 900) nodes.filter((n) => n !== trunk && alive(n)).forEach((n) => block(view.spot(n.p), 5));
    for (const p of plan.limbs.flatMap((l) => l.path.map((at) => ({at, thick: l.thick})))) {
      const q = view.spot(p.at);
      block(q, Math.max(2, p.thick * q.scale * 0.8));
    }
    if (focus !== trunk) {
      const q = view.spot(focus.p);
      const {wide} = tag(focus, here);
      const x = focus.ends && focus.total ? q.x - wide - 6 : Math.min(q.x + 18, view.w - wide - 8);
      put(focus, x, q.y + 17 + focus.thick * q.scale);
      paths.push(...column(view, focus, {here, over, alive, put}));
    }
    if (found) [...found].slice(0, 40).forEach((n) => beside(n, 1));
    const pages = within(focus).filter((n) => n.stone && n !== focus);
    focus.kids.filter((n) => n.stone).forEach((n) => beside(n, 1));
    if (!found) {
      pages.filter((n) => pages.length < 100 || n.total > focus.total * 0.012).sort((a, b) => b.total - a.total)
        .slice(0, 60).forEach((n) => beside(n, 0.75));
    }
    if (focus.up) beside(focus.up, 0.7);
    if (over) beside(over, 1);
    near.forEach((_, n) => beside(n, 0.9));

    for (const n of shown) {
      if (now.has(n)) continue;
      const {link} = tags.get(n);
      link.style.opacity = 0;
      link.classList.remove("shown");
    }
    shown = now;
    while (lines.children.length < paths.length) lines.append(document.createElementNS(SVG, "path"));
    [...lines.children].forEach((line, i) => {
      line.setAttribute("d", paths[i]?.d || "");
      line.setAttribute("class", paths[i]?.on ? "on" : "");
    });
  }

  // The entries on the open page, named in one column with a line to each. Returns the lines.
  function column(view, focus, {here, over, alive, put}) {
    const items = focus.kids.filter((n) => alive(n) && !n.stone)
      .map((n) => ({n, q: view.spot(n.p), wide: tag(n, here).wide})).sort((a, b) => a.q.y - b.q.y);
    const step = Math.min(24, (view.h - 20) / items.length);
    if (!items.length || step < 13) return [];
    const [top, bottom] = [14, view.h - 14];
    const ys = items.map((i) => i.q.y);
    for (let k = 1; k < ys.length; k++) ys[k] = Math.max(ys[k], ys[k - 1] + step);
    const drift = (items.reduce((sum, i) => sum + i.q.y, 0) - ys.reduce((sum, y) => sum + y, 0)) / ys.length;
    const shift = Math.max(top - ys[0], Math.min(bottom - ys[ys.length - 1], drift));
    const edge = Math.max(...items.map(({q}) => q.x + 28));
    return items.map(({n, q, wide}, k) => {
      const x = Math.min(edge, view.w - wide - 8);
      const y = ys[k] + shift;
      const bend = Math.min(x - 7, Math.max(q.x, x - 26));
      put(n, x, y, n === here || n === over || here.stone ? 1 : 0.6);
      const [fromX, fromY, toX, toY, end] = [q.x, q.y, bend, y, x - 7].map((v) => v.toFixed(1));
      return {on: n === over || n === here, d: `M${fromX} ${fromY}L${toX} ${toY}H${end}`};
    });
  }

  return draw;
}
