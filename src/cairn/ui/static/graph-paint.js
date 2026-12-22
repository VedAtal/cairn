// Draws the tree: a bundle of strands per entry, from the trunk to its leaf, and a mark for every node.
import {context} from "./graph-gl.js";
import {add, clamp, dot, ease, layout, mix, shape, size, sub, unit, upward} from "./graph-layout.js";
import {LENS} from "./graph-view.js";

const POINTS = 88;  // along a strand
const COLUMNS = 14;  // strands per row of their table
const WIDE = 128;  // nodes per row of theirs
const LINKS = 40;
const EACH = 16;  // strands per entry, fewer in a big store
const LIGHT = unit([-0.35, 0.78, 0.55]);

const NODE = `ivec2 at(int id, int row, int rows) { return ivec2(id % ${WIDE}, id / ${WIDE} + row * rows); }`;
const INK = "vec4 shown(vec3 c, float cover) { return vec4(pow(max(c, 0.), vec3(1. / 2.2)) * cover, cover); }";
// A line's ends in clip space give the direction to widen it in.
const RIBBON = `
vec4 widen(vec3 p, vec3 along, float side, float width, float least) {
  vec4 c = mvp * vec4(p, 1.), d = mvp * vec4(p + along * .01, 1.);
  vec2 way = normalize((d.xy / d.w - c.xy / c.w) * res + 1e-6);
  c.xy += vec2(-way.y, way.x) * side * max(width * px / c.w, least) / res * 2. * c.w;
  return c;
}`;

const STRAND = [`
uniform sampler2D points, facts, state, look;
uniform mat4 mvp;
uniform vec2 res;
uniform float px, rows;
out vec3 hue;
out float side, t, lit, grown, tone, bud, shade;
${NODE}${RIBBON}
void main() {
  int strand = gl_InstanceID, k = gl_VertexID >> 1;
  ivec2 first = ivec2(strand % ${COLUMNS} * ${POINTS}, strand / ${COLUMNS});
  vec4 a = texelFetch(points, first + ivec2(k, 0), 0);
  vec3 next = texelFetch(points, first + ivec2(min(k + 1, ${POINTS - 1}), 0), 0).xyz;
  vec3 last = texelFetch(points, first + ivec2(max(k - 1, 0), 0), 0).xyz;
  vec4 fact = texelFetch(facts, ivec2(strand % ${COLUMNS}, strand / ${COLUMNS}), 0);
  int id = int(fact.x + .5);
  vec4 now = texelFetch(state, at(id, 0, int(rows)), 0);
  hue = texelFetch(look, at(id, 1, int(rows)), 0).rgb;
  lit = now.x;
  grown = now.y;
  tone = fact.y;
  bud = fact.z;
  shade = floor(a.w) / 63.;  // packed with the strand's width
  side = float(gl_VertexID & 1) * 2. - 1.;
  t = float(k) / ${POINTS - 1}.;
  gl_Position = widen(a.xyz, normalize(next - last + 1e-7), side, fract(a.w) * .0176 * mix(1., .55, t), .58);
}`, `
in vec3 hue;
in float side, t, lit, grown, tone, bud, shade;
uniform vec3 bg, core;
uniform float any;
out vec4 o;
${INK}
void main() {
  if (t > grown) discard;
  float bulge = sqrt(max(0., 1. - side * side));
  vec3 c = mix(core, hue, .30 + .70 * smoothstep(.08, .8, t));
  c *= (.34 + .74 * shade) * (.80 + .36 * tone) * (.72 + .28 * bulge);
  c = mix(bg, c, mix(smoothstep(0., .05, t), .55, bud));
  o = shown(mix(c, bg, any * (1. - lit) * .86), 1.);
}`];

const MARK = [`
uniform sampler2D look, state;
uniform mat4 mvp;
uniform vec2 res;
uniform float px, any, rows;
out vec2 q;
out vec3 col;
out float stone, point, fade;
${NODE}
void main() {
  int id = gl_InstanceID;
  vec4 p = texelFetch(look, at(id, 0, int(rows)), 0), kind = texelFetch(look, at(id, 1, int(rows)), 0);
  vec4 now = texelFetch(state, at(id, 0, int(rows)), 0);
  q = vec2(gl_VertexID & 1, gl_VertexID >> 1) * 2. - 1.;
  col = kind.rgb;
  stone = kind.a;
  point = now.z;
  fade = any * (1. - (stone > .5 ? now.w : now.x));
  vec4 c = mvp * vec4(p.xy, p.z + .03, 1.);
  float w = clamp(p.w * px / c.w * (1. + .45 * point), 1.1, res.y * (stone > .5 ? .0068 : .0115)) * 1.25;
  c.xy += q * w * smoothstep(.9, 1., now.y) / res * 2. * c.w;
  gl_Position = c;
}`, `
in vec2 q;
in vec3 col;
in float stone, point, fade;
uniform vec3 bg, ink;
out vec4 o;
${INK}
void main() {
  float r = length(q) * 1.25, e = fwidth(r) * .9, cover = smoothstep(1. + e, 1. - e, r);
  if (cover < .01) discard;
  vec3 c = col;
  if (stone > .5) c = mix(mix(bg, ink, .55), col, smoothstep(.62 + e, .62 - e, r));
  o = shown(mix(mix(c, ink, point * smoothstep(.72, .86, r)), bg, fade * .84), cover);
}`];

const LINK = [`
uniform sampler2D points;
uniform mat4 mvp;
uniform vec2 res;
uniform float px;
out float side, t;
${RIBBON}
void main() {
  int k = gl_VertexID >> 1;
  side = float(gl_VertexID & 1) * 2. - 1.;
  t = float(k) / ${POINTS - 1}.;
  vec3 next = texelFetch(points, ivec2(min(k + 1, ${POINTS - 1}), gl_InstanceID), 0).xyz;
  vec3 last = texelFetch(points, ivec2(max(k - 1, 0), gl_InstanceID), 0).xyz;
  gl_Position = widen(texelFetch(points, ivec2(k, gl_InstanceID), 0).xyz, normalize(next - last), side, .006, 1.3);
}`, `
in float side, t;
uniform vec3 link;
uniform float reach;
out vec4 o;
${INK}
void main() {
  o = shown(link, (1. - side * side) * step(t, reach) * smoothstep(.30, .24, abs(fract(t * 26.) - .5)));
}`];

function random(seed) {
  let s = seed;
  return () => {
    s = Math.imul(s ^ (s >>> 15), 1 | s);
    s ^= s + Math.imul(s ^ (s >>> 7), 61 | s);
    return ((s ^ (s >>> 14)) >>> 0) / 4294967296;
  };
}

// Every entry is the same few strands all the way from trunk to leaf, so a limb is exactly the entries it holds.
function strands(plan, form) {
  const next = random(5);
  const each = clamp(Math.round(200 * EACH / Math.max(1, plan.total)), 1, EACH);
  const buds = plan.limbs.filter((l) => l.up && !l.own && !l.kids.length && !l.spray);
  const count = plan.leaves.length * each + buds.length;
  const rows = Math.max(1, Math.ceil(count / COLUMNS));
  const points = new Float32Array(POINTS * COLUMNS * rows * 4);
  const facts = new Float32Array(COLUMNS * rows * 4);
  let made = 0;

  function lay(line, shades, width, id, bud) {  // resampled, closer together near the leaf, where it bends most
    const far = [0];
    for (let i = 1; i < line.length; i++) far.push(far[i - 1] + size(sub(line[i], line[i - 1])));
    let c = 0;
    for (let i = 0; i < POINTS; i++) {
      const at = (1 - (1 - i / (POINTS - 1)) ** 1.7) * far[far.length - 1];
      while (c < far.length - 2 && far[c + 1] < at) c++;
      const t = clamp((at - far[c]) / (far[c + 1] - far[c] || 1), 0, 1);
      const shade = Math.floor(clamp(shades[c] + (shades[c + 1] - shades[c]) * t, 0, 1) * 63);
      points.set([...mix(line[c], line[c + 1], t), shade + width * 0.5], (made * POINTS + i) * 4);
    }
    facts.set([id, next(), bud], made * 4);
    made++;
  }

  for (const leaf of plan.leaves) {
    const chain = upward(leaf.limb).reverse();
    for (let copy = 0; copy < each; copy++) {
      const index = leaf.at + (copy + 0.5) / each;
      const depth = next() * 2 - 1;
      const loose = [next() - 0.5, next() - 0.5, 0];
      const section = (l) => {
        const s = clamp(form.across(l, index), -1, 1);
        return [s * form.radius(l), depth * Math.sqrt(1 - s * s) * form.radius(l)];
      };
      const [line, shades] = [[], []];
      for (const l of chain) {
        const limb = form.limb(l);
        const [from, to] = [section(limb.up), section(l)];
        from[0] -= limb.mid * limb.wide;
        for (let i = line.length ? 1 : 0; i <= 26; i++) {
          const u = i / 26;
          const [across, deep] = [0, 1].map((k) => from[k] + (to[k] - from[k]) * ease(u));
          const way = unit(sub(limb.at(Math.min(1, u + 0.02)), limb.at(Math.max(0, u - 0.02))));
          const side = [way[1], -way[0], 0];
          const p = add(add(limb.at(u), side, across), [0, 0, 1], deep);
          line.push(form.bend(add(p, loose, 0.012 * Math.sin(Math.PI * u))));
          const out = unit([side[0] * across, side[1] * across, Math.abs(deep) + form.radius(l) * 0.35]);
          shades.push(dot(out, LIGHT) * 0.5 + 0.5);
        }
      }
      const [s, z] = section(leaf.limb);
      const twig = form.twig(leaf, s, z);
      const last = shades[shades.length - 1];
      for (let i = 1; i <= 26; i++) {
        line.push(mix(form.bend(twig.at(i / 26)), leaf.p, i / 26));
        shades.push(last + (0.65 - last) * i / 26);
      }
      lay(line, shades, 0.55 + 0.6 * next(), leaf.node.id, 0);
    }
  }
  for (const l of buds) {
    const limb = form.limb(l);
    const line = Array.from({length: 31}, (_, i) => form.bend(limb.at(i / 30)));
    lay(line, line.map(() => 0.4), 0.6, l.node.id, 1);
  }
  return {points, facts, rows, count};
}

// Lays the tree out, gives each node its place on it, and returns what draws it; null without WebGL 2.
export function plant(canvas, root, nodes) {
  const made = context(canvas);
  if (!made) return null;
  const {gl, program, table} = made;
  const [strand, mark, line] = [STRAND, MARK, LINK].map((shaders) => program(...shaders));
  const plan = layout(root);
  const form = shape(plan);
  const bundle = strands(plan, form);
  const points = table(POINTS * COLUMNS, bundle.rows, bundle.points);
  const facts = table(COLUMNS, bundle.rows, bundle.facts);

  for (const l of plan.limbs) {
    const {at} = form.limb(l);
    l.path = Array.from({length: 12}, (_, i) => form.bend(at((i + 0.5) / 12)));
    l.thick = form.radius(l);
    if (l.own) continue;
    const p = form.bend(l.p);
    Object.assign(l.node, {p, ends: !l.kids.length, thick: l.thick,
                           tip: l.spray ? add(p, [l.spray.far + 0.06, 0, 0]) : p});
  }
  for (const leaf of plan.leaves) leaf.node.p = leaf.p;

  const rows = Math.ceil(nodes.length / WIDE);
  const look = new Float32Array(WIDE * rows * 8);  // each node's place and size, then its colour and kind
  const small = clamp(Math.cbrt(900 / nodes.length), 0.7, 1);
  for (const n of nodes) {
    const wide = n.stone ? 0.034 + 0.009 * Math.sqrt(Math.min(n.total, 400)) : 0.034 * small;
    look.set([...n.p, n === root ? 0 : wide], n.id * 4);
  }
  const looks = table(WIDE, rows * 2, look);
  const state = new Float32Array(WIDE * rows * 4);
  const states = table(WIDE, rows, state);
  const linkPoints = new Float32Array(POINTS * LINKS * 4);
  const links = table(POINTS, LINKS, linkPoints);
  let linked = 0;
  let colours = null;

  return {
    plan,

    tint(chosen) {
      colours = chosen;
      for (const n of nodes) {
        const tone = colours.type[n.type] || colours.type.general;
        look.set([...tone, n.stone ? 1 : 0], (WIDE * rows + n.id) * 4);
      }
      table(WIDE, rows * 2, look, looks);
    },

    link(from, others) {
      linked = Math.min(LINKS, others.length);
      others.slice(0, LINKS).forEach(({p}, row) => {
        const way = sub(p, from.p);
        const aside = add([0, 0, 0.2 + 0.2 * size(way)], unit([way[1], -way[0], 0]), 0.24 * size(way));
        const bow = add(mix(from.p, p, 0.5), aside);
        for (let i = 0; i < POINTS; i++) {
          const t = i / (POINTS - 1);
          linkPoints.set(mix(mix(from.p, bow, t), mix(bow, p, t), t), (row * POINTS + i) * 4);
        }
      });
      table(POINTS, LINKS, linkPoints, links);
    },

    draw({mvp, w, h}, {any, reach}) {
      for (const n of nodes) state.set([n.glow, n.grown, n.point, n.route], n.id * 4);
      table(WIDE, rows, state, states);
      const sharp = Math.min(2, devicePixelRatio);
      const res = [w, h].map((v) => Math.round(v * sharp));
      if (canvas.width !== res[0] || canvas.height !== res[1]) [canvas.width, canvas.height] = res;
      const {type, ...plain} = colours;
      const shared = {...plain, mvp, res, px: res[1] / 2 / LENS, any, reach, rows};
      gl.viewport(0, 0, ...res);
      gl.clearColor(...colours.bg.map((v) => v ** (1 / 2.2)), 1);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      gl.enable(gl.DEPTH_TEST);
      gl.disable(gl.BLEND);
      strand({...shared, points: {table: points}, facts: {table: facts}, state: {table: states}, look: {table: looks}});
      gl.drawArraysInstanced(gl.TRIANGLE_STRIP, 0, POINTS * 2, bundle.count);
      gl.disable(gl.DEPTH_TEST);
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
      mark({...shared, look: {table: looks}, state: {table: states}});
      gl.drawArraysInstanced(gl.TRIANGLE_STRIP, 0, 4, nodes.length);
      if (!linked) return;
      line({...shared, points: {table: links}});
      gl.drawArraysInstanced(gl.TRIANGLE_STRIP, 0, POINTS * 2, linked);
    },
  };
}
