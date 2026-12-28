"""Run the whole fictional example through the real local server, over HTTP.

    python demo/run_demo.py --data demo-data --out demo-output

Blocked export -> approvals -> 60 s export at 25% -> one correction (100 to 96) -> re-approval -> export at 20%.
Leaves a seeded workspace that `FRAME_DATA=demo-data python run.py` can open.
"""
from __future__ import annotations
import argparse, json, mimetypes, os, shutil, socket, sys, threading, time, urllib.error, urllib.request, uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent; sys.path.insert(0, str(HERE.parent)); outside = []

def watch(name, args):      # measured, not assumed: record any connection that leaves this computer
    if name == 'socket.connect' and isinstance(args[1], tuple) and not str(args[1][0]).startswith('127.') and args[1][0] not in ('::1', 'localhost'): outside.append(args[1])

class Api:
    def __init__(self, port): self.base = f'http://127.0.0.1:{port}'; self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def call(self, method, path, body=None, headers=None, raw=False):
        data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
        try: r = self.http.open(urllib.request.Request(self.base + path, data, headers or {'Content-Type': 'application/json'}, method=method), timeout=120)
        except urllib.error.HTTPError as e: return e.code, json.loads(e.read())
        content = r.read(); return r.status, content if raw else json.loads(content)
    def ok(self, *a, **k):
        status, body = self.call(*a, **k)
        if status >= 300: raise SystemExit(f'{a[0]} {a[1]} failed ({status}): {body}')
        return body
    def upload(self, path, file):
        b = uuid.uuid4().hex; kind = mimetypes.guess_type(file.name)[0] or 'application/octet-stream'
        body = f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{file.name}"\r\nContent-Type: {kind}\r\n\r\n'.encode() + file.read_bytes() + f'\r\n--{b}--\r\n'.encode()
        return self.ok('POST', path, body, {'Content-Type': f'multipart/form-data; boundary={b}'})

def approve(api, base, who='Demo reviewer'):
    names = []
    for scope in ('facts', 'rights'):
        items = [i for i in api.ok('GET', base)['approvals'] if i['scope'] == scope and not i['approved']]; names += [i['id'] for i in items]
        if items: api.ok('POST', base + '/approvals', {'scope': scope, 'approver': who, 'items': [{'id': i['id'], 'hash': i['hash']} for i in items]})
    return names

def render(api, base, mode='final'):
    r = api.ok('POST', base + '/renders', {'mode': mode})
    while (a := api.ok('GET', f"{base}/renders/{r['id']}"))['status'] in ('queued', 'running'): time.sleep(.3)
    if a['status'] != 'done': raise SystemExit(f"Render {a['status']}: {a['error'] or a['issues']}")
    return a

def save(api, pid, attempt, folder):
    folder.mkdir(parents=True, exist_ok=True)
    for name, aid in attempt['outputs'].items(): (folder / name).write_bytes(api.ok('GET', f'/api/projects/{pid}/assets/{aid}', raw=True))

def main():
    p = argparse.ArgumentParser(); p.add_argument('--data', default='demo-data'); p.add_argument('--out', default='demo-output'); a = p.parse_args(); data, out = Path(a.data).resolve(), Path(a.out).resolve()
    if data.exists() and any(data.iterdir()): raise SystemExit(f'{data} already holds data. Choose another --data folder; this demo never overwrites one.')
    os.environ['FRAME_DATA'] = str(data); sys.addaudithook(watch); import uvicorn; from app import app
    with socket.socket() as s: s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning')); threading.Thread(target=server.run, daemon=True).start()
    while not server.started: time.sleep(.05)
    api = Api(port); pid = api.ok('POST', '/api/projects', {'name': 'Fictional demo: Namoona Masala'})['id']; report = {}
    visual = api.upload(f'/api/projects/{pid}/visuals', HERE / 'storefront.png')['id']
    board = json.loads((HERE / 'storyboard.json').read_text('utf-8').replace('ASSET:storefront.png', visual)); sid = api.ok('POST', f'/api/projects/{pid}/storyboards', board)['storyboard']['id']; base = f'/api/projects/{pid}/storyboards/{sid}'
    status, body = api.call('POST', base + '/renders', {'mode': 'final'}); assert status == 409; report['blocked_before_approval'] = len(body['detail']['issues']); print(f"1. Final export blocked: {len(body['detail']['issues'])} approvals missing")
    print(f'2. Approved {len(approve(api, base))} items'); first = render(api, base); save(api, pid, first, out / '1_growth_25_percent')
    show = lambda r: f"{r['quality']['frames']} frames, {r['quality']['seconds']['container']:.3f} s, {r['cost']['wall_seconds']} s to render, {r['cost']['stages_built']} stages built, {r['cost']['stages_reused']} reused"
    print('3. Exported at 25%:', show(first)); fix = api.ok('PATCH', base + '/claims/rev_end', json.loads((HERE / 'correction.json').read_text('utf-8')))
    print('4. Corrected 100 to 96:', ', '.join(f"{k} {v['before']} to {v['after']}" for k, v in fix['calculated'].items())); print('   Rebuild:', ', '.join(fix['invalidated']), '| keep:', ', '.join(fix['kept']))
    status, body = api.call('POST', base + '/renders', {'mode': 'final'}); assert status == 409; again = approve(api, base); print('5. Blocked until re-approved:', ', '.join(again)); second = render(api, base); save(api, pid, second, out / '2_growth_20_percent'); print('6. Exported at 20%:', show(second))
    compare = api.ok('POST', f'/api/projects/{pid}/channel-comparisons', json.loads((HERE / 'channel_export.json').read_text('utf-8'))); (out / 'channel_comparison.json').write_text(json.dumps(compare, indent=2), 'utf-8')
    calls = api.ok('GET', '/api/external-calls'); print(f"7. External calls logged: {calls['total']}; connections leaving this computer: {len(outside)}")
    report.update(project=pid, storyboard=sid, invalidated=fix['invalidated'], kept=fix['kept'], calculated=fix['calculated'], reapproved=again, renders=[{k: r[k] for k in ('id', 'quality', 'cost', 'stages')} for r in (first, second)], external_calls=calls['total'], outside_connections=len(outside)); (out / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), 'utf-8'); server.should_exit = True
    if calls['total'] or outside: raise SystemExit('Unexpected external connection')

if __name__ == '__main__': main()
