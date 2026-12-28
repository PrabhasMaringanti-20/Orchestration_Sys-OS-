"""Storyboard API: sources -> claims -> scenes -> approvals -> cached renders.

Installed into the existing FRAME OS app, so the loopback guard, project store and the
single-worker queue are shared, not duplicated. Imported text is stored and shown as evidence only.
"""
from __future__ import annotations
import functools, json, re, shutil, tempfile, time, uuid
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
import storyboard_render as R
import youtube_metadata as Y
from claims import ClaimBook, NUMBER, digest, instruction_like, iso, squash, tokens, value_in_quote, TOKEN
from script_adapter import ROLES, get_adapter

core = None                       # the app module, set by install()
router = APIRouter()
RESERVED = {'growth', 'change', 'counter_change'}
TARGET_SECONDS = 60
MUSIC_DIR = Path(__file__).resolve().parent / 'music'
MUSIC = {'calm-tech': 'Calm tech', 'gentle-story': 'Gentle story', 'focus-minimal': 'Quiet focus'}     # bundled, see music/LICENSE.md
Track = Literal['calm-tech', 'gentle-story', 'focus-minimal']
Key = Annotated[str, StringConstraints(pattern=r'^[a-z][a-z0-9_]{0,39}$')]
Text = lambda n, least=0: Annotated[str, StringConstraints(strip_whitespace=True, min_length=least, max_length=n)]
Role = Literal['hook', 'context', 'chart', 'explanation', 'counterpoint', 'close']


# ---- request schema -------------------------------------------------------------------------
class Strict(BaseModel): model_config = ConfigDict(extra='forbid')

class Period(Strict):
    label: Text(40, 1); start: date; end: date
    @model_validator(mode='after')
    def ordered(self):
        if self.end < self.start: raise ValueError('Period ends before it starts')
        return self

class SourceIn(Strict):
    key: Key; title: Text(120, 1); publisher: Text(120) = ''; url: Text(600, 1); published: date | None = None; accessed: date | None = None
    primary: bool = False; excerpt: Annotated[str, StringConstraints(max_length=8000)] = ''
    @field_validator('url')
    @classmethod
    def web_url(cls, v):
        u = urlsplit(v)
        if u.scheme not in ('http', 'https') or not u.hostname or u.username or re.search(r'\s', v): raise ValueError('Source URL must be a plain http(s) address')
        return v

def in_range(v):
    if v is not None and (not v.is_finite() or abs(v) > Decimal(10) ** 15): raise ValueError('Value is out of range')
    return v
Number = Annotated[Decimal, AfterValidator(in_range)]
Unit = Literal['INR_crore', 'INR_lakh', 'INR', 'percent', 'count']

class FactIn(Strict):
    key: Key; label: Text(60, 1); value: Number | None = None; unit: Unit = 'count'
    period: Period | None = None; source: Key | None = None; quote: Text(600) | None = None
    use: Literal['comparison_from', 'comparison_to', 'driver', 'counterpoint', 'context'] = 'context'; sentence: Text(220) | None = None
    @field_validator('key')
    @classmethod
    def free(cls, v):
        if v in RESERVED: raise ValueError(f"'{v}' is reserved for a calculated claim")
        return v

class RightIn(Strict):
    key: Key; asset_id: Text(64, 1); holder: Text(120) = ''; licence: Text(120) = ''; licence_url: Text(600) = ''; evidence: Text(600) = ''; attribution: Text(80) = ''
    allows_commercial: bool = False; allows_derivatives: bool = False; expires: date | None = None

class StoryboardIn(Strict):
    title: Text(120, 1); topic: Text(200, 1); subject: Text(40, 1); metric: Text(30, 1) = 'revenue'; language: Literal['en', 'hi', 'te', 'ta'] = 'en'
    fictional: bool = False; allow_synthetic_voice: bool = False; script_adapter: Text(40, 1) = 'mock'
    sources: list[SourceIn] = Field(default_factory=list, max_length=20); facts: list[FactIn] = Field(min_length=2, max_length=30)
    rights: list[RightIn] = Field(default_factory=list, max_length=30); asset_ids: list[Text(64, 1)] = Field(default_factory=list, max_length=6)
    music: Track | None = None
    @model_validator(mode='after')
    def coherent(self):
        for name, items in (('source', self.sources), ('fact', self.facts), ('rights', self.rights)):
            keys = [x.key for x in items]
            if len(keys) != len(set(keys)): raise ValueError(f'Duplicate {name} key')
        a, b = ([f for f in self.facts if f.use == u] for u in ('comparison_from', 'comparison_to'))
        if len(a) != 1 or len(b) != 1: raise ValueError('Give exactly one comparison_from fact and one comparison_to fact')
        if a[0].value is None or b[0].value is None: raise ValueError('Comparison facts need numeric values')
        if a[0].unit != b[0].unit: raise ValueError('Comparison facts must use the same unit')
        known = {s.key for s in self.sources}
        for f in self.facts:
            if f.source and f.source not in known: raise ValueError(f"Fact '{f.key}' cites unknown source '{f.source}'")
        if len([f for f in self.facts if f.use == 'counterpoint']) > 2: raise ValueError('Use at most two counterpoint facts')
        return self

class ClaimPatch(Strict):
    label: Text(60, 1) | None = None; value: Number | None = None; unit: Unit | None = None; period: Period | None = None
    source: Key | None = None; quote: Text(600) | None = None; new_source: SourceIn | None = None; reason: Text(300) = ''

class SentenceIn(Strict): text: Text(220, 1); kind: Literal['fact', 'opinion', 'transition', 'disclosure'] = 'fact'; claims: list[Key] = Field(default_factory=list, max_length=8)
class ScenePatch(Strict):
    heading: Text(70, 1) | None = None; sentences: list[SentenceIn] | None = Field(None, min_length=1, max_length=5); seconds: float | None = Field(None, ge=2, le=40)
    asset_id: Text(64) | None = None; clear_narration: bool = False
class StoryboardPatch(Strict): title: Text(120, 1) | None = None; allow_synthetic_voice: bool | None = None; fictional: bool | None = None
class ApprovalItem(Strict): id: Text(120, 1); hash: Text(64, 1)
class ApprovalIn(Strict): scope: Literal['facts', 'rights']; approver: Text(80, 1); items: list[ApprovalItem] = Field(min_length=1, max_length=80)
class MusicIn(Strict):
    track: Track | None = None; asset_id: Text(64, 1) | None = None; level: Literal['quiet', 'medium', 'loud'] = 'medium'
    @model_validator(mode='after')
    def one_source(self):
        if self.track and self.asset_id: raise ValueError('Choose a bundled track or your own audio, not both')
        return self
class CaptionsIn(Strict): srt: Annotated[str, StringConstraints(max_length=40000)]
class RenderIn(Strict): mode: Literal['draft', 'final'] = 'draft'


# ---- storage --------------------------------------------------------------------------------
TABLES = '''
CREATE TABLE IF NOT EXISTS storyboards(id TEXT PRIMARY KEY,project TEXT NOT NULL,title TEXT NOT NULL,topic TEXT NOT NULL,subject TEXT NOT NULL,metric TEXT NOT NULL,language TEXT NOT NULL,fictional INTEGER NOT NULL,allow_synthetic_voice INTEGER NOT NULL,script_adapter TEXT NOT NULL,target_frames INTEGER NOT NULL,created REAL NOT NULL,updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY,storyboard TEXT NOT NULL,key TEXT NOT NULL,title TEXT NOT NULL,publisher TEXT NOT NULL,url TEXT NOT NULL,published TEXT,accessed TEXT,is_primary INTEGER NOT NULL,excerpt TEXT NOT NULL,created REAL NOT NULL,UNIQUE(storyboard,key));
CREATE TABLE IF NOT EXISTS claims(id TEXT PRIMARY KEY,storyboard TEXT NOT NULL,position INTEGER NOT NULL,key TEXT NOT NULL,label TEXT NOT NULL,value TEXT,unit TEXT,period_label TEXT,period_start TEXT,period_end TEXT,source_key TEXT,quote TEXT,use_as TEXT NOT NULL,sentence TEXT,op TEXT,from_key TEXT,to_key TEXT,UNIQUE(storyboard,key));
CREATE TABLE IF NOT EXISTS scenes(id TEXT PRIMARY KEY,storyboard TEXT NOT NULL,position INTEGER NOT NULL,role TEXT NOT NULL,heading TEXT NOT NULL,sentences TEXT NOT NULL,visual TEXT NOT NULL,frames INTEGER NOT NULL,asset_id TEXT,narration_asset TEXT,narration_hash TEXT,caption_override TEXT,UNIQUE(storyboard,role));
CREATE TABLE IF NOT EXISTS rights(id TEXT PRIMARY KEY,storyboard TEXT NOT NULL,key TEXT NOT NULL,asset_id TEXT NOT NULL,asset_sha TEXT NOT NULL,holder TEXT NOT NULL,licence TEXT NOT NULL,licence_url TEXT NOT NULL,evidence TEXT NOT NULL,attribution TEXT NOT NULL,allows_commercial INTEGER NOT NULL,allows_derivatives INTEGER NOT NULL,expires TEXT,created REAL NOT NULL,UNIQUE(storyboard,key));
CREATE TABLE IF NOT EXISTS approvals(id TEXT PRIMARY KEY,storyboard TEXT NOT NULL,scope TEXT NOT NULL,item TEXT NOT NULL,hash TEXT NOT NULL,approver TEXT NOT NULL,at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS render_attempts(id TEXT PRIMARY KEY,storyboard TEXT NOT NULL,job TEXT,mode TEXT NOT NULL,status TEXT NOT NULL,inputs_hash TEXT,stages TEXT,quality TEXT,cost TEXT,outputs TEXT,issues TEXT,error TEXT,created REAL NOT NULL,finished REAL);
CREATE TABLE IF NOT EXISTS storyboard_music(storyboard TEXT PRIMARY KEY,asset_id TEXT NOT NULL,track TEXT,level TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS storyboard_events(id INTEGER PRIMARY KEY AUTOINCREMENT,storyboard TEXT NOT NULL,kind TEXT NOT NULL,detail TEXT NOT NULL,at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS channel_comparisons(id TEXT PRIMARY KEY,project TEXT NOT NULL,result TEXT NOT NULL,created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS external_calls(id INTEGER PRIMARY KEY AUTOINCREMENT,service TEXT NOT NULL,endpoint TEXT NOT NULL,quota_units INTEGER NOT NULL,paid INTEGER NOT NULL,status TEXT NOT NULL,at REAL NOT NULL);
'''

def init_db():
    with tx() as c:
        c.executescript(TABLES); c.execute("UPDATE render_attempts SET status='interrupted',error='Server restarted during this render',finished=? WHERE status IN ('queued','running')", (time.time(),))

@contextmanager
def tx():
    with closing(core.connect()) as c:
        with c: yield c

def insert(c, table, **v): c.execute(f"INSERT INTO {table}({','.join(v)}) VALUES({','.join('?' * len(v))})", tuple(v.values()))
def event(c, sid, kind, detail): insert(c, 'storyboard_events', storyboard=sid, kind=kind, detail=json.dumps(detail, ensure_ascii=False, default=str), at=time.time()); c.execute('UPDATE storyboards SET updated=? WHERE id=?', (time.time(), sid))
def nid(): return uuid.uuid4().hex
def folder(pid, sid) -> Path: return core.DATA / pid / 'storyboards' / sid

@functools.lru_cache(maxsize=256)
def _sha(path, mtime, size): return R.file_sha(path)
def sha_of(path):
    try: st = Path(path).stat(); return _sha(str(path), st.st_mtime_ns, st.st_size)
    except OSError: return 'missing'

def snapshot(pid, sid) -> dict:
    """Everything a gate check or render needs, read in one transaction."""
    with closing(core.connect()) as c:
        c.execute('BEGIN'); q = lambda sql, *a: [dict(r) for r in c.execute(sql, a)]
        sb = next(iter(q('SELECT * FROM storyboards WHERE id=? AND project=?', sid, pid)), None)
        if not sb: raise HTTPException(404, 'Storyboard not found')
        s = {'storyboard': sb, 'sources': q('SELECT * FROM sources WHERE storyboard=? ORDER BY created,key', sid), 'claims': q('SELECT * FROM claims WHERE storyboard=? ORDER BY position', sid),
             'scenes': q('SELECT * FROM scenes WHERE storyboard=? ORDER BY position', sid), 'rights': q('SELECT * FROM rights WHERE storyboard=? ORDER BY created,key', sid),
             'approvals': q('SELECT * FROM approvals WHERE storyboard=? ORDER BY at', sid), 'events': q('SELECT kind,detail,at FROM storyboard_events WHERE storyboard=? ORDER BY id', sid)}
        s['music'] = next(iter(q('SELECT asset_id,track,level FROM storyboard_music WHERE storyboard=?', sid)), None)
        used = {x for r in s['scenes'] for x in (r['asset_id'], r['narration_asset']) if x} | {r['asset_id'] for r in s['rights']} | ({s['music']['asset_id']} if s['music'] else set())
        s['assets'] = {a['id']: a for a in q('SELECT * FROM assets WHERE project=?', pid) if a['id'] in used}
    for a in s['assets'].values(): a['sha'] = sha_of(a['path'])
    for r in s['scenes']: r['sentences'], r['visual'], r['caption_override'] = json.loads(r['sentences']), json.loads(r['visual']), json.loads(r['caption_override'] or 'null')
    for e in s['events']: e['detail'] = json.loads(e['detail'])
    s['source_by_key'] = {x['key']: x for x in s['sources']}; return s


# ---- approvals: every approval is bound to the exact content that was reviewed ---------------
def approval_items(s) -> list[dict]:
    raw = {c['key']: c for c in s['claims']}; book = ClaimBook(s['claims'], s['storyboard']['language']); out = []
    def content(c):
        if c['op']: return [c['key'], c['label'], c['op'], content(raw[c['from_key']]), content(raw[c['to_key']])]
        src = s['source_by_key'].get(c['source_key'])
        return [c[k] for k in ('key', 'label', 'value', 'unit', 'period_label', 'period_start', 'period_end', 'quote')] + [[src[k] for k in ('url', 'title', 'publisher', 'published', 'is_primary', 'excerpt')] if src else None]
    for c in s['claims']:
        i = book.items[c['key']]; out.append({'scope': 'facts', 'id': f"claim:{c['key']}", 'label': f"{c['label']}: {i['display']}" + (f" ({i['interval'] or c['period_label']})" if i['interval'] or c['period_label'] else ''), 'hash': digest(content(c)),
                    'detail': i.get('working', '') if c['op'] else f"\u201c{c['quote']}\u201d, {s['source_by_key'][c['source_key']]['title']}" if c['quote'] and c['source_key'] in s['source_by_key'] else 'No evidence yet'})
    for r in s['scenes']:
        n = sum(x['kind'] != 'fact' for x in r['sentences'])
        out.append({'scope': 'facts', 'id': f"script:{r['role']}", 'label': f"Script, {r['role']}" + (f" ({n} line{'s' if n > 1 else ''} marked as not a fact)" if n else '') + (', edited captions' if r['caption_override'] else ''), 'detail': ' '.join([book.resolve(r['heading']) + ':'] + [book.resolve(x['text']) for x in r['sentences']] + (['Captions: ' + ' '.join(q['text'] for q in r['caption_override']['cues'])] if r['caption_override'] else [])),
                    'hash': digest([r['role'], r['heading'], r['sentences'], r['visual'], r['caption_override'], s['storyboard']['fictional']])})
    for r in s['rights']:
        a = s['assets'].get(r['asset_id']); out.append({'scope': 'rights', 'id': f"rights:{r['key']}", 'label': f"{a['name'] if a else 'Missing asset'}: {r['licence'] or 'no licence'}", 'detail': f"{r['holder'] or 'No holder'}. {r['evidence'] or 'No evidence'}", 'hash': digest([[r[k] for k in r if k not in ('id', 'created', 'storyboard')], a['sha'] if a else None])})
    latest = {(a['scope'], a['item']): a for a in s['approvals']}
    for i in out:
        a = latest.get((i['scope'], i['id'])); ok = bool(a and a['hash'] == i['hash'])
        i.update(approved=ok, approver=a['approver'] if ok else None, at=a['at'] if ok else None, changed_since_approval=bool(a and not ok))
    return out


# ---- the export gate ------------------------------------------------------------------------
def check(s, plan) -> list[dict]:
    """All reasons a final export is not allowed (block) or needs care (warn)."""
    out, book, sb = [], plan.book, s['storyboard']
    def add(code, where, message, level='block'): out.append({'code': code, 'level': level, 'where': where, 'message': message})
    shown = []
    for r, e in zip(s['scenes'], plan.scenes):
        role = r['role']; cited_all = list(dict.fromkeys([k for x in r['sentences'] for k in x['claims']] + r['visual']['claims'])); shown += cited_all
        for n, x in enumerate(r['sentences'], 1):
            used = tokens(x['text']); cited = list(dict.fromkeys(x['claims'] + used)); shown += used; where = f'{role}, line {n}'
            if x['kind'] == 'fact' and not cited: add('missing_citation', where, 'This factual line does not cite a claim.')
            for k in cited:
                if k not in book.items: add('unknown_claim', where, f"Cites '{k}', which does not exist.")
            if used and x['kind'] != 'fact': add('fact_marked_as_opinion', where, 'This line uses a figure, so it must be marked as a fact.')
            _literals(x['text'], cited, book, lambda m: add('unlinked_number', where, m))
        _literals(r['heading'], cited_all, book, lambda m: add('unlinked_number', f'{role}, heading', m)); shown += tokens(r['heading'])
        if r['caption_override'] and e['override']:
            allowed = set(NUMBER.findall(' '.join(e['display'])))
            extra = sorted({n for c in e['override'] for n in NUMBER.findall(c['text'])} - allowed)
            if extra: add('caption_number_mismatch', f'{role}, captions', f"Edited captions show {', '.join(extra)}, which the narration does not say.")
        if e['stale_override']: add('caption_edit_out_of_date', f'{role}, captions', 'The narration changed, so your caption edit for this scene is set aside. Automatic captions are used.', 'warn')
        if e['stale_recording']: add('narration_out_of_date', role, 'Your recording says the old text. Record this scene again.')
        elif e['voice'] == 'silent': add('narration_missing', role, 'No narration. Record this scene; the offline scratch voice is English only.' if sb['language'] != 'en' else 'No narration. Record this scene; this FFmpeg build has no offline scratch voice.')
        elif e['voice'] == 'synthetic' and not sb['allow_synthetic_voice']: add('own_narration_required', role, 'Record your own narration, or allow the labelled synthetic voice for this storyboard.')
        if r['asset_id'] and r['visual']['type'] not in R.IMAGE_LAYOUTS: add('visual_not_shown', role, 'This layout has no image slot, so the visual is not used.', 'warn')
    for key in dict.fromkeys(book.with_inputs(k for k in shown if k in book.items)):
        c, i, where = book.raw[key], book.items[key], f'claim {key}'
        if c['op']:
            if i['problem']: add('undefined_calculation', where, i['problem'][:1].upper() + i['problem'][1:] + '.')
            else: _comparable(book.raw[c['from_key']], book.raw[c['to_key']], where, add)
            continue
        src = s['source_by_key'].get(c['source_key'])
        if not src: add('missing_citation', where, f"{c['label']} has no source."); continue
        if not c['quote']: add('missing_quote', where, 'Add the exact words from the source that support this fact.')
        elif squash(c['quote']) not in squash(src['excerpt']): add('quote_not_in_source', where, f"The quote does not appear in the excerpt of '{src['title']}'.")
        elif i['number'] is not None and not value_in_quote(i['number'], c['unit'], c['quote']): add('value_not_in_quote', where, f"The quote does not say {i['display']}. Cite evidence for the new figure.")
        if not c['period_start']: add('missing_date', where, f"{c['label']} has no dated period.")
        if not src['published']: add('undated_source', where, f"'{src['title']}' has no publication date.")
        if not src['is_primary']: add('source_not_primary', where, f"'{src['title']}' is not marked as a primary source.", 'warn')
    a, b = (next(book.items[c['key']] for c in s['claims'] if c['use_as'] == u) for u in ('comparison_from', 'comparison_to'))
    if a['number'] < 0 or b['number'] < 0: add('negative_bar', 'chart', 'The comparison chart cannot draw negative values.')
    total = sum(r['frames'] for r in s['scenes'])
    if total != sb['target_frames']: add('wrong_duration', 'timeline', f"Scenes add up to {total / R.FPS:.2f} s, not {sb['target_frames'] / R.FPS:.0f} s.")
    needed = [(r['asset_id'], r['role']) for r in s['scenes'] if r['asset_id']] + [(e['recording']['id'], e['role']) for e in plan.scenes if e['recording']] + ([(s['music']['asset_id'], 'music')] if s['music'] else [])
    for aid, role in needed:
        r, asset_row = next((x for x in s['rights'] if x['asset_id'] == aid), None), s['assets'].get(aid); name = asset_row['name'] if asset_row else 'Missing asset'
        if not r: add('rights_missing', role, f"No rights record for '{name}'."); continue
        gaps = [w for w, ok in (('holder', r['holder']), ('licence', r['licence']), ('evidence', r['evidence']), ('commercial use', r['allows_commercial']), ('derivative use', r['allows_derivatives'])) if not ok]
        if gaps: add('rights_incomplete', role, f"Rights for '{name}' do not cover: {', '.join(gaps)}.")
        if r['expires'] and iso(r['expires']) < date.today(): add('rights_expired', role, f"Rights for '{name}' expired on {r['expires']}.")
        if not asset_row or asset_row['sha'] != r['asset_sha']: add('asset_changed', role, f"'{name}' is not the file this rights record was made for.")
    for i in approval_items(s):
        if not i['approved']: add(f"{i['scope']}_not_approved", i['id'], ('Changed since it was approved: ' if i['changed_since_approval'] else 'Needs approval: ') + i['label'])
    for x in s['sources']:
        hits = instruction_like(x['excerpt'])
        if hits: add('instructions_in_evidence', f"source {x['key']}", f"This excerpt contains instruction-like text (\u201c{hits[0]}\u201d). It is kept as evidence and is not followed.", 'warn')
    if sb['language'] != 'en': add('model_limit', 'script', 'The mock script adapter writes English only. Replace each line with your own text in the chosen language.', 'warn')
    return out

def _literals(text, cited, book, add):
    """A typed number is allowed only if a cited fact's quote contains it, so it cannot outlive a correction."""
    bare = TOKEN.sub(' ', text); evidence = set()
    for k in book.with_inputs(k for k in cited if k in book.raw): evidence |= set(NUMBER.findall(book.raw[k]['quote'] or ''))
    for n in dict.fromkeys(NUMBER.findall(bare)):
        if n not in evidence: add(f"'{n}' is typed in by hand and no cited evidence contains it. Use a fact token such as {{rev_end}}.")

def _comparable(a, b, where, add):
    if not all((a['period_start'], a['period_end'], b['period_start'], b['period_end'])): return
    days = [(iso(x['period_end']) - iso(x['period_start'])).days + 1 for x in (a, b)]
    if iso(b['period_start']) <= iso(a['period_end']): add('period_mismatch', where, 'The second period must start after the first one ends.')
    elif max(days) > 1.1 * min(days): add('period_mismatch', where, f'The periods differ in length ({days[0]} and {days[1]} days), so growth would mislead.')


def view(pid, sid) -> dict:
    s = snapshot(pid, sid); plan = R.Plan(s, 'final', folder(pid, sid)); issues = check(s, plan); book = plan.book; scenes, status = [], plan.status()
    for r, e, st in zip(s['scenes'], plan.scenes, status['scenes']):
        scenes.append({'role': r['role'], 'heading': r['heading'], 'heading_text': e['spec']['heading'], 'seconds': r['frames'] / R.FPS, 'start_seconds': e['offset'] / R.FPS, 'visual': r['visual'], 'asset_id': r['asset_id'], 'narration_asset': r['narration_asset'],
                       'sentences': [dict(x, resolved=t) for x, t in zip(r['sentences'], e['display'])], 'still': e['visual_key'][:16], 'status': st})
    claims = [{k: c[k] for k in ('key', 'label', 'value', 'unit', 'period_label', 'period_start', 'period_end', 'source_key', 'quote', 'use_as', 'op', 'from_key', 'to_key')} |
              {k: book.items[c['key']].get(k) for k in ('display', 'signed', 'interval', 'problem', 'working', 'exact')} | {'used_in': [r['role'] for r in s['scenes'] if c['key'] in book.with_inputs({k for x in r['sentences'] for k in x['claims'] + tokens(x['text'])} | set(r['visual']['claims']))]} for c in s['claims']]
    attempts = [_attempt(a) for a in core.rows('SELECT * FROM render_attempts WHERE storyboard=? ORDER BY created DESC LIMIT 20', (sid,))]
    for a in attempts:
        if a['status'] == 'done': a['up_to_date'] = a['inputs_hash'] == (plan if a['mode'] == 'final' else R.Plan(s, 'draft', folder(pid, sid))).final_key
    return {'storyboard': dict(s['storyboard'], fictional=bool(s['storyboard']['fictional']), allow_synthetic_voice=bool(s['storyboard']['allow_synthetic_voice'])), 'claims': claims,
            'sources': [{**{k: x[k] for k in ('key', 'title', 'publisher', 'url', 'published', 'accessed', 'excerpt')}, 'primary': bool(x['is_primary']), 'untrusted': True, 'instruction_like': instruction_like(x['excerpt'])} for x in s['sources']],
            'scenes': scenes, 'music': s['music'], 'music_tracks': [{'id': k, 'name': v} for k, v in MUSIC.items()], 'rights': [{k: v for k, v in r.items() if k not in ('id', 'storyboard')} for r in s['rights']], 'approvals': approval_items(s), 'issues': issues, 'final_allowed': not any(i['level'] == 'block' for i in issues),
            'thumbnails': status['thumbnails'], 'attempts': attempts, 'history': s['events'], 'limits': limits(s, plan)}

def limits(s, plan):
    out = list(get_adapter(s['storyboard']['script_adapter']).limits)
    out.append('Offline scratch voice: ready (English, robotic, always labelled).' if R.has_scratch_voice() else 'Offline scratch voice: not in this FFmpeg build. Scenes without a recording are silent.')
    out.append('Source links are stored, not opened. You confirm that each excerpt matches its page.'); out.append('Approver names are typed in, not authenticated. This is a single-user local app.')
    return out

def _attempt(a): return {**a, **{k: json.loads(a[k]) if a[k] else None for k in ('stages', 'quality', 'cost', 'outputs', 'issues')}}

def edit_result(pid, sid, before: R.Plan) -> dict:
    """What an edit invalidated, computed by comparing cache keys before and after."""
    now = view(pid, sid); after = R.Plan(snapshot(pid, sid), 'final', folder(pid, sid)); old, new = before.keys(), after.keys()
    now['invalidated'] = {k: [stage for stage in new[k] if old.get(k, {}).get(stage) != new[k][stage]] for k in new}; now['invalidated'] = {k: v for k, v in now['invalidated'].items() if v}
    now['kept'] = [k for k in new if k not in now['invalidated'] and any(new[k].values())]; now['calculated'] = {k: {'before': before.book.items[k]['display'], 'after': c['display']} for k, c in after.book.items.items() if k in before.book.items and c['op'] and before.book.items[k]['display'] != c['display']}
    return now

def plan_now(pid, sid): return R.Plan(snapshot(pid, sid), 'final', folder(pid, sid))
def store_source(c, sid, x: SourceIn, now): insert(c, 'sources', id=nid(), storyboard=sid, key=x.key, title=x.title, publisher=x.publisher, url=x.url, published=x.published and x.published.isoformat(), accessed=x.accessed and x.accessed.isoformat(), is_primary=int(x.primary), excerpt=x.excerpt, created=now)
def store_right(c, pid, sid, x: RightIn, now):
    a = core.asset(pid, x.asset_id); d = x.model_dump(mode='json'); d.update(allows_commercial=int(x.allows_commercial), allows_derivatives=int(x.allows_derivatives)); insert(c, 'rights', id=nid(), storyboard=sid, asset_sha=sha_of(a['path']), created=now, **d)
def store_music(c, pid, sid, track, aid, level, now):
    """Point the storyboard at a track. A bundled one brings its own rights record; it still needs approval."""
    old = c.execute('SELECT asset_id FROM storyboard_music WHERE storyboard=?', (sid,)).fetchone(); c.execute('DELETE FROM storyboard_music WHERE storyboard=?', (sid,))
    if old and old['asset_id'] != aid: c.execute('DELETE FROM rights WHERE storyboard=? AND asset_id=?', (sid, old['asset_id']))
    if not aid: return
    insert(c, 'storyboard_music', storyboard=sid, asset_id=aid, track=track, level=level)
    if track and not c.execute('SELECT 1 FROM rights WHERE storyboard=? AND asset_id=?', (sid, aid)).fetchone():
        c.execute("DELETE FROM rights WHERE storyboard=? AND key='music'", (sid,))
        store_right(c, pid, sid, RightIn(key='music', asset_id=aid, holder='Huashu (author of huashu-motion)', licence='Free for any use, rights waived by the author', licence_url='https://github.com/alchaincyf/huashu-motion', evidence='AI-generated instrumental, shortened. Licence text: music/LICENSE.md. The author gives no promise that a platform will not flag it.', allows_commercial=True, allows_derivatives=True), now)
def bundled_music(pid, track):
    """The project's own copy of a bundled track, made once."""
    source = MUSIC_DIR / f'{track}.mp3'; name = f'Music, {MUSIC[track]}.mp3'
    for a in core.rows('SELECT * FROM assets WHERE project=? AND name=?', (pid, name)):
        if sha_of(a['path']) == sha_of(source): return a['id']
    path = core.DATA / pid / 'uploads' / (nid() + '.mp3'); path.parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(source, path); return core.add_asset(pid, path, name, 'audio')
def visual_asset(pid, aid):
    a = core.asset(pid, aid)
    if a['kind'] != 'image': raise HTTPException(400, 'Scene visuals must be imported images')
    return a


# ---- routes ---------------------------------------------------------------------------------
@router.post('/api/projects/{pid}/storyboards', status_code=201)
def create_storyboard(pid: str, body: StoryboardIn):
    core.project(pid)
    try: adapter = get_adapter(body.script_adapter)
    except LookupError as e: raise HTTPException(400, str(e))
    for aid in body.asset_ids: visual_asset(pid, aid)
    for r in body.rights: core.asset(pid, r.asset_id)
    by_use = lambda u: [{'key': f.key, 'sentence': f.sentence} for f in body.facts if f.use == u]; start, end = (next(f for f in body.facts if f.use == u) for u in ('comparison_from', 'comparison_to')); counter = [f for f in body.facts if f.use == 'counterpoint']
    if len(counter) == 2 and (counter[0].unit != counter[1].unit or None in (counter[0].value, counter[1].value)): raise HTTPException(422, 'Two counterpoint facts must be numbers in the same unit')
    gap = (end.period.start - start.period.start).days if start.period and end.period else 0
    brief = {'subject': body.subject, 'metric': body.metric, 'fictional': body.fictional, 'from': by_use('comparison_from')[0], 'to': by_use('comparison_to')[0], 'drivers': by_use('driver'), 'counterpoint': by_use('counterpoint'), 'growth_defined': start.value > 0, 'one_year': 360 <= gap <= 370}
    script = adapter.write(brief); sid, now = nid(), time.time(); metric = body.metric[:1].upper() + body.metric[1:]
    facts = [dict(key=f.key, label=f.label, value=None if f.value is None else format(f.value, 'f'), unit=f.unit, period_label=f.period and f.period.label, period_start=f.period and f.period.start.isoformat(), period_end=f.period and f.period.end.isoformat(), source_key=f.source, quote=f.quote, use_as=f.use, sentence=f.sentence, op=None, from_key=None, to_key=None) for f in body.facts]
    calc = [('growth', f'{metric} growth', 'pct_change', start.key, end.key), ('change', f'{metric} change', 'difference', start.key, end.key)] + ([('counter_change', f'{counter[0].label} change', 'difference', counter[0].key, counter[1].key)] if len(counter) == 2 else [])
    facts += [dict(key=k, label=l, value=None, unit=None, period_label=None, period_start=None, period_end=None, source_key=None, quote=None, use_as='calculated', sentence=None, op=o, from_key=a, to_key=b) for k, l, o, a, b in calc]
    queue = list(body.asset_ids); music = bundled_music(pid, body.music) if body.music else None
    with tx() as c:
        insert(c, 'storyboards', id=sid, project=pid, title=body.title, topic=body.topic, subject=body.subject, metric=body.metric, language=body.language, fictional=int(body.fictional), allow_synthetic_voice=int(body.allow_synthetic_voice), script_adapter=body.script_adapter, target_frames=TARGET_SECONDS * R.FPS, created=now, updated=now)
        for x in body.sources: store_source(c, sid, x, now)
        for i, f in enumerate(facts): insert(c, 'claims', id=nid(), storyboard=sid, position=i, **f)
        for i, x in enumerate(script):
            pick = queue.pop(0) if queue and x['visual']['type'] in R.IMAGE_LAYOUTS else None
            insert(c, 'scenes', id=nid(), storyboard=sid, position=i, role=x['role'], heading=x['heading'], sentences=json.dumps(x['sentences'], ensure_ascii=False), visual=json.dumps(x['visual']), frames=round(x['seconds'] * R.FPS), asset_id=pick)
        for r in body.rights: store_right(c, pid, sid, r, now)
        if music: store_music(c, pid, sid, body.music, music, 'medium', now)
        event(c, sid, 'created', {'adapter': adapter.name, 'external_calls': 0})
    return view(pid, sid)

@router.post('/api/projects/{pid}/storyboards/demo', status_code=201)
def create_demo(pid: str):
    """Load the bundled fictional example, including its cleared illustration."""
    core.project(pid); here = Path(__file__).resolve().parent / 'demo'; path = core.DATA / pid / 'uploads' / (nid() + '.png'); path.parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(here / 'storefront.png', path)
    aid = core.add_asset(pid, path, 'storefront.png', 'image'); return create_storyboard(pid, StoryboardIn.model_validate_json((here / 'storyboard.json').read_text('utf-8').replace('ASSET:storefront.png', aid)))

@router.get('/api/projects/{pid}/storyboards')
def list_storyboards(pid: str): core.project(pid); return core.rows('SELECT id,title,topic,language,created,updated FROM storyboards WHERE project=? ORDER BY created DESC', (pid,))
@router.get('/api/projects/{pid}/storyboards/{sid}')
def get_storyboard(pid: str, sid: str): return view(pid, sid)

@router.patch('/api/projects/{pid}/storyboards/{sid}')
def patch_storyboard(pid: str, sid: str, body: StoryboardPatch):
    before = plan_now(pid, sid); change = body.model_dump(exclude_none=True)
    with tx() as c:
        for k, v in change.items(): c.execute(f'UPDATE storyboards SET {k}=? WHERE id=?', (int(v) if isinstance(v, bool) else v, sid))
        event(c, sid, 'settings', change)
    return edit_result(pid, sid, before)

@router.post('/api/projects/{pid}/storyboards/{sid}/sources', status_code=201)
def add_source(pid: str, sid: str, body: SourceIn):
    before = plan_now(pid, sid)
    if body.key in before.snap['source_by_key']: raise HTTPException(409, 'That source key is taken. Sources are kept as evidence, so add a new one.')
    with tx() as c: store_source(c, sid, body, time.time()); event(c, sid, 'source added', {'key': body.key, 'url': body.url})
    return edit_result(pid, sid, before)

@router.post('/api/projects/{pid}/storyboards/{sid}/claims', status_code=201)
def add_claim(pid: str, sid: str, body: FactIn):
    before = plan_now(pid, sid); s = before.snap
    if body.key in before.book.raw: raise HTTPException(409, 'That fact key is taken')
    if body.use not in ('driver', 'context'): raise HTTPException(400, 'Comparison and counterpoint facts are set when the storyboard is created')
    if body.source and body.source not in s['source_by_key']: raise HTTPException(400, 'Unknown source')
    with tx() as c:
        insert(c, 'claims', id=nid(), storyboard=sid, position=len(s['claims']), key=body.key, label=body.label, value=None if body.value is None else format(body.value, 'f'), unit=body.unit, period_label=body.period and body.period.label, period_start=body.period and body.period.start.isoformat(), period_end=body.period and body.period.end.isoformat(), source_key=body.source, quote=body.quote, use_as=body.use, sentence=body.sentence)
        event(c, sid, 'fact added', {'key': body.key})
    return edit_result(pid, sid, before)

@router.patch('/api/projects/{pid}/storyboards/{sid}/claims/{key}')
def correct_claim(pid: str, sid: str, key: str, body: ClaimPatch):
    """Correct one fact. Growth, script, chart, captions and thumbnails follow; unaffected scenes stay cached."""
    before = plan_now(pid, sid); raw = before.book.raw.get(key)
    if not raw: raise HTTPException(404, 'Fact not found')
    if raw['op']: raise HTTPException(400, 'This figure is calculated. Correct one of the facts it uses instead.')
    sent = body.model_fields_set; new = {}
    if body.value is not None: new['value'] = format(body.value, 'f')
    elif 'value' in sent and raw['use_as'] in ('comparison_from', 'comparison_to', 'counterpoint'): raise HTTPException(400, 'This fact needs a number')
    if body.label: new['label'] = body.label
    if body.unit and body.unit != raw['unit']:
        if raw['use_as'] in ('comparison_from', 'comparison_to', 'counterpoint'): raise HTTPException(400, 'Changing the unit of a compared fact needs a new storyboard')
        new['unit'] = body.unit
    if 'period' in sent: new.update(period_label=body.period and body.period.label, period_start=body.period and body.period.start.isoformat(), period_end=body.period and body.period.end.isoformat())
    if body.new_source:
        if body.new_source.key in before.snap['source_by_key']: raise HTTPException(409, 'That source key is taken')
        new['source_key'] = body.new_source.key
    elif 'source' in sent:
        if body.source and body.source not in before.snap['source_by_key']: raise HTTPException(400, 'Unknown source')
        new['source_key'] = body.source
    if 'quote' in sent: new['quote'] = body.quote
    if not new: raise HTTPException(400, 'Nothing to change')
    with tx() as c:
        if body.new_source: store_source(c, sid, body.new_source, time.time())
        c.execute(f"UPDATE claims SET {','.join(f'{k}=?' for k in new)} WHERE storyboard=? AND key=?", (*new.values(), sid, key))
        event(c, sid, 'fact corrected', {'key': key, 'before': {k: raw[k] for k in new}, 'after': new, 'reason': body.reason})
    return edit_result(pid, sid, before)

@router.patch('/api/projects/{pid}/storyboards/{sid}/scenes/{role}')
def patch_scene(pid: str, sid: str, role: Role, body: ScenePatch):
    before = plan_now(pid, sid); row = next(x for x in before.snap['scenes'] if x['role'] == role); new = {}
    if body.heading: new['heading'] = body.heading
    if body.sentences is not None: new['sentences'] = json.dumps([{'text': x.text, 'kind': x.kind, 'claims': list(dict.fromkeys(x.claims + tokens(x.text)))} for x in body.sentences], ensure_ascii=False)
    if body.seconds is not None: new['frames'] = round(body.seconds * R.FPS)
    if 'asset_id' in body.model_fields_set:
        if body.asset_id:
            visual_asset(pid, body.asset_id)
            if row['visual']['type'] not in R.IMAGE_LAYOUTS: raise HTTPException(400, 'This scene layout has no image slot')
        new['asset_id'] = body.asset_id or None
    if body.clear_narration: new.update(narration_asset=None, narration_hash=None)
    if not new: raise HTTPException(400, 'Nothing to change')
    with tx() as c: c.execute(f"UPDATE scenes SET {','.join(f'{k}=?' for k in new)} WHERE storyboard=? AND role=?", (*new.values(), sid, role)); event(c, sid, 'scene edited', {'role': role, 'fields': list(new)})
    return edit_result(pid, sid, before)

@router.put('/api/projects/{pid}/storyboards/{sid}/rights/{key}')
def put_right(pid: str, sid: str, key: Key, body: RightIn):
    if body.key != key: raise HTTPException(400, 'Rights key does not match the address')
    before = plan_now(pid, sid)
    with tx() as c: c.execute('DELETE FROM rights WHERE storyboard=? AND key=?', (sid, key)); store_right(c, pid, sid, body, time.time()); event(c, sid, 'rights recorded', {'key': key, 'licence': body.licence})
    return edit_result(pid, sid, before)

@router.put('/api/projects/{pid}/storyboards/{sid}/music')
def put_music(pid: str, sid: str, body: MusicIn):
    """Choose a bundled track, your own imported audio, or neither for no music."""
    before = plan_now(pid, sid); aid = body.asset_id
    if aid and core.asset(pid, aid)['kind'] not in ('audio', 'stem'): raise HTTPException(400, 'Music must be an imported audio file')
    if body.track: aid = bundled_music(pid, body.track)
    with tx() as c: store_music(c, pid, sid, body.track, aid, body.level, time.time()); event(c, sid, 'music chosen', body.model_dump())
    return edit_result(pid, sid, before)

@router.get('/api/music/{track}')
def hear_music(track: Track): return FileResponse(MUSIC_DIR / f'{track}.mp3', media_type='audio/mpeg')

@router.post('/api/projects/{pid}/storyboards/{sid}/approvals')
def approve(pid: str, sid: str, body: ApprovalIn):
    """Approve exactly what was shown. A hash that no longer matches means the content changed after it was read."""
    current = {i['id']: i for i in approval_items(snapshot(pid, sid)) if i['scope'] == body.scope}
    for i in body.items:
        if i.id not in current: raise HTTPException(404, f'Nothing to approve called {i.id}')
        if current[i.id]['hash'] != i.hash: raise HTTPException(409, f'{i.id} changed after you reviewed it. Reload and review it again.')
    with tx() as c:
        for i in body.items: insert(c, 'approvals', id=nid(), storyboard=sid, scope=body.scope, item=i.id, hash=i.hash, approver=body.approver, at=time.time())
        event(c, sid, f'{body.scope} approved', {'approver': body.approver, 'items': [i.id for i in body.items]})
    return view(pid, sid)

def caption_cues(plan, e, automatic=False):
    """Cues and whether they are timed to real narration or only estimated from text length."""
    e = dict(e, override=None) if automatic else e; info = plan.cached('narration', e['narration_key'], '.wav')
    if info: return R.build_cues(e, info['spans']), True
    n = [max(20, round(len(t) / 15 * R.FPS)) for t in e['display']]; k = min(1, (e['frames'] - 20) / sum(n)); at, spans = 9, []
    for x in n: spans.append([round(at), round(at + x * k)]); at += x * k
    return R.build_cues(e, spans), False

@router.get('/api/projects/{pid}/storyboards/{sid}/captions')
def get_captions(pid: str, sid: str):
    """Editable SRT. Timings are measured once narration exists, otherwise estimated."""
    plan = plan_now(pid, sid); timed = []
    for e in plan.scenes: e['cues'], real = caption_cues(plan, e); timed.append(real)
    return {'srt': R.to_srt(plan.scenes), 'timing': 'measured' if all(timed) else 'estimated', 'edited_scenes': [e['role'] for e in plan.scenes if e['override']]}

@router.put('/api/projects/{pid}/storyboards/{sid}/captions')
def put_captions(pid: str, sid: str, body: CaptionsIn):
    before = plan_now(pid, sid); auto = {e['role']: e for e in before.scenes}
    try: cues = R.parse_srt(body.srt, before.total)
    except ValueError as e: raise HTTPException(400, str(e))
    split = {r: [] for r in auto}
    for n, q in enumerate(cues, 1):
        e = next(x for x in before.scenes if x['offset'] <= q['start'] < x['offset'] + x['frames'])
        if q['end'] > e['offset'] + e['frames']: raise HTTPException(400, f"Caption {n} crosses from '{e['role']}' into the next scene. Split it at {R.stamp(e['offset'] + e['frames'])}.")
        split[e['role']].append({'start': q['start'] - e['offset'], 'end': q['end'] - e['offset'], 'text': q['text']})
    with tx() as c:
        changed = []
        for role, mine in split.items():
            e = auto[role]; plain, _ = caption_cues(before, e, automatic=True)
            same = [(x['start'], x['end'], ' '.join(x['lines'])) for x in plain] == [(x['start'], x['end'], ' '.join(x['text'].split())) for x in mine]
            value = None if same else json.dumps({'base': e['text_hash'], 'cues': mine}, ensure_ascii=False)
            if not same: changed.append(role)
            c.execute('UPDATE scenes SET caption_override=? WHERE storyboard=? AND role=?', (value, sid, role))
        event(c, sid, 'captions edited', {'scenes': changed})
    return edit_result(pid, sid, before)

@router.delete('/api/projects/{pid}/storyboards/{sid}/captions')
def reset_captions(pid: str, sid: str):
    before = plan_now(pid, sid)
    with tx() as c: c.execute('UPDATE scenes SET caption_override=NULL WHERE storyboard=?', (sid,)); event(c, sid, 'captions reset', {})
    return edit_result(pid, sid, before)

async def receive(pid, file, suffixes, limit):
    ext = Path(file.filename or '').suffix.lower()
    if ext not in suffixes: raise HTTPException(400, f"Use one of: {', '.join(sorted(suffixes))}")
    path = core.DATA / pid / 'uploads' / (nid() + ext); path.parent.mkdir(parents=True, exist_ok=True); size = 0
    try:
        with path.open('wb') as f:
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > limit: raise HTTPException(413, 'File is too large')
                f.write(chunk)
        return path
    except BaseException: path.unlink(missing_ok=True); raise
    finally: await file.close()

@router.post('/api/projects/{pid}/visuals', status_code=201)
async def upload_visual(pid: str, file: UploadFile = File(...)):
    """Import a still image. The original is kept untouched; frames use a re-encoded copy."""
    core.project(pid); name = Path(file.filename or 'image').name[:120]; path = await receive(pid, file, {'.png', '.jpg', '.jpeg', '.webp'}, 25 << 20)
    try:
        with tempfile.TemporaryDirectory() as t: R.prepare_image({'path': str(path), 'name': name}, Path(t) / 'x.png')
    except Exception: path.unlink(missing_ok=True); raise HTTPException(400, 'Not a readable PNG, JPEG or WebP image')
    return {'id': core.add_asset(pid, path, name, 'image'), 'name': name, 'kind': 'image', 'sha256': sha_of(path)}

@router.post('/api/projects/{pid}/storyboards/{sid}/scenes/{role}/narration', status_code=201)
async def upload_narration(pid: str, sid: str, role: Role, file: UploadFile = File(...), speaker: str = Form(..., min_length=1, max_length=80), consent: bool = Form(False)):
    """Attach your own recording. It is tied to the exact words of the scene and expires when they change."""
    before = plan_now(pid, sid); e = next(x for x in before.scenes if x['role'] == role)
    if not consent: raise HTTPException(400, 'Confirm that this is your voice, or that the speaker agreed to this use')
    path = await receive(pid, file, {'.wav', '.mp3', '.m4a', '.flac', '.ogg', '.opus', '.webm'}, 100 << 20)
    try:
        if not core.has_stream(path, 'audio'): raise ValueError
        seconds = float(core.probe(path)['format'].get('duration') or 0)
    except Exception: path.unlink(missing_ok=True); raise HTTPException(400, 'Not a readable audio file')
    if seconds <= 0 or seconds * R.FPS > e['frames'] + .5: path.unlink(missing_ok=True); raise HTTPException(400, f"The recording is {seconds:.1f} s but this scene is {e['frames'] / R.FPS:.1f} s. Shorten it or lengthen the scene.")
    aid = core.add_asset(pid, path, f'Narration, {role}{path.suffix}', 'narration')
    with tx() as c:
        c.execute('UPDATE scenes SET narration_asset=?,narration_hash=? WHERE storyboard=? AND role=?', (aid, e['text_hash'], sid, role)); c.execute('DELETE FROM rights WHERE storyboard=? AND key=?', (sid, f'narration_{role}'))
        store_right(c, pid, sid, RightIn(key=f'narration_{role}', asset_id=aid, holder=speaker, licence='Own voice recording', evidence=f'Consent confirmed at upload on {date.today().isoformat()}', allows_commercial=True, allows_derivatives=True), time.time()); event(c, sid, 'narration recorded', {'role': role, 'speaker': speaker})
    return edit_result(pid, sid, before)

@router.get('/api/projects/{pid}/storyboards/{sid}/scenes/{role}/still.png')
def scene_still(pid: str, sid: str, role: Role):
    s = snapshot(pid, sid)
    with tempfile.TemporaryDirectory() as t: return Response(R.still(s, role, folder(pid, sid), Path(t)), media_type='image/png', headers={'Cache-Control': 'private, max-age=60'})


# ---- rendering through the existing one-worker queue ----------------------------------------
@router.post('/api/projects/{pid}/storyboards/{sid}/renders', status_code=202)
def start_render(pid: str, sid: str, body: RenderIn):
    s = snapshot(pid, sid); plan = R.Plan(s, body.mode, folder(pid, sid)); blocks = [i for i in check(s, plan) if i['level'] == 'block'] if body.mode == 'final' else []; rid, jid, now = nid(), nid(), time.time()
    with tx() as c:
        insert(c, 'render_attempts', id=rid, storyboard=sid, job=None if blocks else jid, mode=body.mode, status='blocked' if blocks else 'queued', inputs_hash=plan.final_key, issues=json.dumps(blocks, ensure_ascii=False), created=now, finished=now if blocks else None)
        if not blocks: insert(c, 'jobs', id=jid, project=pid, status='queued', stage='Waiting', config=json.dumps({'type': 'storyboard', 'storyboard': sid, 'mode': body.mode, 'attempt': rid}), error=None, created=now, updated=now)
    if blocks: raise HTTPException(409, {'message': f'Final export is blocked by {len(blocks)} issue{"s" if len(blocks) > 1 else ""}.', 'attempt': rid, 'issues': blocks})
    core.EXEC.submit(render_job, jid, rid, pid, sid, body.mode); return {'id': rid, 'job': jid, 'status': 'queued'}

@router.get('/api/projects/{pid}/storyboards/{sid}/renders/{rid}')
def get_render(pid: str, sid: str, rid: str):
    snapshot(pid, sid); a = core.one('SELECT * FROM render_attempts WHERE id=? AND storyboard=?', (rid, sid))
    if not a: raise HTTPException(404, 'Render not found')
    return _attempt(a)

def render_job(jid, rid, pid, sid, mode):
    started, cpu = time.time(), _child_cpu()
    def save(**v):
        with tx() as c: c.execute(f"UPDATE render_attempts SET {','.join(f'{k}=?' for k in v)} WHERE id=?", (*[json.dumps(x, ensure_ascii=False, default=str) if isinstance(x, (dict, list)) else x for x in v.values()], rid))
    root = folder(pid, sid); out = root / 'renders' / rid
    try:
        core.progress(jid, 'running', 'Checking facts and rights'); save(status='running'); s = snapshot(pid, sid)
        if mode == 'final':     # checked again here: the storyboard may have changed while the job waited
            blocks = [i for i in check(s, R.Plan(s, mode, root)) if i['level'] == 'block']
            if blocks: save(status='blocked', issues=blocks, finished=time.time()); core.progress(jid, 'failed', 'Stopped safely', 'Something changed after you started this export: ' + blocks[0]['message']); return
        plan, files, qc, log = R.render(s, mode, root, out, lambda stage: core.progress(jid, 'running', stage)); finished = time.time()
        calls = core.rows('SELECT service,endpoint,quota_units,paid FROM external_calls WHERE at BETWEEN ? AND ?', (started, finished)); built = [x for x in log if x['status'] == 'built']; reused = [x for x in log if x['status'] == 'cache']
        cost = {'external_calls': len(calls), 'paid_calls': sum(c['paid'] for c in calls), 'paid_cost_inr': 0 if not any(c['paid'] for c in calls) else None, 'wall_seconds': round(finished - started, 1), 'cpu_seconds': round(_child_cpu() - cpu, 1) if cpu is not None else None,
                'distinct_frames_drawn': sum(x.get('distinct_frames', 0) for x in log), 'stages_built': len(built), 'stages_reused': len(reused), 'seconds_by_stage': {k: round(sum(x['seconds'] for x in log if x['stage'] == k), 1) for k in dict.fromkeys(x['stage'] for x in log)}, 'output_bytes': sum((out / f).stat().st_size for f in files)}
        ledger = make_ledger(s, plan, mode, qc, cost, rid); (out / 'ledger.json').write_text(json.dumps(ledger, ensure_ascii=False, indent=2, default=str), 'utf-8'); (out / 'ledger.md').write_text(ledger_md(ledger), 'utf-8'); files.update({'ledger.json': 'document', 'ledger.md': 'document'})
        outputs = {n: core.add_asset(pid, out / n, f'{mode.title()} {rid[:6]} {n}', kind) for n, kind in files.items()}
        save(status='done', inputs_hash=plan.final_key, stages=log, quality=qc, cost=cost, outputs=outputs, finished=finished); core.progress(jid, 'done', f'Storyboard {mode} ready')
    except Exception as e:
        shutil.rmtree(out / 'work', ignore_errors=True); message = str(getattr(e, 'detail', None) or e)[-1500:]; save(status='failed', error=message, finished=time.time()); core.progress(jid, 'failed', 'Stopped safely', message)

def _child_cpu():
    try: import resource
    except ImportError: return None
    u = resource.getrusage(resource.RUSAGE_CHILDREN); return u.ru_utime + u.ru_stime


# ---- source ledger --------------------------------------------------------------------------
def make_ledger(s, plan, mode, qc, cost, rid):
    book, sb = plan.book, s['storyboard']; stamp = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat(timespec='seconds')
    used = book.with_inputs(dict.fromkeys(k for r in s['scenes'] for k in [*r['visual']['claims'], *(k for x in r['sentences'] for k in x['claims'] + tokens(x['text']))] if k in book.items)); claims = []
    for k in used:
        c, i = book.raw[k], book.items[k]; row = {'id': k, 'label': c['label'], 'shown_as': i['display'], 'scenes': [r['role'] for r in s['scenes'] if k in {*r['visual']['claims'], *(k2 for x in r['sentences'] for k2 in x['claims'] + tokens(x['text']))}]}
        if c['op']: row.update(kind='calculated', from_claims=[c['from_key'], c['to_key']], interval=i['interval'], working=i.get('working'), exact_value=i['exact'], rounded=bool(i.get('rounded')))
        else:
            src = s['source_by_key'].get(c['source_key']); row.update(kind='sourced', value=c['value'], unit=c['unit'], period={'label': c['period_label'], 'start': c['period_start'], 'end': c['period_end']}, quote=c['quote'],
                source={k2: src[k2] for k2 in ('key', 'title', 'publisher', 'url', 'published', 'accessed')} | {'primary': bool(src['is_primary']), 'excerpt_sha256': digest(src['excerpt'])} if src else None)
        claims.append(row)
    used_assets = {x for r in s['scenes'] for x in (r['asset_id'], r['narration_asset']) if x} | ({s['music']['asset_id']} if s['music'] else set()); items = approval_items(s)
    return {'ledger_version': 1, 'render': rid, 'mode': mode, 'made_at': stamp(time.time()), 'title': sb['title'], 'topic': sb['topic'], 'language': sb['language'], 'fictional': bool(sb['fictional']), 'claims': claims,
            'lines': [{'scene': e['role'], 'start': R.stamp(e['offset'] + a), 'text': t, 'kind': x['kind'], 'claims': x['claims']} for e in plan.scenes for x, t, (a, _) in zip(e['scene']['sentences'], e['display'], e['spans'])],
            'narration': [{'scene': e['role'], 'voice': e['voice']} for e in plan.scenes], 'music': {'name': plan.music['name'], 'asset_id': plan.music['id'], 'level': plan.music_level} if plan.music else None, 'rights': [{k: r[k] for k in ('key', 'asset_id', 'asset_sha', 'holder', 'licence', 'licence_url', 'evidence', 'attribution', 'expires')} for r in s['rights'] if r['asset_id'] in used_assets],
            'tools': [{'name': 'Anek fonts', 'licence': 'SIL Open Font License 1.1'}, {'name': 'FFmpeg', 'licence': 'LGPL/GPL, local program'}, {'name': 'resvg', 'licence': 'Apache-2.0 or MIT'}] + ([{'name': 'CMU Flite scratch voice', 'licence': 'BSD-style'}] if plan.synthetic_voice() else []),
            'approvals': [{'item': i['id'], 'label': i['label'], 'approved': i['approved'], 'approver': i['approver'], 'at': stamp(i['at']) if i['at'] else None} for i in items], 'corrections': [dict(e['detail'], at=stamp(e['at'])) for e in s['events'] if e['kind'] == 'fact corrected'],
            'warnings': [i for i in check(s, plan) if i['level'] == 'warn'], 'quality': qc, 'cost': cost}

def ledger_md(L):
    e = lambda t: re.sub(r'([\\`*_\[\]<>|])', r'\\\1', ' '.join(str(t if t is not None else '').split())); out = [f"# Source ledger: {e(L['title'])}", '']
    if L['fictional']: out += ['**Fictional example.** The company, figures and sources below are invented for testing.', '']
    if L['mode'] == 'draft': out += ['**Draft.** Facts and rights may not be approved.', '']
    out += [f"Render {L['render'][:8]}, made {L['made_at']}.", '', '## Claims', '', '| Claim | Shown as | Period | Evidence |', '|---|---|---|---|']
    for c in L['claims']:
        if c['kind'] == 'calculated': out.append(f"| {e(c['label'])} | {e(c['shown_as'])} | {e(c['interval'])} | {e(c['working'])} = {e(c['exact_value'])}{' (rounded)' if c['rounded'] else ''} |")
        else: src = c['source'] or {}; out.append(f"| {e(c['label'])} | {e(c['shown_as'])} | {e(c['period']['label'])} ({e(c['period']['start'])} to {e(c['period']['end'])}) | “{e(c['quote'])}” {e(src.get('title', 'NO SOURCE'))}, {e(src.get('published'))}, {e(src.get('url'))} |")
    out += ['', '## Narration by line', ''] + [f"- {l['start']} {l['scene']}: {e(l['text'])} ({l['kind']}{': ' + ', '.join(l['claims']) if l['claims'] else ''})" for l in L['lines']]
    out += ['', '## Visuals, voice and music', ''] + [f"- {e(r['holder'])}: {e(r['licence'])}. {e(r['evidence'])} (sha256 {r['asset_sha'][:12]})" for r in L['rights']] + [f"- Voice: {', '.join(sorted({n['voice'] for n in L['narration']}))}"] + ([f"- Music: {e(L['music']['name'])}, {L['music']['level']}"] if L['music'] else []) + [f"- {t['name']}: {t['licence']}" for t in L['tools']]
    if L['corrections']: out += ['', '## Corrections', ''] + [f"- {c['at']} {c['key']}: {e(c['before'].get('value', ''))} to {e(c['after'].get('value', ''))}. {e(c['reason'])}" for c in L['corrections']]
    if L['warnings']: out += ['', '## Warnings', ''] + [f"- {e(w['where'])}: {e(w['message'])}" for w in L['warnings']]
    done = [a for a in L['approvals'] if a['approved']]; out += ['', '## Approvals', '', f"{len(done)} of {len(L['approvals'])} items approved" + (f" by {', '.join(sorted({e(a['approver']) for a in done}))}." if done else '.')]
    q = L['quality']; out += ['', '## Checks', '', f"- {q['frames']} frames, {q['seconds']['container']:.3f} s, largest drift {max(map(abs, q['drift_in_frames'].values()))} frames", f"- External calls: {L['cost']['external_calls']}, paid calls: {L['cost']['paid_calls']}"]
    return '\n'.join(out) + '\n'


# ---- channel comparison (metadata only) -----------------------------------------------------
@router.post('/api/projects/{pid}/channel-comparisons', status_code=201)
def compare_channels(pid: str, body: Y.ExportIn):
    core.project(pid); return _keep(pid, Y.compare(body))
@router.get('/api/projects/{pid}/channel-comparisons')
def list_comparisons(pid: str): core.project(pid); return [json.loads(r['result']) | {'id': r['id'], 'created': r['created']} for r in core.rows('SELECT * FROM channel_comparisons WHERE project=? ORDER BY created DESC LIMIT 20', (pid,))]
@router.post('/api/projects/{pid}/channel-comparisons/youtube', status_code=201)
def compare_channels_live(pid: str, body: Y.LiveIn):
    core.project(pid)
    try: export = Y.fetch(body, log=log_call)
    except Y.NotApproved as e: raise HTTPException(403, str(e))
    except Y.UpstreamError as e: raise HTTPException(502, str(e))
    return _keep(pid, Y.compare(export))
def _keep(pid, result):
    with tx() as c: cid = nid(); insert(c, 'channel_comparisons', id=cid, project=pid, result=json.dumps(result, ensure_ascii=False), created=time.time())
    return result | {'id': cid}
def log_call(service, endpoint, quota_units, status, paid=False):
    with tx() as c: insert(c, 'external_calls', service=service, endpoint=endpoint, quota_units=quota_units, paid=int(paid), status=str(status), at=time.time())
@router.get('/api/external-calls')
def external_calls(): return core.one('SELECT COUNT(*) AS total,COALESCE(SUM(paid),0) AS paid,COALESCE(SUM(quota_units),0) AS quota_units FROM external_calls') | {'live_youtube_enabled': Y.enabled(), 'recent': core.rows('SELECT service,endpoint,quota_units,paid,status,at FROM external_calls ORDER BY id DESC LIMIT 100')}


def install(app_module):
    global core
    core = app_module; init_db(); core.app.include_router(router)
