// Where everything on the tree sits. It grows left to right: a trunk, a limb per project and page, a leaf per entry.
export const clamp = (x, low, high) => Math.min(high, Math.max(low, x));
export const add = (a, b, k = 1) => [a[0] + b[0] * k, a[1] + b[1] * k, a[2] + b[2] * k];
export const sub = (a, b) => add(a, b, -1);
export const mix = (a, b, t) => add(a, sub(b, a), t);
export const size = (a) => Math.hypot(a[0], a[1], a[2]);
export const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
export const ease = (u) => u * u * (3 - 2 * u);
export const within = (n) => [n, ...n.kids.flatMap(within)];
export const upward = (n) => (n ? [n, ...upward(n.up)] : []);
export const unit = (a) => add([0, 0, 0], a, 1 / (size(a) || 1));

const LEAF = {arc: 2.5, least: 0.85, first: 0.34, ring: 0.21, gap: 0.185};
const ALONG = [1, 0, 0];
const BUD = 0.42;  // the height a page with nothing on it takes

function chance(text) {  // the same number for the same text, so the tree never reshuffles
  let h = 2166136261;
  for (const c of text) h = Math.imul(h ^ c.charCodeAt(0), 16777619);
  return ((h ^ (h >>> 13)) >>> 0) % 9973 / 9973;
}

function lattice(x, y, z) {
  let h = Math.imul(x, 374761393) ^ Math.imul(y, 668265263) ^ Math.imul(z, 1440662683);
  h = Math.imul(h ^ (h >>> 13), 1274126177);
  return ((h ^ (h >>> 16)) >>> 0) / 2147483648 - 1;
}

function noise(x, y, z) {
  const [i, j, k] = [Math.floor(x), Math.floor(y), Math.floor(z)];
  const [u, v, w] = [x - i, y - j, z - k].map(ease);
  const row = (b, d) => lattice(i, j + b, k + d) * (1 - u) + lattice(i + 1, j + b, k + d) * u;
  return (row(0, 0) * (1 - v) + row(1, 0) * v) * (1 - w) + (row(0, 1) * (1 - v) + row(1, 1) * v) * w;
}

// Leaves in arcs around the end of a limb. A fuller page grows longer rather than wider, so a big store still packs.
function spray(entries) {
  const arc = clamp(LEAF.arc - 0.42 * Math.log2(Math.max(1, entries.length / 14)), LEAF.least, LEAF.arc);
  const leaves = [];
  let radius = LEAF.first;
  while (leaves.length < entries.length) {
    const count = Math.min(Math.floor(arc * radius / LEAF.gap) + 1, entries.length - leaves.length);
    const spread = Math.min(arc, (count - 1) * LEAF.gap / radius * 1.25);
    for (let i = 0; i < count; i++) {
      const angle = count === 1 ? 0 : (i / (count - 1) - 0.5) * spread;
      leaves.push({node: entries[leaves.length], angle, radius});
    }
    radius += LEAF.ring;
  }
  const far = radius - LEAF.ring;
  return {leaves, far, tall: Math.max(0.5, 2 * far * Math.sin(arc / 2) * Math.min(1, entries.length / 5) + BUD)};
}

export function layout(root) {
  const limbs = [];
  const limb = (node, up, rest = {}) => {
    const made = {node, up, level: up ? up.level + 1 : 0, kids: [], spray: null, ...rest};
    limbs.push(made);
    return made;
  };
  const branch = (node, up) => {
    const made = limb(node, up);
    const entries = node.kids.filter((k) => !k.stone);
    made.kids = node.kids.filter((k) => k.stone).map((k) => branch(k, made));
    if (entries.length && made.kids.length) made.kids.push(limb(node, made, {spray: spray(entries), own: true}));
    else if (entries.length) made.spray = spray(entries);
    return made;
  };
  const trunk = branch(root, null);

  // In a big store neighbouring pages end at different distances, so their leaves interleave.
  const ends = limbs.filter((l) => !l.kids.length);
  const tiers = clamp(Math.round(Math.sqrt(ends.length / 24)), 1, 5);
  ends.forEach((l, i) => { l.late = i % tiers / tiers * 0.95; });
  const need = (l) => {
    const own = (l.spray ? l.spray.tall : BUD) / (l.kids.length ? 1 : tiers ** 0.8);
    l.need = Math.max(own, l.kids.reduce((sum, k) => sum + need(k), 0));
    return l.need;
  };
  const height = need(trunk);
  const step = Math.max(1.75, height * 0.19);

  let index = 0;
  const leaves = [];
  (function put(l, y, tall) {
    const deep = l.up ? l.up.p[2] + (chance(l.node.ref + l.level) - 0.5) * 0.8 : 0;
    l.p = [(l.level + (l.late || 0)) * step, y, deep];
    l.lo = index;
    for (const leaf of l.spray ? [...l.spray.leaves].sort((a, b) => a.angle - b.angle) : []) {
      const [c, s] = [Math.cos(leaf.angle), Math.sin(leaf.angle)];
      const at = add(l.p, [c * leaf.radius, -s * leaf.radius, (chance(leaf.node.ref) - 0.5) * 0.3]);
      leaves.push({node: leaf.node, limb: l, at: index++, p: at, out: [c, -s, 0]});
    }
    const sum = l.kids.reduce((total, k) => total + k.need, 0);
    let top = y + tall / 2;
    for (const k of l.kids) {
      const share = tall * k.need / sum;
      put(k, top - share / 2, share);
      top -= share;
    }
    l.hi = index;
  })(trunk, 0, height);

  const ground = {p: [-step * 0.8, 0, 0], lo: 0, hi: index};
  return {limbs, leaves, ground, step, total: index};
}

function hermite(a, da, b, db, m, u) {
  const [u2, u3] = [u * u, u * u * u];
  const [p, q, r, s] = [2 * u3 - 3 * u2 + 1, (u3 - 2 * u2 + u) * m, 3 * u2 - 2 * u3, (u3 - u2) * m];
  return [0, 1, 2].map((k) => p * a[k] + q * da[k] + r * b[k] + s * db[k]);
}

// How limbs bend and how thick they are. An entry keeps its place in the cross-section from trunk to leaf.
export function shape(plan) {
  const count = (l) => Math.max(1e-6, l.hi - l.lo);
  const thick = 0.029 * Math.min(2.6, Math.sqrt(plan.step / 1.5));
  const radius = (l) => thick * Math.sqrt(Math.max(1, count(l))) * (l === plan.ground ? 1.25 : 1);
  const across = (l, index) => ((index - l.lo) / count(l) - 0.5) * 2;  // -1 at the limb's top edge, 1 at its bottom
  const bend = (p) => {
    const [x, y, z] = p.map((v) => v * 1.25 / plan.step);
    return add(p, [noise(x + 7, y, z), noise(x, y + 19, z), noise(x, y, z + 31)], 0.02 * plan.step);
  };
  const path = (from, to, out, pull) => {
    const long = size(sub(to, from)) * pull;
    return (u) => hermite(from, ALONG, to, out, long, u);
  };
  return {
    radius, across, bend,
    limb(l) {  // from the limb's share of its parent to its own centre
      const up = l.up || plan.ground;
      const [mid, wide] = [across(up, (l.lo + l.hi) / 2), radius(up)];
      return {up, mid, wide, at: path(add(up.p, [0, -mid * wide, 0]), l.p, ALONG, 1.05)};
    },
    twig: ({limb, p, out}, down, lift) => ({at: path(add(limb.p, [0, -down, lift]), p, out, 0.75)}),
  };
}
