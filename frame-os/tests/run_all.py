"""Run every test group at once, each in its own process and data folder."""
import subprocess, sys, time
from pathlib import Path
here = Path(__file__).resolve().parent; start = time.time()
groups = [['smoke.py'], ['test_facts.py'], ['test_youtube.py'], ['test_render.py', 'Render'], ['test_render.py', 'Narration', 'Attempts'], ['test_render.py', 'Music']]
running = [(g, subprocess.Popen([sys.executable, '-W', 'ignore', here / g[0], *g[1:]], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8')) for g in groups]; failed = 0
for g, p in running:
    out, _ = p.communicate(timeout=600); failed += bool(p.returncode); lines = out.strip().splitlines(); print(('PASS ' if not p.returncode else 'FAIL ') + ' '.join(g) + ': ' + ' '.join(l for l in lines if l.startswith(('Ran', 'OK', 'FAILED', 'PASS'))))
    if p.returncode: print(out)
print(f'{len(groups) - failed} of {len(groups)} groups passed in {time.time() - start:.0f} s'); sys.exit(bool(failed))
