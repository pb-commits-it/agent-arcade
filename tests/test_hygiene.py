import base64
import hashlib
import os
import re
import subprocess
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PINNED_IBM_PLEX_MONO = {
    "400": (
        49248,
        "ba204497f16b6d334cee9d1e963a831b73e3a56e1d6300a8489d18df7214b350",
    ),
    "500": (
        50400,
        "33faf307fa6031fb4062276d7320a6d632de890cbb347576fd80cfa01077bc25",
    ),
}
PINNED_IBM_PLEX_ZIP_SHA256 = (
    "6d23f01257663d8cc49a0d64c22ced630b79e0e2a0ac08a0da86e9a38bbc481c"
)

BINARY_SUFFIXES = {".gb", ".gbc", ".png", ".woff2", ".ico", ".jpg", ".jpeg", ".webp"}


def tracked_files() -> list[Path]:
    out = subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True)
    return [ROOT / line for line in out.splitlines() if line.strip()]


def tracked_text_files() -> list[Path]:
    files = []
    for path in tracked_files():
        if path.suffix.lower() in BINARY_SUFFIXES or not path.is_file():
            continue
        files.append(path)
    return files


class RepositoryHygieneTests(unittest.TestCase):
    def test_no_github_actions_directory(self):
        self.assertFalse(
            (ROOT / ".github").exists(),
            ".github directory must not exist in the repository",
        )
        indexed = subprocess.check_output(
            ["git", "ls-files", ".github"], cwd=ROOT, text=True
        ).strip()
        self.assertEqual(indexed, "", "No .github files may remain in git index")
        verify_script = ROOT / "scripts/verify.sh"
        self.assertTrue(verify_script.is_file(), "scripts/verify.sh must exist")
        self.assertTrue(
            os.access(verify_script, os.X_OK), "scripts/verify.sh must be executable"
        )
        script_text = verify_script.read_text("utf-8")
        self.assertIsNone(
            re.search(r"\b(?:curl|wget)\b", script_text),
            "scripts/verify.sh must run strictly offline with zero curl/wget calls",
        )

    def test_no_macos_homebrew_paths(self):
        needle = "/opt/" + "homebrew/"
        hits = []
        for path in tracked_text_files():
            text = path.read_text("utf-8", errors="replace")
            if needle in text.lower():
                hits.append(str(path.relative_to(ROOT)))
        self.assertEqual(hits, [], f"Found macOS local prefix in: {hits}")

    def test_no_internal_stage_or_offline_ci_copy(self):
        needles = (
            "stage " + "a",
            "stage " + "b",
            "cut" + "over",
            "clean-" + "room",
            "offline " + "ci",
            "approved from paul's " + "reference",
            "at" + "las",
        )
        hits = []
        for path in tracked_text_files():
            rel = str(path.relative_to(ROOT))
            low = path.read_text("utf-8", errors="replace").lower()
            for needle in needles:
                if needle in low:
                    hits.append((rel, needle))
        self.assertEqual(hits, [], f"Found disallowed internal copy: {hits}")

    def test_no_hardcoded_drbee_in_product_code(self):
        needle = "dr" + "bee.me"
        scoped_prefixes = ("arcade/", "agent/", "web/", "tests/", "docs/")
        scoped_files = {"README.md", "THIRD_PARTY_NOTICES.md"}
        hits = []
        for path in tracked_text_files():
            rel = str(path.relative_to(ROOT))
            if rel in scoped_files or rel.startswith(scoped_prefixes):
                low = path.read_text("utf-8", errors="replace").lower()
                if needle in low:
                    hits.append(rel)
        self.assertEqual(hits, [], f"Found hard-coded personal domain in: {hits}")

    def test_svg_xml_safety_ofl_and_plan_copy(self):
        notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text("utf-8")
        self.assertIn("Embedded SVG Diagram Fonts", notices)
        self.assertIn(PINNED_IBM_PLEX_ZIP_SHA256, notices)
        self.assertIn('Reserved Font Name "Plex"', notices)
        for marker in (
            "SIL OPEN FONT LICENSE Version 1.1",
            "PREAMBLE",
            "DEFINITIONS",
            "PERMISSION & CONDITIONS",
            "TERMINATION",
            "DISCLAIMER",
        ):
            self.assertIn(marker, notices)

        font_face_re = re.compile(
            r'@font-face\{font-family:"([^"]+)";font-weight:(\d+);font-style:([a-z]+);'
            r'src:url\("data:font/woff2;base64,([A-Za-z0-9+/=]+)"\)\s*format\("woff2"\);\}'
        )
        for svg_rel in (
            "docs/figures/architecture.svg",
            "docs/figures/architecture-dark.svg",
        ):
            text = (ROOT / svg_rel).read_text("utf-8")
            root = ET.fromstring(text)
            for comment in re.findall(r"<!--(.*?)-->", text, re.S):
                self.assertNotIn(
                    "--", comment, f"{svg_rel}: XML comment contains invalid '--'"
                )
            self.assertNotIn("fonts.googleapis.com", text)
            self.assertNotIn("fonts.gstatic.com", text)
            self.assertNotIn("@import", text)
            self.assertNotIn("<link", text)
            style_match = re.search(r"<style>(.*?)</style>", text, re.S)
            self.assertIsNotNone(style_match, f"{svg_rel}: missing <style>")
            self.assertIsNone(
                re.search(r"url\(['\"]?https?://", style_match.group(1)),
                f"{svg_rel}: external URL in <style>",
            )
            self.assertIsNone(
                re.search(r"<image[^>]+href=['\"]https?://", text),
                f"{svg_rel}: external <image> href",
            )

            ns = {"svg": "http://www.w3.org/2000/svg"}
            metadata = root.find("svg:metadata[@id='ah-licenses']", ns)
            self.assertIsNotNone(
                metadata, f"{svg_rel}: missing <metadata id='ah-licenses'>"
            )
            meta_text = "".join(metadata.itertext())
            for expected in (
                "MIT",
                "Instrument Serif",
                "Inter Tight",
                "IBM Plex Mono",
                'Reserved Font Name "Plex"',
                "SIL OPEN FONT LICENSE Version 1.1",
                "PERMISSION & CONDITIONS",
                "DISCLAIMER",
            ):
                self.assertTrue(
                    expected in meta_text,
                    f"{svg_rel}: metadata missing {expected}",
                )

            self.assertIn("MIT / OFL-1.1 FONTS", text)
            self.assertNotIn("MIT LICENSE", text)
            self.assertIn("1. Local mock: tests/mock-acp-agent.mjs ($0)", text)
            self.assertIn("1–6 step open-loop input plans", text)
            self.assertNotIn("2–6 step", text)
            self.assertNotIn("font-style:italic", text)

            faces = font_face_re.findall(text)
            self.assertEqual(len(faces), 6, f"{svg_rel}: expected 6 embedded WOFF2 fonts")
            plex_seen = {}
            for family, weight, style, b64 in faces:
                raw = base64.b64decode(b64)
                digest = hashlib.sha256(raw).hexdigest()
                self.assertIn(digest, notices, f"{svg_rel}: {family} {weight} SHA missing from notices")
                self.assertIn(digest, meta_text, f"{svg_rel}: {family} {weight} SHA missing from metadata")
                if family == "IBM Plex Mono":
                    plex_seen[weight] = (len(raw), digest)
            self.assertEqual(plex_seen, PINNED_IBM_PLEX_MONO)

    def test_readme_operations_anchor_exists(self):
        readme = (ROOT / "README.md").read_text("utf-8")
        operations = (ROOT / "docs/operations.md").read_text("utf-8")
        self.assertIn("docs/operations.md#worker-adapter-and-credentials", readme)
        self.assertIn("## Worker adapter and credentials", operations)

    def test_no_unverified_model_or_tier_hardcoded(self):
        needles = ("gpt-5.6-" + "sol", "ultra" + "fast")
        scoped_prefixes = ("agent/", "arcade/", "web/", "tests/", "scripts/", "docs/")
        scoped_files = {"README.md"}
        hits = []
        for path in tracked_text_files():
            rel = str(path.relative_to(ROOT))
            if rel in scoped_files or rel.startswith(scoped_prefixes):
                low = path.read_text("utf-8", errors="replace").lower()
                for needle in needles:
                    if needle in low:
                        hits.append((rel, needle))
        self.assertEqual(hits, [], f"Found hard-coded model/tier token: {hits}")


if __name__ == "__main__":
    unittest.main()
