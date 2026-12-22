"""The complete cabinet catalog must pass provenance checks and restore checkpoints."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from arcade.engine import Engine
from arcade.library import installed, ROOT


class CatalogTests(unittest.TestCase):
    def test_verify_assets_and_permissive_provenance(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/verify_assets.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_every_game_accepts_controls_and_restores_its_own_checkpoint(self):
        games, _ = installed()
        self.assertEqual(len(games), 15)
        configured = {
            k: {**g, "path": ROOT / "assets" / g["rom_file"]}
            for k, g in games.items()
        }
        first = next(iter(games))
        with tempfile.TemporaryDirectory() as d:
            e = Engine(
                Path(d), configured[first]["path"], games=configured, game_id=first
            )
            try:
                epoch = e.claim("catalog-test")["epoch"]
                saved = {}
                for key in games:
                    e.begin_turn("catalog-test", epoch, 6)
                    e.choose_game("catalog-test", epoch, "visit-" + key, key)
                    e.act(
                        owner="catalog-test",
                        epoch=epoch,
                        action_id="start-" + key,
                        expected_seq=e.state()["seq"],
                        buttons=["start"],
                        frames=60,
                    )
                    self.assertEqual(e.state()["game_id"], key)
                    saved[key] = e.frame()[1]
                for key in games:
                    e.begin_turn("catalog-test", epoch, 6)
                    e.choose_game("catalog-test", epoch, "return-" + key, key)
                    self.assertEqual(e.frame()[1], saved[key], key)
                    self.assertIsNone(e.state()["last_action"], key)
            finally:
                e.close()
