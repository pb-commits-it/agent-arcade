"""Generate public cabinet metadata from the verified permissive ROM catalog."""

from pathlib import Path
import json

ROOT = Path(__file__).resolve().parents[1]

# x/y are reachable floor positions. Screen matrix maps a 160x144 unit quad onto cabinet glass.
LAYOUT = [
    ("domination", 470, 374, [0.34, 0, 0, 0.30, 446, 223]),
    ("flooder", 600, 374, [0.34, 0, 0, 0.30, 573, 224]),
    ("tobu-tobu-girl-deluxe", 731, 374, [0.34, 0, 0, 0.30, 706, 224]),
    ("2048", 860, 374, [0.34, 0, 0, 0.30, 833, 224]),
    ("adjustris", 994, 374, [0.32, 0, 0.035, 0.30, 972, 223]),
    ("libbet", 365, 400, [0.18, -0.10, 0.09, 0.31, 267, 281]),
    ("square-fall", 328, 474, [0.22, -0.12, 0.12, 0.34, 213, 333]),
    ("rebound", 283, 548, [0.26, -0.13, 0.14, 0.37, 129, 397]),
    ("postbot", 223, 620, [0.30, -0.15, 0.14, 0.43, 49, 456]),
    ("squishy-the-turtle", 310, 825, [0.35, -0.17, 0.16, 0.51, 133, 680]),
    ("slime-trials", 1155, 405, [0.22, 0.11, -0.09, 0.32, 1247, 271]),
    ("unstoppable-knight", 1190, 482, [0.25, 0.13, -0.11, 0.35, 1317, 319]),
    ("jp", 1240, 554, [0.28, 0.14, -0.13, 0.39, 1374, 374]),
    ("dawn-will-come", 1295, 630, [0.31, 0.15, -0.14, 0.43, 1456, 426]),
    ("sushi-nights", 1215, 825, [0.39, 0.17, -0.16, 0.52, 1358, 661]),
]


def build() -> None:
    library = {
        g["id"]: g for g in json.loads((ROOT / "assets/library.json").read_text())
    }
    assert len(LAYOUT) == len(library) == 15
    games = []
    for i, (key, x, y, matrix) in enumerate(LAYOUT, 1):
        g = library[key]
        games.append(
            {
                **{
                    k: g[k]
                    for k in ["id", "title", "manual", "credit", "license", "upstream"]
                },
                "genre": g.get("genre", "Homebrew"),
                "x": x,
                "y": y,
                "matrix": matrix,
                "number": f"{i:02d}",
            }
        )
    (ROOT / "web/catalog.js").write_text(
        "// Built from assets/library.json by scripts/build_catalog.py.\n"
        "export const games = " + json.dumps(games, indent=2) + ";\n"
    )


if __name__ == "__main__":
    build()
