#!/bin/bash
set -euo pipefail

if [ "$#" -eq 0 ]; then
    MODE="branch"
    TARGET="main"
elif [ "$#" -eq 1 ]; then
    MODE="branch"
    TARGET="$1"
else
    MODE="$1"
    TARGET="$2"
fi

WEBSITE_REPO_URL="${WEBSITE_REPO_URL:-https://github.com/spl1ce0/spl1ceAI-website.git}"
WEBSITE_DIR="${WEBSITE_DIR:-$HOME/spl1ceAI-website}"

if [ "$MODE" = "pr" ]; then
    if ! [[ "$TARGET" =~ ^[0-9]+$ ]]; then
        echo "❌ Invalid PR number: ${TARGET}"
        exit 1
    fi
elif [ "$MODE" = "branch" ]; then
    if ! [[ "$TARGET" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$ ]] || [[ "$TARGET" == *".."* ]] || [[ "$TARGET" == *"//"* ]] || [[ "$TARGET" == */ ]] || [[ "$TARGET" == *.lock ]] || [[ "$TARGET" == *. ]]; then
        echo "❌ Invalid branch name: ${TARGET}"
        exit 1
    fi
else
    echo "❌ Unknown update mode: ${MODE}"
    exit 1
fi

if [ ! -d "$WEBSITE_DIR" ]; then
    echo "Cloning website repository into $WEBSITE_DIR..."
    mkdir -p "$(dirname "$WEBSITE_DIR")"
    git clone "$WEBSITE_REPO_URL" "$WEBSITE_DIR"
elif [ ! -d "$WEBSITE_DIR/.git" ]; then
    echo "Initializing git repository in existing directory $WEBSITE_DIR..."
    cd "$WEBSITE_DIR"
    git init
    git remote add origin "$WEBSITE_REPO_URL"
fi

cd "$WEBSITE_DIR"

if ! git remote get-url origin >/dev/null 2>&1; then
    git remote add origin "$WEBSITE_REPO_URL"
fi

OLD_LOCK_HASH=""
if [ -f "package-lock.json" ]; then
    OLD_LOCK_HASH="$(git hash-object package-lock.json 2>/dev/null || true)"
fi

echo "Pulling latest code (${MODE}: ${TARGET}) in $WEBSITE_DIR..."
if [ "$MODE" = "pr" ]; then
    git fetch origin "pull/${TARGET}/head"
    git checkout -f --detach FETCH_HEAD
else
    git fetch origin "+refs/heads/${TARGET}:refs/remotes/origin/${TARGET}"
    git checkout -f -B "$TARGET" "origin/${TARGET}"
fi

NEW_LOCK_HASH=""
if [ -f "package-lock.json" ]; then
    NEW_LOCK_HASH="$(git hash-object package-lock.json 2>/dev/null || true)"
fi

run_low_priority() {
    local prefix=()
    if command -v nice >/dev/null 2>&1; then
        prefix+=(nice -n 19)
    fi
    if command -v ionice >/dev/null 2>&1 && ionice -c3 true >/dev/null 2>&1; then
        prefix+=(ionice -c3)
    fi
    "${prefix[@]}" "$@"
}

if [ ! -d "node_modules" ] || [ "$OLD_LOCK_HASH" != "$NEW_LOCK_HASH" ]; then
    echo "Installing dependencies..."
    if [ -f "package-lock.json" ]; then
        run_low_priority npm ci --no-audit --no-fund
    else
        run_low_priority npm install --no-audit --no-fund
    fi
else
    echo "Skipping npm ci (node_modules present and package-lock.json unchanged)."
fi

echo "Building production bundle..."
run_low_priority npm run build

echo "✅ Website successfully updated and rebuilt (${MODE}: ${TARGET})."
