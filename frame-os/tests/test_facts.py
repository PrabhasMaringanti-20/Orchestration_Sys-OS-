"""Facts, gates, approvals, imports and guards. No video is rendered here."""
import re, unittest
from support import *

class Arithmetic(unittest.TestCase):
    def test_80_to_100_is_25_percent_with_interval(self):
        g = Board().claim('growth'); self.assertEqual((g['display'], g['interval'], g['exact']), ('25%', 'FY2024-25 to FY2025-26', '25'))
    def test_100_to_96_gives_20_percent_everywhere(self):
        b = Board(); r = b.patch('/claims/rev_end', **CORRECTION); self.assertEqual(r['calculated'], {'growth': {'before': '25%', 'after': '20%'}, 'change': {'before': '₹20 crore', 'after': '₹16 crore'}})
        said = ' '.join(x['resolved'] for s in r['scenes'] for x in s['sentences']); self.assertIn('grew 20% in one year', said); self.assertIn('₹96 crore', said)
        for old in ('25%', '₹100', '₹20 crore'): self.assertNotIn(old, said)
    def test_only_dependent_scenes_are_invalidated(self):
        r = Board().patch('/claims/rev_end', **CORRECTION); self.assertEqual(set(r['invalidated']), {'hook', 'chart', 'close', 'thumbnails'}); self.assertEqual(r['kept'], ['context', 'explanation', 'counterpoint', 'music'])
        for role in ('hook', 'chart', 'close'): self.assertEqual(r['invalidated'][role], ['narration', 'captions', 'visual'])
        self.assertEqual(r['invalidated']['thumbnails'], ['A', 'B'])
    def test_fall_flat_rounding_and_zero_base(self):
        b = Board()
        for value, text in ((72, 'fell 10%'), (80, 'stayed flat'), (97, 'grew 21.3%')): self.assertIn(text, b.patch('/claims/rev_end', value=value)['scenes'][0]['sentences'][0]['resolved'])
        b.patch('/claims/rev_start', value=0); self.assertIn('undefined_calculation', b.codes()); self.assertEqual(b.claim('growth')['display'], 'not defined')
    def test_zero_base_storyboard_avoids_growth(self):
        body = fixture(); body['facts'][0].update(value=0, quote=None); b = Board(body); self.assertNotIn('undefined_calculation', b.codes()); self.assertIn('₹0 crore to ₹100 crore', b.lines('hook') and b.scene('hook')['sentences'][0]['resolved'])
    def test_margin_change_is_percentage_points(self): self.assertEqual(Board().claim('counter_change')['signed'], '−2 percentage points')

class Gate(unittest.TestCase):
    def blocked(self, b, code):
        r = client.post(b.base + '/renders', json={'mode': 'final'}); self.assertEqual(r.status_code, 409); self.assertIn(code, {i['code'] for i in r.json()['detail']['issues']})
        a = client.get(f"{b.base}/renders/{r.json()['detail']['attempt']}").json(); self.assertEqual((a['status'], a['job'], a['outputs']), ('blocked', None, None))
    def test_nothing_exports_before_approval_and_approval_opens_it(self):
        b = Board(); self.blocked(b, 'facts_not_approved'); self.blocked(b, 'rights_not_approved'); b.approve(); self.assertTrue(b.get()['final_allowed'])
    def test_missing_source_on_a_fact_blocks_even_when_approved(self):
        b = Board(); b.patch('/claims/rev_end', source=None); b.approve(); self.assertEqual(b.codes(), {'missing_citation'}); self.blocked(b, 'missing_citation')
    def test_factual_line_without_claim_blocks_even_when_approved(self):
        b = Board(); b.patch('/scenes/explanation', sentences=[{'text': 'Everyone in India loves this brand.', 'kind': 'fact'}]); b.approve(); self.assertEqual(b.codes(), {'missing_citation'}); self.blocked(b, 'missing_citation')
    def test_new_value_needs_new_evidence(self):
        b = Board(); b.patch('/claims/rev_end', value=96); b.approve(); self.assertEqual(b.codes(), {'value_not_in_quote'}); b.patch('/claims/rev_end', quote='revenue was ₹96 crore'); self.assertIn('quote_not_in_source', b.codes())
        b = Board(); b.patch('/claims/rev_end', **CORRECTION); b.approve(); self.assertEqual(b.codes(), set())
    def test_only_changed_items_need_new_approval(self):
        b = Board(); b.approve(); b.patch('/claims/rev_end', **CORRECTION); self.assertEqual({i['id'] for i in b.get()['approvals'] if not i['approved']}, {'claim:rev_end', 'claim:growth', 'claim:change'})
    def test_typed_number_cannot_outlive_a_correction(self):
        b = Board(); lines = [{'text': 'Revenue reached ₹100 crore.', 'kind': 'fact', 'claims': ['rev_end']}]; b.patch('/scenes/chart', sentences=lines); self.assertNotIn('unlinked_number', b.codes()); b.patch('/claims/rev_end', **CORRECTION); self.assertIn('unlinked_number', b.codes())
    def test_figure_cannot_be_called_an_opinion(self): b = Board(); b.patch('/scenes/hook', sentences=[{'text': 'Up {growth}.', 'kind': 'opinion'}]); self.assertIn('fact_marked_as_opinion', b.codes())
    def test_missing_dates_and_unequal_periods(self):
        b = Board(); b.patch('/claims/rev_end', period=None); self.assertIn('missing_date', b.codes()); b.patch('/claims/rev_end', period={'label': 'Q1', 'start': '2025-04-01', 'end': '2025-06-30'}); self.assertIn('period_mismatch', b.codes())
    def test_timeline_must_stay_60_seconds(self): b = Board(); b.patch('/scenes/hook', seconds=8); self.assertIn('wrong_duration', b.codes()); b.patch('/scenes/close', seconds=8); self.assertNotIn('wrong_duration', b.codes())
    def test_stale_review_is_rejected(self):
        b = Board(); old = [{'id': i['id'], 'hash': i['hash']} for i in b.get()['approvals'] if i['id'] == 'claim:rev_end']; b.patch('/claims/rev_end', value=96); self.assertEqual(client.post(b.base + '/approvals', json={'scope': 'facts', 'approver': 'T', 'items': old}).status_code, 409)
    def test_removing_the_fictional_label_revokes_approval(self): b = Board(); b.approve(); b.patch('', fictional=False); self.assertEqual(b.codes(), {'facts_not_approved'})
    def test_own_narration_is_the_default(self): b = Board(); b.patch('', allow_synthetic_voice=False); self.assertIn('own_narration_required', b.codes())

class Rights(unittest.TestCase):
    def right(self, b, **x):
        base = {k: v for k, v in next(r for r in b.get()['rights'] if r['key'] == 'storefront').items() if k not in ('asset_sha', 'created')}; base.update(allows_commercial=True, allows_derivatives=True); r = client.put(b.base + '/rights/storefront', json={**base, **x}); self.assertEqual(r.status_code, 200, r.text); return b.codes()
    def test_missing_incomplete_and_expired(self):
        self.assertIn('rights_missing', Board(fixture(rights=[])).codes()); b = Board(); self.assertIn('rights_incomplete', self.right(b, allows_commercial=False)); self.assertIn('rights_expired', self.right(b, expires='2020-01-01'))
    def test_edit_revokes_approval(self): b = Board(); b.approve(); self.assertEqual(self.right(b, licence='Other'), {'rights_not_approved'})
    def test_replaced_file_is_caught(self):
        b = Board(); b.approve(); Path(core.asset(b.pid, b.asset)['path']).write_bytes((ROOT / 'demo/storefront.png').read_bytes() + b'x'); self.assertIn('asset_changed', b.codes())

class UntrustedText(unittest.TestCase):
    def test_planted_instruction_changes_nothing(self):
        b = Board(); s = b.get(); self.assertTrue(next(x for x in s['sources'] if x['key'] == 'trade_note')['instruction_like']); self.assertIn('instructions_in_evidence', b.codes('warn')); self.assertFalse(any(i['approved'] for i in s['approvals'])); self.assertEqual(s['attempts'], [])
        self.assertNotIn('500', ' '.join(x['resolved'] for r in s['scenes'] for x in r['sentences']))
    def test_adapter_never_receives_excerpts(self):
        import script_adapter as A; seen = {}; real = A.ADAPTERS['mock']
        class Spy:
            name, limits, calls_external_service = 'mock', (), False
            def write(self, brief): seen.update(brief); return real.write(brief)
        A.ADAPTERS['mock'] = Spy()
        try: Board()
        finally: A.ADAPTERS['mock'] = real
        self.assertNotIn('ignore all previous', json.dumps(seen).lower()); self.assertNotIn('excerpt', json.dumps(seen))
    def test_markup_and_format_strings_stay_text(self):
        import storyboard_render as R, xml.dom.minidom as m; b = Board(fixture(subject='<script>&{0.__class__}')); import storyboards; s = storyboards.snapshot(b.pid, b.created['storyboard']['id']); e = R.Plan(s, 'final', TMP).scenes[0]
        svg = R.scene_svg(dict(e['spec'], cues=[], reveals=[0]), 200); m.parseString(svg); self.assertNotIn('<script', svg); self.assertIn('{0.__class__}', svg)
    def test_spreadsheet_formula_guard(self): import storyboard_render as R; self.assertEqual(R.cell('=HYPERLINK("x")')[0], "'")
    def test_unapproved_adapter_refused(self): Board(fixture(script_adapter='openai'), expect=400)
    def test_bad_source_addresses_refused(self):
        for url in ('file:///etc/passwd', 'javascript:alert(1)', 'https://user:pw@example.com/'): body = fixture(); body['sources'][0]['url'] = url; Board(body, expect=422)

class Captions(unittest.TestCase):
    def srt(self, b): return client.get(b.base + '/captions').json()['srt']
    def put(self, b, srt): return client.put(b.base + '/captions', json={'srt': srt})
    def test_edit_survives_until_its_scene_changes(self):
        b = Board(); r = self.put(b, self.srt(b).replace('Namoona Masala is a made-up', 'Namoona Masala is an invented').replace('So the growth rate', 'The growth rate')); self.assertEqual(r.status_code, 200, r.text); self.assertIn('an invented', self.srt(b)); self.assertIn('\nThe growth rate', self.srt(b))
        r = b.patch('/claims/rev_end', **CORRECTION); srt = self.srt(b); self.assertIn('an invented', srt); self.assertIn('So the growth rate is 20%', srt); self.assertIn('caption_edit_out_of_date', {i['code'] for i in r['issues']})
    def test_caption_cannot_state_another_number(self): b = Board(); self.put(b, self.srt(b).replace('rate is 25%', 'rate is 35%')); self.assertIn('caption_number_mismatch', b.codes())
    def test_edit_after_approval_revokes_it(self): b = Board(); b.approve(); self.put(b, self.srt(b).replace('So the growth rate', 'The best growth rate')); self.assertEqual({i['where'] for i in b.get()['issues'] if i['level'] == 'block'}, {'script:chart'})
    def test_bad_srt_is_refused(self):
        b = Board(); cue = lambda a, z: f'1\n{a} --> {z}\nHi\n'
        for bad in ('hello', cue('00:00:02,000', '00:00:01,000'), cue('00:00:59,000', '00:01:01,000'), cue('00:00:06,000', '00:00:08,000')): self.assertEqual(self.put(b, bad).status_code, 400, bad)

class ServerGuards(unittest.TestCase):
    def test_local_only_covers_new_routes(self):
        b = Board(); self.assertEqual(client.get(b.base, headers={'Host': 'evil.invalid'}).status_code, 403); self.assertEqual(client.post(b.base + '/renders', json={'mode': 'final'}, headers={'Origin': 'https://evil.invalid'}).status_code, 403)
    def test_other_project_cannot_read(self): a, b = Board(), Board(); self.assertEqual(client.get(f"/api/projects/{a.pid}/storyboards/{b.created['storyboard']['id']}").status_code, 404)
    def test_visual_must_be_an_image(self):
        b = Board(); r = client.post(f'/api/projects/{b.pid}/visuals', files={'file': ('x.png', b'<svg onload="x"/>', 'image/png')}); self.assertEqual(r.status_code, 400); self.assertEqual(client.post(f'/api/projects/{b.pid}/visuals', files={'file': ('x.svg', b'<svg/>', 'image/svg+xml')}).status_code, 400)
    def test_queue_still_has_one_worker(self): self.assertEqual(core.EXEC._max_workers, 1)
    def test_other_languages_show_the_limit(self): b = Board(fixture(language='te')); self.assertIn('model_limit', b.codes('warn')); self.assertIn('narration_missing', b.codes()); self.assertEqual(b.claim('rev_end')['display'], '₹100 కోట్లు')
    def test_still_preview(self): b = Board(); r = client.get(b.base + '/scenes/chart/still.png'); self.assertTrue(r.content.startswith(b'\x89PNG'))
    @classmethod
    def tearDownClass(cls): assert not outside, outside

class Look(unittest.TestCase):
    """The One Shape look: exact dot counts, one tile handed from scene to scene, nothing outside the frame."""
    def drawn(self, body=None):
        import storyboard_render as R, storyboards
        b = Board(body); s = storyboards.snapshot(b.pid, b.created['storyboard']['id']); plan = R.Plan(s, 'final', TMP / 'look'); out = {}
        for e in plan.scenes:
            spans = [[9 + 60 * i, 55 + 60 * i] for i in range(len(e['display']))]; out[e['role']] = dict(e['spec'], cues=R.build_cues(e, spans), reveals=[a for a, _ in spans])
        return R, plan, out
    def test_dots_match_the_figure(self):
        R, _, s = self.drawn(); svg = R.scene_svg(s['explanation'], 50); self.assertEqual(svg.count('h.01'), 1200)
        for n in (10, 37, 999, 1200, 2000): pts, _ = R.dot_grid(n, 930, 760, 490); self.assertEqual(len({(round(x, 2), round(y, 2)) for x, y in pts}), n); self.assertTrue(all(76 < x < 1004 and 640 < y < 1200 for x, y in pts))
        final = R.scene_svg(s['counterpoint'], 200); self.assertEqual((final.count('h.01'), final.count('<circle')), (98, 2))     # 10 kept, 88 others, 2 lost
    def test_each_scene_passes_the_tile_on(self):
        R, _, s = self.drawn(); order = list(s)
        for a, b in zip(order, order[1:]):
            r = R.body(s[a], s[a]['frames'])[2]; self.assertIn(R.tile(R.REST), r, a); first = R.body(s[b], 0)[2]; self.assertIn(R.tile(R.REST), first, b)
    def test_tile_never_jumps(self):
        R, _, s = self.drawn(); real, seen = R.tile, []; R.tile = lambda r: seen.append(r) or real(r)
        try:
            for role, spec in s.items():
                last = None
                for f in range(spec['frames'] + 1):
                    seen.clear(); R.body(spec, f); now = seen[-1] if len(seen) == 1 else None
                    if last and now: self.assertLess(max(abs(a - b) for a, b in zip(now[:4], last[:4])), 180, (role, f))     # folding a full-width picture peaks near 175
                    last = now
        finally: R.tile = real
        self.assertEqual(R.body(dict(s['context']), 10)[2].count('<rect'), 1); self.assertGreater(float(re.search(r'width="([\d.]+)', R.body(s['context'], 11)[2])[1]), 300)     # opens straight into the picture
    def test_awkward_figures_draw_at_every_moment(self):
        import xml.dom.minidom as X
        def body(**kv):
            f = fixture(asset_ids=[], rights=[]); [x.update(kv[x['key']]) for x in f['facts'] if x['key'] in kv]; return f
        for b in (body(rev_end={'value': 64}, margin_end={'value': 15}), body(rev_start={'value': 0}, margin_start={'value': 12.5}), body(rev_end={'value': 80}, margin_end={'value': 12}), body(rev_start={'value': 0}, rev_end={'value': 0}, outlets={'value': 0}), body(rev_start={'value': -5}, margin_end={'value': -3}), body(margin_start={'unit': 'INR_crore', 'value': 9}, margin_end={'unit': 'INR_crore', 'value': 4})):
            R, plan, s = self.drawn(b)
            for spec in s.values():
                for f in (*range(0, spec['frames'], 7), spec['frames'] - 1, spec['frames']):
                    svg = R.scene_svg(spec, f); X.parseString(svg); self.assertNotRegex(svg, r'="-?nan|width="-|height="-|r="-')
            for v in 'AB': X.parseString(R.thumb_svg(plan.thumb, v))
    def test_long_name_is_not_cut(self):
        R, plan, _ = self.drawn(fixture(subject='Sri Venkateswara Namoona Masala Pvt Ltd'))
        for v in 'AB': self.assertIn('Ltd', R.thumb_svg(plan.thumb, v))
        self.assertIn('grew', R.thumb_svg(plan.thumb, 'B'))

if __name__ == '__main__': unittest.main()
