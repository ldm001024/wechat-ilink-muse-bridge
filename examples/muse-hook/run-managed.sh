#!/usr/bin/env bash
# Installed outside the release being replaced. Hold the lease through one
# watch invocation, and restore an interrupted trial before loading any code.
set -euo pipefail
umask 077
ROOT=$(cd -- "$(dirname -- "$0")" && pwd -P)
: "${ILINK_DATA_DIR:?set a private data directory outside the deployment}"
: "${ILINK_HOOK_STATE_DIR:?set a private hook state directory outside the deployment}"
for dir in "$ILINK_DATA_DIR" "$ILINK_HOOK_STATE_DIR"; do
  [[ "$dir" == /* ]] || exit 2
  resolved=$(realpath -m -- "$dir")
  [[ "$resolved/" != "$ROOT/"* && "$ROOT/" != "$resolved/"* ]] || exit 2
done
exec 7>"$ROOT/run.lock"
flock -n 7 || exit 0
if [[ -L "$ROOT/rollback" ]]; then
  [[ $(readlink "$ROOT/rollback") =~ ^releases/[0-9a-f]{40}$ ]] || exit 2
  mv -Tf -- "$ROOT/rollback" "$ROOT/current"
fi
export ILINK_MANAGED_ROOT="$ROOT" ILINK_CLIENT="$ROOT/current/ilink.py"
export PYTHONDONTWRITEBYTECODE=1
exec bash "$ROOT/current/examples/muse-hook/ilink-watch.sh"
