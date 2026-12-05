#!/usr/bin/env bash
# Refresh the vendored owl2uml package from an OWLtoUML checkout (or clone it).
#   scripts/sync_owl2uml.sh                 # clones github.com/dkoepsell/OWLtoUML
#   scripts/sync_owl2uml.sh ~/src/OWLtoUML  # copies from a local checkout
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${1:-}"
TMP=""
if [ -z "$SRC" ]; then
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT
  git clone -q --depth 1 https://github.com/dkoepsell/OWLtoUML "$TMP/OWLtoUML"
  SRC="$TMP/OWLtoUML"
fi
[ -d "$SRC/src/owl2uml" ] || { echo "no src/owl2uml under $SRC" >&2; exit 1; }
COMMIT="$(git -C "$SRC" rev-parse HEAD 2>/dev/null || echo unknown)"
DEST="$ROOT/vendor/owl2uml/src/owl2uml"
rm -rf "$DEST"
mkdir -p "$(dirname "$DEST")"
cp -r "$SRC/src/owl2uml" "$DEST"
find "$DEST" -name __pycache__ -prune -exec rm -rf {} +
cp "$SRC/src/webapp/static/vendor/svg-pan-zoom.min.js" "$ROOT/client/vendor/svg-pan-zoom.min.js"
sed -i "s/^- Upstream commit: .*/- Upstream commit: \`$COMMIT\` ($(date +%F) sync)/" \
  "$ROOT/vendor/owl2uml/VENDORED.md"
echo "owl2uml synced from $SRC at $COMMIT"
echo "run: python -m pytest tests/test_live_uml.py -q"
