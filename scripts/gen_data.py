"""Regenerate every domain's synthetic dataset + golden set + MANIFEST.json (deterministic)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from engine.domain import list_domains, load_domain  # noqa: E402
from engine.synth import write_dataset  # noqa: E402

for name in list_domains("domains"):
    m = write_dataset(load_domain(name, "domains"))
    print(f"{name:12s} records={m['records']:3d} golden={m['golden_cases']:3d}")
