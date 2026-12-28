# Minimal films

Three 9:16 films (1080 x 1920) made from the fictional demo facts in `../demo/storyboard.json`.
Neutral paper and ink, one muted turmeric accent, one idea on screen at a time.

| Folder | Film | Idea | Music |
|---|---|---|---|
| `line/` | One Shape | The extra ₹20 crore becomes a tile, then 1,200 dots, then ₹100 of sales | Calm Tech |
| `city/` | Paper Street | White paper shops and tins, filmed in one move | Gentle Story |
| `jars/` | Spice Jars | Two glass jars filled in proportion to sales | Focus Minimal |

Finished videos are in `finished/`. Each folder is an editable huashu-motion project: `index.html` is the source. Run `om sound <folder>`, then `om render <folder>`.
Colours, the two sales figures and the year names are variables at the top of each `index.html`.

## Limits

- These films were made outside the app, so its citation checks, approvals and export gate did not run on them. The app's own export now draws the One Shape look itself (`../storyboard_render.py`), with those checks.
- The shop count and margin figures are written in the page text, so a correction must be made there too.
- `city/` draws one tin per ₹10 crore, so sales figures must be multiples of 10.
- The lettering has Latin letters and the rupee sign only.

## Rights

- Lettering: Anek Latin, SIL Open Font License (`../fonts/OFL.txt`).
- Music: AI-generated tracks from the huashu-motion library, dedicated to free use including commercial use, with no
  warranty against platform claims. Do not register them with Content ID. See `MUSIC_LICENSE.md`.
- huashu-motion runtime: `HUASHU_MOTION_LICENSE.txt`. GSAP and Three.js licences are in each `vendor/` folder.
- All drawings and 3D models were made in code for these films.
