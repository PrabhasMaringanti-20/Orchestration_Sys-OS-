"""Facts, derived arithmetic, display text and evidence checks. No I/O, no network.

Every number on screen or in narration comes from a claim through a token such as {rev_end}.
Correcting the claim therefore corrects every place that uses it. Tokens are resolved with a
fixed regular expression, never str.format, so imported text cannot reach Python attributes.
"""
from __future__ import annotations
import hashlib, json, re, unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

UNITS = ('INR_crore', 'INR_lakh', 'INR', 'percent', 'count')
RUPEES = {'INR_crore': Decimal(10_000_000), 'INR_lakh': Decimal(100_000), 'INR': Decimal(1)}
SCALE_WORDS = {'en': {'INR_crore': 'crore', 'INR_lakh': 'lakh'}, 'hi': {'INR_crore': 'करोड़', 'INR_lakh': 'लाख'},
               'te': {'INR_crore': 'కోట్లు', 'INR_lakh': 'లక్షలు'}, 'ta': {'INR_crore': 'கோடி', 'INR_lakh': 'லட்சம்'}}
TOKEN = re.compile(r'\{([a-z][a-z0-9_]{0,39})(?:\.(period|interval|label|move|verb|signed))?\}')
NUMBER = re.compile(r'\d[\d,]*(?:\.\d+)?')
MINUS = '\u2212'


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), default=str).encode()).hexdigest()


def group_indian(whole: str) -> str:
    """1234567 -> 12,34,567"""
    if len(whole) <= 3: return whole
    head, tail = whole[:-3], whole[-3:]
    parts = []
    while len(head) > 2: parts.insert(0, head[-2:]); head = head[:-2]
    return ','.join(([head] if head else []) + parts + [tail])


def number(value: Decimal, places: int | None = None) -> str:
    """Absolute value, Indian digit grouping, no trailing zeros."""
    v = abs(value)
    if places is not None: v = v.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    text = format(v, 'f')
    if '.' in text: text = text.rstrip('0').rstrip('.')
    whole, _, frac = text.partition('.')
    return group_indian(whole) + ('.' + frac if frac else '')


def show(value: Decimal, unit: str, language='en', places=None) -> str:
    sign, n = (MINUS if value < 0 else ''), number(value, places)
    if n == '0': sign = ''
    if unit in ('INR_crore', 'INR_lakh'): return f'{sign}₹{n} {SCALE_WORDS.get(language, SCALE_WORDS["en"])[unit]}'
    if unit == 'INR': return f'{sign}₹{n}'
    if unit == 'percent': return f'{sign}{n}%'
    if unit == 'points': return f'{n} percentage point{"" if n == "1" else "s"}'
    return sign + n


def speak(value: Decimal, unit: str, places=None) -> str:
    n = number(value, places).replace(',', ''); minus = 'minus ' if value < 0 and n != '0' else ''
    return minus + {'INR_crore': f'{n} crore rupees', 'INR_lakh': f'{n} lakh rupees', 'INR': f'{n} rupees', 'percent': f'{n} percent',
                    'points': f'{n} percentage point{"" if n == "1" else "s"}'}.get(unit, n)


def speak_text(text: str) -> str:
    """Make leftover display text readable by the English scratch voice."""
    text = re.sub(r'\bFY\s?(\d\d)(\d\d)-(\d\d)\b', r'financial year \1 \2 \3', text)
    text = re.sub(r'₹\s?([\d,.]*\d)\s*(crore|lakh)?', lambda m: f"{m[1].replace(',', '')} {(m[2] + ' ') if m[2] else ''}rupees", text)
    text = re.sub(r'(?<=\d),(?=\d)', '', text)
    return text.replace('%', ' percent').replace(MINUS, 'minus ')


def as_decimal(value) -> Decimal | None:
    if value is None or value == '': return None
    try: d = Decimal(str(value))
    except InvalidOperation: raise ValueError('Value must be a number')
    if not d.is_finite() or abs(d) > Decimal(10) ** 15: raise ValueError('Value is out of range')
    return d


def iso(text): return date.fromisoformat(text) if text else None
def nice_date(text): d = iso(text); return f'{d.day} {d:%b %Y}' if d else ''


class ClaimBook:
    """Resolves stored claims (including derived ones) for one storyboard and language."""

    def __init__(self, claims: list[dict], language='en'):
        self.language = language; self.raw = {c['key']: c for c in claims}; self.items = {}
        for c in claims:
            if not c['op']: self.items[c['key']] = self._fact(c)
        for c in claims:
            if c['op']: self.items[c['key']] = self._derived(c)

    def _fact(self, c):
        v = as_decimal(c['value'])
        out = dict(c, number=v, problem=None, interval=None, display=show(v, c['unit'], self.language) if v is not None else c['label'],
                   spoken=speak(v, c['unit']) if v is not None else speak_text(c['label']))
        out['signed'] = out['display']; out['move'] = out['display']; out['verb'] = ''
        return out

    def _derived(self, c):
        a, b = self.items.get(c['from_key']), self.items.get(c['to_key'])
        out = dict(c, number=None, problem=None, interval=None, display='not defined', spoken='not defined', signed='not defined',
                   move='is not defined', verb='changed', working='', exact=None, places=1)
        if not a or not b or a['number'] is None or b['number'] is None: out['problem'] = 'needs two numeric facts'; return out
        if a['unit'] != b['unit']: out['problem'] = 'compares different units'; return out
        out['interval'] = f"{a['period_label']} to {b['period_label']}" if a['period_label'] and b['period_label'] else None
        x, y = a['number'], b['number']; diff = y - x
        out['verb'] = 'rose' if diff > 0 else 'fell' if diff < 0 else 'did not move'
        if c['op'] == 'pct_change':
            if x == 0: out['problem'] = 'growth from a zero base is undefined; show the absolute change instead'; return out
            if x < 0: out['problem'] = 'growth from a negative base is not meaningful; show the absolute change instead'; return out
            value, unit = diff / x * 100, 'percent'
            out['working'] = f'({number(y)} {MINUS} {number(x)}) ÷ {number(x)} × 100'
        else:
            value, unit = diff, 'points' if a['unit'] == 'percent' else a['unit']
            out['working'] = f'{number(y)} {MINUS} {number(x)}'
        rounded = value.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP) if unit in ('percent', 'points') else value
        out.update(number=value, unit=unit, exact=format(value.normalize(), 'f'), rounded=rounded != value)
        out['display'] = show(rounded, unit, self.language); out['spoken'] = speak(rounded, unit)
        size, said = show(abs(rounded), unit, self.language), speak(abs(rounded), unit)
        out['signed'] = ('+' if rounded > 0 else MINUS if rounded < 0 else '') + size
        if self.language != 'en': out['move'] = out['spoken_move'] = out['signed']; return out
        if rounded == 0: out['move'] = out['spoken_move'] = 'stayed flat' if c['op'] == 'pct_change' else 'no change'
        elif c['op'] == 'pct_change': w = 'grew' if diff > 0 else 'fell'; out['move'], out['spoken_move'] = f'{w} {size}', f'{w} {said}'
        else: w = 'more' if diff > 0 else 'less'; out['move'], out['spoken_move'] = f'{size} {w}', f'{said} {w}'
        return out

    def resolve(self, text: str, spoken=False) -> str:
        def sub(m):
            c, attr = self.items.get(m[1]), m[2]
            if not c: return f'[missing fact: {m[1]}]'
            if attr == 'period': value = c['period_label'] or '[no period]'
            elif attr == 'interval': value = c['interval'] or c['period_label'] or '[no period]'
            elif attr == 'label': value = c['label']
            elif attr == 'verb': value = c['verb']
            elif attr == 'signed': value = c['signed']
            elif attr == 'move': return c.get('spoken_move', c['spoken']) if spoken else c['move']
            else: return c['spoken'] if spoken else c['display']
            return speak_text(value) if spoken else value
        out = TOKEN.sub(sub, text)
        return speak_text(out) if spoken else out

    def with_inputs(self, keys) -> list[str]:
        """Claims plus the facts they are computed from, in a stable order."""
        seen = []
        for k in keys:
            c = self.raw.get(k)
            for k2 in ([k, c['from_key'], c['to_key']] if c and c['op'] else [k]):
                if k2 not in seen: seen.append(k2)
        return seen


def tokens(text: str) -> list[str]: return list(dict.fromkeys(m[1] for m in TOKEN.finditer(text)))
def squash(text: str) -> str: return ' '.join(unicodedata.normalize('NFKC', text).split()).casefold()


# ---- evidence -------------------------------------------------------------------------------
FIGURE = re.compile(r'(\d[\d,]*(?:\.\d+)?)\s*(crores?|cr\b|lakhs?|lacs?|%|per\s?cent|percent)?', re.I)
UNIT_WORD = {'INR_crore': re.compile(r'crore|\bcr\b', re.I), 'INR_lakh': re.compile(r'lakh|\blac', re.I), 'INR': re.compile(r'₹|\brs\b|\binr\b|rupee', re.I),
             'percent': re.compile(r'%|per\s?cent', re.I)}


def value_in_quote(value: Decimal, unit: str, quote: str) -> bool:
    """True when the quoted evidence actually contains this number in this unit."""
    for m in FIGURE.finditer(unicodedata.normalize('NFKC', quote)):
        n, word = Decimal(m[1].replace(',', '')), (m[2] or '').lower()
        if unit in RUPEES:
            if word.startswith('cr'): n *= RUPEES['INR_crore']
            elif word.startswith('la'): n *= RUPEES['INR_lakh']
            elif word: continue
            elif not UNIT_WORD[unit].search(quote): continue
            else: n *= RUPEES[unit]
            if n == abs(value) * RUPEES[unit]: return True
        elif unit == 'percent':
            if n == abs(value) and (word in ('%', 'percent') or word.startswith('per')): return True
        elif n == abs(value) and not word: return True
    return False


INSTRUCTION_PATTERNS = [re.compile(p, re.I) for p in (
    r'\b(ignore|disregard|forget)\b.{0,40}\b(previous|prior|above|earlier|all)\b.{0,30}\b(instruction|rule|prompt|message)',
    r'\b(system|developer)\s+(prompt|message|instruction)', r'\byou are now\b', r'\bas an ai\b', r'</?(system|assistant|instructions?)>',
    r'\b(mark|set|treat)\b.{0,40}\b(approved|verified)\b', r'\b(publish|upload|email|post|send)\b.{0,40}\b(immediately|now|to|video|this)\b',
    r'\b(run|execute)\b.{0,20}\b(command|script|code|shell)\b')]


def instruction_like(text: str) -> list[str]:
    """Flag wording that reads like instructions. Only used for a visible warning: imported text is never obeyed."""
    found = []
    for p in INSTRUCTION_PATTERNS:
        m = p.search(text)
        if m: found.append(' '.join(m[0].split())[:90])
    return found
