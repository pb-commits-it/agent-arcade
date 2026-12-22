"""Validated installed game library; ROM files never enter the web static root."""

import hashlib
import json
from pathlib import Path
from .residents import Resident, ResidentRegistry

ROOT = Path(__file__).resolve().parents[1]


def installed():
    games = {}
    for game in json.loads((ROOT / "assets/library.json").read_text()):
        rom = ROOT / "assets" / game["rom_file"]
        if (
            rom.parent != ROOT / "assets"
            or hashlib.sha256(rom.read_bytes()).hexdigest() != game["sha256"]
        ):
            raise ValueError("Installed ROM does not match its manifest")
        if game["id"] in games:
            raise ValueError("Duplicate canonical game")
        games[game["id"]] = game
    registry = ResidentRegistry(
        [
            Resident(**r)
            for r in json.loads((ROOT / "assets/residents.json").read_text())
        ]
    )
    for r in registry.residents.values():
        if r.game_id not in games:
            raise ValueError("Resident game is not installed")
    return games, registry
