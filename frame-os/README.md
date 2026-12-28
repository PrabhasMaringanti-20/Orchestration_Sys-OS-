# FRAME OS — Private Studio v0.2
A local-first, single-user media production toolkit. This is a real first milestone, not a finished AI filmmaker or a cloud-hosted service.

## Storyboards (new in v0.2)
Build a 60-second 9:16 business explainer from sourced figures. Correct one fact and only the scenes that use it are rebuilt. Start with [RELEASE.md](RELEASE.md) for the demo, test results, limits and rollback, and [docs/STORYBOARD_API.md](docs/STORYBOARD_API.md) for the API.

## Start on Windows
1. Extract this ZIP into a folder you control (not a shared or synchronized folder if privacy is important).
2. Install official Python 3.11 and FFmpeg (including ffprobe). Add FFmpeg's bin folder to PATH. Verify `python --version`, `ffmpeg -version`, and `ffprobe -version` in a terminal.
3. Double-click `start.bat` (or run it in Command Prompt). The initial setup installs Python packages from PyPI; internet is needed for installation.
4. Open http://127.0.0.1:8765/ in your browser. Leave the terminal open while jobs run.
5. Create a project, import your own audio or video, select it as source, configure processing, then Run pipeline. Preview or save the generated assets.

Linux/macOS: install Python and FFmpeg using trusted package managers, then run `./start.sh`. If you want to use an existing virtual environment, run `pip install -r requirements.txt` then `python run.py`. Python 3.11 is recommended for optional ML dependencies.

## Working features
- Project creation, SQLite persistence and isolated per-project media files.
- Local import and preview of supported audio/video files.
- Audio extraction, high-pass filter and FFT noise suppression using FFmpeg.
- Optional silence removal (audio export only; video timing would otherwise become misaligned).
- Source audio gain controls via the optional four-stem model; individual near-mute from -60 dB.
- Add a licensed background track or licensed effect, independent dB gains, effect start time, and loudness normalization.
- SRT subtitles and optional burned-in captions, when the local Whisper model is installed.
- Export WAV plus synchronized MP4 (copies the source video stream if possible; burn-in encodes H.264). Use a compatible source such as H.264 MP4.
- Single background queue, stage status, error reporting and retained intermediate outputs.
- Private loopback interface; no public URL, login service, paid API, automatic publishing or telemetry in app code.

## Optional local subtitle and separation models
These features are implemented as adapters, but not exercised in the supplied environment because the large model packages/weights were absent. They fail closed when not installed.

Install optional dependencies inside the virtual environment:
```powershell
.venv\Scripts\python.exe -m pip install -r requirements-ai.txt
```
On Linux/macOS substitute `.venv/bin/python`. Demucs requires a compatible PyTorch/torchaudio setup; Python 3.11 is recommended. Its upstream project is archived, so compatibility with new Torch releases may require pinning matched versions or selecting a maintained alternative later.

### Whisper
Acquire a compatible faster-whisper CTranslate2 model (e.g. small or medium) from a trusted distribution, with all model files, during a deliberate online setup. Place it in a private folder. Set the absolute path before launching:
```powershell
$env:FRAME_WHISPER_MODEL = "C:\models\faster-whisper-small"
.venv\Scripts\python.exe run.py
```
Linux/macOS: `export FRAME_WHISPER_MODEL=/absolute/path/to/model`. Default CPU/int8. For an appropriately configured CUDA environment, set FRAME_WHISPER_DEVICE=cuda and FRAME_WHISPER_COMPUTE=float16. A larger model may improve Telugu accuracy at greater compute cost. Review subtitles and pronunciation before publication. There is no translation. Storyboard captions are editable; Whisper subtitles are not.

### Demucs
Acquire the official htdemucs-compatible local model repository including the required model definitions/weights. Set FRAME_DEMUCS_REPO to the absolute directory containing these files. The app calls Demucs with --repo, so a processing job does not need to contact a model server. CPU is default; optionally set FRAME_DEMUCS_DEVICE=cuda with a compatible Torch install. Demucs outputs vocals, drums, bass, other; music removal is approximate and depends on the source. A low gain is not mathematically exact silence. In a dialogue-over-music clip, separation can leave artifacts or affect spoken voice. Listen before exporting.

Use only files you own or have permission to edit. The application does not fetch commercial songs, download YouTube audio, generate cover melodies, or obtain asset licenses for you.

## Private operation
- The shipped server binds 127.0.0.1 only and rejects non-local Host/cross-origin requests. Do not change the bind address or use a tunnel until authentication, TLS, access policies and threat-model review have been implemented.
- Input, output, SQLite database and model weights remain on the computer. The app has no cloud connector and does not call paid APIs. Installation/model acquisition needs deliberate external downloads. Local processing is not a guarantee against all OS/network threats. Only import trusted media; consider firewall egress restrictions and sandboxing FFmpeg for hardened deployment.
- Source material is never overwritten. Data are stored under data/ (or FRAME_DATA). Back it up locally; do not publish or commit it. Keep API credentials out of source control when later connectors are implemented. The app is single-user and does not provide encryption at rest.
- A stopped server interrupts active jobs; restarting marks those jobs interrupted. Re-run them manually. No automatic resumption or cancellation yet.
- Maximum import size defaults to 1024 MB; set FRAME_MAX_UPLOAD_MB to change. Delete project data manually only when the server has stopped; no delete UI yet.
- No face or voice data is collected at this stage; a later avatar module must be opt-in. Your actual machine, not the browser display, runs the service.

## Verification
Run `python tests/run_all.py` for everything (install httpx if needed). `tests/smoke.py` covers the v0.1 pipeline: it creates synthetic non-musical test files in a temporary directory, tests local-origin guards, imports files, runs a real FFmpeg processing job and validates output duration and audio/video tracks. It checks missing-model errors. It does not verify AI inference, visual browser layout on all screen sizes, security hardening or Windows setup, which need follow-up testing.

## Next development milestones
1. Audio/ASR: validate CPU/GPU local inference on real Telugu sample; waveform/timeline, region edits, stem preview, silence time-map, subtitle editor and caption styling. Separate source stems once, then reuse them during non-destructive remix. Include background ducking, noise profiles and speech-aware denoise.
2. Effects studio: multiple timed sound effects, drum rolls from authorized assets, fades, track automation, audio meters and keyframes; original/authorized sound library.
3. Video studio: cinematic grading, crop/zoom, B-roll tracks, transitions, motion graphics, VFX layer stack, picture-in-picture, Shorts reframing, multi-track preview and renderer.
4. Content orchestration: local or explicitly approved provider adapters for topic discovery, research, fact-check, script and storyboard, scene asset planning, render, QC. Structured scene manifests; source/asset licenses; checkpoints and retries. Use LangGraph or equivalent state-machine orchestrator as needed.
5. Identity: opt-in digital twin and voice integration; explicit consent, local recording management, budget preview, provider data retention. Automatic speech sync and quality gates. Store only encrypted credentials.
6. Private deployment: authenticated access, TLS, job cancellation, encrypted secrets, durable worker queue, backup and recovery, audit logs. Only after approval configure YouTube private upload and publish-review gates. No public site or YouTube account is connected in this milestone.

## Cost
Base toolkit has no paid subscriptions or API fees. Existing computer and electricity are required. Model files are free to acquire subject to provider/license terms, with hardware-dependent speed and disk/RAM usage. Optional paid integrations and cloud hosting are future decisions; they will never be enabled by default. No purchase was made.

## Known limitations
No full video editor, generative VFX, cinematic avatar, model-written scripts, cloud orchestration, or publishing yet. No automatic music ducking/precise stem mixer yet; one background and one effect per job. No public sharing. This build intentionally prioritizes a functioning private media engine.
