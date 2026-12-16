import hashlib
import json
from pathlib import Path

root = Path(__file__).resolve().parent.parent
manifest = json.loads((root / "docs/vendor-assets.json").read_text(encoding="utf-8"))
for name, asset in manifest["files"].items():
    if hashlib.sha256((root / name).read_bytes()).hexdigest() != asset["sha256"]:
        raise SystemExit(f"Vendor hash mismatch: {name}")
print("Local vendor assets: PASS")
