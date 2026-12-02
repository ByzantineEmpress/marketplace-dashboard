#!/usr/bin/env bash
# Auto-update marketplace-dashboard from GitHub (origin/main).
#
# Designed to run every 2 minutes via marketplace-autoupdate.timer.
# - Uses flock so concurrent runs never collide.
# - Exits immediately (<1s) with zero downtime when HEAD == origin/main.
# - If a new commit is found: pulls, ensures uid 100:101 mount ownership,
#   rebuilds the Docker image, recreates containers, and checks /login health.
set -euo pipefail

REPO_DIR="${REPO_DIR:-/opt/marketplace-dashboard}"
BRANCH="${BRANCH:-main}"
LOCK_FILE="/run/marketplace-auto-update.lock"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    exit 0
fi

if [ ! -d "$REPO_DIR/.git" ]; then
    echo "[auto-update] $REPO_DIR is not a git repo; skipping."
    exit 0
fi

cd "$REPO_DIR"
git config --global --add safe.directory "$REPO_DIR" 2>/dev/null || true

# Fetch latest from origin as the repo owner (ubuntu) so .git object permissions stay clean.
if id ubuntu >/dev/null 2>&1; then
    su -s /bin/bash ubuntu -c "cd '$REPO_DIR' && git fetch origin '$BRANCH' --quiet"
else
    git fetch origin "$BRANCH" --quiet
fi

LOCAL_SHA="$(git rev-parse HEAD)"
REMOTE_SHA="$(git rev-parse "origin/$BRANCH")"

if [ "$LOCAL_SHA" = "$REMOTE_SHA" ]; then
    exit 0
fi

echo "[auto-update] New revision detected on origin/$BRANCH: ${LOCAL_SHA:0:9} -> ${REMOTE_SHA:0:9}"

# Pull changes cleanly as ubuntu (discarding any stale tracked-file drift if needed)
if id ubuntu >/dev/null 2>&1; then
    su -s /bin/bash ubuntu -c "cd '$REPO_DIR' && git checkout '$BRANCH' --quiet && git reset --hard 'origin/$BRANCH' --quiet"
else
    git checkout "$BRANCH" --quiet
    git reset --hard "origin/$BRANCH" --quiet
fi

# Ensure container mount ownership (uid 100:101)
mkdir -p "$REPO_DIR/data" "$REPO_DIR/data/backups" "$REPO_DIR/static/uploads"
chown -R 100:101 "$REPO_DIR/data" "$REPO_DIR/static/uploads"
chmod 750 "$REPO_DIR/data" "$REPO_DIR/data/backups"
chmod 775 "$REPO_DIR/static/uploads"

# Refresh systemd units if they changed in git
if [ -f "$REPO_DIR/deploy/auto-update.sh" ]; then
    install -m 755 "$REPO_DIR/deploy/auto-update.sh" /usr/local/bin/marketplace-auto-update
fi
if [ -f "$REPO_DIR/deploy/marketplace-autoupdate.service" ]; then
    install -m 644 "$REPO_DIR/deploy/marketplace-autoupdate.service" /etc/systemd/system/
    install -m 644 "$REPO_DIR/deploy/marketplace-autoupdate.timer" /etc/systemd/system/
    systemctl daemon-reload
fi

DOCKER="/usr/bin/docker"
[ -x "$DOCKER" ] || DOCKER="$(command -v docker)"

echo "[auto-update] Building web image..."
if ! "$DOCKER" compose -f docker-compose.lightsail.yml build web; then
    echo "[auto-update] ERROR: docker build failed; leaving running container untouched."
    exit 1
fi

echo "[auto-update] Recreating containers..."
"$DOCKER" compose -f docker-compose.lightsail.yml up -d

echo "[auto-update] Checking /login health..."
for _ in $(seq 1 20); do
    if "$DOCKER" compose -f docker-compose.lightsail.yml exec -T web \
        curl -fsS -o /dev/null http://localhost:8000/login 2>/dev/null; then
        echo "[auto-update] Live and healthy at ${REMOTE_SHA:0:9}!"
        exit 0
    fi
    sleep 3
done

echo "[auto-update] WARNING: /login did not respond within 60s."
exit 1
