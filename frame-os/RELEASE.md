# v0.2: business explainer storyboards

A 60-second 9:16 explainer where every figure traces to a source, and correcting one fact rebuilds only the scenes that use it.

## The look: One Shape

One turmeric tile runs through the whole video on plain paper. It becomes the growth, the picture frame, the extra sales, one dot per shop and the margin, then the closing line. Each scene ends and starts with the tile in the same place, so a correction still rebuilds only the scenes that use it.

- Whole counts from 10 to 2,000 are drawn as exactly that many dots. Larger counts are shown as figures.
- Whole percentages from 0 to 100 are drawn on a grid of 100 dots. Others use bars.
- An outline means an amount that was lost.
- Your own pictures keep their colours. Calm, plain ones suit this look best.

Old exports are kept, but the first export after this update redraws every scene. To get the earlier colourful look back, use `git checkout bcc4c89 -- frame-os/storyboard_render.py frame-os/demo frame-os/tests frame-os/examples` from the repository root.

## Background music

Each storyboard can have one track. Choose it in the Music panel, or with `music` in the JSON.

- Three calm AI-generated instrumentals are bundled in `music/`. Their author waived all rights, but does not promise that a platform's copyright system will never flag them. See `music/LICENSE.md`.
- Your own audio works too: import it, choose it, then add its rights. Short tracks repeat, with an audible join.
- Music needs rights approval before a final export, like a picture does.
- Three levels: Quiet, Medium (the default) and Loud. Storyboards keep the level they were saved with.
- It gets quieter while the voice speaks and fades out over the last 2.5 seconds.
- Changing the music does not redraw any scene. Correcting a fact does not touch the music.

## Set up

Needs Python 3.11 or later and FFmpeg 5 or later.

```bash
python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt
```

Run the whole fictional example and leave a seeded workspace:

```bash
.venv/bin/python demo/run_demo.py --data demo-data --out demo-output
```

Open that workspace at http://127.0.0.1:8765/#storyboards:

```bash
FRAME_DATA=demo-data .venv/bin/python run.py
```

Run the tests (they also need `httpx`):

```bash
.venv/bin/python -m pip install httpx && .venv/bin/python tests/run_all.py
```

## Results

Measured on a 4-core Linux container with FFmpeg 6.1. `examples/` holds these exact outputs.

| Check | 80 to 100 | Corrected to 96 |
|---|---|---|
| Growth shown | 25%, FY2024-25 to FY2025-26 | 20%, FY2024-25 to FY2025-26 |
| Frames after muxing | 1,800 of 1,800 | 1,800 of 1,800 |
| Duration | 60.000 s | 60.000 s |
| Render time | 93 s | 42 s |
| Stages built / reused | 23 / 0 | 13 / 10 |
| External calls, paid calls | 0, 0 | 0, 0 |

## Verified

- Tests: 70 new tests plus the original v0.1 smoke test pass on Python 3.11, 3.13 and 3.14. Removing either citation check or breaking the growth formula makes tests fail.
- The complete demo passes inside a network namespace where outside addresses are unreachable.
- The editor was driven in Chromium: load, approve, change music, correct, render, edit captions, compare channels. No console errors, no outside requests, no sideways scroll at 390 px.
- Own recordings work end to end, using synthetic tones as stand-ins for a voice.
- v0.1 opens a v0.2 data folder, and v0.2 opens a v0.1 database.

## Untested

- Real human recordings, and how the scratch voice sounds. Levels and duration were measured; nobody has listened. The same goes for the music mix.
- Live YouTube Data API calls. Only a fake transport was used.
- Windows and macOS. Most Windows FFmpeg builds have no Flite voice, so scenes stay silent there until you record them.
- Hindi, Telugu and Tamil scripts in a full render. Letter shaping was checked by eye on one frame.
- Playback inside YouTube, Instagram or other apps.

## Deferred

- A model-written script. The adapter seam is in `script_adapter.py`; nothing is connected.
- Video clips as scene visuals and one continuous recording split across scenes.
- Other lengths and frame rates. This release makes 60 s at 30 fps.
- Authenticated approvers. Names are typed in.

## Limits to know

- The app checks that a quote is in the excerpt you pasted. It never opens the link, so you confirm the excerpt matches the page.
- It cannot tell that a claim without digits, marked as an opinion, is really a fact. The approval list shows every such line.
- Caption timing on your own recordings is estimated from text length. Check it before posting.
- YouTube's API terms restrict storing API data and publishing derived metrics. Read them before turning on live calls.

## Cost drivers

Money: none by default. Time and CPU go to drawing distinct frames (nearly all 1,800, because the picture keeps moving slowly) and H.264 encoding. Each export adds about 10 MB, plus a similar amount of cache. The optional YouTube reader costs 3 free quota units per channel.

## Optional YouTube metadata

Off by default. Set `FRAME_YOUTUBE_ENABLED=1` and `FRAME_YOUTUBE_API_KEY` before starting the app, and send `confirm_external_calls: true` with each request. It reads three metadata endpoints and has no code for media, thumbnails or caption files.

## Roll back

Stop the app and copy your data folder first. Run this from the repository root. The untouched v0.1 is commit `2971d2c` on this branch:

```bash
git checkout 2971d2c -- frame-os/app.py frame-os/static frame-os/requirements.txt
```

v0.1 ignores the added tables and files, and your projects and media stay usable. To return, check the same paths out from the branch tip. Deleting `data/<project>/storyboards/*/cache` is always safe; it is rebuilt.
