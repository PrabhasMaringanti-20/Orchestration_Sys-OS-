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


# ---- SVG drawing: the One Shape look --------------------------------------------------------
# One accent tile carries the story. Every scene hands it on at the same resting place (REST), so the
# video reads as one move while each scene still depends only on its own facts and can be cached alone.
PAPER, INK, GREY, PALE, ACCENT, OCHRE = '#eceae4', '#24231f', '#67635a', '#d3cfc5', '#a8772b', '#7d5a22'     # OCHRE: accent dark enough for small text
IMAGE_LAYOUTS = {'fact_card', 'message', 'recap'}
X0, X1, CX = 76, 1004, 540
REST = (512, 742, 56, 56, 1)      # x, y, width, height, fill opacity
MOVE, LEAVE, PUSH = 22, 15, .03   # frames for a tile move, frames to clear a scene, slow camera push


def clean(text): return ''.join(ch for ch in str(text) if ch >= ' ')

def T(x, y, text, size, fill=INK, weight=800, anchor='middle', extra=''):
    text = clean(text); fam = family(text); w = weight if fam == 'Latin' else (500 if weight == 500 else 800)
    return (f'<text x="{x:g}" y="{y:g}" font-family="Anek {fam}" font-size="{size:g}" font-weight="{w}" fill="{fill}" text-anchor="{anchor}"{extra}>{escape(text)}</text>')

def box(x, y, w, h, fill, extra=''): return f'<rect x="{x:.2f}" y="{y:.2f}" width="{w:.2f}" height="{h:.2f}" fill="{fill}"{extra}/>' if w > .05 and h > .05 else ''

def ease(frame, start, length=16):
    t = max(0., min(1., (frame - start) / length)); return 1 - (1 - t) ** 3

def glide(frame, start, length=MOVE):
    t = max(0., min(1., (frame - start) / length)); return 4 * t ** 3 if t < .5 else 1 - (2 - 2 * t) ** 3 / 2

def mix(a, b, p): return tuple(x + (y - x) * p for x, y in zip(a, b))

def enter(body, p, dy=30):
    """Fade and rise."""
    return '' if p <= 0 or not body else body if p >= 1 else f'<g opacity="{p:.3f}" transform="translate(0 {dy * (1 - p):.2f})">{body}</g>'

def tile(r):
    """The one shape. Fill opacity 0 leaves an outline, which stands for an amount that was lost."""
    x, y, w, h, a = r
    if w <= .05 or h <= .05: return ''
    if a >= 1: return box(x, y, w, h, ACCENT)
    s = min(5, w, h); return f'<rect x="{x + s / 2:.2f}" y="{y + s / 2:.2f}" width="{w - s:.2f}" height="{h - s:.2f}" fill="{ACCENT}" fill-opacity="{a:.3f}" stroke="{ACCENT}" stroke-width="{s:g}"/>'

def dots(points, size, color):
    return f'<path d="{"".join(f"M{x:.1f} {y:.1f}h.01" for x, y in points)}" stroke="{color}" stroke-width="{size:.2f}" stroke-linecap="round"/>' if points else ''

def rings(points, size): return ''.join(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{size / 2 - 2.5:.2f}" fill="none" stroke="{ACCENT}" stroke-width="5"/>' for x, y in points)

def nudge(points, size, p):
    """Dots opening out from the resting tile (p=0) to their places (p=1)."""
    xs, ys = [x for x, _ in points], [y for _, y in points]; w, h = max(xs) - min(xs) or 1, max(ys) - min(ys) or 1; x, y, tw, th, _ = REST
    small = min(tw, th) / math.sqrt(len(points)) * 1.35; inner = lambda v, lo, span, at, room: at + small / 2 + (v - lo) / span * (room - small)
    return [mix((inner(a, min(xs), w, x, tw), inner(b, min(ys), h, y, th)), (a, b), p) for a, b in points], small + (size - small) * p

def dot_grid(n, cy, wide, tall, most=74):
    """Exactly n dots, in full rows when n divides evenly near the best fit. Counted from the bottom row up."""
    ideal = math.sqrt(n * wide / tall); even = [c for c in range(max(1, math.ceil(ideal * .75)), math.floor(ideal * 1.34) + 1) if n % c == 0]
    cols = min(even, key=lambda c: abs(c - ideal)) if even else max(1, round(ideal)); lines = math.ceil(n / cols); step = min(wide / cols, tall / lines, most)
    return [(CX + (i % cols - (cols - 1) / 2) * step, cy + ((lines - 1) / 2 - i // cols) * step) for i in range(n)], step * (.46 if n > 300 else .62)

def whole(c, top): return c['value'] == int(c['value']) and 0 <= c['value'] <= top
def dated(c): when = c['interval'] or c['period_label']; return f"{c['label']}, {when}" if when else c['label']
def small(y, text, size=42, fill=GREY, weight=500, width=X1 - X0, x=CX, anchor='middle'): return T(x, y, text, fit(text, width, size, weight), fill, weight, anchor)

def stacked(text, y, size, most, gap=1.05):
    """Centred lines that shrink until all of the text fits, so a long name is never cut."""
    while size > 40 and (len(wrap(text, size, X1 - X0)) > most or any(measure(l, size) > X1 - X0 for l in wrap(text, size, X1 - X0))): size -= 4
    return ''.join(T(CX, y + i * size * gap, l, size) for i, l in enumerate(wrap(text, size, X1 - X0, balance=True)))

def heading(s):
    big = s['role'] == 'hook'; size, weight = (84, 800) if big else (56, 700); lines = wrap(s['heading'], size, 860, weight, balance=True)
    while len(lines) > 2 or any(measure(l, size, weight) > X1 - X0 for l in lines):
        size -= 4; lines = wrap(s['heading'], size, X1 - X0, weight)
        if size < 44: break
    lines = lines[:3]; return ''.join(T(CX, 350 + i * size * 1.06, l, size, INK if big else GREY, weight) for i, l in enumerate(lines)), 350 + (len(lines) - 1) * size * 1.06

def picture(s, y, h):
    return (f'<clipPath id="pic"><rect x="{X0}" y="{y:g}" width="{X1 - X0}" height="{h:g}"/></clipPath>'
            f'<image href="{s["image"]}" x="{X0}" y="{y:g}" width="{X1 - X0}" height="{h:g}" preserveAspectRatio="xMidYMid slice" clip-path="url(#pic)"/>') + (T(X1, y + h + 36, s['credit'], 28, GREY, 500, 'end') if s['credit'] else '')

def parts(a, b): a, b = max(0., a), max(0., b); return min(a, b), abs(b - a), max(a, b) or 1., 1 if b >= a else 0     # shared, changed, largest, gained?

def rule(y, w=150): return (CX - w / 2, y, w, 8, 1)

def listed(items, top, bottom, signed=False):
    """Centred figures stacked in the space given."""
    step = min(250, (bottom - top) / max(1, len(items))); start = (top + bottom - step * len(items)) / 2; out = []
    for i, c in enumerate(items):
        value = c['signed'] if signed else c['display']; size = min(fit(value, X1 - X0, 150), step * .56); y = start + i * step + size * .86
        out.append(T(CX, y, value, size) + small(y + min(62, step * .27), dated(c), min(42, step * .19)))
    return out, start, step


def body(s, f):
    """Settled text and drawing for frame f, then the tile. `out` leaves with the scene; the tile goes back to REST."""
    items, kind, reveals, end = s['items'], s['type'], s['reveals'], s['frames'] - LEAVE; pic = s['image']; at = lambda i: reveals[min(i, len(reveals) - 1)]
    away = 0 if s['last'] else glide(f, end, LEAVE); gone = 0 if s['last'] else ease(f, end, 10); head, base = heading(s); out = head if s['role'] == 'hook' else enter(head, ease(f, 3)); extra = ''; r = REST
    if kind == 'big_number':
        c, a, b = items[0], items[1], items[2]; size = fit(c['signed'], 770, 330); lo, diff, hi, up = parts(a['value'], b['value']); wide = 800; x = CX - wide / 2; p = glide(f, 12, 30)
        split = x + wide * lo / hi; r = mix((110, 520, 860, 560, 1), (split, 1010, wide * diff / hi, 76, up), p); q = ease(f, 26, 22)
        extra += box(x, 1010, wide * lo / hi * q, 76, INK) if q else ''
        big = lambda color: T(CX, 800 + size * .16, c['signed'], size, color)     # starts light on the tile, ends dark on paper
        out += enter(small(956, f"{c['label']}, {c['interval']}" if c['interval'] else c['label'], 46), ease(f, 34))
        ends = small(1148, a['display'], 50, INK, 700, 380, x, 'start') + small(1194, a['period_label'], 36, GREY, 500, 380, x, 'start') + small(1148, b['display'], 50, INK, 700, 380, x + wide, 'end') + small(1194, b['period_label'], 36, GREY, 500, 380, x + wide, 'end')
        out += enter(ends, ease(f, 44))
        shade = ease(f, 18, 12); lead = '' if gone >= 1 else f'<g opacity="{1 - gone:.3f}">{big(PAPER) if shade <= 0 else big(INK) if shade >= 1 else big(PAPER) + f"<g opacity={chr(34)}{shade:.3f}{chr(34)}>{big(INK)}</g>"}</g>'
        r = mix(r, REST, away); return out, extra, tile(r) + lead, gone
    if s['image']:
        top, h = base + 60, {'fact_card': 440, 'message': 400, 'recap': 300}[kind]; r = mix(REST, (X0, top, X1 - X0, h, 1), glide(f, 0)); show = ease(f, MOVE - 2, 14)
        photo = enter(picture(s, top, h), show, 0); top += h + 50
    else: top, photo = base + 70, ''
    if kind == 'fact_card':
        c = items[0]; size = fit(c['display'], X1 - X0, 190 if pic else 260); y = top + 40 + size * .7 if pic else 830
        if not pic: r = mix(REST, rule(y + 60), glide(f, 0))
        out += enter(T(CX, y, c['display'], size), ease(f, at(9))) + enter(small(y + (62 if pic else 142), dated(c), 46), ease(f, at(9) + 5)) + (enter(small(y + (110 if pic else 194), c['dates'], 36), ease(f, at(9) + 8)) if c['dates'] else '')
    elif kind == 'comparison_bars':
        a, b, d = items; rise = max(at(0), MOVE); lo, diff, hi, up = parts(a['value'], b['value']); bot, tall, w = 1100, 540, 112; xa, xb = 330, 640; unit = tall / hi; va, vb = max(0., a['value']), max(0., b['value'])
        out += enter(small(base + 54, f"{a['unit_name']}. Scale starts at zero.", 36), ease(f, 6))
        ga, gb = glide(f, 8, 26), glide(f, rise, 34); grown = vb * gb; foot = (xb - w / 2, bot - 8, w, 8, 1)
        extra += box(xa - w / 2, bot - va * unit * ga, w, va * unit * ga, INK) + box(xb - w / 2, bot - min(grown, lo) * unit, w, min(grown, lo) * unit, INK) + box(190, bot, 590, 3, INK)
        r = mix(REST, foot, glide(f, 0)); over = max(0., grown - lo) * unit; riding = (xb - w / 2, bot - min(grown, lo) * unit - max(8, over), w, max(8, over), 1)
        if gb > 0: r = riding
        if not up: r = mix(r, (xb - w / 2, bot - va * unit, w, diff * unit, 0), glide(f, rise + 30, 18))
        elif not diff: r = mix(r, (xb - w / 2, bot - vb * unit, w, 0, 1), glide(f, rise + 30, 12))
        head_a, head_b = bot - va * unit, bot - max(va, vb) * unit if not up else bot - vb * unit
        for c, x, y, start in ((a, xa, head_a, 26), (b, xb, head_b, rise + 34)): out += enter(small(y - 28, c['display'], 58, INK, 800, 300, x), ease(f, start)) + enter(small(bot + 56, c['period_label'], 42, INK, 700, 290, x) + small(bot + 98, c['dates'], 30, GREY, 500, 272, x), ease(f, 10 if c is a else at(0)))
        if diff and len(reveals) > 1: g = glide(f, at(1), 20); extra += box(xa + w / 2, bot - va * unit - 1.5, (xb - xa - w) * g, 3, GREY)
        mid = bot - (lo + diff / 2) * unit; size = fit(d['signed'], 250, 96); out += enter(T(xb + w / 2 + 30, max(mid, head_b + 48) + size * .34, d['signed'], size, ACCENT, 800, 'start'), ease(f, at(9)))
    elif kind == 'fact_list':
        groups = {}
        for i, c in enumerate(items): groups.setdefault(at(i), []).append(c)     # one sentence, one idea on screen
        starts = list(groups); stage = ''
        for i, (start, group) in enumerate(groups.items()):
            until = starts[i + 1] - 18 if i + 1 < len(starts) else s['frames'] + 99; q = 1 - ease(f, until, 10); fade = lambda t: f'<g opacity="{q:.3f}">{t}</g>' if 0 < q < 1 else t if q else ''
            if f < start - 3 * bool(i) - 6 * (not i) or f >= until + LEAVE: continue
            c = group[0]; back = glide(f, until, LEAVE); n = int(c['value'])
            if len(group) == 1 and c['unit_name'] == 'Count' and whole(c, 2000) and n >= 10:
                pts, size = dot_grid(n, 930, 760, 490); p = glide(f, start - 3, 34) * (1 - back) * (1 - away); r = REST
                if p > 0: stage += dots(*nudge(pts, size, p), ACCENT)
                out += fade(enter(T(CX, base + 196, c['display'], fit(c['display'], X1 - X0, 170)), ease(f, start + 4)) + enter(small(base + 256, dated(c), 44), ease(f, start + 8)) + enter(small(1212, f"Each dot is 1 of {c['display']}.", 34), ease(f, start + 26)))
            elif len(group) == 1:
                size = fit(c['display'], X1 - X0, 300); r = mix(mix(REST, rule(880), glide(f, start - 3)), REST, back)
                out += fade(enter(T(CX, 820, c['display'], size), ease(f, start + 11)) + enter(small(970, dated(c), 48), ease(f, start + 11)))
            else:
                rows, y, step = listed(group, base + 90, 1190); r = mix(mix(REST, rule(base + 66), glide(f, start - 3)), REST, back); out += fade(''.join(enter(t, ease(f, start + 6 * j)) for j, t in enumerate(rows)))
        if stage: extra += stage; r = None      # while dots are out, they are the tile
    elif kind == 'change_pair':
        a, b, d = items; grid = a['unit_name'] == b['unit_name'] == 'Per cent' and whole(a, 100) and whole(b, 100); first, second = at(9), at(9) + 34; out += enter(small(base + 88, a['label'], 50, INK, 700), ease(f, 8))
        if grid:
            pts, size = dot_grid(100, 712, 440, 440, 44); p = glide(f, 2, 30) * (1 - away); r = REST if p <= 0 else None; x, y = int(a['value']), int(b['value'])
            if p > 0:
                place, size = nudge(pts, size, p); old = lambda t: t if not gone else f'<g opacity="{1 - gone:.3f}">{t}</g>'; sort, swap = ease(f, first, 14), ease(f, second, 14); kept = place[:min(x, y)]
                rest = place[max(x, y):]; extra += old(dots(rest, size, PALE if sort else ACCENT)) + (f'<g opacity="{1 - sort:.3f}">{dots(rest, size, ACCENT)}</g>' if 0 < sort < 1 else '')
                moved = place[min(x, y):max(x, y)]
                if x >= y: extra += dots(kept, size, ACCENT) + (dots(moved, size, ACCENT) if not swap else (f'<g opacity="{1 - swap:.3f}">{dots(moved, size, ACCENT)}</g>' if swap < 1 else '') + old(rings(moved, size)))
                else: extra += dots(kept, size, ACCENT) + dots(moved, size, PALE if sort else ACCENT) + (f'<g opacity="{swap:.3f}">{dots(moved, size, ACCENT)}</g>' if swap else '')
                if gone: extra += f'<g opacity="{gone:.3f}">{tile(mix((324, 494, 432, 432, 1), REST, away))}</g>'     # closes the gaps as the dots fold up
            out += enter(small(972, 'Each dot is 1%.', 34), ease(f, first + 8))
        else:
            lo, diff, hi, up = parts(a['value'], b['value']); x, wide = 140, 800; va, vb = max(0., a['value']) / hi * wide, max(0., b['value']) / hi * wide
            extra += box(x, 600, va * glide(f, first, 26), 90, INK) + box(x, 760, min(va, vb) * glide(f, second - 8, 26), 90, INK)
            r = mix(REST, (x + min(va, vb), 760, abs(vb - va), 90, up), glide(f, second, 24))
        size = min(fit(a['display'], 380, 130), fit(b['display'], 380, 130)); y = 1010 if not grid else 1096
        gone_grey = lambda c, x, color: T(x, y, c['display'], size, color) + small(y + 48, c['period_label'], 36, GREY, 500, 380, x)
        out += enter(gone_grey(a, 320, GREY), ease(f, first)) + enter(box(505, y - size * .32, 70, 5, GREY) + f'<path d="M558 {y - size * .32 - 13:.1f}l17 15.5l-17 15.5" fill="none" stroke="{GREY}" stroke-width="5"/>', ease(f, second - 6), 0) + enter(gone_grey(b, 760, INK), ease(f, second))
        out += enter(small(y + 112, d['signed'], 44, OCHRE, 700), ease(f, second + 14))
    elif kind == 'recap':
        rows, y, step = listed(items, top if pic else base + 110, 1130, signed=True); line = rule(y + step - step * .13, 520) if len(items) > 1 else rule(y + step + 6)
        if not pic: r = mix(REST, line, glide(f, 0, 26))
        out += ''.join(enter(t, ease(f, at(0) + 8 if i == 0 else at(9) + 6 * i)) for i, t in enumerate(rows)) + enter(small(1204, 'Explainer only. Not investment advice.', 36, INK, 700), ease(f, at(9) + 10))
    elif kind == 'message':
        size = 72 if pic is None else 60; texts = [wrap(t, size, 860, 700, balance=True) for t in s['lines']]; room = 1190 - top
        while size > 36 and sum(len(t) for t in texts) * size * 1.12 + 60 * (len(texts) - 1) > room: size -= 4; texts = [wrap(t, size, 860, 700, balance=True) for t in s['lines']]
        y = top + max(0, (room - sum(len(t) for t in texts) * size * 1.12 - 60 * (len(texts) - 1)) / 2)
        if not pic: r = mix(REST, rule(y - 70 if y - 70 > base + 30 else base + 34), glide(f, 2))
        for i, t in enumerate(texts):
            out += enter(''.join(T(CX, y + (j + .85) * size * 1.12, l, size, INK, 700) for j, l in enumerate(t)), ease(f, at(i))); y += len(t) * size * 1.12 + 60
    if photo: extra, photo = extra, photo if not gone else enter(photo, 1 - gone, 0)
    shape = tile(mix(r, REST, away)) if r else ''
    return out, extra, shape + photo, gone

def scene_svg(s, f):
    out, extra, shape, gone = body(s, f); zoom = 1 + PUSH * min(1, f / s['frames']); fade = lambda t: '' if gone >= 1 or not t else f'<g opacity="{1 - gone:.3f}">{t}</g>' if gone else t
    zoom = 1 + (zoom - 1) * (1 - (0 if s['last'] else glide(f, s['frames'] - LEAVE, LEAVE)))      # back to 1 so the tile meets the next scene exactly
    dotted = s['type'] in ('fact_list', 'change_pair') and '<path d="M' in extra     # dots fold into the tile themselves; ink drawings fade
    page = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}">', box(0, 0, W, H, PAPER)]
    page += [f'<g transform="translate({CX} 770) scale({zoom:.5f}) translate({-CX} -770)">', extra if dotted else fade(extra), shape, fade(out), '</g>']
    if s['source_line']: page.append(enter(small(1272, s['source_line'], 30), ease(f, 0, 8) * (1 - gone), 0))
    if s['badge']: page.append(small(212, s['badge'], 31, GREY, 700, X1 - X0 - 60))
    cue = next((c for c in s['cues'] if c['start'] <= f < c['end']), None) if s['burn'] else None
    if cue:
        lines = cue['lines']; size = min([54] + [fit(l, 850, 54, 700) for l in lines]); page += [T(CX, 1428 - (len(lines) - 1) * 34 + i * 68, l, size, INK, 700) for i, l in enumerate(lines)]
    if s['draft']: page.append(f'<g transform="rotate(-24 540 900)" opacity=".16">{T(540, 940, "DRAFT, NOT APPROVED", 96)}</g>')
    return ''.join(page) + '</svg>'

def thumb_svg(t, variant):
    page = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}">' + box(0, 0, W, H, PAPER) + (small(212, t['badge'], 36, GREY, 700) if t['badge'] else '')
    if variant == 'A':
        page += stacked(t['subject'], 400, 112, 2); size = fit(t['hero'], 800, 400)
        page += box(X0, 640, X1 - X0, 560, ACCENT) + T(CX, 920 + size * .33, t['hero'], size, PAPER)
        return page + stacked(t['label'], 1330, 84, 2) + small(1500, t['interval'], 60) + '</svg>'
    a, b = t['from'], t['to']; lo, diff, hi, up = parts(a['value'], b['value']); unit, bot = 640 / hi, 1500
    page += stacked(t['question'], 380, 108, 3)
    for c, x in ((a, 310), (b, 770)):
        v = max(0., c['value']); solid = lo if c is b else v; page += box(x - 110, bot - solid * unit, 220, solid * unit, INK) + small(bot + 84, c['period_label'], 58, GREY, 700, 430, x)
        page += small(bot - (max(v, lo + diff) if c is b else v) * unit - 34, c['display'], 92, INK, 800, 430, x)
    return page + tile((660, bot - (lo + diff) * unit, 220, diff * unit, up)) + box(X0, bot, X1 - X0, 4, INK) + '</svg>'


# ---- specifications and cache keys ----------------------------------------------------------
UNIT_NAMES = {'INR_crore': '₹ crore', 'INR_lakh': '₹ lakh', 'INR': '₹', 'percent': 'Per cent', 'count': 'Count'}

class Plan:
    """Resolved view of a snapshot for one mode, with chained cache keys per scene."""

    def __init__(self, snap, mode, root: Path):
        self.snap, self.mode, self.root = snap, mode, Path(root); self.size = SIZES[mode]
        sb = snap['storyboard']; self.book = ClaimBook(snap['claims'], sb['language']); self.scenes, offset = [], 0
        self.total = sum(s['frames'] for s in snap['scenes'])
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
            e['spec'] = self.spec(s, e, s is snap['scenes'][-1])
            e['visual_key'] = digest([CODE, 'visual', e['captions_key'], e['spec'], self.size, offset, self.total])
            self.scenes.append(e); offset += s['frames']
        self.thumb = self.thumb_spec()
        self.thumb_keys = {v: digest([CODE, 'thumbnail', v, self.thumb]) for v in 'AB'}
        m = snap.get('music'); self.music = m and snap['assets'].get(m['asset_id']); self.music_level = m['level'] if m else None
        self.music_key = digest([CODE, 'music', self.music['sha'], self.music_level, self.total]) if self.music else None
        self.final_key = digest([self.mode, [(e['narration_key'], e['visual_key']) for e in self.scenes], self.music_key])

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

    def spec(self, s, e, last):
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
                'badge': self.badge(), 'draft': self.mode == 'draft', 'burn': True, 'frames': e['frames'], 'last': last}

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
        out['thumbnails'] = dict(self.thumb_keys); out['music'] = {'music': self.music_key}; return out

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


# ---- music ----------------------------------------------------------------------------------
MUSIC_LUFS = {'quiet': -24, 'medium': -20, 'loud': -16}     # in the pauses; narration is -16 and pushes the music lower while it speaks
DUCK = 'sidechaincompress=threshold=0.02:ratio=4:attack=60:release=700'
LIMIT = 'alimiter=limit=0.84:attack=5:release=60:level=0'     # voice and music together stay below -1.5 dB

def loudness(*source):
    log = run(['ffmpeg', '-hide_banner', '-nostdin', *source, '-vn', '-af', 'ebur128=peak=true', '-f', 'null', '-']); tail = log[log.rfind('Summary:'):]
    def pick(p): m = re.search(p, tail); return float(m[1]) if m else -99.
    return pick(r'I:\s+(-?[\d.]+) LUFS'), pick(r'Peak:\s+(-?[\d.]+) dBFS')

def build_music(plan, tmp: Path):
    """One levelled bed for the whole video. A short track repeats; gain is constant, so the music keeps its own dynamics."""
    seconds = plan.total / FPS; source = ['-stream_loop', -1, '-protocol_whitelist', 'file', '-i', plan.music['path'], '-t', seconds]; level, peak = loudness(*source)
    if level < -60: raise RuntimeError(f"'{plan.music['name']}' is silent. Choose other music.")
    gain = min(MUSIC_LUFS[plan.music_level] - level, -3 - peak); out = tmp / 'music.wav'
    ff(*source, '-vn', '-af', f'volume={gain:.2f}dB,aresample={RATE},aformat=sample_fmts=s16:channel_layouts=stereo,afade=t=in:d=0.4,afade=t=out:st={max(0, seconds - 2.5):.3f}:d=2.5,apad,atrim=end_sample={plan.total * SPF}', '-c:a', 'pcm_s16le', '-fflags', '+bitexact', out)
    return out, {'gain_db': round(gain, 2)}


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
    (tmp / 'frames.txt').write_text('\n'.join(listing), 'utf-8'); out = tmp / 'visual.mp4'; bar = max(2, round(h * .0042))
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
    bed = None
    if plan.music:
        on_stage('Music'); t = clock(); bed = plan.path('music', plan.music_key, '.wav'); hit = plan.cached('music', plan.music_key, '.wav')
        if not hit: plan.store('music', plan.music_key, '.wav', *build_music(plan, work))
        note('all', 'music', 'cache' if hit else 'built', t)
    on_stage('Joining and checking duration'); t = clock(); files = {}
    def listing(name, field): (work / name).write_text('ffconcat version 1.0\n' + '\n'.join(f"file '{e[field].as_posix()}'" for e in plan.scenes), 'utf-8'); return work / name
    video = out / 'video.mp4'; label = 'Fictional example. ' if snap['storyboard']['fictional'] else ''
    voice = ['-f', 'concat', '-safe', 0, '-i', listing('a.txt', 'wav')]; sound = ['-map', '1:a:0']
    if any(e['voice'] != 'silent' for e in plan.scenes) and loudness(*voice)[1] < -60: raise RuntimeError('Audio check failed: narration is silent')     # checked before music can hide it
    if bed: sound = ['-i', bed, '-filter_complex', f'[1:a]asplit[v][key];[2:a][key]{DUCK}[m];[v][m]amix=inputs=2:duration=first:normalize=0,{LIMIT}[a]', '-map', '[a]']
    ff('-f', 'concat', '-safe', 0, '-i', listing('v.txt', 'mp4'), *voice, *sound, '-map', '0:v:0', '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k',
       '-metadata', f"title={snap['storyboard']['title']}", '-metadata', f'comment={label}{"Draft, not approved." if mode == "draft" else "Facts and rights approved in FRAME OS."}', '-movflags', '+faststart', video)
    note('all', 'mux', 'built', t); t = clock(); qc = measure_output(video, plan.total, plan.size); note('all', 'quality check', 'built', t)
    if not qc['within_one_frame']: raise RuntimeError(f"Duration check failed after muxing: {qc}")
    files['video.mp4'] = 'video'; (out / 'captions.srt').write_text(to_srt(plan.scenes), 'utf-8'); files['captions.srt'] = 'subtitle'
    (out / 'timing.csv').write_text(timing_csv(plan), 'utf-8-sig'); files['timing.csv'] = 'document'
    for v, (png, svg) in thumbs.items():
        name = f'thumbnail_{v.lower()}'; shutil.copyfile(png, out / f'{name}.png'); (out / f'{name}.svg').write_text(svg, 'utf-8'); files[f'{name}.png'] = 'image'; files[f'{name}.svg'] = 'document'
    shutil.rmtree(work); return plan, files, qc, log

def measure_output(path, frames, size):
    with ThreadPoolExecutor(1) as pool:
        heard = pool.submit(loudness, '-i', path); info = ffprobe(path, '-threads', '0', '-count_frames'); lufs, peak = heard.result()
    v = next(s for s in info['streams'] if s['codec_type'] == 'video'); a = next(s for s in info['streams'] if s['codec_type'] == 'audio'); target = frames / FPS
    times = {'container': float(info['format']['duration']), 'video': float(v['duration']), 'audio': float(a['duration'])}; drift = {k: round((x - target) * FPS, 3) for k, x in times.items()}
    return {'target_seconds': target, 'seconds': times, 'frames': int(v['nb_read_frames']), 'target_frames': frames, 'drift_in_frames': drift, 'size': [v['width'], v['height']],
            'within_one_frame': int(v['nb_read_frames']) == frames and max(map(abs, drift.values())) <= 1 and [v['width'], v['height']] == list(size), 'loudness_lufs': lufs, 'peak_db': peak}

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
    cues = build_cues(e, [[0, 1]] * len(e['display'])); spec = dict(e['spec'], frames=10 ** 6, last=True, reveals=[0], cues=[dict(cues[-1], start=0, end=10 ** 6)] if cues else [])
    return bytes(resvg_py.svg_to_bytes(svg_string=scene_svg(spec, 9999), width=width, skip_system_fonts=True, font_files=FONTS, resources_dir=str(tmp)))
