# FRAME OS engineering specification

## Product principles
Local-first, private by default, source-preserving; no external calls unless explicitly enabled and individually configured. Automation is a state machine with deterministic processing nodes, not unrestricted agent execution. Cost estimates before paid jobs. Human approval before publishing.

## Pipeline contract
A project contains source assets, outputs, optional model configuration, and jobs. The current JSON config specifies audio input, denoise, silence edit, stems/gains, music/effect and effect offset, subtitles language, burn-in, export. Every job has a status and stage. Next version should add immutable timeline manifests, per-stage job tables, idempotency keys, asset hashes, version history, retry/cancel, cost estimates, and approval records.

## Roadmap acceptance criteria
- M1: private import / process / export, persisted jobs, tests (current release).
- M2: locally test real Telugu SRT and local Demucs four-stem isolation; allow waveform preview, editable captions, per-stem remix without regeneration, silence map.
- M3: multi-track timeline, preset-driven audio FX/VFX, video render; compare output against supplied sample and resolve synchronization issues.
- M4: create original script and scenes from topic, verify claims with linked sources; choose licensed assets and automatically render three-minute pilot.
- M5: use authorized digital twin, voice and paid API adapter with hard application budget caps and no external transfer without explicit settings.
- M6: production queue, secure remote deployment if desired, automated private upload, human publication gate, analytics feedback.
