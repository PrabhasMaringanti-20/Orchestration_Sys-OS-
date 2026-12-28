"""Shared fixtures: isolated data folder per test process, and a tripwire for outside connections."""
import json, os, sys, tempfile, time, warnings
from pathlib import Path
warnings.filterwarnings('ignore')
ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT))
_tmp = tempfile.TemporaryDirectory(prefix='frame-test-'); os.environ['FRAME_DATA'] = _tmp.name + '/data'
for k in ('FRAME_YOUTUBE_ENABLED', 'FRAME_YOUTUBE_API_KEY'): os.environ.pop(k, None)
outside = []
def _watch(name, args):
    if name == 'socket.connect' and isinstance(args[1], tuple) and not str(args[1][0]).startswith('127.'): outside.append(args[1])
sys.addaudithook(_watch)
import app as core
from fastapi.testclient import TestClient
client = TestClient(core.app); TMP = Path(_tmp.name)

def fixture(**changes): return {**json.loads((ROOT / 'demo/storyboard.json').read_text('utf-8')), **changes}

class Board:
    """One project and storyboard with short helpers."""
    def __init__(self, body=None, expect=201):
        self.pid = client.post('/api/projects', json={'name': 't'}).json()['id']; p = f'/api/projects/{self.pid}'
        self.asset = client.post(p + '/visuals', files={'file': ('storefront.png', (ROOT / 'demo/storefront.png').read_bytes(), 'image/png')}).json()['id']
        raw = json.dumps(body or fixture()).replace('ASSET:storefront.png', self.asset); r = client.post(p + '/storyboards', content=raw, headers={'Content-Type': 'application/json'}); assert r.status_code == expect, r.text
        self.created = r.json(); self.base = p + '/storyboards/' + (self.created['storyboard']['id'] if expect == 201 else '')
    def get(self): return client.get(self.base).json()
    def codes(self, level='block'): return {i['code'] for i in self.get()['issues'] if i['level'] == level}
    def patch(self, tail, expect=200, **body): r = client.patch(self.base + tail, json=body); assert r.status_code == expect, r.text; return r.json()
    def approve(self):
        for scope in ('facts', 'rights'):
            items = [{'id': i['id'], 'hash': i['hash']} for i in self.get()['approvals'] if i['scope'] == scope and not i['approved']]
            if items: r = client.post(self.base + '/approvals', json={'scope': scope, 'approver': 'Tester', 'items': items}); assert r.status_code == 200, r.text
    def scene(self, role): return next(s for s in self.get()['scenes'] if s['role'] == role)
    def lines(self, role): return [{k: x[k] for k in ('text', 'kind', 'claims')} for x in self.scene(role)['sentences']]
    def claim(self, key): return next(c for c in self.get()['claims'] if c['key'] == key)
    def render(self, mode='final'):
        r = client.post(self.base + '/renders', json={'mode': mode}); assert r.status_code == 202, r.text; return self.wait(r.json()['id'])
    def wait(self, rid):
        for _ in range(900):
            a = client.get(f'{self.base}/renders/{rid}').json()
            if a['status'] not in ('queued', 'running'): return a
            time.sleep(.1)
        raise AssertionError('render did not finish')
    def file(self, attempt, name): return client.get(f"/api/projects/{self.pid}/assets/{attempt['outputs'][name]}").content

CORRECTION = json.loads((ROOT / 'demo/correction.json').read_text('utf-8'))
