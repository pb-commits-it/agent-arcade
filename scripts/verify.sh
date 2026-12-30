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
global_needles = (
    "/opt/" + "homebrew/",
    "stage " + "a",
    "stage " + "b",
    "cut" + "over",
    "clean-" + "room",
    "offline " + "ci",
    "at" + "las",
    "approved from paul's " + "reference",
)
domain_needle = "dr" + "bee.me"
model_needles = ("gpt-5.6-" + "sol", "ultra" + "fast")
domain_prefixes = ("arcade/", "agent/", "web/", "tests/", "docs/")
domain_files = {"README.md", "THIRD_PARTY_NOTICES.md"}
model_prefixes = ("agent/", "arcade/", "web/", "tests/", "scripts/", "docs/")
model_files = {"README.md"}

errors = []
for rel in subprocess.check_output(["git", "ls-files"], text=True).splitlines():
    path = root / rel
    if not path.is_file() or path.suffix.lower() in binary_suffixes:
        continue
    low = path.read_text("utf-8", errors="replace").lower()
    for needle in global_needles:
        if needle in low:
            errors.append(f"{rel}: disallowed token {needle!r}")
    if (rel in domain_files or rel.startswith(domain_prefixes)) and domain_needle in low:
        errors.append(f"{rel}: disallowed hard-coded domain")
    if rel in model_files or rel.startswith(model_prefixes):
        for needle in model_needles:
            if needle in low:
                errors.append(f"{rel}: disallowed hard-coded model/tier token {needle!r}")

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
