# Storyboard API

All routes are served on `127.0.0.1:8765` behind the existing Host and Origin guard. Bodies are JSON unless noted. `docs/storyboard.schema.json` is the generated schema for the create request, `demo/storyboard.json` is a complete example, and `/openapi.json` on the running app describes every route. `{b}` below means `/api/projects/{pid}/storyboards/{sid}`.

| Route | Purpose |
|---|---|
| `POST /api/projects/{pid}/storyboards` | Create six scenes from a topic, sources, facts, rights and asset IDs |
| `POST /api/projects/{pid}/storyboards/demo` | Load the fictional example |
| `GET /api/projects/{pid}/storyboards`, `GET {b}` | List, or read everything the editor shows, including `issues` and `final_allowed` |
| `PATCH {b}` | `title`, `fictional`, `allow_synthetic_voice` |
| `PATCH {b}/claims/{key}` | Correct one fact. Optional `new_source` adds evidence in the same step |
| `POST {b}/claims`, `POST {b}/sources` | Add a fact or a source |
| `PATCH {b}/scenes/{role}` | `heading`, `sentences`, `seconds`, `asset_id`, `clear_narration` |
| `POST {b}/scenes/{role}/narration` | Multipart: `file`, `speaker`, `consent=true` |
| `GET {b}/scenes/{role}/still.png` | Settled preview frame |
| `PUT {b}/rights/{key}` | Record rights for an asset |
| `PUT {b}/music` | `track` (`calm-tech`, `gentle-story`, `focus-minimal`) or `asset_id` of imported audio, and `level` (`quiet`, `medium`, `loud`; `medium` if left out). Send neither for no music |
| `GET /api/music/{track}` | Listen to a bundled track |
| `POST {b}/approvals` | `scope`, `approver`, `items: [{id, hash}]`, copied from `approvals` in `GET {b}` |
| `GET`, `PUT`, `DELETE {b}/captions` | Read, edit or reset the SRT |
| `POST {b}/renders` | `{"mode": "draft"}` or `{"mode": "final"}`. Returns 202, or 409 with every blocking issue |
| `GET {b}/renders/{id}` | Status, stages built or reused, measured quality, cost, output asset IDs |
| `POST /api/projects/{pid}/visuals` | Multipart PNG, JPEG or WebP |
| `POST`, `GET /api/projects/{pid}/channel-comparisons` | Compare a permitted metadata export |
| `POST /api/projects/{pid}/channel-comparisons/youtube` | Optional live metadata. Returns 403 unless enabled and confirmed |
| `GET /api/external-calls` | Count of logged external calls, paid calls and quota units |

## Facts

`unit` is `INR_crore`, `INR_lakh`, `INR`, `percent` or `count`. Exactly one fact has `use: comparison_from` and one `comparison_to`. Up to three `driver` facts and two `counterpoint` facts shape the script. The app adds the calculated claims `growth`, `change` and, for two counterpoint facts, `counter_change`.

## Tokens

Write figures as tokens so they follow corrections: `{rev_end}`, `{rev_end.period}`, `{rev_end.label}`, `{growth}`, `{growth.move}` ("grew 25%"), `{growth.signed}` ("+25%"), `{growth.interval}`, `{change.move}` ("₹20 crore more"), `{counter_change.verb}` ("fell"). A digit typed by hand blocks export unless a cited quote contains it.

## What blocks a final export

- A factual line with no claim, or a claim with no source, quote, date or matching number in the quote.
- A quote that is not in the stored excerpt, or a source with no publication date.
- Growth from a zero or negative base, periods of different length, or periods that overlap.
- Missing, incomplete, expired or changed rights, or an asset file that no longer matches its record.
- Any fact, script or rights item not approved in its current form. Approvals are tied to a content hash.
- A recording that says old words, no narration, or a synthetic voice that was not allowed.
- Scenes that do not add up to 60 seconds, or edited captions with a number the narration does not say.

The check runs when you ask and again when the queued job starts.

## Tables

`storyboards`, `sources`, `claims`, `scenes`, `rights`, `approvals`, `render_attempts`, `storyboard_music`, `storyboard_events`, `channel_comparisons` and `external_calls` are added next to the v0.1 tables, which are unchanged. Files live in `data/<project>/storyboards/<id>/cache` and `.../renders/<attempt>`. Each render gets a new folder; earlier exports are kept.

## Channel export

Items use the YouTube Data API v3 `videos.list` shape (`id`, `snippet`, `statistics`). Wrap them with `retrieved_at` and `permission: {basis, granted_by, note}`, where `basis` is `own_channel_export`, `written_permission`, `api_terms` or `synthetic_fixture`. See `demo/channel_export.json`. Other fields are dropped.
