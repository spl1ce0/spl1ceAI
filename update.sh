#!/bin/bash
set -euo pipefail

SCRIPTPATH="$( cd -- "$(dirname "$0")" >/dev/null 2>&1 ; pwd -P )"
cd "$SCRIPTPATH"

MODE="${1:-branch}"
TARGET="${2:-main}"

echo "Updating code (${MODE}: ${TARGET})..."

if [ "$MODE" = "pr" ]; then
    if ! [[ "$TARGET" =~ ^[0-9]+$ ]]; then
        echo "❌ Invalid PR number: ${TARGET}"
        exit 1
    fi
    git fetch origin "pull/${TARGET}/head"
    git checkout --detach FETCH_HEAD
elif [ "$MODE" = "branch" ]; then
    git fetch origin "$TARGET"
    if [ "$TARGET" = "main" ]; then
        git checkout main
        git reset --hard origin/main
    else
        git checkout --detach "origin/${TARGET}"
    fi
else
    echo "❌ Unknown update mode: ${MODE}"
    exit 1
fi

echo "Updating dependencies..."
./venv/bin/pip install -r requirements.txt

echo "✅ Update successful (${MODE}: ${TARGET})."
echo "Note: This script requires the systemd service to be configured with 'Restart=always'."
echo "Stopping bot process so service restarts automatically..."
sleep 3

if [ -n "${BOT_PID:-}" ] && kill -0 "$BOT_PID" 2>/dev/null; then
    kill "$BOT_PID"
else
    pkill -f "${SCRIPTPATH}/bot.py" || pkill -f "bot.py" || true
fi
