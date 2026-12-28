"""Channel comparison from permitted metadata exports, plus an optional YouTube Data API reader.

Default path: the caller supplies a JSON export and says who permitted its use. The live reader is off
unless FRAME_YOUTUBE_ENABLED=1, a key is set, and the request itself confirms the call. It can reach three
metadata endpoints only. There is no code path to video, audio, thumbnail or caption files.
"""
from __future__ import annotations
import json, os, re, urllib.error, urllib.parse, urllib.request
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Annotated, Callable, Literal
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

HOST = 'https://www.googleapis.com/youtube/v3/'
ENDPOINTS = {'channels': 'contentDetails', 'playlistItems': 'contentDetails', 'videos': 'snippet,statistics'}   # 1 quota unit each
BANDS = ((0, 7), (8, 30), (31, 90), (91, 365), (366, None)); MIN_SAMPLE = 3; MAX_AGE_OF_DATA = 30
Short = lambda n, least=0: Annotated[str, StringConstraints(strip_whitespace=True, min_length=least, max_length=n)]

class NotApproved(RuntimeError): pass
class UpstreamError(RuntimeError): pass

class Permission(BaseModel):
    model_config = ConfigDict(extra='forbid')
    basis: Literal['own_channel_export', 'written_permission', 'api_terms', 'synthetic_fixture']; granted_by: Short(120, 1); note: Short(300) = ''
class Snippet(BaseModel): channelId: Short(64, 1); channelTitle: Short(120, 1); title: Short(200) = ''; publishedAt: datetime
class Statistics(BaseModel): viewCount: int | None = Field(None, ge=0)
class Video(BaseModel): id: Short(32, 1); snippet: Snippet; statistics: Statistics = Statistics()     # other fields are dropped, not stored
class ExportIn(BaseModel):
    """Same item shape as a YouTube Data API v3 videos.list response, wrapped with permission and a retrieval time."""
    model_config = ConfigDict(extra='forbid')
    permission: Permission; retrieved_at: datetime; items: list[Video] = Field(min_length=1, max_length=2000)
class LiveIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    channel_ids: list[Annotated[str, StringConstraints(pattern=r'^UC[A-Za-z0-9_-]{22}$')]] = Field(min_length=1, max_length=5); videos_per_channel: int = Field(50, ge=1, le=50); confirm_external_calls: bool = False


def utc(t): return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)
def band_label(b): return f'{b[0]} to {b[1]} days' if b[1] is not None else f'Over {b[0] - 1} days'

def compare(export: ExportIn, today: date | None = None) -> dict:
    """Median views per channel within bands of video age, so old uploads are not set against new ones."""
    taken = utc(export.retrieved_at); channels, skipped, seen = {}, {'no view count': 0, 'published after the export': 0, 'duplicate': 0}, set()
    for v in export.items:
        if v.id in seen: skipped['duplicate'] += 1; continue
        seen.add(v.id); age = (taken - utc(v.snippet.publishedAt)).days
        if age < 0: skipped['published after the export'] += 1; continue
        if v.statistics.viewCount is None: skipped['no view count'] += 1; continue
        band = next(i for i, (lo, hi) in enumerate(BANDS) if age >= lo and (hi is None or age <= hi))
        channels.setdefault(v.snippet.channelId, {'name': v.snippet.channelTitle, 'bands': {}})['bands'].setdefault(band, []).append(v.statistics.viewCount)
    rows = []
    for i, b in enumerate(BANDS):
        cells = [{'channel_id': k, 'channel': c['name'], 'videos': len(c['bands'].get(i, [])), 'median_views': median(c['bands'][i]) if len(c['bands'].get(i, [])) >= MIN_SAMPLE else None} for k, c in channels.items()]
        if any(c['videos'] for c in cells): rows.append({'age': band_label(b), 'channels': cells, 'comparable': sum(c['median_views'] is not None for c in cells) >= 2})
    age_of_data = ((today or datetime.now(timezone.utc).date()) - taken.date()).days
    notes = [f'A median needs at least {MIN_SAMPLE} videos in the age band.', 'Views are totals at export time. Shorts and long videos are not separated.']
    if age_of_data > MAX_AGE_OF_DATA: notes.append(f'This export is {age_of_data} days old. Refresh or delete stored YouTube API data after {MAX_AGE_OF_DATA} days.')
    return {'permission': export.permission.model_dump(), 'retrieved_at': taken.isoformat(), 'videos_used': sum(len(x) for c in channels.values() for x in c['bands'].values()), 'skipped': {k: n for k, n in skipped.items() if n}, 'rows': rows, 'notes': notes, 'stale': age_of_data > MAX_AGE_OF_DATA}


def enabled() -> bool: return os.getenv('FRAME_YOUTUBE_ENABLED') == '1' and bool(os.getenv('FRAME_YOUTUBE_API_KEY'))

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None      # never carry the key to another address

def _http(url: str, key: str) -> bytes:
    with urllib.request.build_opener(_NoRedirect).open(urllib.request.Request(url, headers={'X-Goog-Api-Key': key, 'Accept': 'application/json'}), timeout=15) as r: return r.read(5_000_000)

def fetch(body: LiveIn, log: Callable, transport: Callable[[str, str], bytes] = None) -> ExportIn:
    """Read public metadata for named channels. Every request is logged with its quota cost, including failures."""
    if not enabled(): raise NotApproved('Live YouTube metadata is off. Import a JSON export, or set FRAME_YOUTUBE_ENABLED=1 and FRAME_YOUTUBE_API_KEY before starting the app.')
    if not body.confirm_external_calls: raise NotApproved(f'This would make up to {3 * len(body.channel_ids)} calls to the YouTube Data API. Send confirm_external_calls: true to allow it.')
    send = transport or _http; key = os.environ['FRAME_YOUTUBE_API_KEY']
    def get(endpoint, **params):
        url = HOST + endpoint + '?' + urllib.parse.urlencode({'part': ENDPOINTS[endpoint], **params})
        try: data = json.loads(send(url, key))
        except urllib.error.HTTPError as e: log('youtube-data-api', endpoint, 1, e.code); raise UpstreamError(f'YouTube Data API answered {e.code} for {endpoint}')
        except (OSError, ValueError) as e: log('youtube-data-api', endpoint, 1, type(e).__name__); raise UpstreamError(f'YouTube Data API could not be read ({type(e).__name__})')
        log('youtube-data-api', endpoint, 1, 200); return data
    items = []
    for channel in body.channel_ids:
        found = get('channels', id=channel).get('items') or []
        if not found: continue
        listed = get('playlistItems', playlistId=found[0]['contentDetails']['relatedPlaylists']['uploads'], maxResults=body.videos_per_channel).get('items') or []
        ids = [i['contentDetails']['videoId'] for i in listed if re.fullmatch(r'[A-Za-z0-9_-]{11}', i['contentDetails']['videoId'])]
        if ids: items += get('videos', id=','.join(ids)).get('items') or []
    if not items: raise UpstreamError('No public videos were found for these channels')
    return ExportIn(permission=Permission(basis='api_terms', granted_by='YouTube Data API v3 (public metadata)'), retrieved_at=datetime.now(timezone.utc), items=items)
