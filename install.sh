#!/usr/bin/env bash
# Install the CoinFello plugin into the active Hermes profile.
set -euo pipefail

HERMES_ROOT="${HERMES_HOME:-$HOME/.hermes}"
TARGET="$HERMES_ROOT/plugins/coinfello"
SRC="$(cd "$(dirname "$0")" && pwd)"

mkdir -p "$(dirname "$TARGET")"

if [ -e "$TARGET" ]; then
  echo "Already installed at $TARGET; reinstalling over it."
  rsync -a --delete \
    --exclude .git/ --exclude __pycache__/ --exclude .pytest_cache/ \
    --exclude .venv/ --exclude '*.pyc' --exclude .coinfello-state.json --exclude '.coinfello-venues-*.json' \
    "$SRC/" "$TARGET/"
else
  rsync -a \
    --exclude .git/ --exclude __pycache__/ --exclude .pytest_cache/ \
    --exclude .venv/ --exclude '*.pyc' --exclude .coinfello-state.json --exclude '.coinfello-venues-*.json' \
    "$SRC/" "$TARGET/"
fi

echo "Installed to $TARGET"

# `hermes auth add` reads CoinFello's public sign-in id for this plugin (not a
# secret; PKCE protects the code) from the profile's .env. Hermes's own
# `config set` writes it there, replacing a line rather than adding one, in the
# profile `hermes auth add` will use. An id already set is left alone, and the
# stored value is never printed. Without hermes on PATH, or when the set fails,
# the install still finishes and step 3 shows the command.
CLIENT_ID_READY=no
if command -v hermes >/dev/null 2>&1; then
  if hermes config get COINFELLO_OAUTH_CLIENT_ID >/dev/null 2>&1; then
    CLIENT_ID_READY=yes
  elif hermes config set COINFELLO_OAUTH_CLIENT_ID coinfello-hermes; then
    CLIENT_ID_READY=yes
    echo "Set CoinFello's sign-in id (COINFELLO_OAUTH_CLIENT_ID) in this Hermes profile."
  fi
fi

echo "Next:"
echo "  1. hermes config set plugins.enabled '[\"coinfello\"]'   # merge with existing entries"
echo "  2. Restart Hermes; the coinfello_* tools appear in every session."
echo "  3. Sign in to CoinFello (once):"
if [ "$CLIENT_ID_READY" = no ]; then
  echo "       hermes config set COINFELLO_OAUTH_CLIENT_ID coinfello-hermes"
fi
echo "       hermes auth add coinfello:coinfello"
echo "  4. In the desktop app: Ctrl+K (Cmd+K on macOS), Reload desktop plugins (the pane is opt-in;"
echo "     flip it on under Capabilities, Plugins)."
