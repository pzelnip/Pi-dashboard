#!/usr/bin/env bash
set -euo pipefail

# The clone this script lives in, unless overridden.
REPO_DIR="${REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
# The systemd unit sets DASHBOARD_PORT when it isn't the default (and the
# "Force update" button passes the server's environment on); cron inherits
# nothing, so the stock setup falls back to 8080.
PORT="${DASHBOARD_PORT:-8080}"
BRANCH="main"
SERVICE="dashboard.service"
# mise from apt is /usr/bin/mise, which cron's PATH covers; fall back to the
# mise.run installer's location, which it doesn't.
MISE="$(command -v mise || echo /home/pi/.local/bin/mise)"

# --force restarts the service even when the remote is already merged
# locally. Used by the dashboard's "Force update" button so a click
# always produces a visible action; cron runs without --force and only
# restarts when there's actually new code.
FORCE=0
if [ "${1:-}" = "--force" ]; then
  FORCE=1
fi

# Cron and the "Force update" button can fire together; two concurrent runs
# would collide on .git/index.lock or restart the service twice. The second
# run skips rather than waits: the one in progress already restarts the
# service, and the page's /api/version poll reloads it.
exec 9>"$REPO_DIR/.update.lock"
if ! flock -n 9; then
  echo "[$(date)] update already running, skipping" >&2
  exit 0
fi

cd "$REPO_DIR"

git fetch origin "$BRANCH"

LOCAL_REV="$(git rev-parse HEAD)"
REMOTE_REV="$(git rev-parse "origin/$BRANCH")"

if [ "$LOCAL_REV" != "$REMOTE_REV" ] || [ "$FORCE" = "1" ]; then
  if [ "$LOCAL_REV" != "$REMOTE_REV" ]; then
    git pull --ff-only origin "$BRANCH"
  fi

  # Install the Python pinned in .tool-versions (a no-op when it's already
  # there), and drop the venv if it was built on a different version so
  # `uv run` rebuilds it on the new one when the service starts.
  "$MISE" install
  WANT_PY="$("$MISE" exec -- python -c 'import platform; print(platform.python_version())')"
  HAVE_PY="$(sed -n 's/^version_info = //p' .venv/pyvenv.cfg 2>/dev/null || true)"
  if [ "$WANT_PY" != "$HAVE_PY" ]; then
    echo "[$(date)] python ${HAVE_PY:-none} -> $WANT_PY, rebuilding .venv" >&2
    rm -rf .venv
  fi

  sudo systemctl restart "$SERVICE"

  for i in $(seq 1 10); do
    if curl -fsS "http://localhost:$PORT/api/version" > /dev/null 2>&1; then
      echo "[$(date)] dashboard restarted (force=$FORCE), /api/version OK" >&2
      exit 0
    fi
    sleep 1
  done

  echo "[$(date)] ERROR: dashboard /api/version unreachable after restart" >&2
  systemctl status "$SERVICE" --no-pager >&2
  exit 1
fi
