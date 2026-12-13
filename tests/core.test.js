// Tests for web/core.js (routing, route figures, address search) and for the page script.
// Run: node --test tests/
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const RB = require('../web/core.js');

const WEB = path.join(__dirname, '..', 'web');
const read = f => fs.readFileSync(path.join(WEB, f), 'utf8');
const D = JSON.parse(read('data.json'));
const ADDR_JSON = JSON.parse(read('adreces.json'));
const G = RB.buildGraph(D);
const ADDR = RB.parseAddresses(ADDR_JSON, D.meta.origin);
const STREETS = RB.graphStreets(G, D.names);
const find = text => RB.findPlace(text, G, STREETS, ADDR);
// Two trips between fixed points (EPSG:25831), each snapped to the nearest crossing.
const at = (x, y) => RB.nearestNode(G, x - D.meta.origin[0], y - D.meta.origin[1]);
const TRIPS = [
  {label: 'Pl. Catalunya → Sagrada Família', a: at(430553.2, 4582008.9), b: at(431022.8, 4583824.2)},
  {label: 'Pl. del Sol → Park Güell', a: at(429512.3, 4583716.4), b: at(429200.0, 4584976.1)},
];
const preset = label => TRIPS.find(p => p.label.startsWith(label));
const badLength = (r, bad) => r.edges.reduce((s, e) => s + G.EL[e] * bad[e], 0);

// A small graph: nodes on a line, one edge between each pair, heights in metres.
function lineGraph(heights, len = 20) {
  const n = heights.length, nodes = [], edges = [];
  for (let i = 0; i < n; i++) nodes.push(i * len, 0);
  for (let i = 0; i < n - 1; i++) edges.push(i, i + 1, len, 50, 0, 600, 550, 500);
  return RB.buildGraph({meta: {edgeStride: 8}, nodes, edges, elev: heights.map(z => Math.round(z * 10)), names: ['']});
}
test('older data files with evening and night noise read the same daytime noise', () => {
  const g6 = RB.buildGraph({meta: {edgeStride: 6}, nodes: [0, 0, 10, 0], edges: [0, 1, 10, 50, 0, 623], names: ['']});
  const g8 = RB.buildGraph({meta: {edgeStride: 8}, nodes: [0, 0, 10, 0], edges: [0, 1, 10, 50, 0, 623, 551, 482], names: ['']});
  for (const g of [g6, g8]) { assert.equal(g.m, 1); assert.equal(g.NDB[0], 62); assert.equal(g.NSRC[0], 3); }
});
const lineRoute = n => ({nodes: [...Array(n).keys()], edges: [...Array(n - 1).keys()]});

/* ---------- the page ---------- */

test('the page script compiles and loads core.js first', () => {
  const html = read('index.html');
  const inline = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]);
  assert.equal(inline.length, 1);
  assert.doesNotThrow(() => new vm.Script(inline[0], {filename: 'index.html'}));
  const core = html.indexOf('<script src="core.js"></script>'), page = html.indexOf('<script>');
  assert.ok(core > 0 && core < page, 'core.js must load before the page script');
});

test('every #id the page script looks up exists in the markup', () => {
  const html = read('index.html');
  const ids = new Set([...html.matchAll(/\sid="([^"]+)"/g)].map(m => m[1]));
  const used = new Set([...html.matchAll(/(?:\$|querySelector|getElementById)\(\s*'#?([a-z][\w-]*)'\s*\)/g)].map(m => m[1]));
  used.delete('streets'); // filled at run time, but it exists: checked below with the rest
  const missing = [...used].filter(id => html.includes(`'#${id}'`) && !ids.has(id));
  assert.deepEqual(missing, []);
  for (const k of ['color', 'fonts', 'refugis', 'lavabos', 'jardins']) assert.ok(ids.has('l-' + k), `#l-${k}`);
});

/* ---------- graph and routing ---------- */

test('the graph is consistent with data.json', () => {
  assert.equal(G.n * 2, D.nodes.length);
  assert.equal(G.m * D.meta.edgeStride, D.edges.length);
  assert.equal(G.AS[G.n], 2 * G.m);
  assert.ok(G.hasZ);
  for (let e = 0; e < G.m; e += 97) {
    assert.ok(G.EA[e] < G.n && G.EB[e] < G.n);
    assert.ok(G.EL[e] > 0);
  }
});

test('noise penalty goes from 0 at 50 dB to 1 at 75 dB', () => {
  assert.equal(RB.noiseBad(40), 0);
  assert.equal(RB.noiseBad(50), 0);
  assert.equal(RB.noiseBad(62.5), 0.5);
  assert.equal(RB.noiseBad(75), 1);
  assert.equal(RB.noiseBad(90), 1);
});

test('routes are connected paths whose length adds up', () => {
  const bad = RB.badness(G, 'fresca');
  for (const p of TRIPS) {
    for (const k of [0, 2.4, 4]) {
      const r = RB.shortest(G, p.a, p.b, k, bad);
      assert.ok(r, `${p.label} k=${k}`);
      assert.equal(r.nodes[0], p.a);
      assert.equal(r.nodes.at(-1), p.b);
      assert.equal(r.nodes.length, r.edges.length + 1);
      r.edges.forEach((e, i) => {
        const ends = [G.EA[e], G.EB[e]].sort().join(), want = [r.nodes[i], r.nodes[i + 1]].sort().join();
        assert.equal(ends, want, `edge ${i} of ${p.label}`);
      });
      const s = RB.routeStats(G, r);
      assert.ok(Math.abs(s.len - r.edges.reduce((t, e) => t + G.EL[e], 0)) < 1e-6);
      assert.ok(s.shade >= 0 && s.shade <= 1);
      assert.ok(s.db > 30 && s.db < 90);
    }
  }
});

test('Pl. Catalunya → Sagrada Família: about 2.5 km, and the shaded route is shadier', () => {
  const p = preset('Pl. Catalunya'), bad = RB.badness(G, 'fresca');
  const short = RB.routeStats(G, RB.shortest(G, p.a, p.b, 0, bad));
  const fresh = RB.routeStats(G, RB.shortest(G, p.a, p.b, 2.4, bad));
  assert.ok(short.len > 2300 && short.len < 2700, `shortest ${short.len}`);
  assert.ok(fresh.shade > short.shade);
  assert.ok(fresh.len < short.len * 1.2, 'the detour stays reasonable');
});

test('the slider never makes a route longer and worse at the same time', () => {
  // Parametric shortest paths: as k grows the length can only grow and the penalised
  // metres can only drop. A broken cost or heap breaks this.
  for (const mode of ['fresca', 'soroll']) {
    const bad = RB.badness(G, mode);
    for (const p of TRIPS) {
      let prev = null;
      for (let w = 0; w <= 100; w += 5) {
        const r = RB.shortest(G, p.a, p.b, w / 100 * 4, bad);
        const cur = {len: r.edges.reduce((t, e) => t + G.EL[e], 0), bad: badLength(r, bad)};
        if (prev) {
          assert.ok(cur.len >= prev.len - 1e-6, `${mode} ${p.label} w=${w}: length dropped`);
          assert.ok(cur.bad <= prev.bad + 1e-6, `${mode} ${p.label} w=${w}: penalty grew`);
        }
        prev = cur;
      }
    }
  }
});

test('a route to the same point is empty', () => {
  const r = RB.shortest(G, 5, 5, 1, RB.badness(G, 'fresca'));
  assert.deepEqual(r, {nodes: [5], edges: []});
});

test('fountains and refuges along a route come in walking order', () => {
  const p = preset('Pl. Catalunya'), bad = RB.badness(G, 'fresca');
  const stops = RB.stopsNear(G, D, RB.shortest(G, p.a, p.b, 2.4, bad));
  assert.ok(stops.fonts.length > 0);
  for (const list of Object.values(stops)) for (let i = 1; i < list.length; i++) assert.ok(list[i].at >= list[i - 1].at);
});

test('sameRoute compares edges', () => {
  assert.equal(RB.sameRoute({edges: [1, 2]}, {edges: [1, 2]}), true);
  assert.equal(RB.sameRoute({edges: [1, 2]}, {edges: [2, 1]}), false);
  assert.equal(RB.sameRoute(null, {edges: []}), false);
});

/* ---------- climbs ---------- */

test('climbs add up rises and drops in walking order', () => {
  const g = lineGraph([0, 5, 3, 8]);
  const c = RB.climbs(g, lineRoute(4));
  assert.ok(Math.abs(c.up - 10) < 1e-6 && Math.abs(c.down - 2) < 1e-6, JSON.stringify(c));
  assert.equal(c.prof.length, 4);
  assert.ok(Math.abs(c.maxSlope - 5 / 20) < 1e-6);
});

test('climbs ignore wobbles under 1 m', () => {
  const c = RB.climbs(lineGraph([10, 10.5, 10, 10.6, 10]), lineRoute(5));
  assert.equal(Math.round(c.up * 10), 0);
  assert.equal(Math.round(c.down * 10), 0);
});

test('climb minus descent is the height difference, and reversing swaps them', () => {
  const bad = RB.badness(G, 'fresca');
  for (const p of TRIPS) {
    const r = RB.shortest(G, p.a, p.b, 0, bad), c = RB.climbs(G, r);
    assert.ok(Math.abs(c.up - c.down - (G.NZ[p.b] - G.NZ[p.a])) < 1e-3, p.label);
    const back = RB.climbs(G, {nodes: [...r.nodes].reverse(), edges: [...r.edges].reverse()});
    assert.ok(Math.abs(back.up - c.down) < 2 && Math.abs(back.down - c.up) < 2, p.label);
  }
});

test('Pl. del Sol → Park Güell climbs a lot; Pl. Catalunya → Sagrada Família hardly', () => {
  const bad = RB.badness(G, 'fresca');
  const up = label => { const p = preset(label); return RB.climbs(G, RB.shortest(G, p.a, p.b, 0, bad)).up; };
  assert.ok(up('Pl. del Sol') > 60, `Park Güell ${up('Pl. del Sol')}`);
  assert.ok(up('Pl. Catalunya') < 30, `Sagrada Família ${up('Pl. Catalunya')}`);
  assert.equal(RB.climbLabel(5), 'gairebé pla');
  assert.equal(RB.climbLabel(20), 'pujada suau');
  assert.equal(RB.climbLabel(45), 'força pujada');
  assert.equal(RB.climbLabel(80), 'molta pujada');
});

/* ---------- address search ---------- */

test('splitNumber separates the street from the house number', () => {
  const cases = {
    'Mallorca 401': ['Mallorca', 401],
    'Carrer de Mallorca, 401': ['Carrer de Mallorca', 401],
    'Pujades, núm. 100': ['Pujades', 100],
    'Av. Diagonal 640 bis': ['Av. Diagonal', 640],
    'Diagonal 640B': ['Diagonal', 640],
    'Mallorca 401-403': ['Mallorca', 401],
    'Mallorca': ['Mallorca', null],
    'Plaça 1 de Maig': ['Plaça 1 de Maig', null],
    '401': ['401', null]
  };
  for (const [text, [street, num]] of Object.entries(cases)) assert.deepEqual(RB.splitNumber(text), {street, num}, text);
});

test('placeKey drops accents, street types and particles', () => {
  assert.deepEqual(RB.placeKey('Carrer de Mallorca'), {type: 'carrer', key: 'mallorca', full: 'carrer mallorca'});
  assert.deepEqual(RB.placeKey('c/ Mallorca'), {type: 'carrer', key: 'mallorca', full: 'c mallorca'});
  assert.equal(RB.placeKey('La Rambla').key, 'rambla');
  assert.equal(RB.placeKey('Avinguda del Paral·lel').key, 'parallel');
  assert.equal(RB.placeKey('parallel').key, 'parallel');
  assert.deepEqual(RB.placeKey('Gran Via de les Corts Catalanes'), {type: 'gran via', key: 'corts catalanes', full: 'gran via corts catalanes'});
  assert.equal(RB.placeKey('Plaça de Catalunya').type, 'placa');
});

test('typed addresses find the right street and number', () => {
  const cases = [
    ['Mallorca 401', 'Carrer Mallorca, 401'],
    ['Carrer de Mallorca, 401', 'Carrer Mallorca, 401'],
    ['Passeig de Gràcia 43', 'Passeig Gràcia, 43'],
    ['c/ de la Riera de Sant Miquel, 10', 'Carrer Riera de Sant Miquel, 10'],
    ['Gran Via 585', 'Gran Via Corts Catalanes, 585'],
    ['Gran Via 1100', 'Gran Via Corts Catalanes, 1100'],
    ['Av. Diagonal 640 bis', 'Avinguda Diagonal, 640'],
    ['la rambla 91', 'La Rambla, 91'],
    ['Rambla Catalunya 50', 'Rambla Catalunya, 50'],
    ['Paral·lel 100', 'Avinguda Paral·lel, 100'],
    ['parallel 100', 'Avinguda Paral·lel, 100'],
    ['Sant Joan 50', 'Passeig Sant Joan, 50'],
    ['Pujades, núm. 100', 'Carrer Pujades, 100'],
    ['Peris i Mencheta 20', 'Carrer Peris i Mencheta, 20']
  ];
  for (const [text, label] of cases) {
    const hit = find(text);
    assert.ok(hit, text);
    assert.equal(hit.label, label, text);
    assert.equal(hit.msg, '', text);
    assert.ok(hit.node >= 0 && hit.node < G.n, text);
  }
});

test('Mallorca 401 is the Sagrada Família, so it routes like the example', () => {
  const p = preset('Pl. Catalunya'), hit = find('Mallorca 401');
  const d = Math.hypot(G.NX[hit.node] - G.NX[p.b], G.NY[hit.node] - G.NY[p.b]);
  assert.ok(d < 250, `${Math.round(d)} m from the example's end`);
});

test('renamed streets show the current name and are found by the old one', () => {
  assert.equal(find('Plaça Antonio López 1').label, 'Plaça Correus, 1');
  assert.equal(find('Plaça Correus').label, 'Plaça Correus');
  assert.equal(find('Carrer Reis Catòlics 3').label, 'Carrer Elisa Moragas i Badia, 3');
});

test('a missing number leads to the nearest one on the same side, and says so', () => {
  const hit = find('Mallorca 42');
  assert.equal(hit.label, 'Carrer Mallorca, 44');
  assert.match(hit.msg, /No trobo el número 42/);
  assert.match(find('Mallorca 9999').msg, /No trobo el número 9999/);
});

test('streets without a number, and unknown text', () => {
  assert.equal(find('Olot').label, 'Carrer Olot');
  assert.equal(find('Mallorca').label, 'Carrer Mallorca');
  assert.equal(find('xyzzy 4'), null);
});

test('without the address list a number falls back to the street, with a message', () => {
  const hit = RB.findPlace('Mallorca 401', G, STREETS, null);
  assert.equal(hit.label, 'Carrer Mallorca');
  assert.match(hit.msg, /no s'han pogut carregar/);
});

test('addresses work with a data.json from another build', () => {
  // Same places, another origin: what a stale cache gives. The search must still land on
  // the same crossing, because the runs are coordinates and not node numbers.
  const shifted = JSON.parse(JSON.stringify(ADDR_JSON));
  shifted.origin = [ADDR_JSON.origin[0] - 1000, ADDR_JSON.origin[1] + 500];
  for (const s of shifted.streets) for (let i = 2; i < s[3].length; i += 4) { s[3][i] += 1000; s[3][i + 1] -= 500; }
  const other = RB.parseAddresses(shifted, D.meta.origin);
  for (const text of ['Mallorca 401', 'Peris i Mencheta 20', 'Gran Via 585']) {
    assert.equal(RB.findPlace(text, G, STREETS, other).node, find(text).node, text);
  }
});

test('an address list in an unknown format is refused', () => {
  assert.throws(() => RB.parseAddresses({generated: 'x', nodes: 9187, streets: []}, D.meta.origin));
  assert.throws(() => RB.parseAddresses(null, D.meta.origin));
});
