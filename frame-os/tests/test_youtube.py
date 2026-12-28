"""Channel comparison and the optional live adapter, against a fake transport only."""
import unittest, urllib.error
from datetime import date
from support import *
import youtube_metadata as Y
EXPORT = json.loads((ROOT / 'demo/channel_export.json').read_text('utf-8')); CH = 'UC' + 'a' * 22

class Compare(unittest.TestCase):
    def test_medians_by_age_band(self):
        r = Y.compare(Y.ExportIn(**EXPORT), date(2026, 12, 28)); rows = {x['age']: x for x in r['rows']}; self.assertEqual([c['median_views'] for c in rows['8 to 30 days']['channels']], [10000, 15200]); self.assertEqual([c['median_views'] for c in rows['31 to 90 days']['channels']], [26000, 18000])
        self.assertIsNone(rows['0 to 7 days']['channels'][1]['median_views']); self.assertFalse(rows['0 to 7 days']['comparable']); self.assertEqual(r['skipped'], {'no view count': 1}); self.assertFalse(r['stale'])
    def test_old_export_is_flagged(self): self.assertTrue(Y.compare(Y.ExportIn(**EXPORT), date(2027, 3, 1))['stale'])
    def test_permission_is_required(self):
        b = Board(); url = f'/api/projects/{b.pid}/channel-comparisons'; self.assertEqual(client.post(url, json=EXPORT).status_code, 201); self.assertEqual(client.post(url, json={k: v for k, v in EXPORT.items() if k != 'permission'}).status_code, 422); self.assertEqual(len(client.get(url).json()), 1)

class Live(unittest.TestCase):
    def tearDown(self): os.environ.pop('FRAME_YOUTUBE_ENABLED', None); os.environ.pop('FRAME_YOUTUBE_API_KEY', None)
    def on(self): os.environ.update(FRAME_YOUTUBE_ENABLED='1', FRAME_YOUTUBE_API_KEY='test-key-not-real')
    def test_off_by_default_and_needs_confirmation(self):
        b = Board(); url = f'/api/projects/{b.pid}/channel-comparisons/youtube'; body = {'channel_ids': [CH], 'confirm_external_calls': True}; self.assertEqual(client.post(url, json=body).status_code, 403); self.on(); self.assertEqual(client.post(url, json={'channel_ids': [CH]}).status_code, 403); self.assertEqual(client.get('/api/external-calls').json()['total'], 0)
    def test_metadata_endpoints_only_and_every_call_logged(self):
        self.on(); urls, log = [], []
        def fake(url, key):
            urls.append(url); name = url.split('/v3/')[1].split('?')[0]
            return json.dumps({'items': {'channels': [{'contentDetails': {'relatedPlaylists': {'uploads': 'UU1'}}}], 'playlistItems': [{'contentDetails': {'videoId': 'abcdefghijk'}}], 'videos': [{'id': 'abcdefghijk', 'snippet': {'channelId': CH, 'channelTitle': 'C', 'title': 'T', 'publishedAt': '2026-12-01T00:00:00Z', 'thumbnails': {'default': {'url': 'https://i.example/x.jpg'}}}, 'statistics': {'viewCount': '5'}}]}[name]}).encode()
        e = Y.fetch(Y.LiveIn(channel_ids=[CH], confirm_external_calls=True), lambda *a: log.append(a), fake); self.assertEqual([u.split('?')[0] for u in urls], [Y.HOST + x for x in ('channels', 'playlistItems', 'videos')]); self.assertEqual([x[2:] for x in log], [(1, 200)] * 3)
        self.assertNotIn('test-key-not-real', ' '.join(urls)); self.assertNotIn('thumbnails', e.model_dump_json())
    def test_failures_are_logged_too(self):
        self.on(); log = []
        def broken(url, key): raise urllib.error.HTTPError(url, 403, 'quota', {}, None)
        with self.assertRaises(Y.UpstreamError): Y.fetch(Y.LiveIn(channel_ids=[CH], confirm_external_calls=True), lambda *a: log.append(a), broken)
        self.assertEqual(log[0][3], 403); self.assertEqual(outside, [])

if __name__ == '__main__': unittest.main()
