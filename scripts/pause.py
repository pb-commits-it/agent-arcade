"""Pause one resident, or every installed resident with --all."""

from pathlib import Path
import urllib.request, json, argparse

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument("--resident", choices=["moss", "june", "kit"], default="moss")
parser.add_argument("--all", action="store_true")
args = parser.parse_args()
for resident in ["moss", "june", "kit"] if args.all else [args.resident]:
    state = (
        root / ".state" if resident == "moss" else root / ".state/players" / resident
    )
    token = (state / "control-token").read_text().strip()
    req = urllib.request.Request(
        "http://127.0.0.1:8790/control/pause?resident=" + resident,
        data=b"{}",
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        print(json.dumps({"resident": resident, **json.load(response)}))
