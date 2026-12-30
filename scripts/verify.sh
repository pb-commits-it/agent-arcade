#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ -n "${ARCADE_PYTHON:-}" ]]; then
  PYTHON="$ARCADE_PYTHON"
elif [[ -x "$ROOT/.venv/bin/python" ]]; then
  PYTHON="$ROOT/.venv/bin/python"
else
  PYTHON="$(command -v python3)"
fi

if [[ -n "${RUFF_BIN:-}" ]]; then
  RUFF="$RUFF_BIN"
elif [[ -x "$(dirname "$PYTHON")/ruff" ]]; then
  RUFF="$(dirname "$PYTHON")/ruff"
else
  RUFF="$(command -v ruff || true)"
fi

GITLEAKS="${GITLEAKS_BIN:-gitleaks}"

echo "[1/7] Checking commit identity, attribution trailers, zero-.github/, and repository hygiene..."
"$PYTHON" - <<'PY'
import hashlib
import re
import subprocess
import sys
from pathlib import Path

root = Path.cwd()
allowed_author = "288492227+pb-commits-it@users.noreply.github.com"
allowed_committers = {allowed_author, "noreply@github.com"}
attr_re = re.compile(
    r"(?im)^\s*(?:co-" + r"authored-by\s*:|genera" + r"ted\s+(?:with|by)\b)"
)

for row in subprocess.check_output(
    ["git", "log", "--format=%H%x09%ae%x09%ce"], text=True
).splitlines():
    sha, ae, ce = row.split("\t")
    if ae != allowed_author or ce not in allowed_committers:
        print(
            f"Disallowed commit identity on {sha[:12]}: author={ae} committer={ce}",
            file=sys.stderr,
        )
        sys.exit(1)
    diff = subprocess.check_output(
        ["git", "diff-tree", "--root", "--no-commit-id", "-p", "--no-ext-diff", sha],
        text=True,
        errors="replace",
    )
    for line in diff.splitlines():
        if line.startswith("+") and not line.startswith("+++") and attr_re.search(line[1:]):
            print(f"Disallowed attribution line in diff of {sha[:12]}", file=sys.stderr)
            sys.exit(1)

bodies = subprocess.check_output(["git", "log", "--format=%H%x00%B%x1e"], text=True)
for rec in bodies.split("\x1e"):
    rec = rec.strip()
    if not rec or "\x00" not in rec:
        continue
    sha, body = rec.split("\x00", 1)
    if attr_re.search(body):
        print(f"Disallowed trailer in commit message on {sha[:12]}", file=sys.stderr)
        sys.exit(1)

if (root / ".github").exists() or subprocess.check_output(
    ["git", "ls-files", ".github"], text=True
).strip():
    print("Disallowed .github/ directory or tracked workflow found.", file=sys.stderr)
    sys.exit(1)

binary_suffixes = {".gb", ".gbc", ".png", ".woff2", ".ico", ".jpg", ".jpeg", ".webp"}
global_digests = {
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
domain_digests = {
    8: {"50f6a78f7a1191fd05a62abe7527d96b8480ade8be12faeef88cd21549c5528a"},
}
model_digests = {
    9: {"0b59b63958709c2c508c39a42d044b9a04ba44d67d534a8985a3ea672b6676ce"},
    11: {"419255f2bb4c6801939e868fe2cdbbdc34d51742400939d1842d262a1fec749c"},
}
domain_prefixes = ("arcade/", "agent/", "web/", "tests/", "docs/")
domain_files = {"README.md", "THIRD_PARTY_NOTICES.md"}
model_prefixes = ("agent/", "arcade/", "web/", "tests/", "scripts/", "docs/")
model_files = {"README.md"}

def find_digest_hits(low_bytes, by_length):
    n = len(low_bytes)
    hits = []
    sha256 = hashlib.sha256
    for win_len, digests in by_length.items():
        if win_len > n:
            continue
        seen = set()
        for i in range(n - win_len + 1):
            window = low_bytes[i : i + win_len]
            if window in seen:
                continue
            seen.add(window)
            digest = sha256(window).hexdigest()
            if digest in digests:
                hits.append((win_len, digest))
    return hits

errors = []
for rel in subprocess.check_output(["git", "ls-files"], text=True).splitlines():
    path = root / rel
    if not path.is_file() or path.suffix.lower() in binary_suffixes:
        continue
    low_bytes = path.read_text("utf-8", errors="replace").lower().encode("utf-8")
    for win_len, digest in find_digest_hits(low_bytes, global_digests):
        errors.append(f"{rel}: disallowed token digest len={win_len} sha256={digest[:16]}")
    if rel in domain_files or rel.startswith(domain_prefixes):
        for win_len, digest in find_digest_hits(low_bytes, domain_digests):
            errors.append(f"{rel}: disallowed hard-coded domain digest sha256={digest[:16]}")
    if rel in model_files or rel.startswith(model_prefixes):
        for win_len, digest in find_digest_hits(low_bytes, model_digests):
            errors.append(f"{rel}: disallowed hard-coded model/tier digest sha256={digest[:16]}")

if errors:
    for err in errors:
        print(err, file=sys.stderr)
    sys.exit(1)
print("Identity, attribution, zero-.github/, and hygiene checks passed.")
PY

echo "[2/7] Verifying bundled ROM provenance, sidecar licenses, previews, and floorplan..."
"$PYTHON" scripts/verify_assets.py

echo "[3/7] Running offline gitleaks full-history secret scan..."
if ! command -v "$GITLEAKS" >/dev/null 2>&1 && [[ ! -x "$GITLEAKS" ]]; then
  echo "ERROR: pre-installed gitleaks binary not found (set GITLEAKS_BIN or install gitleaks on PATH); failing closed." >&2
  exit 1
fi
"$GITLEAKS" git --redact --exit-code 1 --no-banner .

echo "[4/7] Running ruff check..."
if [[ -z "$RUFF" ]] || { ! command -v "$RUFF" >/dev/null 2>&1 && [[ ! -x "$RUFF" ]]; }; then
  echo "ERROR: pre-installed ruff binary not found (set RUFF_BIN or install ruff in venv); failing closed." >&2
  exit 1
fi
"$RUFF" check arcade scripts deploy tests

echo "[5/7] Running offline Python unittest suite..."
TMP_STATE="$(mktemp -d)"
trap 'rm -rf "$TMP_STATE"' EXIT
PYTHONDONTWRITEBYTECODE=1 SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy ARCADE_STATE="$TMP_STATE" \
  "$PYTHON" -m unittest discover -s tests -v

echo "[6/7] Running Node unit and offline mock-ACP E2E suite..."
CHROME_FOUND=""
if [[ -n "${ARCADE_CHROME_BIN:-}" ]] && [[ -x "${ARCADE_CHROME_BIN}" ]]; then
  CHROME_FOUND="${ARCADE_CHROME_BIN}"
else
  for candidate in google-chrome google-chrome-stable chromium chromium-browser; do
    if command -v "$candidate" >/dev/null 2>&1; then
      CHROME_FOUND="$(command -v "$candidate")"
      break
    fi
  done
fi
if [[ -n "$CHROME_FOUND" ]]; then
  SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy ARCADE_PYTHON="$PYTHON" \
    ARCADE_CHROME_BIN="$CHROME_FOUND" ARCADE_REQUIRE_BROWSER=1 \
    node --test --test-concurrency=1 tests/*.test.mjs
else
  SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy ARCADE_PYTHON="$PYTHON" \
    node --test --test-concurrency=1 tests/*.test.mjs
fi

echo "[7/7] Running offline loopback soak benchmark smoke check..."
PYTHONDONTWRITEBYTECODE=1 SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy \
  "$PYTHON" scripts/benchmark_soak.py --mode smoke --report-only

echo "All offline verification checks passed."
