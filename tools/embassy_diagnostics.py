from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import embassy_dash
from collections import Counter
import difflib

data = embassy_dash.data
norm_map = embassy_dash.norm_map
embassy_map = embassy_dash.embassy_map

# Build counter of incoming mentions
incoming = Counter()
for region, emb_list in data.items():
    for e in emb_list:
        incoming[e.strip().lower()] += 1

# Top 20 mentioned targets
print('Top 20 mentioned embassy targets:')
for name, cnt in incoming.most_common(20):
    canon = embassy_map.get(name)
    print(f"{cnt:6d}  {name}  -> resolved: {repr(canon)}")

# Find targets that don't resolve to a canonical region
unresolved = [n for n in incoming.keys() if embassy_map.get(n) is None or embassy_map.get(n) == n]
print(f"\nTotal distinct targets: {len(incoming)}; unresolved count (likely mismatch): {len(unresolved)}")
print('Sample unresolved names and suggestions:')
for n in list(unresolved)[:50]:
    # suggest close matches from norm_map
    suggestions = difflib.get_close_matches(n, norm_map.keys(), n=5, cutoff=0.75)
    print(f" - {n} -> suggestions: {suggestions}")
