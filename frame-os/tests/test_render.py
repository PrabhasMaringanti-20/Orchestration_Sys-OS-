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
    def test_music_is_in_the_video_and_the_ledger(self):
        L = json.loads(self.b.file(self.second, 'ledger.json')); self.assertEqual(L['music']['name'], 'Music, Calm tech.mp3'); self.assertIn('music', {r['key'] for r in L['rights']}); self.assertIn(('all', 'music', 'cache'), {(x['scene'], x['stage'], x['status']) for x in self.second['stages']}); self.assertLess(self.second['quality']['peak_db'], 0)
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

def level(path, start, seconds): return R.loudness('-ss', start, '-t', seconds, '-i', path)[0]

class Music(unittest.TestCase):
    def put(self, b, expect=200, **body): r = client.put(b.base + '/music', json=body); self.assertEqual(r.status_code, expect, r.text); return r.json()
    def test_changing_music_keeps_every_scene_and_needs_approval(self):
        b = Board(); b.approve(); r = self.put(b, track='focus-minimal'); self.assertEqual(list(r['invalidated']), ['music']); self.assertEqual({i['code'] for i in r['issues'] if i['level'] == 'block'}, {'rights_not_approved'})
        b.approve(); self.assertEqual(list(self.put(b, track='focus-minimal', level='loud')['invalidated']), ['music']); self.assertTrue(b.get()['final_allowed']); r = self.put(b); self.assertIsNone(r['music']); self.assertNotIn('music', b.patch('/claims/rev_end', **CORRECTION)['kept']); b.approve(); r = b.get(); self.assertTrue(r['final_allowed']); self.assertEqual([x['key'] for x in r['rights']], ['storefront'])
    def test_bundled_track_is_copied_once(self): b = Board(); self.put(b, track='gentle-story'); self.put(b, track='calm-tech'); self.put(b, track='gentle-story'); names = [a['name'] for a in client.get('/api/projects/' + b.pid).json()['assets']]; self.assertEqual(names.count('Music, Gentle story.mp3'), 1)
    def test_own_music_needs_rights(self):
        b = Board(); f = tone('own.wav', 5); aid = client.post(f'/api/projects/{b.pid}/upload', files={'file': ('own.wav', f.read_bytes(), 'audio/wav')}).json()['id']; self.put(b, asset_id=aid); self.assertIn('rights_missing', b.codes())
        self.put(b, 400, asset_id=b.asset); self.put(b, 404, asset_id='nope'); self.put(b, 422, asset_id=aid, track='calm-tech'); self.put(b, 422, track='../app')
    def test_short_track_fills_the_video_and_ducks_under_the_voice(self):
        out = TMP / 'mix'; out.mkdir(); b = Board(); f = tone('hum.wav', 5); aid = client.post(f'/api/projects/{b.pid}/upload', files={'file': ('hum.wav', f.read_bytes(), 'audio/wav')}).json()['id']; self.put(b, asset_id=aid)
        s = storyboards.snapshot(b.pid, b.created['storyboard']['id']); plan = R.Plan(s, 'draft', out); bed, _ = R.build_music(plan, out); self.assertEqual(int(R.ffprobe(bed)['streams'][0]['duration_ts']), 1800 * R.SPF)
        for at in (3, 30, 54): self.assertAlmostEqual(level(bed, at, 3), R.MUSIC_LUFS['medium'], delta=1)
        self.assertLess(level(bed, 59.4, .5), R.MUSIC_LUFS['medium'] - 8)     # faded out
        ducked = out / 'ducked.wav'; R.ff('-i', bed, '-f', 'lavfi', '-i', "sine=frequency=500:duration=60,volume='if(between(t,20,30),4,0)':eval=frame,aformat=channel_layouts=stereo", '-filter_complex', f'[0:a][1:a]{R.DUCK}', ducked)
        quiet, speech = level(ducked, 10, 5), level(ducked, 23, 5); self.assertAlmostEqual(quiet, R.MUSIC_LUFS['medium'], delta=1); self.assertLess(speech, quiet - 5)
    def test_music_cannot_hide_silent_narration(self):
        b = Board(); hush = TMP / 'hush.wav'; R.ff('-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo', '-t', 2, hush)
        for s in b.get()['scenes']: r = client.post(f"{b.base}/scenes/{s['role']}/narration", files={'file': ('hush.wav', hush.read_bytes(), 'audio/wav')}, data={'speaker': 'Tester', 'consent': 'true'}); self.assertEqual(r.status_code, 201, r.text)
        a = b.render('draft'); self.assertEqual(a['status'], 'failed'); self.assertIn('narration is silent', a['error'])
    def test_no_music_still_exports(self):
        b = Board(fixture(music=None)); a = b.render('draft'); self.assertEqual(a['status'], 'done', a['error']); self.assertNotIn('music', {x['stage'] for x in a['stages']}); self.assertNotIn('Music:', b.file(a, 'ledger.md').decode())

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
