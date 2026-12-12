/* Ruta Barcelona: routing, route figures and address search, with no DOM.
   The page loads it as a classic script (window.RB); the tests require() it in Node. */
(function (root, factory) {
  const RB = factory();
  if (typeof module === 'object' && module.exports) module.exports = RB;
  else root.RB = RB;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  /* ---------- graph ---------- */

  // Typed arrays and an adjacency list (AS offsets into AE) from data.json.
  function buildGraph(D) {
    const K = D.meta.edgeStride || 5, n = D.nodes.length / 2, m = D.edges.length / K;
    const g = {
      n, m,
      NX: new Float64Array(n), NY: new Float64Array(n), NZ: new Float32Array(n),
      hasZ: Array.isArray(D.elev) && D.elev.length === n,
      EA: new Int32Array(m), EB: new Int32Array(m), EL: new Float32Array(m), ES: new Uint8Array(m), EN: new Int32Array(m),
      NDB: {}, NSRC: {}, AS: new Int32Array(n + 1), AE: new Int32Array(2 * m), bbox: null
    };
    for (let i = 0; i < n; i++) { g.NX[i] = D.nodes[2 * i]; g.NY[i] = D.nodes[2 * i + 1]; }
    if (g.hasZ) for (let i = 0; i < n; i++) g.NZ[i] = D.elev[i] / 10;
    for (const p of 'DEN') { g.NDB[p] = new Uint8Array(m); g.NSRC[p] = new Uint8Array(m); }
    for (let e = 0; e < m; e++) {
      const k = K * e;
      g.EA[e] = D.edges[k]; g.EB[e] = D.edges[k + 1]; g.EL[e] = D.edges[k + 2]; g.ES[e] = D.edges[k + 3]; g.EN[e] = D.edges[k + 4];
      [...'DEN'].forEach((p, j) => { const v = D.edges[k + 5 + j] ?? 550; g.NDB[p][e] = Math.floor(v / 10); g.NSRC[p][e] = v % 10; });
    }
    for (let e = 0; e < m; e++) { g.AS[g.EA[e] + 1]++; g.AS[g.EB[e] + 1]++; }
    for (let i = 0; i < n; i++) g.AS[i + 1] += g.AS[i];
    const fill = g.AS.slice(0, n);
    for (let e = 0; e < m; e++) { g.AE[fill[g.EA[e]]++] = e; g.AE[fill[g.EB[e]]++] = e; }
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (let i = 0; i < n; i++) { x0 = Math.min(x0, g.NX[i]); x1 = Math.max(x1, g.NX[i]); y0 = Math.min(y0, g.NY[i]); y1 = Math.max(y1, g.NY[i]); }
    g.bbox = [x0, y0, x1, y1];
    return g;
  }

  // Penalty 0..1 per edge: the part without shade, or the noise between 50 and 75 dB.
  const noiseBad = db => Math.max(0, Math.min(1, (db - 50) / 25));
  function badness(g, mode, period, out) {
    out = out || new Float32Array(g.m);
    const nd = g.NDB[period];
    for (let e = 0; e < g.m; e++) out[e] = mode === 'fresca' ? 1 - g.ES[e] / 100 : noiseBad(nd[e]);
    return out;
  }

  // Dijkstra with cost length × (1 + k × penalty). Returns {nodes, edges} or null.
  function shortest(g, a, b, k, bad) {
    if (a === b) return {nodes: [a], edges: []};
    const {AS, AE, EA, EB, EL} = g;
    const dist = new Float64Array(g.n).fill(Infinity), prev = new Int32Array(g.n).fill(-1);
    const hk = [], hv = [];
    const push = (key, v) => { let i = hk.length; hk.push(key); hv.push(v); while (i > 0) { const p = (i - 1) >> 1; if (hk[p] <= key) break; hk[i] = hk[p]; hv[i] = hv[p]; i = p; } hk[i] = key; hv[i] = v; };
    const pop = () => { const top = hv[0], key = hk.pop(), v = hv.pop(), len = hk.length; if (len) { let i = 0; for (;;) { let c = 2 * i + 1; if (c >= len) break; if (c + 1 < len && hk[c + 1] < hk[c]) c++; if (hk[c] >= key) break; hk[i] = hk[c]; hv[i] = hv[c]; i = c; } hk[i] = key; hv[i] = v; } return top; };
    dist[a] = 0; push(0, a);
    while (hk.length) {
      const d = hk[0], u = pop();
      if (d > dist[u]) continue;
      if (u === b) break;
      for (let j = AS[u]; j < AS[u + 1]; j++) {
        const e = AE[j], v = EA[e] === u ? EB[e] : EA[e];
        const c = d + EL[e] * (1 + k * bad[e]);
        if (c < dist[v]) { dist[v] = c; prev[v] = e; push(c, v); }
      }
    }
    if (!isFinite(dist[b])) return null;
    const edges = [], nodes = [b];
    for (let u = b; u !== a;) { const e = prev[u]; edges.push(e); u = EA[e] === u ? EB[e] : EA[e]; nodes.push(u); }
    edges.reverse(); nodes.reverse();
    return {nodes, edges};
  }

  // Total climb and descent in walking order. Changes under STEP metres are
  // ignored (hysteresis) so the terrain model's small wobbles do not add up.
  function climbs(g, r) {
    const STEP = 1, ns = r.nodes, {NZ, EL} = g;
    let up = 0, down = 0, ref = NZ[ns[0]], acc = 0, maxSlope = 0;
    const prof = [[0, NZ[ns[0]]]];
    for (let j = 0; j < r.edges.length; j++) {
      const e = r.edges[j], z = NZ[ns[j + 1]], dz = z - NZ[ns[j]];
      if (z - ref >= STEP) { up += z - ref; ref = z; } else if (ref - z >= STEP) { down += ref - z; ref = z; }
      if (EL[e] >= 15) maxSlope = Math.max(maxSlope, dz / EL[e]);
      acc += EL[e];
      prof.push([acc, z]);
    }
    const last = NZ[ns[ns.length - 1]];
    if (last > ref) up += last - ref; else down += ref - last;
    return {up, down, maxSlope, prof};
  }

  // Length, shade, noise (energetic mean and metres per band) and climbs of a route.
  function routeStats(g, r, period) {
    const nd = g.NDB[period];
    let L = 0, S = 0, E = 0, q = 0, md = 0, ld = 0;
    for (const e of r.edges) {
      const l = g.EL[e], db = nd[e];
      L += l; S += l * g.ES[e] / 100; E += l * 10 ** (db / 10);
      if (db < 55) q += l; else if (db < 65) md += l; else ld += l;
    }
    return Object.assign({len: L, shade: L ? S / L : 1, sun: L - S, db: L ? 10 * Math.log10(E / L) : 0, quiet: q, moderate: md, loud: ld}, climbs(g, r));
  }

  const climbLabel = up => up < 10 ? 'gairebé pla' : up < 30 ? 'pujada suau' : up < 60 ? 'força pujada' : 'molta pujada';
  const sameRoute = (r1, r2) => !!(r1 && r2 && r1.edges.length === r2.edges.length && r1.edges.every((e, i) => e === r2.edges[i]));

  function segDist(px, py, ax, ay, bx, by) {
    const dx = bx - ax, dy = by - ay, l2 = dx * dx + dy * dy;
    const t = l2 ? Math.max(0, Math.min(1, ((px - ax) * dx + (py - ay) * dy) / l2)) : 0;
    return Math.hypot(px - ax - t * dx, py - ay - t * dy);
  }

  // Fountains, refuges, toilets and gardens close to the route, in walking order.
  function stopsNear(g, D, r) {
    const lim = {jardins: 80, fonts: 30, refugis: 60, lavabos: 60};
    const out = Object.fromEntries(Object.keys(lim).map(k => [k, []]));
    if (!r || r.nodes.length < 2) return out;
    const ns = r.nodes, {NX, NY} = g;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const i of ns) { x0 = Math.min(x0, NX[i]); x1 = Math.max(x1, NX[i]); y0 = Math.min(y0, NY[i]); y1 = Math.max(y1, NY[i]); }
    for (const kind of Object.keys(out)) {
      const L = lim[kind];
      for (const p of D[kind] || []) {
        const [x, y] = p;
        if (x < x0 - L || x > x1 + L || y < y0 - L || y > y1 + L) continue;
        let best = Infinity, at = 0;
        for (let j = 0; j < ns.length - 1; j++) {
          const d = segDist(x, y, NX[ns[j]], NY[ns[j]], NX[ns[j + 1]], NY[ns[j + 1]]);
          if (d < best) { best = d; at = j; }
        }
        if (best <= L) out[kind].push({p, at});
      }
      out[kind].sort((a, b) => a.at - b.at);
    }
    return out;
  }

  function nearestNode(g, x, y) {
    let best = 0, bd = Infinity;
    for (let i = 0; i < g.n; i++) { const d = (g.NX[i] - x) ** 2 + (g.NY[i] - y) ** 2; if (d < bd) { bd = d; best = i; } }
    return best;
  }

  // The street's own crossing closest to the middle of all its segments.
  function nodeForStreet(g, idx) {
    let sx = 0, sy = 0, c = 0;
    const ends = [];
    for (let e = 0; e < g.m; e++) if (g.EN[e] === idx) { for (const v of [g.EA[e], g.EB[e]]) { sx += g.NX[v]; sy += g.NY[v]; c++; ends.push(v); } }
    if (!c) return null;
    sx /= c; sy /= c;
    let best = ends[0], bd = Infinity;
    for (const v of ends) { const d = (g.NX[v] - sx) ** 2 + (g.NY[v] - sy) ** 2; if (d < bd) { bd = d; best = v; } }
    return best;
  }

  /* ---------- street and address search ---------- */
  // "Mallorca 401", "c/ de Mallorca, 401", "Av. Diagonal 640 bis": street words are compared
  // without accents, street type or particles, so "mallorca" finds "Carrer Mallorca".

  const VIA = {carrer: 'carrer', c: 'carrer', cl: 'carrer', calle: 'carrer', avinguda: 'avinguda', av: 'avinguda', avda: 'avinguda', avgda: 'avinguda', avenida: 'avinguda',
    passeig: 'passeig', pg: 'passeig', paseo: 'passeig', placa: 'placa', pl: 'placa', plaza: 'placa', pza: 'placa', placeta: 'placeta', passatge: 'passatge', ptge: 'passatge', pasaje: 'passatge',
    rambla: 'rambla', rbla: 'rambla', ronda: 'ronda', rda: 'ronda', travessera: 'travessera', trav: 'travessera', via: 'via', cami: 'cami', carretera: 'carretera', ctra: 'carretera',
    baixada: 'baixada', torrent: 'torrent', riera: 'riera', costa: 'costa', pujada: 'pujada', jardins: 'jardins', moll: 'moll', parc: 'parc', escales: 'escales', espigo: 'espigo'};
  const PARTICLES = new Set(['de', 'del', 'dels', 'd', 'la', 'les', 'l', 'el', 'els', 'i', 'y', 'en', 'na', 'sa', 'ses']);

  function placeKey(text) {
    const t = text.toLowerCase().replace(/l[·.•]l/g, 'll').normalize('NFD').replace(/[̀-ͯ]/g, '');
    let w = t.replace(/[^a-z0-9]+/g, ' ').trim().split(' ').filter(Boolean);
    while (w.length > 1 && PARTICLES.has(w[0])) w.shift();
    const full = w.filter(x => !PARTICLES.has(x)).join(' ');
    let type = '';
    if (w[0] === 'gran' && w[1] === 'via') { type = 'gran via'; w = w.slice(2); }
    else if (VIA[w[0]]) { type = VIA[w[0]]; if (w.length > 1) w = w.slice(1); }
    const key = w.filter(x => !PARTICLES.has(x)).join(' ');
    return {type, key: key || type, full};
  }

  function splitNumber(text) {
    const m = text.match(/^(.*?\D)[\s,]+(?:n(?:[uú]m|o|º|°)?\.?\s*)?(\d{1,4})\s*(?:-\s*\d{1,4})?\s*(?:bis|[a-z])?\.?$/i);
    const street = m && m[1].replace(/[\s,]+$/, '').trim();
    return street ? {street, num: +m[2]} : {street: text, num: null};
  }

  function matchScore(q, k) {
    if (k.full === q.full) return q.type ? 150 : 100;
    if (k.key === q.full) return 110;                       // "Riera de Sant Miquel" for "Carrer Riera de Sant Miquel"
    let v;
    if (k.key === q.key) v = 100;
    else if (q.key.length >= 3 && ` ${k.key} `.includes(` ${q.key} `)) v = 60;
    else if (q.key.length >= 4 && k.key.startsWith(q.key)) v = 40;
    else if (q.type && q.key === q.type && k.type === q.type) return 30;  // only a type: "Gran Via 585"
    else return -1;
    if (q.type && q.key !== q.type) v += k.type === q.type ? 30 : -20;
    return v;
  }

  // Best candidate for the typed text: {c, score}, ties broken by extra(c).
  function bestStreet(text, list, extra) {
    const q = placeKey(text);
    let c = null, score = -1, tie = -1;
    for (const cand of list) {
      let v = -1;
      for (const k of cand.keys) v = Math.max(v, matchScore(q, k));
      if (v < 0 || v < score) continue;
      const t = extra ? extra(cand) : 0;
      if (v > score || t > tie) { c = cand; score = v; tie = t; }
    }
    return c && {c, score};
  }

  // Streets of the graph that have segments, for searches without a number.
  function graphStreets(g, names) {
    const edges = new Int32Array(names.length);
    for (let e = 0; e < g.m; e++) edges[g.EN[e]]++;
    return names.map((name, idx) => ({name, idx, edges: edges[idx], keys: [placeKey(name)]})).filter(c => c.name && c.edges);
  }

  // adreces.json gives each run of house numbers as coordinates, not node numbers, so it works
  // with a data.json from another build (browsers may cache the two files apart). The runs are
  // moved to the data's origin; an unknown format throws.
  function parseAddresses(j, dataOrigin) {
    if (!j || j.stride !== 4 || !Array.isArray(j.origin) || !Array.isArray(j.streets)) throw new Error('adreces.json: unknown format');
    const sx = j.origin[0] - dataOrigin[0], sy = j.origin[1] - dataOrigin[1];
    return j.streets.map(([name, alt, count, runs]) => {
      const r = runs.slice();
      for (let i = 2; i < r.length; i += 4) { r[i] += sx; r[i + 1] += sy; }
      return {name, count, runs: r, keys: [placeKey(name), ...(alt ? [placeKey(alt)] : [])]};
    });
  }

  // The house number's run on the same side of the street, else the closest one.
  function numberOn(street, n) {
    const R = street.runs;
    let best = null, bc = Infinity;
    for (let i = 0; i < R.length; i += 4) {
      const a = R[i], b = R[i + 1], side = a % 2 === n % 2;
      const d = n < a ? a - n : n > b ? n - b : 0;
      const cost = 2 * d + (side ? 0 : 21); // the same side of the street, unless it is 10+ numbers away
      if (cost < bc) { bc = cost; best = {x: R[i + 2], y: R[i + 3], exact: !cost, near: n < a ? a : n > b ? b : side ? n : a}; }
    }
    return best;
  }

  // A typed street or address -> {node, label, msg}, or null. addr is null when the
  // address list could not be loaded: then a number leads to the middle of the street.
  function findPlace(text, g, streets, addr) {
    const {street, num} = splitNumber(text);
    if (num != null && addr) {
      const m = bestStreet(street, addr, c => (numberOn(c, num).exact ? 1e6 : 0) + c.count);
      if (m) {
        const hit = numberOn(m.c, num);
        return {node: nearestNode(g, hit.x, hit.y), label: `${m.c.name}, ${hit.near}`,
          msg: hit.exact ? '' : `No trobo el número ${num} de ${m.c.name}: et porto al ${hit.near}.`};
      }
    }
    const name = num != null ? street : text;
    const s = bestStreet(name, streets, c => c.edges);
    const a = addr && bestStreet(name, addr, c => c.count);
    const why = num == null ? '' : addr ? `No trobo el número ${num}: et porto al mig del carrer.` : 'Les adreces no s\'han pogut carregar: et porto al mig del carrer.';
    if (s && !(a && a.score > s.score)) return {node: nodeForStreet(g, s.c.idx), label: s.c.name, msg: why};
    if (a) { const R = a.c.runs, mid = (R.length / 4) >> 1; return {node: nearestNode(g, R[4 * mid + 2], R[4 * mid + 3]), label: a.c.name, msg: why}; }
    return null;
  }

  return {
    buildGraph, noiseBad, badness, shortest, climbs, routeStats, climbLabel, sameRoute, segDist, stopsNear,
    nearestNode, nodeForStreet, placeKey, splitNumber, matchScore, bestStreet, graphStreets, parseAddresses,
    numberOn, findPlace
  };
});
