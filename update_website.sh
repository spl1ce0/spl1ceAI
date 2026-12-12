#!/bin/bash
set -euo pipefail

BRANCH="${1:-main}"
WEBSITE_REPO_URL="${WEBSITE_REPO_URL:-https://github.com/spl1ce0/spl1ceAI-website.git}"

if ! [[ "$BRANCH" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$ ]] || [[ "$BRANCH" == *".."* ]] || [[ "$BRANCH" == *"//"* ]] || [[ "$BRANCH" == */ ]] || [[ "$BRANCH" == *.lock ]] || [[ "$BRANCH" == *. ]]; then
    echo "❌ Invalid branch name: ${BRANCH}"
    exit 1
fi

if [ -z "${WEBSITE_DIR:-}" ]; then
    CURRENT_USER="${USER:-$(id -un 2>/dev/null || true)}"
    ALLOW_BRANCH_LOWER="$(printf '%s' "${ALLOW_BRANCH_UPDATE:-}" | tr '[:upper:]' '[:lower:]')"
    if [ "$CURRENT_USER" = "debian" ] || [ "$ALLOW_BRANCH_LOWER" = "1" ] || [ "$ALLOW_BRANCH_LOWER" = "true" ] || [ "$ALLOW_BRANCH_LOWER" = "yes" ]; then
        WEBSITE_DIR="$HOME/spl1ceAI-website-test"
    else
        WEBSITE_DIR="$HOME/spl1ceAI-website"
    fi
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

echo "Pulling latest code (${BRANCH}) in $WEBSITE_DIR..."
git fetch origin "+refs/heads/${BRANCH}:refs/remotes/origin/${BRANCH}"
git checkout -f -B "$BRANCH" "origin/${BRANCH}"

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

echo "✅ Website successfully updated and rebuilt (branch: ${BRANCH})."
