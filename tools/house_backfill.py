import sys
from pathlib import Path
sys.path.insert(0, str(Path.home() / "Documents/insider-agent"))
from core.house_fetcher import fetch_year_ptrs

print("=== Starting full House PTR backfill ===")
for year in [2026, 2025]:
    added, skipped, errors = fetch_year_ptrs(year, max_filings=None, verbose=True)
    print(f"Year {year} done: added={added} skipped={skipped} errors={errors}")
print("=== ALL DONE ===")
