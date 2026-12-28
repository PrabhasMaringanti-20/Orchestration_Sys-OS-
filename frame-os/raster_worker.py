"""Rasterise SVG files listed on stdin. Runs as a short-lived child of the single render job."""
import json, sys
from pathlib import Path
import resvg_py

job = json.load(sys.stdin)
for source, target in job['tasks']:
    png = resvg_py.svg_to_bytes(svg_string=Path(source).read_text(encoding='utf-8'), width=job['width'], skip_system_fonts=True,
                                font_files=job['fonts'], resources_dir=job['resources'])
    Path(target).write_bytes(bytes(png))
