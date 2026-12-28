"""Real FFmpeg renders at reduced size (270x480), same 1800-frame timeline as full size."""
import csv, io, sqlite3, subprocess, unittest
from support import *
import storyboard_render as R, storyboards
R.SIZES = {'final': (270, 480), 'draft': (270, 480)}

def tone(name, seconds, silence=0): p = TMP / name; subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'sine=frequency=300:duration={seconds}', '-af', f'adelay={int(silence * 1000)}', str(p)], check=True); return p

class Render(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.b = b = Board(); b.approve(); cls.first = b.render(); b.patch('/claims/rev_end', **CORRECTION); cls.early = client.post(b.base + '/renders', json={'mode': 'final'}); b.approve(); cls.second = b.render()
    def test_both_exports_are_60_seconds_within_one_frame(self):
        for a in (self.first, self.second):
            self.assertEqual(a['status'], 'done', a['error']); q = a['quality']; self.assertEqual(q['frames'], 1800); self.assertTrue(q['within_one_frame'])
            p = TMP / 'check.mp4'; p.write_bytes(self.b.file(a, 'video.mp4')); info = core.probe(p); self.assertLessEqual(abs(float(info['format']['duration']) - 60), 1 / 30)     # measured again, outside the app
            for s in info['streams']: self.assertLessEqual(abs(float(s['duration']) - 60), 1 / 30)
    def test_correction_blocks_until_reapproved(self): self.assertEqual(self.early.status_code, 409)
    def test_correction_reuses_unaffected_scenes(self):
        built = {(x['scene'], x['stage']) for x in self.second['stages'] if x['status'] == 'built'}
        for role in ('context', 'explanation', 'counterpoint'): self.assertFalse(any(s == role for s, _ in built), role)
        for role in ('hook', 'chart', 'close'): self.assertTrue({(role, x) for x in ('narration', 'captions', 'visual')} <= built)
        self.assertTrue({('thumbnail A', 'thumbnail'), ('thumbnail B', 'thumbnail')} <= built)
    def test_outputs_carry_the_new_figures(self):
        old, new = (self.b.file(a, 'captions.srt').decode() for a in (self.first, self.second)); self.assertIn('25%', old); self.assertIn('20%', new); self.assertNotIn('25%', new); self.assertNotIn('₹100', new)
        self.assertIn('+20%', self.b.file(self.second, 'thumbnail_a.svg').decode()); self.assertIn('₹96 crore', self.b.file(self.second, 'thumbnail_b.svg').decode()); self.assertNotEqual(self.b.file(self.first, 'thumbnail_a.png'), self.b.file(self.second, 'thumbnail_a.png'))
    def test_first_export_is_preserved_and_marked_out_of_date(self): state = {a['id']: a.get('up_to_date') for a in self.b.get()['attempts']}; self.assertFalse(state[self.first['id']]); self.assertTrue(state[self.second['id']]); self.assertIn('25%', self.b.file(self.first, 'captions.srt').decode())
    def test_timing_sheet_and_ledger(self):
        rows = list(csv.DictReader(io.StringIO(self.b.file(self.second, 'timing.csv').decode('utf-8-sig')))); self.assertEqual(list(dict.fromkeys(r['scene'] for r in rows)), ['hook', 'context', 'chart', 'explanation', 'counterpoint', 'close']); self.assertTrue(all(int(r['start_frame']) < int(r['end_frame']) <= 1800 for r in rows)); self.assertTrue(all(r['claim_ids'] for r in rows if r['kind'] == 'fact'))
        L = json.loads(self.b.file(self.second, 'ledger.json')); c = {x['id']: x for x in L['claims']}; self.assertEqual(c['growth']['exact_value'], '20'); self.assertEqual(c['rev_end']['source']['key'], 'restatement_2026'); self.assertTrue(all(x['source'] for x in c.values() if x['kind'] == 'sourced')); self.assertEqual(L['corrections'][0]['before']['value'], '100'); self.assertTrue(all(a['approved'] for a in L['approvals']))
    def test_no_external_or_paid_calls(self): self.assertEqual((self.second['cost']['external_calls'], self.second['cost']['paid_calls'], outside), (0, 0, []))
    def test_unchanged_render_draws_nothing(self): a = self.b.render(); self.assertEqual(a['cost']['distinct_frames_drawn'], 0); self.assertEqual({x['stage'] for x in a['stages'] if x['status'] == 'built'}, {'mux', 'quality check'})
    def test_damaged_cache_is_rebuilt(self):
        s = storyboards.snapshot(self.b.pid, self.b.created['storyboard']['id']); plan = R.Plan(s, 'final', storyboards.folder(self.b.pid, self.b.created['storyboard']['id'])); key = plan.scenes[3]['narration_key']; plan.path('narration', key, '.wav').write_bytes(b'broken'); self.assertIsNone(plan.cached('narration', key, '.wav')); self.assertEqual(self.b.render()['status'], 'done')

class Narration(unittest.TestCase):
    def attach(self, b, role, path, consent='true'): return client.post(f'{b.base}/scenes/{role}/narration', files={'file': (path.name, path.read_bytes(), 'audio/wav')}, data={'speaker': 'Tester', 'consent': consent})
    def test_own_voice_end_to_end_and_goes_stale(self):
        b = Board(fixture(allow_synthetic_voice=False)); lengths = {s['role']: s['seconds'] for s in b.get()['scenes']}
        for role, n in lengths.items(): self.assertEqual(self.attach(b, role, tone(f'{role}.wav', n - 2, .5)).status_code, 201)
        self.assertEqual(b.codes(), {'facts_not_approved', 'rights_not_approved'}); b.approve(); a = b.render(); self.assertEqual(a['status'], 'done', a['error']); self.assertTrue(a['quality']['within_one_frame'])
        L = json.loads(b.file(a, 'ledger.json')); self.assertEqual({n['voice'] for n in L['narration']}, {'recording'}); self.assertNotIn('SYNTHETIC', b.file(a, 'ledger.md').decode().upper())
        b.patch('/claims/rev_end', **CORRECTION); b.approve(); self.assertEqual(sorted(i['where'] for i in b.get()['issues'] if i['code'] == 'narration_out_of_date'), ['chart', 'close', 'hook'])
    def test_consent_length_and_format(self):
        b = Board(); self.assertEqual(self.attach(b, 'hook', tone('a.wav', 3), 'false').status_code, 400); self.assertEqual(self.attach(b, 'hook', tone('b.wav', 9)).status_code, 400); bad = TMP / 'c.wav'; bad.write_bytes(b'no'); self.assertEqual(self.attach(b, 'hook', bad).status_code, 400)

class Attempts(unittest.TestCase):
    def test_draft_needs_no_approval_and_says_so(self):
        b = Board(); a = b.render('draft'); self.assertEqual(a['status'], 'done', a['error']); self.assertIn('**Draft.**', b.file(a, 'ledger.md').decode()); info = TMP / 'd.mp4'; info.write_bytes(b.file(a, 'video.mp4')); self.assertIn('not approved', core.probe(info)['format']['tags']['comment'])
    def test_edit_while_queued_stops_the_final(self):
        import threading; b = Board(); b.approve(); gate = threading.Event(); core.EXEC.submit(gate.wait); r = client.post(b.base + '/renders', json={'mode': 'final'}); self.assertEqual(r.status_code, 202); b.patch('/claims/rev_end', value=96); gate.set(); a = b.wait(r.json()['id']); self.assertEqual(a['status'], 'blocked'); self.assertIsNone(a['outputs'])
    def test_overlong_script_fails_clearly(self):
        b = Board(); b.patch('/scenes/hook', sentences=[{'text': 'This line keeps going far beyond the time it has been given on screen, again and again. ' * 2, 'kind': 'opinion'}] * 3); a = b.render('draft'); self.assertEqual(a['status'], 'failed'); self.assertIn('Shorten the text', a['error'])
    def test_restart_marks_attempt_interrupted_and_v01_database_opens(self):
        db = TMP / 'old'; db.mkdir(exist_ok=True); c = sqlite3.connect(db / 'studio.sqlite3'); c.executescript("CREATE TABLE projects(id TEXT PRIMARY KEY,name TEXT NOT NULL,created REAL NOT NULL);INSERT INTO projects VALUES('p1','Old project',1);"); c.commit(); c.close()
        code = "import app,storyboards;print(app.projects()[0]['name']);storyboards.insert.__name__;c=app.connect();c.execute(\"INSERT INTO render_attempts(id,storyboard,mode,status,created) VALUES('r','s','final','running',1)\");c.commit();storyboards.init_db();print(app.one('SELECT status FROM render_attempts')['status'])"
        out = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env={**os.environ, 'FRAME_DATA': str(db)}, capture_output=True, text=True); self.assertEqual(out.stdout.split('\n')[:2], ['Old project', 'interrupted'], out.stderr)

if __name__ == '__main__': unittest.main()
