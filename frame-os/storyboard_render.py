"""Deterministic 9:16 renderer: claims -> SVG frames + narration -> cached scenes -> one checked MP4.

Everything here works on a plain snapshot dict, so a render is unaffected by edits made while it runs.
Cache keys chain: narration -> captions -> visual. A changed fact changes the resolved text, which changes
only the scenes that use it. This module makes no network requests.
"""
from __future__ import annotations
import csv, functools, hashlib, io, json, math, os, re, shutil, subprocess, sys, time, uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from xml.sax.saxutils import escape
from fontTools.ttLib import TTFont
from claims import ClaimBook, digest, nice_date, show, MINUS
from decimal import Decimal

ROOT = Path(__file__).resolve().parent
FONT_DIR = ROOT / 'fonts'; FONTS = sorted(str(p) for p in FONT_DIR.glob('*.ttf'))
FPS, RATE, SPF = 30, 48000, 1600          # 48000 / 30 = 1600 samples per frame, so audio is frame-exact
W, H = 1080, 1920
SIZES = {'final': (1080, 1920), 'draft': (540, 960)}
CODE = digest([hashlib.sha256((ROOT / n).read_bytes()).hexdigest() for n in ('storyboard_render.py', 'claims.py', 'raster_worker.py')])
VOICE = 'slt'; MAX_TEMPO = 1.35; LEAD = 9; TAIL = 9; GAP = 8     # frames
WORKERS = max(1, int(os.getenv('FRAME_RASTER_WORKERS', str(min(4, os.cpu_count() or 1)))))


def run(args, cwd=None, timeout=900, stdin=None):
    p = subprocess.run([str(a) for a in args], capture_output=True, text=True, encoding='utf-8', errors='replace', cwd=cwd, timeout=timeout, input=stdin)
    if p.returncode: raise RuntimeError((p.stderr or p.stdout or 'Command failed')[-1500:])
    return p.stdout + p.stderr if 'null' in map(str, args) else p.stdout


def ff(*args, cwd=None): return run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', *args], cwd=cwd)
def ffprobe(path, *extra): return json.loads(run(['ffprobe', '-v', 'error', *extra, '-show_streams', '-show_format', '-of', 'json', path], timeout=120))
def file_sha(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@functools.lru_cache
def has_scratch_voice() -> bool:
    try: return bool(re.search(r'\sflite\s', run(['ffmpeg', '-hide_banner', '-filters'], timeout=30)))
    except Exception: return False


# ---- text measurement -----------------------------------------------------------------------
SCRIPTS = [('Telugu', '\u0c00', '\u0c7f'), ('Devanagari', '\u0900', '\u097f'), ('Tamil', '\u0b80', '\u0bff')]

def family(text):
    for name, lo, hi in SCRIPTS:
        if any(lo <= ch <= hi for ch in text): return name
    return 'Latin'

@functools.lru_cache(maxsize=None)
def _metrics(fam, weight):
    names = [f'Anek{fam}_{weight}', f'Anek{fam}_800ExtraBold']
    path = next(p for n in names for p in FONT_DIR.glob(n + '*.ttf'))
    with TTFont(path, lazy=True) as font:
        hmtx, upm = font['hmtx'], font['head'].unitsPerEm; return {cp: hmtx[g][0] / upm for cp, g in font.getBestCmap().items()}

def measure(text, size, weight=800):
    widths = _metrics(family(text), {500: '500Medium', 700: '700Bold', 800: '800ExtraBold'}[weight])
    return sum(widths.get(ord(ch), .6) for ch in text) * size

def fit(text, width, size, weight=800): return min(size, math.floor(size * width / max(1, measure(text, size, weight))))

UNBROKEN = re.compile(r'(₹[\d,.]+|\d[\d,.]*) (?=(?:crore|lakh|percentage)\b|[\u0900-\u0dff])')

def wrap(text, size, width, weight=800, balance=False):
    if balance:     # same number of lines, evened out, so a caption never ends in one stray word
        n, w = len(wrap(text, size, width, weight)), width
        while w > width * .45 and len(wrap(text, size, w - 20, weight)) == n and all(measure(l, size, weight) <= w - 20 for l in wrap(text, size, w - 20, weight)): w -= 20
        return wrap(text, size, w, weight)
    lines, current = [], ''
    for word in [w.replace('\u00a0', ' ') for w in UNBROKEN.sub('\\1\u00a0', ' '.join(text.split())).split(' ') if w]:
        trial = f'{current} {word}'.strip()
        if current and measure(trial, size, weight) > width: lines.append(current); current = word
        else: current = trial
    return lines + ([current] if current else [])


# ---- SVG drawing ----------------------------------------------------------------------------
INK, CREAM, TURMERIC, CHILLI, LEAF, HUSK = '#2a1020', '#fff6df', '#f5b700', '#b3261a', '#14503b', '#9c7f55'
THEME = {  # ground, ink, emphasis, awning stripes, motif
    'hook': (TURMERIC, INK, INK, (CHILLI, CREAM), '#e0a400'), 'context': (CREAM, INK, CHILLI, (CHILLI, TURMERIC), '#f1e2bd'),
    'chart': (CREAM, INK, CHILLI, (CHILLI, TURMERIC), '#f1e2bd'), 'explanation': (LEAF, CREAM, TURMERIC, (TURMERIC, CREAM), '#1b6049'),
    'counterpoint': (CHILLI, CREAM, TURMERIC, (CREAM, TURMERIC), '#c23a2c'), 'close': (TURMERIC, INK, INK, (CHILLI, CREAM), '#e0a400')}
IMAGE_LAYOUTS = {'fact_card', 'message', 'recap'}
X0, X1 = 76, 1004


def clean(text): return ''.join(ch for ch in str(text) if ch >= ' ')

def T(x, y, text, size, fill=INK, weight=800, anchor='start', extra=''):
    text = clean(text); fam = family(text); w = weight if fam == 'Latin' else (500 if weight == 500 else 800)
    return (f'<text x="{x:g}" y="{y:g}" font-family="Anek {fam}" font-size="{size:g}" font-weight="{w}" fill="{fill}" text-anchor="{anchor}"{extra}>{escape(text)}</text>')

def box(x, y, w, h, fill, r=0): return f'<rect x="{x:g}" y="{y:g}" width="{w:g}" height="{h:g}" rx="{r:g}" fill="{fill}"/>'

def pill(x, y, text, size, bg, fg, weight=800, anchor='start', pad=.5):
    w = measure(text, size, weight) + size * pad * 2; left = x - w / 2 if anchor == 'middle' else x
    return box(left, y, w, size * 1.6, bg, size * .8) + T(left + size * pad, y + size * 1.13, text, size, fg, weight)

def arrow(x0, y0, x1, y1, color, w=10, head=26):
    a = math.atan2(y1 - y0, x1 - x0); bx, by = x1 - head * math.cos(a), y1 - head * math.sin(a)
    p, q = (x1 - head * 1.5 * math.cos(a - .5), y1 - head * 1.5 * math.sin(a - .5)), (x1 - head * 1.5 * math.cos(a + .5), y1 - head * 1.5 * math.sin(a + .5))
    return (f'<path d="M{x0:.1f} {y0:.1f}L{bx:.1f} {by:.1f}" stroke="{color}" stroke-width="{w}" stroke-linecap="round"/>'
            f'<path d="M{x1:.1f} {y1:.1f}L{p[0]:.1f} {p[1]:.1f}L{q[0]:.1f} {q[1]:.1f}Z" fill="{color}"/>')

def ease(frame, start, length=13):
    t = max(0., min(1., (frame - start) / length)); return 1 - (1 - t) ** 3

def enter(body, p, dy=46):
    """Fade and rise. Once settled the markup is constant, so held frames are rasterised once."""
    if p <= 0: return ''
    return body if p >= 1 else f'<g opacity="{p:.3f}" transform="translate(0 {dy * (1 - p):.1f})">{body}</g>'

def nice_max(v):
    v = float(v) or 1; e = 10 ** math.floor(math.log10(v))
    return next(m * e for m in (1, 1.2, 1.6, 2, 3, 4, 5, 6, 8, 10) if m * e >= v * .999999)

def heading(s, ink):
    size = 92; lines = wrap(s['heading'], size, X1 - X0)
    while len(lines) > 2 or any(measure(l, size) > X1 - X0 for l in lines):
        size -= 6; lines = wrap(s['heading'], size, X1 - X0)
        if size < 50: break
    return ''.join(T(X0, 335 + i * size * 1.03, l, size, ink) for i, l in enumerate(lines[:3])), 335 + (len(lines[:3]) - 1) * size * 1.03

def picture(s, y, h, ink):
    if not s['image']: return ''
    out = (f'<clipPath id="pic"><rect x="{X0}" y="{y}" width="{X1 - X0}" height="{h}" rx="30"/></clipPath>'
           f'<image href="{s["image"]}" x="{X0}" y="{y}" width="{X1 - X0}" height="{h}" preserveAspectRatio="xMidYMid slice" clip-path="url(#pic)"/>')
    return out + (T(X1, y + h + 38, s['credit'], 28, ink, 500, 'end') if s['credit'] else '')

def rows(items, top, bottom, ink, hot, frame, reveals, signed=False):
    out, n = '', len(items); step = min(270, (bottom - top) / max(1, n))
    for i, c in enumerate(items):
        value = c['signed'] if signed else c['display']; size = fit(value, X1 - X0, 150 if step > 230 else 118); y = top + i * step + (20 if i else 0)
        body = (box(X0, y - 20, X1 - X0, 3, ink) if i else '') + T(X0, y + size * .95, value, size, hot)
        label = f"{c['label']}, {c['interval'] or c['period_label']}" if (c['interval'] or c['period_label']) else c['label']
        body += T(X0, y + size * .95 + 58, label, fit(label, X1 - X0, 44, 500), ink, 500)
        out += enter(body, ease(frame, reveals[min(i, len(reveals) - 1)]))
    return out

def body(s, f):
    ground, ink, hot, _, _ = THEME[s['role']]; items, kind, reveals = s['items'], s['type'], s['reveals']
    head, base = heading(s, ink); out = head if s['role'] == 'hook' else enter(head, ease(f, 2))
    if kind == 'big_number':
        c, a, b = items[0], items[1], items[2]; size = fit(c['signed'], X1 - X0, 430)
        p = ease(f, 3, 11); cy = 880
        big = T(X0 - size * .03, cy, c['signed'], size, ink)
        out += '' if p <= 0 else big if p >= 1 else f'<g opacity="{min(1, p * 1.6):.3f}" transform="translate({X0} {cy}) scale({.82 + .18 * p:.4f}) translate({-X0} {-cy})">{big}</g>'
        label = f"{c['label']}, {c['interval']}"; ls = fit(label, X1 - X0 - 50, 50, 700)
        out += enter(pill(X0, cy + 60, label, ls, ink, ground, 700), ease(f, 12))
        x = X0; y = cy + 270; ps = 64; one = T(x, y, a['display'], ps, ink); x2 = x + measure(a['display'], ps)
        out += enter(one + arrow(x2 + 28, y - 22, x2 + 128, y - 22, CHILLI, 10, 24) + T(x2 + 160, y, b['display'], ps, ink), ease(f, 24))
    elif kind == 'fact_card':
        c = items[0]; top = base + 60
        if s['image']: out += enter(picture(s, top, 480, ink), ease(f, 5)); cy = top + 480 + 210
        else: cy = 860
        size = fit(c['display'], X1 - X0, 200 if s['image'] else 280); label = f"{c['label']}, {c['period_label']}" if c['period_label'] else c['label']
        block = T(X0 - 4, cy, c['display'], size, hot) + T(X0, cy + 66, label, fit(label, X1 - X0, 52, 700), ink, 700)
        if c['dates']: block += T(X0, cy + 118, c['dates'], 38, ink, 500)
        out += enter(block, ease(f, reveals[-1]))
    elif kind == 'comparison_bars':
        a, b, d = items; hi = nice_max(max(a['value'], b['value'])); bot, tall = 1050, 440
        yy = lambda v: bot - tall * v / hi
        out += enter(T(X0, base + 62, f"{a['unit_name']}. Scale starts at zero.", 42, ink, 500), ease(f, 5))
        for t in (hi / 2, hi): out += box(170, yy(t) - 1, X1 - 170, 2, '#e3d3a8') + T(150, yy(t) + 12, f'{t:g}', 36, ink, 500, 'end')
        out += T(150, bot + 12, '0', 36, ink, 500, 'end')
        p = [ease(f, 6, 18), ease(f, reveals[0], 20)]
        for i, (c, cx, color) in enumerate(((a, 360, HUSK), (b, 800, hot))):
            h = tall * c['value'] / hi * p[i]; w = 240; r = min(12, h)
            if h > .5: out += f'<path d="M{cx - w / 2} {bot}V{bot - h + r:.1f}q0 {-r:.1f} {r:.1f} {-r:.1f}H{cx + w / 2 - r:.1f}q{r:.1f} 0 {r:.1f} {r:.1f}V{bot}Z" fill="{color}"/>'
            size = fit(c['display'], 330, 66); wide = measure(c['display'], size) + 24     # ground-coloured backing keeps gridlines off the label
            out += enter(box(cx - wide / 2, yy(c['value']) - 84, wide, 72, ground) + T(cx, yy(c['value']) - 26, c['display'], size, ink, 800, 'middle'), 0 if p[i] < 1 else ease(f, (24 if i == 0 else reveals[0] + 20), 6), 14)
            out += T(cx, bot + 62, c['period_label'], 48, ink, 800, 'middle') + T(cx, bot + 106, c['dates'], fit(c['dates'], 420, 32, 500), ink, 500, 'middle')
        out += box(170, bot - 1, X1 - 170, 4, ink)
        ya, yb = yy(a['value']), yy(b['value'])
        if abs(ya - yb) > 34 and len(reveals) > 1:
            mark = box(480, ya - 2, 196, 4, ink) + arrow(580, ya, 580, yb, ink, 8, 22)
            out += enter(mark, ease(f, reveals[1]), 0)
        out += enter(_delta(d, hot, 360 if ya >= yb else 800, min(ya, yb) if abs(ya - yb) < 150 else max(ya, yb)), ease(f, reveals[-1]))
    elif kind == 'fact_list': out += rows(items, base + 110, 1215, ink, hot, f, reveals)
    elif kind == 'change_pair':
        a, b, d = items; label = a['label']
        out += enter(T(X0, 610, label, fit(label, X1 - X0, 60, 700), ink, 700), ease(f, reveals[0] + 8))
        p2 = ease(f, reveals[-1]); size = min(fit(a['display'], 390, 230), fit(b['display'], 390, 230)); y = 860
        def side(c, x, color): return T(x, y, c['display'], size, color) + T(x + 4, y + 66, c['period_label'], 44, ink, 500)
        out += enter(side(a, X0 - 4, ink), p2) + enter(arrow(480, y - 70, 580, y - 70, ink, 12, 28), ease(f, reveals[-1] + 14)) + enter(side(b, 620, hot), ease(f, reveals[-1] + 18))
        out += enter(pill(X0, 1040, d['signed'], fit(d['signed'], 800, 62, 700), ink, ground, 700), ease(f, reveals[-1] + 32))
    elif kind == 'recap':
        top = base + 60
        if s['image']: out += enter(picture(s, top, 260, ink), ease(f, 4)); top += 340
        else: top += 40
        out += rows(items, top, 1180, ink, hot, f, reveals, signed=True)
        out += enter(T(X0, 1212, 'Explainer only. Not investment advice.', 38, ink, 700), ease(f, reveals[-1]))
    elif kind == 'message':
        top = base + 70
        if s['image']: out += enter(picture(s, top, 400, ink), ease(f, 5)); top += 470
        for i, text in enumerate(s['lines']):
            wrapped = wrap(text, 62, X1 - X0 - 40, 700)
            out += enter(box(X0, top, 8, 72 * len(wrapped), hot) + ''.join(T(X0 + 40, top + 54 + j * 72, l, 62, ink, 700) for j, l in enumerate(wrapped)), ease(f, reveals[min(i, len(reveals) - 1)]))
            top += 72 * len(wrapped) + 60
    return out

def _delta(d, hot, cx, top):
    text = d['signed']; size = fit(text, 300, 84); w = measure(text, size) + 56; y = max(425, top - 250)
    return box(cx - w / 2, y, w, 116, hot, 26) + T(cx, y + 58 + size * .33, text, size, CREAM, 800, 'middle')

def awning(stripes):
    return ''.join(f'<path d="M{i * 120} 0h120v78a60 60 0 0 1 -120 0Z" fill="{stripes[i % 2]}"/>' for i in range(9))

def scene_svg(s, f):
    ground, ink, hot, stripes, motif = THEME[s['role']]
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}">', box(0, 0, W, H, ground)]
    out += [f'<path d="M{45 + i * 110} 1640l38 60l-38 60l-38 -60Z" fill="{motif}"/>' for i in range(10)]
    out.append(body(s, f))
    if s['source_line']: out.append(T(X0, 1268, s['source_line'], fit(s['source_line'], X1 - X0, 32, 500), ink, 500))
    p = ease(f, 0, 9)
    if s['wipe'] and p < 1: out.append(box(0, H * p, W, H * (1 - p), s['wipe']))
    out.append(awning(stripes))
    if s['badge']: out.append(T(X0, 212, s['badge'], fit(s['badge'], X1 - X0 - 60, 33, 700), ink, 700, extra=' letter-spacing="1.5"'))
    cue = next((c for c in s['cues'] if c['start'] <= f < c['end']), None) if s['burn'] else None
    if cue:
        lines = cue['lines']; size = min([54] + [fit(l, 850, 54, 700) for l in lines]); bw = max(measure(l, size, 700) for l in lines) + 72; bh = len(lines) * 68 + 40
        out.append(box((W - bw) / 2, 1410 - bh / 2, bw, bh, INK, 24)); out += [T(W / 2, 1410 - bh / 2 + 72 + i * 68, l, size, CREAM, 700, 'middle') for i, l in enumerate(lines)]
    if s['draft']: out.append(f'<g transform="rotate(-24 540 900)" opacity=".2">{T(540, 940, "DRAFT, NOT APPROVED", 96, ink, 800, "middle")}</g>')
    return ''.join(out) + '</svg>'

def thumb_svg(t, variant):
    badge = T(X0, 212, t['badge'], fit(t['badge'], X1 - X0, 36, 700), INK if variant == 'A' else CREAM, 700, extra=' letter-spacing="1.5"')
    head = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}">'
    if variant == 'A':
        size = fit(t['hero'], X1 - X0, 520); out = box(0, 0, W, H, TURMERIC) + awning((CHILLI, CREAM)) + badge
        out += ''.join(T(X0, 420 + i * 124, l, 120, INK) for i, l in enumerate(wrap(t['subject'], 120, X1 - X0)[:2]))
        out += T(X0 - 10, 1090, t['hero'], size, CHILLI if size else INK) + ''.join(T(X0, 1230 + i * 92, l, 84, INK) for i, l in enumerate(wrap(t['label'], 84, X1 - X0)[:2]))
        return head + out + pill(X0, 1420, t['interval'], fit(t['interval'], X1 - X0 - 70, 64, 700), INK, TURMERIC, 700) + '</svg>'
    a, b = t['from'], t['to']; hi = max(a['value'], b['value']) or 1; out = box(0, 0, W, H, LEAF) + awning((TURMERIC, CREAM)) + badge
    out += ''.join(T(X0, 400 + i * 112, l, 108, CREAM) for i, l in enumerate(wrap(t['question'], 108, X1 - X0)[:3]))
    for c, cx, color in ((a, 300, CREAM), (b, 780, TURMERIC)):
        h = 560 * c['value'] / hi; out += box(cx - 170, 1500 - h, 340, h, color, 14) + box(cx - 170, 1480, 340, 20, color)
        out += T(cx, 1500 - h - 34, c['display'], fit(c['display'], 440, 96), CREAM, 800, 'middle') + T(cx, 1580, c['period_label'], 60, CREAM, 700, 'middle')
    return head + out + '</svg>'


# ---- specifications and cache keys ----------------------------------------------------------
UNIT_NAMES = {'INR_crore': '₹ crore', 'INR_lakh': '₹ lakh', 'INR': '₹', 'percent': 'Per cent', 'count': 'Count'}

class Plan:
    """Resolved view of a snapshot for one mode, with chained cache keys per scene."""

    def __init__(self, snap, mode, root: Path):
        self.snap, self.mode, self.root = snap, mode, Path(root); self.size = SIZES[mode]
        sb = snap['storyboard']; self.book = ClaimBook(snap['claims'], sb['language']); self.scenes, offset = [], 0
        self.total = sum(s['frames'] for s in snap['scenes']); previous = None
        for s in snap['scenes']:
            e = {'scene': s, 'role': s['role'], 'frames': s['frames'], 'offset': offset}
            e['display'] = [self.book.resolve(x['text']) for x in s['sentences']]; e['spoken'] = [self.book.resolve(x['text'], spoken=True) for x in s['sentences']]
            e['text_hash'] = digest(e['display']); asset = snap['assets'].get(s['narration_asset'])
            fresh = asset and s['narration_hash'] == e['text_hash']
            e['voice'] = 'recording' if fresh else 'synthetic' if sb['language'] == 'en' and has_scratch_voice() else 'silent'
            e['stale_recording'] = bool(asset and not fresh); e['recording'] = asset if fresh else None
            override = s['caption_override']; e['override'] = override['cues'] if override and override['base'] == e['text_hash'] else None
            e['stale_override'] = bool(override and not e['override'])
            e['narration_key'] = digest([CODE, 'narration', e['voice'], asset['sha'] if fresh else (e['spoken'], VOICE), e['display'], e['frames']])
            e['captions_key'] = digest([CODE, 'captions', e['narration_key'], e['display'], e['override']])
            e['spec'] = self.spec(s, e, previous)
            e['visual_key'] = digest([CODE, 'visual', e['captions_key'], e['spec'], self.size, offset, self.total])
            self.scenes.append(e); offset += s['frames']; previous = s['role']
        self.thumb = self.thumb_spec()
        self.thumb_keys = {v: digest([CODE, 'thumbnail', v, self.thumb]) for v in 'AB'}
        self.final_key = digest([self.mode, [(e['narration_key'], e['visual_key']) for e in self.scenes]])

    def badge(self):
        sb = self.snap['storyboard']; parts = ['DRAFT'] if self.mode == 'draft' else []
        if sb['fictional']: parts.append('FICTIONAL EXAMPLE')
        if self.synthetic_voice(): parts.append('SYNTHETIC VOICE')
        return ' · '.join(parts)

    def synthetic_voice(self):
        """Decided from all scenes up front, so the on-screen label is the same throughout."""
        sb = self.snap['storyboard']
        return sb['language'] == 'en' and has_scratch_voice() and any(not (s['narration_asset'] in self.snap['assets'] and s['narration_hash'] == digest([self.book.resolve(x['text']) for x in s['sentences']])) for s in self.snap['scenes'])

    def item(self, key):
        c = self.book.items[key]
        return {'display': c['display'], 'signed': c['signed'], 'label': c['label'], 'period_label': c['period_label'] or '', 'interval': c['interval'],
                'value': float(c['number']) if c['number'] is not None else 0., 'unit_name': UNIT_NAMES.get(c['unit'], ''),
                'dates': f"{nice_date(c['period_start'])} to {nice_date(c['period_end'])}" if c['period_start'] and c['period_end'] and c['period_start'] != c['period_end'] else ''}

    def spec(self, s, e, previous):
        v = s['visual']; keys = [k for k in v['claims'] if k in self.book.items]
        if v['type'] == 'big_number' and keys: keys = self.book.with_inputs(keys)
        titles = []
        for k in self.book.with_inputs(sorted({*keys, *(k for x in s['sentences'] for k in x['claims'])}, key=lambda k: list(self.book.raw).index(k) if k in self.book.raw else 99)):
            src = self.snap['source_by_key'].get((self.book.raw.get(k) or {}).get('source_key'))
            if src and src['title'] not in titles: titles.append(src['title'])
        asset = self.snap['assets'].get(s['asset_id']); right = next((r for r in self.snap['rights'] if r['asset_id'] == s['asset_id'] and asset), None)
        return {'role': s['role'], 'type': v['type'], 'heading': self.book.resolve(s['heading']), 'items': [self.item(k) for k in keys], 'lines': e['display'] if v['type'] == 'message' else [],
                'source_line': f'Source: {titles[0]}' if len(titles) == 1 else f'Sources: {titles[0]} and {len(titles) - 1} more' if titles else '',
                'image': 'visual.png' if asset and v['type'] in IMAGE_LAYOUTS else None, 'image_sha': asset['sha'] if asset else None, 'credit': (right or {}).get('attribution') or '',
                'badge': self.badge(), 'draft': self.mode == 'draft', 'burn': True, 'wipe': THEME[previous][0] if previous and THEME[previous][0] != THEME[s['role']][0] else None}

    def thumb_spec(self):
        items = self.book.items; a, b = next(k for k, c in self.book.raw.items() if c['use_as'] == 'comparison_from'), next(k for k, c in self.book.raw.items() if c['use_as'] == 'comparison_to')
        lead = items['growth'] if not items['growth']['problem'] else items['change']; sb = self.snap['storyboard']; verb = {'rose': 'grew', 'fell': 'shrank'}.get(lead['verb'], 'held still')
        return {'subject': sb['subject'], 'hero': lead['signed'], 'label': lead['label'], 'interval': lead['interval'] or '', 'from': self.item(a), 'to': self.item(b),
                'question': f"How {sb['subject']} {verb}", 'badge': 'FICTIONAL EXAMPLE' if sb['fictional'] else ''}

    # cache ------------------------------------------------------------------------------------
    def path(self, stage, key, ext): return self.root / 'cache' / f'{stage}-{key[:40]}{ext}'

    def cached(self, stage, key, ext):
        p = self.path(stage, key, ext); meta = p.with_suffix(p.suffix + '.json')
        try: info = json.loads(meta.read_text('utf-8')); return info if p.is_file() and p.stat().st_size == info['bytes'] and file_sha(p) == info['sha'] else None
        except (OSError, ValueError, KeyError): return None

    def store(self, stage, key, ext, made: Path, info=None):
        p = self.path(stage, key, ext); p.parent.mkdir(parents=True, exist_ok=True); info = dict(info or {}, bytes=made.stat().st_size, sha=file_sha(made))
        os.replace(made, p); tmp = p.with_suffix(p.suffix + f'.{uuid.uuid4().hex}.tmp'); tmp.write_text(json.dumps(info), 'utf-8'); os.replace(tmp, p.with_suffix(p.suffix + '.json'))
        return info

    def keys(self):
        out = {e['role']: {'narration': e['narration_key'], 'captions': e['captions_key'], 'visual': e['visual_key']} for e in self.scenes}
        out['thumbnails'] = dict(self.thumb_keys); return out

    def status(self):
        def exists(stage, key, ext): return 'ready' if self.path(stage, key, ext).is_file() else 'needs render'
        return {'scenes': [{'role': e['role'], 'voice': e['voice'], 'recording_out_of_date': e['stale_recording'], 'caption_edit_out_of_date': e['stale_override'],
                            'narration': exists('narration', e['narration_key'], '.wav'), 'captions': exists('narration', e['narration_key'], '.wav'), 'visual': exists('visual', e['visual_key'], '.mp4')} for e in self.scenes],
                'thumbnails': {v: exists('thumbnail', k, '.png') for v, k in self.thumb_keys.items()}}


# ---- narration ------------------------------------------------------------------------------
def frames_of(seconds): return math.ceil(seconds * FPS - 1e-6)

def layout_speech(lengths, frames, role):
    """Start frame of each sentence. Spreads spare time into the gaps, never overlaps."""
    room = frames - LEAD - TAIL; need = sum(lengths) + GAP * (len(lengths) - 1)
    if need > room: raise RuntimeError(f"Narration for '{role}' needs {(need + LEAD + TAIL) / FPS:.1f} s but the scene is {frames / FPS:.1f} s. Shorten the text or lengthen the scene.")
    gap = GAP + min(14, (room - need) // max(1, len(lengths))); at, starts = LEAD, []
    for n in lengths: starts.append(at); at += n + gap
    return starts

def build_narration(plan, e, tmp: Path):
    n, out = e['frames'], tmp / 'narration.wav'; exact = f'aresample={RATE},aformat=sample_fmts=s16:channel_layouts=stereo,apad,atrim=end_sample={n * SPF},asetpts=N/SR/TB'
    tail = ['-c:a', 'pcm_s16le', '-ar', RATE, '-ac', 2, '-fflags', '+bitexact', out]; weights = [max(1, len(t)) for t in e['display']]; info = {'voice': e['voice']}
    if e['voice'] == 'recording':
        src = e['recording']['path']; seconds = float(ffprobe(src)['format']['duration'])
        if seconds * FPS > n + .5: raise RuntimeError(f"Your recording for '{e['role']}' is {seconds:.1f} s but the scene is {n / FPS:.1f} s. Re-record it or lengthen the scene. It is never sped up.")
        log = run(['ffmpeg', '-hide_banner', '-nostdin', '-i', src, '-vn', '-af', 'silencedetect=noise=-38dB:d=0.25', '-f', 'null', '-'])
        starts = [float(x) for x in re.findall(r'silence_start: (-?[\d.]+)', log)]; ends = [float(x) for x in re.findall(r'silence_end: ([\d.]+)', log)]
        first = ends[0] if ends and starts and starts[0] <= .05 else 0.; last = starts[-1] if starts and len(starts) > len(ends) or (ends and ends[-1] >= seconds - .06) else seconds
        lead = min(LEAD, max(0, int(n - seconds * FPS))); at = lead + first * FPS; span = max(1, (last - first)) * FPS / sum(weights); spans = []
        for w in weights: spans.append([round(at), min(n, round(at + w * span))]); at += w * span
        ff('-i', src, '-vn', '-af', f'loudnorm=I=-16:TP=-1.5:LRA=11,adelay={round(lead * 1000 / FPS)}:all=1,{exact}', *tail); info['timing'] = 'estimated from text length'
    elif e['voice'] == 'synthetic':
        def speak(i):
            (tmp / f's{i}.txt').write_text(e['spoken'][i], 'utf-8'); ff('-f', 'lavfi', '-i', f'flite=textfile=s{i}.txt:voice={VOICE}', '-c:a', 'pcm_s16le', f's{i}.wav', cwd=tmp)
            return float(ffprobe(tmp / f's{i}.wav')['format']['duration'])
        with ThreadPoolExecutor(WORKERS) as pool: seconds = list(pool.map(speak, range(len(weights))))
        room = (n - LEAD - TAIL - GAP * (len(seconds) - 1)) / FPS; tempo = max(1., min(MAX_TEMPO, sum(seconds) / max(.1, room - .1 * len(seconds))))
        lengths = [frames_of(s / tempo) for s in seconds]; starts = layout_speech(lengths, n, e['role']); spans = [[a, a + l] for a, l in zip(starts, lengths)]
        args, chain = [], []
        for i, a in enumerate(starts): args += ['-i', tmp / f's{i}.wav']; chain.append(f'[{i}:a]atempo={tempo:.5f},aresample={RATE},adelay={a * SPF}S:all=1[a{i}]')
        chain.append(''.join(f'[a{i}]' for i in range(len(starts))) + f'amix=inputs={len(starts)}:normalize=0:duration=longest,loudnorm=I=-16:TP=-1.5:LRA=11,{exact}[out]')
        ff(*args, '-filter_complex', ';'.join(chain), '-map', '[out]', *tail); info.update(timing='measured per sentence', tempo=round(tempo, 3))
    else:
        lengths = [frames_of(w / 15) for w in weights]; scale = min(1., (n - LEAD - TAIL - GAP * (len(weights) - 1)) / sum(lengths)); lengths = [max(1, int(l * scale)) for l in lengths]
        starts = layout_speech(lengths, n, e['role']); spans = [[a, a + l] for a, l in zip(starts, lengths)]
        ff('-f', 'lavfi', '-i', f'anullsrc=r={RATE}:cl=stereo', '-af', f'atrim=end_sample={n * SPF}', *tail); info['timing'] = 'estimated, silent placeholder'
    if int(ffprobe(out)['streams'][0]['duration_ts']) != n * SPF: raise RuntimeError(f"Narration for '{e['role']}' is not sample-exact")
    info['spans'] = spans; return out, info


# ---- captions -------------------------------------------------------------------------------
def build_cues(e, spans):
    if e['override']: return [{'start': c['start'], 'end': c['end'], 'lines': caption_lines(c['text'])} for c in e['override']]
    cues = []
    for text, (a, b) in zip(e['display'], spans):
        lines = wrap(text, 54, 850, 700, balance=True); groups = [lines[i:i + 2] for i in range(0, len(lines), 2)]; weight = [len(' '.join(g)) for g in groups]; at = a
        for i, g in enumerate(groups):
            end = b if i == len(groups) - 1 else round(a + (b - a) * sum(weight[:i + 1]) / sum(weight)); cues.append({'start': at, 'end': max(at + 1, end), 'lines': g}); at = end
    for c, d in zip(cues, cues[1:]):    # hold a caption through short pauses so it does not flicker
        if 0 < d['start'] - c['end'] <= 24: c['end'] = d['start']
    if cues: cues[-1]['end'] = min(e['frames'], cues[-1]['end'] + 9)
    return cues

def caption_lines(text):
    lines = [l for part in text.split('\n') for l in wrap(part, 54, 850, 700)]; return lines[:3]

def stamp(frame):
    ms = round(frame * 1000 / FPS); h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000); return f'{h:02}:{m:02}:{s:02},{ms:03}'

def to_srt(scenes):
    out = [(e['offset'] + c['start'], e['offset'] + c['end'], '\n'.join(c['lines'])) for e in scenes for c in e['cues']]
    return '\n'.join(f'{i}\n{stamp(a)} --> {stamp(b)}\n{t}\n' for i, (a, b, t) in enumerate(out, 1))

SRT_TIME = re.compile(r'^\s*(\d{1,2}):(\d\d):(\d\d)[,.](\d{3})\s*-->\s*(\d{1,2}):(\d\d):(\d\d)[,.](\d{3})')

def parse_srt(text, total):
    cues, last = [], 0
    for block in re.split(r'\n\s*\n', text.replace('\ufeff', '').replace('\r\n', '\n').strip()):
        lines = block.split('\n'); i = next((k for k, l in enumerate(lines[:2]) if SRT_TIME.match(l)), None)
        if i is None: raise ValueError(f'Caption block {len(cues) + 1} has no valid timing line')
        g = [int(x) for x in SRT_TIME.match(lines[i]).groups()]; a, b = (round(((h * 60 + m) * 60 + s + ms / 1000) * FPS) for h, m, s, ms in (g[:4], g[4:]))
        body = '\n'.join(re.sub(r'<[^>]*>|\{\\[^}]*\}', '', l).strip() for l in lines[i + 1:]).strip()
        if not body: raise ValueError(f'Caption {len(cues) + 1} is empty')
        if len(body) > 160: raise ValueError(f'Caption {len(cues) + 1} is longer than 160 characters')
        if a >= b: raise ValueError(f'Caption {len(cues) + 1} ends before it starts')
        if a < last: raise ValueError(f'Caption {len(cues) + 1} overlaps the one before it')
        if b > total: raise ValueError(f'Caption {len(cues) + 1} runs past the end of the video')
        cues.append({'start': a, 'end': b, 'text': body}); last = b
    return cues


# ---- picture --------------------------------------------------------------------------------
def rasterise(tasks, width, resources):
    if not tasks: return
    lanes = [tasks[i::WORKERS] for i in range(min(WORKERS, len(tasks)))]
    def lane(t): run([sys.executable, '-I', ROOT / 'raster_worker.py'], stdin=json.dumps({'tasks': t, 'width': width, 'fonts': FONTS, 'resources': str(resources)}))
    with ThreadPoolExecutor(len(lanes)) as pool: list(pool.map(lane, lanes))

def prepare_image(asset, out: Path):
    """Decode with a fixed demuxer and re-encode, so nothing but pixels from the original reaches a frame."""
    head = Path(asset['path']).read_bytes()[:12]; kind = image_kind(head)
    if not kind: raise RuntimeError(f"{asset['name']} is not a PNG, JPEG or WebP image")
    ff('-protocol_whitelist', 'file', '-f', kind, '-i', asset['path'], '-frames:v', 1, '-vf', "scale='min(1400,iw)':-2", '-pix_fmt', 'rgb24', out)

def image_kind(head):
    return 'png_pipe' if head.startswith(b'\x89PNG\r\n\x1a\n') else 'jpeg_pipe' if head.startswith(b'\xff\xd8\xff') else 'webp_pipe' if head[:4] == b'RIFF' and head[8:12] == b'WEBP' else None

def draw_scene(plan, e, tmp: Path):
    """Write each distinct frame once. Returns raster tasks and the hold list."""
    spec = dict(e['spec'], cues=e['cues'], reveals=[a for a, _ in e['spans']] or [0]); seen, tasks, holds = {}, [], []
    if spec['image']: prepare_image(plan.snap['assets'][e['scene']['asset_id']], tmp / 'visual.png')
    for f in range(e['frames']):
        svg = scene_svg(spec, f)
        if svg not in seen:
            seen[svg] = f'f{len(seen):04}.png'; path = tmp / (seen[svg][:-4] + '.svg'); path.write_text(svg, 'utf-8'); tasks.append((str(path), str(tmp / seen[svg])))
        if holds and holds[-1][0] == seen[svg]: holds[-1][1] += 1
        else: holds.append([seen[svg], 1])
    return tasks, holds

def encode_scene(plan, e, tmp: Path, holds):
    w, h = plan.size; n = e['frames']; listing = ['ffconcat version 1.0']
    for name, count in holds + [[holds[-1][0], 1]]: listing += [f'file {name}', 'option framerate 30', f'duration {count / FPS:.6f}']
    (tmp / 'frames.txt').write_text('\n'.join(listing), 'utf-8'); out = tmp / 'visual.mp4'; bar = max(6, round(h * .0073))
    ff('-f', 'concat', '-safe', 0, '-i', 'frames.txt', '-f', 'lavfi', '-i', f'color=c={INK}:s={w}x{bar}:r={FPS}',
       '-filter_complex', # convert colour once per distinct frame, then repeat it; the bar supplies the only per-frame change
       f"[0:v]scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,fps={FPS}:round=near[v];[1:v]scale=out_color_matrix=bt709:out_range=tv,format=yuv420p[b];[v][b]overlay=x='-W+W*({e['offset']}+n+1)/{plan.total}':y=0:format=yuv420[o]",
       '-map', '[o]', '-frames:v', n, '-c:v', 'libx264', '-preset', 'veryfast', '-crf', 18, '-bf', 0, '-g', FPS * 2, '-video_track_timescale', 15360, '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709',
       '-an', '-fflags', '+bitexact', 'visual.mp4', cwd=tmp)
    got = int(ffprobe(out, '-count_packets')['streams'][0]['nb_read_packets'])
    if got != n: raise RuntimeError(f"Scene '{e['role']}' rendered {got} frames, expected {n}")
    return out


# ---- whole render ---------------------------------------------------------------------------
def render(snap, mode, root: Path, out: Path, on_stage=lambda s: None):
    """Build what is missing, mux, measure. Returns files plus a per-stage log. Raises if QC fails."""
    plan = Plan(snap, mode, root); log, clock = [], time.monotonic; work = out / 'work'; work.mkdir(parents=True)
    def note(scene, stage, status, t): log.append({'scene': scene, 'stage': stage, 'status': status, 'seconds': round(clock() - t, 2)})
    for e in plan.scenes:
        on_stage(f"Narration: {e['role']}"); t = clock(); info = plan.cached('narration', e['narration_key'], '.wav')
        if info: note(e['role'], 'narration', 'cache', t)
        else:
            tmp = work / f"n-{e['role']}"; tmp.mkdir(); made, info = build_narration(plan, e, tmp); info = plan.store('narration', e['narration_key'], '.wav', made, info); note(e['role'], 'narration', 'built', t)
        e['spans'], e['narration_info'] = info['spans'], info; e['wav'] = plan.path('narration', e['narration_key'], '.wav')
        t = clock(); kept = plan.cached('captions', e['captions_key'], '.json')
        if kept: e['cues'] = json.loads(plan.path('captions', e['captions_key'], '.json').read_text('utf-8'))
        else:
            e['cues'] = build_cues(e, e['spans']); made = work / f"{e['role']}-cues.json"; made.write_text(json.dumps(e['cues'], ensure_ascii=False), 'utf-8'); plan.store('captions', e['captions_key'], '.json', made)
        note(e['role'], 'captions', 'cache' if kept else 'built', t)
    todo = []
    for e in plan.scenes:
        t = clock(); e['mp4'] = plan.path('visual', e['visual_key'], '.mp4')
        if plan.cached('visual', e['visual_key'], '.mp4'): note(e['role'], 'visual', 'cache', t)
        else: todo.append(e)
    def draw(e):
        t = clock(); on_stage(f"Drawing: {e['role']}"); tmp = work / f"v-{e['role']}"; tmp.mkdir(); tasks, holds = draw_scene(plan, e, tmp); rasterise(tasks, plan.size[0], tmp)
        plan.store('visual', e['visual_key'], '.mp4', encode_scene(plan, e, tmp, holds), {'distinct_frames': len(tasks)}); shutil.rmtree(tmp)
        log.append({'scene': e['role'], 'stage': 'visual', 'status': 'built', 'seconds': round(clock() - t, 2), 'distinct_frames': len(tasks)})
    with ThreadPoolExecutor(2 if WORKERS > 2 else 1) as pool: list(pool.map(draw, todo))     # two scenes at a time inside the one job
    on_stage('Thumbnails'); thumbs = {}
    for v, key in plan.thumb_keys.items():
        t = clock(); png = plan.path('thumbnail', key, '.png'); hit = plan.cached('thumbnail', key, '.png'); svg = thumb_svg(plan.thumb, v)
        if not hit: made = work / f'{v}.svg'; made.write_text(svg, 'utf-8'); rasterise([(str(made), str(work / f'{v}.png'))], W, work); plan.store('thumbnail', key, '.png', work / f'{v}.png')
        note(f'thumbnail {v}', 'thumbnail', 'cache' if hit else 'built', t); thumbs[v] = (png, svg)
    on_stage('Joining and checking duration'); t = clock(); files = {}
    def listing(name, field): (work / name).write_text('ffconcat version 1.0\n' + '\n'.join(f"file '{e[field].as_posix()}'" for e in plan.scenes), 'utf-8'); return work / name
    video = out / 'video.mp4'; label = 'Fictional example. ' if snap['storyboard']['fictional'] else ''
    ff('-f', 'concat', '-safe', 0, '-i', listing('v.txt', 'mp4'), '-f', 'concat', '-safe', 0, '-i', listing('a.txt', 'wav'), '-map', '0:v:0', '-map', '1:a:0', '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k',
       '-metadata', f"title={snap['storyboard']['title']}", '-metadata', f'comment={label}{"Draft, not approved." if mode == "draft" else "Facts and rights approved in FRAME OS."}', '-movflags', '+faststart', video)
    note('all', 'mux', 'built', t); t = clock(); qc = measure_output(video, plan.total, plan.size); note('all', 'quality check', 'built', t)
    if not qc['within_one_frame']: raise RuntimeError(f"Duration check failed after muxing: {qc}")
    if qc['peak_db'] < -60 and any(e['voice'] != 'silent' for e in plan.scenes): raise RuntimeError('Audio check failed: narration is silent')
    files['video.mp4'] = 'video'; (out / 'captions.srt').write_text(to_srt(plan.scenes), 'utf-8'); files['captions.srt'] = 'subtitle'
    (out / 'timing.csv').write_text(timing_csv(plan), 'utf-8-sig'); files['timing.csv'] = 'document'
    for v, (png, svg) in thumbs.items():
        name = f'thumbnail_{v.lower()}'; shutil.copyfile(png, out / f'{name}.png'); (out / f'{name}.svg').write_text(svg, 'utf-8'); files[f'{name}.png'] = 'image'; files[f'{name}.svg'] = 'document'
    shutil.rmtree(work); return plan, files, qc, log

def measure_output(path, frames, size):
    with ThreadPoolExecutor(1) as pool:
        heard = pool.submit(run, ['ffmpeg', '-hide_banner', '-nostdin', '-i', path, '-vn', '-af', 'ebur128=peak=true', '-f', 'null', '-']); info = ffprobe(path, '-threads', '0', '-count_frames'); loud = heard.result()
    v = next(s for s in info['streams'] if s['codec_type'] == 'video'); a = next(s for s in info['streams'] if s['codec_type'] == 'audio'); target = frames / FPS
    tail = loud[loud.rfind('Summary:'):]
    def pick(p): m = re.search(p, tail); return float(m[1]) if m else -99.
    times = {'container': float(info['format']['duration']), 'video': float(v['duration']), 'audio': float(a['duration'])}; drift = {k: round((x - target) * FPS, 3) for k, x in times.items()}
    return {'target_seconds': target, 'seconds': times, 'frames': int(v['nb_read_frames']), 'target_frames': frames, 'drift_in_frames': drift, 'size': [v['width'], v['height']],
            'within_one_frame': int(v['nb_read_frames']) == frames and max(map(abs, drift.values())) <= 1 and [v['width'], v['height']] == list(size), 'loudness_lufs': pick(r'I:\s+(-?[\d.]+) LUFS'), 'peak_db': pick(r'Peak:\s+(-?[\d.]+) dBFS')}

def cell(x):
    x = str(x); return "'" + x if x[:1] in '=+-@\t\r' + MINUS else x     # spreadsheet formula guard

def timing_csv(plan):
    f = io.StringIO(); w = csv.writer(f)
    w.writerow(['scene', 'line', 'kind', 'claim_ids', 'start_frame', 'end_frame', 'start', 'end', 'scene_start', 'scene_end', 'narration', 'timing_basis', 'text'])
    for e in plan.scenes:
        for i, (x, text, (a, b)) in enumerate(zip(e['scene']['sentences'], e['display'], e['spans']), 1):
            o = e['offset']; w.writerow([e['role'], i, x['kind'], ' '.join(x['claims']), o + a, o + b, stamp(o + a), stamp(o + b), stamp(o), stamp(o + e['frames']), e['voice'], e['narration_info']['timing'], cell(text)])
    return f.getvalue()

def still(snap, role, root, tmp: Path, width=360):
    """Settled frame of one scene for the editor. Uses estimated reveals, so it needs no audio."""
    import resvg_py
    plan = Plan(snap, 'final', root); e = next(x for x in plan.scenes if x['role'] == role)
    if e['spec']['image']: prepare_image(snap['assets'][e['scene']['asset_id']], tmp / 'visual.png')
    cues = build_cues(e, [[0, 1]] * len(e['display'])); spec = dict(e['spec'], reveals=[0], cues=[dict(cues[-1], start=0, end=10 ** 6)] if cues else [])
    return bytes(resvg_py.svg_to_bytes(svg_string=scene_svg(spec, 9999), width=width, skip_system_fonts=True, font_files=FONTS, resources_dir=str(tmp)))
