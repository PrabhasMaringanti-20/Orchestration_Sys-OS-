/* Drawing and motion helpers. Everything is a pure function of time. */
(() => {
  const NS = 'http://www.w3.org/2000/svg';
  const el = (tag, at = {}, parent) => { const e = document.createElementNS(NS, tag); for (const k in at) e.setAttribute(k, at[k]); if (parent) parent.appendChild(e); return e; };
  const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
  const seg = (t, at, d) => clamp((t - at) / d);
  const E = {
    lin: x => x, out: x => 1 - Math.pow(1 - x, 3), expo: x => x >= 1 ? 1 : 1 - Math.pow(2, -10 * x), in: x => x * x * x,
    io: x => x < .5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2, sine: x => .5 - Math.cos(Math.PI * x) / 2,
    back: x => { const c = 1.9; return 1 + (c + 1) * Math.pow(x - 1, 3) + c * Math.pow(x - 1, 2); },
    spring: x => x <= 0 ? 0 : x >= 1 ? 1 : 1 - Math.exp(-6.5 * x) * Math.cos(13 * x) * (1 - x * .3) };
  const k = (t, at, d, ease = 'expo') => E[ease](seg(t, at, d));
  const mix = (a, b, p) => a + (b - a) * p;
  const track = (t, keys) => { // [[time, value, ease], ...]
    let v = keys[0][1];
    for (let i = 1; i < keys.length; i++) { const [a, x] = keys[i - 1], [b, y, e] = keys[i]; if (t >= b) v = y; else { if (t > a) v = mix(x, y, E[e || 'io']((t - a) / (b - a))); break; } }
    return v; };
  const rnd = seed => { let s = (seed * 2654435761) >>> 0; return () => { s = (s + 0x6D2B79F5) >>> 0; let x = Math.imul(s ^ s >>> 15, 1 | s); x = x + Math.imul(x ^ x >>> 7, 61 | x) ^ x; return ((x ^ x >>> 14) >>> 0) / 4294967296; }; };
  // Lettering as outlines, centred on 0,0. w+h stretches the ink to an exact box; one of them keeps proportions; cap = capital height.
  const type = (parent, str, { w, h, cap, fill = '#000', weight = '800', track: tr = 0, align = 'c' } = {}) => {
    const F = window.GLYPHS[weight], outer = el('g', {}, parent), inner = el('g', { fill }, outer), letters = [];
    let x = 0, x0 = 1e9, x1 = -1e9, y0 = 1e9, y1 = -1e9;
    for (const ch of str) { const g = F.g[ch]; if (!g) throw new Error('no glyph ' + ch);
      if (g[2]) { const l = el('g', { transform: `translate(${x} 0)` }, inner), m = el('g', {}, l); el('path', { d: g[1], transform: 'scale(1 -1)' }, m); m._c = [(g[2][0] + g[2][2]) / 2, -(g[2][1] + g[2][3]) / 2]; letters.push(m);
        x0 = Math.min(x0, x + g[2][0]); x1 = Math.max(x1, x + g[2][2]); y0 = Math.min(y0, -g[2][3]); y1 = Math.max(y1, -g[2][1]); }
      x += g[0] + tr; }
    let sx, sy; if (w && h) { sx = w / (x1 - x0); sy = h / (y1 - y0); } else if (w) sx = sy = w / (x1 - x0); else sx = sy = (cap || h) / F.cap;
    const ax = align === 'l' ? x0 : align === 'r' ? x1 : (x0 + x1) / 2, ay = (w && h) || w ? (y0 + y1) / 2 : -F.cap / 2;
    inner.setAttribute('transform', `scale(${sx} ${sy}) translate(${-ax} ${-ay})`);
    outer.letters = letters; outer.u = 1 / sy; outer.width = (x1 - x0) * sx; outer.inner = inner; return outer; };
  const put = (e, { x = 0, y = 0, s = 1, sx = s, sy = s, r = 0, o = 1 } = {}) => {
    e.setAttribute('transform', `translate(${x.toFixed(2)} ${y.toFixed(2)}) rotate(${r.toFixed(3)}) scale(${(sx || 1e-4).toFixed(5)} ${(sy || 1e-4).toFixed(5)})`);
    e.setAttribute('opacity', o.toFixed(3)); e.style.display = o <= 0.001 ? 'none' : ''; };
  const letter = (m, { x = 0, y = 0, s = 1, r = 0, o = 1 } = {}, u = 1) => { const [cx, cy] = m._c; m.setAttribute('transform', `translate(${cx + x * u} ${cy + y * u}) rotate(${r}) scale(${s || 1e-4}) translate(${-cx} ${-cy})`); m.setAttribute('opacity', o); };
  const show = (e, on) => { e.style.display = on ? '' : 'none'; };
  window.K = { el, clamp, seg, E, k, mix, track, rnd, type, put, letter, show };
})();
