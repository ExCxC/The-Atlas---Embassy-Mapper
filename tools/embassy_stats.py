from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import embassy_dash

data = embassy_dash.data
norm_map = embassy_dash.norm_map
embassy_map = embassy_dash.embassy_map

print(f"total regions (data keys): {len(data)}")
print(f"unique embassy targets (embassy_map keys): {len(embassy_map)}")

# normalized set of embassy target names
embassy_targets_norm = {k.strip().lower() for k in embassy_map.keys()}

# regions never mentioned as embassy targets
never_mentioned = [r for r in data.keys() if r.strip().lower() not in embassy_targets_norm]

print(f"regions never mentioned as embassy targets: {len(never_mentioned)}")
print("example regions never mentioned (first 20):")
for r in never_mentioned[:20]:
    print(' -', r)

# regions mentioned as embassies but not exact match to a data key
mentioned_but_not_in_data = [k for k in embassy_targets_norm if k not in (rn.lower() for rn in data.keys())]
print(f"embassy target names that don't exactly match any data key: {len(mentioned_but_not_in_data)}")
print("example mismatches (first 20):")
for k in list(mentioned_but_not_in_data)[:20]:
    print(' -', k)


