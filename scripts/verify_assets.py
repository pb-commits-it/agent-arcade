#!/usr/bin/env python3
"""Verify bundled homebrew ROM checksums, permissive licenses, previews, and SVG room art."""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
ALLOWED_LICENSES = {"MIT", "Zlib", "CC0-1.0", "MIT; CC-BY-4.0"}
FORBIDDEN_LICENSE_TOKENS = ("gpl", "lgpl", "agpl", "by-sa", "by-nc", "by-nd", "proprietary")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url, code, f"Unexpected HTTP {code} redirect to {newurl}", headers, fp
        )


def check_png_160x144(path: Path) -> None:
    data = path.read_bytes()
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise ValueError(f"{path}: invalid PNG header")
    width, height = struct.unpack(">II", data[16:24])
    if (width, height) != (160, 144):
        raise ValueError(f"{path}: expected 160x144 PNG, got {width}x{height}")


def verify_direct_200(opener: urllib.request.OpenerDirector, url: str, gid: str, key: str) -> None:
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "after-hours-verify/1.0"})
    try:
        with opener.open(req, timeout=20) as resp:
            if resp.status != 200:
                raise ValueError(f"{gid}: {key} returned HTTP {resp.status}: {url}")
    except urllib.error.HTTPError as err:
        if err.code in {301, 302, 303, 307, 308}:
            raise ValueError(f"{gid}: {key} redirected ({err.code}): {url}") from err
        req_get = urllib.request.Request(url, headers={"User-Agent": "after-hours-verify/1.0"})
        with opener.open(req_get, timeout=20) as resp:
            if resp.status != 200:
                raise ValueError(f"{gid}: {key} returned HTTP {resp.status}: {url}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--network",
        action="store_true",
        help="Verify direct HTTP 200 reachability (zero 301/302 redirects) of all upstream and binary URLs",
    )
    args = parser.parse_args()
    opener = urllib.request.build_opener(_NoRedirectHandler)

    library_path = ROOT / "assets/library.json"
    entries = json.loads(library_path.read_text("utf-8"))
    if len(entries) != 15:
        raise ValueError(f"Expected 15 games in assets/library.json, found {len(entries)}")

    seen_ids: set[str] = set()
    expected_roms: set[str] = set()
    notices_doc = (ROOT / "THIRD_PARTY_NOTICES.md").read_text("utf-8")
    readme_doc = (ROOT / "README.md").read_text("utf-8")
    web_notices = (ROOT / "web/game-notices.txt").read_text("utf-8")
    catalog_js = (ROOT / "web/catalog.js").read_text("utf-8")

    for entry in entries:
        gid = entry["id"]
        if gid in seen_ids:
            raise ValueError(f"Duplicate game id: {gid}")
        seen_ids.add(gid)

        lic = entry["license"]
        if lic not in ALLOWED_LICENSES:
            raise ValueError(f"{gid}: disallowed license {lic!r}")
        if any(tok in lic.lower() for tok in FORBIDDEN_LICENSE_TOKENS):
            raise ValueError(f"{gid}: copyleft or restricted token in {lic!r}")

        for url_key in ("source_url", "upstream"):
            url = entry[url_key]
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.netloc or "//" in parsed.path:
                raise ValueError(f"{gid}: malformed {url_key}: {url}")
            if args.network:
                verify_direct_200(opener, url, gid, url_key)

        rom_name = entry["rom_file"]
        expected_roms.add(rom_name)
        rom_path = ROOT / "assets" / rom_name
        if not rom_path.is_file():
            raise FileNotFoundError(f"{gid}: missing ROM {rom_path}")
        rom_bytes = rom_path.read_bytes()
        digest = hashlib.sha256(rom_bytes).hexdigest()
        if len(rom_bytes) != entry["bytes"] or digest != entry["sha256"]:
            raise ValueError(f"{gid}: ROM size/SHA-256 mismatch on {rom_name}")

        sidecar = ROOT / "assets" / f"{gid}-LICENSE.txt"
        if not sidecar.is_file():
            raise FileNotFoundError(f"{gid}: missing sidecar license {sidecar}")
        sidecar_txt = sidecar.read_text("utf-8")
        upstream = entry["upstream"]
        if digest not in sidecar_txt or upstream not in sidecar_txt or "Unmodified homebrew ROM binary" not in sidecar_txt:
            raise ValueError(f"{gid}: sidecar license missing SHA-256, upstream URL, or unmodified notice")
        if lic == "MIT; CC-BY-4.0" and "https://creativecommons.org/licenses/by/4.0/" not in sidecar_txt:
            raise ValueError(f"{gid}: CC BY 4.0 sidecar missing canonical license link")
        if (
            digest[:16] not in notices_doc
            or upstream not in notices_doc
            or upstream not in readme_doc
            or digest not in web_notices
            or upstream not in web_notices
            or upstream not in catalog_js
        ):
            raise ValueError(f"{gid}: checksum or upstream URL out of sync across README/notices/catalog")

        preview = ROOT / "web/games" / f"{gid}.png"
        if not preview.is_file():
            raise FileNotFoundError(f"{gid}: missing boot preview {preview}")
        check_png_160x144(preview)

    actual_roms = {
        p.name for p in (ROOT / "assets").iterdir() if p.suffix.lower() in {".gb", ".gbc"}
    }
    if actual_roms != expected_roms:
        raise ValueError(f"Unreferenced or missing ROM files: {actual_roms ^ expected_roms}")

    for banned in ("neon-arcade-15.png", "neon-arcade-15.webp"):
        if (ROOT / "web/art" / banned).exists():
            raise ValueError(f"Generated raster backdrop must not exist: {banned}")

    floor_svg = ROOT / "web/art/arcade-floor.svg"
    if not floor_svg.is_file() or 'viewBox="0 0 1536 1024"' not in floor_svg.read_text("utf-8"):
        raise ValueError("Missing or invalid web/art/arcade-floor.svg")

    residents = json.loads((ROOT / "assets/residents.json").read_text("utf-8"))
    for res in residents:
        if res["game_id"] not in seen_ids:
            raise ValueError(f"Resident {res['id']} references uninstalled game {res['game_id']}")

    mode = " (including direct HTTP 200 zero-redirect checks)" if args.network else ""
    print(f"Verified {len(entries)} permissive homebrew ROMs, sidecar notices, previews, and SVG floorplan{mode}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
