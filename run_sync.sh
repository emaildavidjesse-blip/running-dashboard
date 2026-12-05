#!/bin/bash
# Daily Garmin dashboard sync — run by launchd, safe to run manually too.
#
# Usage: run_sync.sh [incremental]
#   (no args)    full historical re-fetch — what the daily 6am launchd job uses
#   incremental  fast incremental sync — what sync_server.py's Refresh button uses
#
# Exit codes (sync_server.py relies on these):
#   0  success (data synced, built, and pushed — or nothing to push)
#   1  sync/build failed
#   3  data synced and built locally, but pulling/pushing to GitHub failed
#   4  another sync is already running

PROJECT_DIR="/Users/davidjesse/running-dashboard"
PYTHON="/usr/bin/python3"
LOG_FILE="$HOME/running-dashboard-sync.log"
LOCK_DIR="/tmp/running-dashboard-sync.lock"

if [ "$1" = "incremental" ]; then
    SYNC_ARGS=()
else
    SYNC_ARGS=(--full)
fi

# Redirect all output (including from Python subprocesses) to the log file.
exec >> "$LOG_FILE" 2>&1

log()  { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }
notify() {
    osascript -e "display notification \"$1 — see ~/running-dashboard-sync.log\" \
        with title \"Garmin Sync Failed\" sound name \"Basso\"" || true
}
fail()      { log "ERROR: $*"; notify "$*"; exit 1; }
fail_push() { log "ERROR: $*"; notify "$*"; exit 3; }

# Run a command with a hard time limit (macOS has no `timeout`). A hung network
# call then fails loudly instead of holding the sync lock forever.
with_timeout() { local secs=$1; shift; perl -e 'alarm shift; exec @ARGV or exit 127' "$secs" "$@"; }
export GIT_SSH_COMMAND="ssh -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=3"

# ── Single-instance lock (Refresh button vs. the 6am full sync) ──
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    other_pid=$(cat "$LOCK_DIR/pid" 2>/dev/null)
    if [ -n "$other_pid" ] && kill -0 "$other_pid" 2>/dev/null; then
        log "Another sync (pid $other_pid) is already running — skipping"
        exit 4
    fi
    log "Removing stale sync lock (pid ${other_pid:-unknown})"
    rm -rf "$LOCK_DIR"
    mkdir "$LOCK_DIR" || fail "Could not create lock $LOCK_DIR"
fi
echo $$ > "$LOCK_DIR/pid"
trap 'rm -rf "$LOCK_DIR"' EXIT

log "========================================"
log "Sync started (${1:-full})"

cd "$PROJECT_DIR" || fail "Could not cd to $PROJECT_DIR"

# Pick up anything pushed from elsewhere before generating new commits.
log "--- git pull --rebase (pre-sync) ---"
with_timeout 90 git pull --rebase --autostash || { git rebase --abort 2>/dev/null; log "WARNING: pre-sync git pull failed (will retry before push)"; }

log "--- refresh_token.py ---"
"$PYTHON" refresh_token.py || log "WARNING: refresh_token.py exited non-zero (see above)"

log "--- sync_garmin.py ${SYNC_ARGS[*]} ---"
"$PYTHON" sync_garmin.py "${SYNC_ARGS[@]}" || fail "sync_garmin.py exited non-zero"

log "--- build_dashboard.py ---"
"$PYTHON" build_dashboard.py || fail "build_dashboard.py exited non-zero"

log "--- git commit & push ---"
git add index.html runs_data.json
[ -d archive ] && git add archive

if ! git diff --cached --quiet; then
    git -c user.name="local-sync" \
        -c user.email="davidjesse@local" \
        commit -m "chore: sync Garmin data $(date '+%Y-%m-%d')" \
        || fail "git commit failed"
else
    log "No changes — nothing to commit"
fi

# Push whenever local is ahead of origin (also retries an earlier failed push).
with_timeout 60 git fetch --quiet origin || fail_push "git fetch failed (offline?) — data is updated locally only"
if [ "$(git rev-list --count '@{u}..HEAD')" -gt 0 ]; then
    # Rebase onto anything pushed meanwhile so back-to-back syncs don't fail
    # with "remote contains work that you do not have locally".
    if ! with_timeout 90 git pull --rebase --autostash; then
        git rebase --abort 2>/dev/null
        fail_push "git pull --rebase failed (conflict?) — data is updated locally only"
    fi
    with_timeout 90 git push || fail_push "git push failed — data is updated locally only"
    log "Pushed to GitHub"
else
    log "Already up to date with origin — nothing to push"
fi

log "Sync complete"
