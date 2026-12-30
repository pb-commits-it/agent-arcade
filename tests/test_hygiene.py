import ast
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

# Opaque (length, lowercase UTF-8 SHA-256) digest tables for sliding-window hygiene matching.
GLOBAL_DISALLOWED_DIGESTS: dict[int, set[str]] = {
    5: {"7c82602500857aa6ed0cf38c4c3e4ec645bdcaa82c00b9155eb08be100c778a9"},
    7: {
        "48afdbc36b93a0106652cc53da65795870c1d1359612ed1550489bcd327bda15",
        "056678d2bfef5a19070a13a3aa402b8ee00d672add268cbdc62e9509831d9b95",
        "542fe1c7bd5bda4a44fe8e8a5343eae52f33d68b2bc49722280a10a98f8fc56e",
    },
    10: {
        "9f67d183c9f3c202292c3048aefc3a2501bd8aa03bde2c66f392b5ef6546cafa",
        "841c60f2f89285f7a0b4c8e00397e45f78fe6d9365d1ee88211af25885777429",
    },
    14: {"d7fc65be60a6ad43e31ae5aa80cf20068f09b951e2b34b81d3ad8609a1fd8228"},
    30: {"3ea925194979abc5ba9d600c349014f8a9a665b6ec576c0fa627524b6b99aab1"},
}

DOMAIN_DISALLOWED_DIGESTS: dict[int, set[str]] = {
    8: {"50f6a78f7a1191fd05a62abe7527d96b8480ade8be12faeef88cd21549c5528a"},
}

MODEL_DISALLOWED_DIGESTS: dict[int, set[str]] = {
    9: {"0b59b63958709c2c508c39a42d044b9a04ba44d67d534a8985a3ea672b6676ce"},
    11: {"419255f2bb4c6801939e868fe2cdbbdc34d51742400939d1842d262a1fec749c"},
}


def find_digest_hits(text: str, by_length: dict[int, set[str]]) -> list[tuple[int, str]]:
    """Sliding-window SHA-256 substring matcher over lowercase UTF-8 text."""
    low = text.lower().encode("utf-8")
    n = len(low)
    hits: list[tuple[int, str]] = []
    sha256 = hashlib.sha256
    for win_len, digests in by_length.items():
        if win_len <= 0 or win_len > n:
            continue
        seen_slices: set[bytes] = set()
        for i in range(n - win_len + 1):
            window = low[i : i + win_len]
            if window in seen_slices:
                continue
            seen_slices.add(window)
            digest = sha256(window).hexdigest()
            if digest in digests:
                hits.append((win_len, digest))
    return hits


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
    def test_sliding_window_digest_matcher_on_neutral_synthetic_needle(self):
        needle = "synthetic-needle-99"
        table = {len(needle): {hashlib.sha256(needle.encode("utf-8")).hexdigest()}}
        self.assertEqual(find_digest_hits("clean repository text", table), [])
        # Exact match, mixed-case match, embedded word, and multi-word phrase matches
        self.assertEqual(len(find_digest_hits(needle, table)), 1)
        self.assertEqual(len(find_digest_hits("prefix/Synthetic-Needle-99/suffix", table)), 1)
        self.assertEqual(len(find_digest_hits("embeddedSYNTHETIC-NEEDLE-99token", table)), 1)

    def test_no_github_actions_directory_and_verify_script_contract(self):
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
        self.assertIn(
            "scripts/benchmark_soak.py",
            script_text,
            "scripts/verify.sh must wire the offline soak benchmark smoke check",
        )

    def test_no_disallowed_global_tokens_by_digest(self):
        hits = []
        for path in tracked_text_files():
            rel = str(path.relative_to(ROOT))
            text = path.read_text("utf-8", errors="replace")
            matched = find_digest_hits(text, GLOBAL_DISALLOWED_DIGESTS)
            if matched:
                hits.append((rel, matched))
        self.assertEqual(hits, [], f"Found disallowed global digest matches: {hits}")

    def test_no_hardcoded_personal_domain_by_digest(self):
        scoped_prefixes = ("arcade/", "agent/", "web/", "tests/", "docs/")
        scoped_files = {"README.md", "THIRD_PARTY_NOTICES.md"}
        hits = []
        for path in tracked_text_files():
            rel = str(path.relative_to(ROOT))
            if rel in scoped_files or rel.startswith(scoped_prefixes):
                text = path.read_text("utf-8", errors="replace")
                matched = find_digest_hits(text, DOMAIN_DISALLOWED_DIGESTS)
                if matched:
                    hits.append((rel, matched))
        self.assertEqual(hits, [], f"Found hard-coded personal domain digest matches: {hits}")

    def test_no_hardcoded_model_or_tier_tokens_by_digest(self):
        scoped_prefixes = ("agent/", "arcade/", "web/", "tests/", "scripts/", "docs/")
        scoped_files = {"README.md"}
        hits = []
        for path in tracked_text_files():
            rel = str(path.relative_to(ROOT))
            if rel in scoped_files or rel.startswith(scoped_prefixes):
                text = path.read_text("utf-8", errors="replace")
                matched = find_digest_hits(text, MODEL_DISALLOWED_DIGESTS)
                if matched:
                    hits.append((rel, matched))
        self.assertEqual(hits, [], f"Found hard-coded model/tier digest matches: {hits}")

    def test_v02_docs_and_no_badges_or_hosted_ci_claims(self):
        replay_doc = ROOT / "docs/replay-format.md"
        self.assertTrue(replay_doc.is_file(), "docs/replay-format.md must exist")
        readme = (ROOT / "README.md").read_text("utf-8")
        arch = (ROOT / "docs/architecture.md").read_text("utf-8")
        ops = (ROOT / "docs/operations.md").read_text("utf-8")

        self.assertIn("docs/replay-format.md", readme)
        self.assertIn("replay-format.md", arch)
        self.assertIn("docs/operations.md#worker-adapter-and-credentials", readme)
        self.assertIn("## Worker adapter and credentials", ops)
        self.assertIn("python -m arcade.journal redact", ops)
        self.assertIn("python -m arcade.checkpoints reseal", ops)
        self.assertIn("scripts/benchmark_soak.py", ops)

        for forbidden_badge in ("img.shields.io", "badge.svg", "actions/workflows"):
            self.assertNotIn(
                forbidden_badge,
                readme.lower(),
                f"README.md must not contain badge or hosted workflow URL: {forbidden_badge}",
            )

    def test_python_310_stdlib_compatibility(self):
        forbidden_attrs = {
            ("datetime", "UTC"),
            ("hashlib", "file_digest"),
            ("asyncio", "TaskGroup"),
            ("asyncio", "timeout"),
            ("typing", "Self"),
        }
        forbidden_imports = {"tomllib"}
        forbidden_from = forbidden_attrs
        errors = []
        for root_dir in ("arcade", "scripts", "tests"):
            for path in sorted((ROOT / root_dir).rglob("*.py")):
                tree = ast.parse(path.read_text("utf-8"), filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            if alias.name in forbidden_imports:
                                errors.append(f"{path}:{node.lineno}: import {alias.name}")
                    elif isinstance(node, ast.ImportFrom):
                        mod = node.module or ""
                        if mod in forbidden_imports:
                            errors.append(f"{path}:{node.lineno}: from {mod}")
                        for alias in node.names:
                            if (mod, alias.name) in forbidden_from:
                                errors.append(f"{path}:{node.lineno}: from {mod} import {alias.name}")
                    elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                        if (node.value.id, node.attr) in forbidden_attrs:
                            errors.append(f"{path}:{node.lineno}: {node.value.id}.{node.attr}")
        self.assertEqual(errors, [], f"Python 3.11+ only stdlib usages found: {errors}")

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


if __name__ == "__main__":
    unittest.main()
