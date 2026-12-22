"""Fetch installed-library manifests; verify every binary before writing any."""

import hashlib, json, urllib.request
from pathlib import Path

root = Path(__file__).resolve().parents[1]
verified = []
for meta in json.loads((root / "assets/library.json").read_text()):
    target = root / "assets" / meta["rom_file"]
    if target.parent != root / "assets":
        raise SystemExit("Invalid asset path")
    if (
        target.exists()
        and hashlib.sha256(target.read_bytes()).hexdigest() == meta["sha256"]
    ):
        print("Already verified " + meta["title"])
        continue
    with urllib.request.urlopen(meta["source_url"], timeout=30) as response:
        data = response.read(meta["bytes"] + 1)
    if len(data) != meta["bytes"] or hashlib.sha256(data).hexdigest() != meta["sha256"]:
        raise SystemExit("Game checksum mismatch; nothing written.")
    verified.append((target, data, meta["title"]))
for target, data, title in verified:
    temporary = target.with_suffix(".download")
    temporary.write_bytes(data)
    temporary.replace(target)
    print("Verified " + title)
