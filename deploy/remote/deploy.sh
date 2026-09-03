#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

readonly release_sha="${1:-}"
readonly deploy_root="/home/ubuntu/.local/share/okx-deploy"
readonly releases_dir="$deploy_root/releases"
readonly lock_file="$deploy_root/deploy.lock"
readonly log_file="$deploy_root/deployments.log"
readonly current_link="/home/ubuntu/workstation/okx_dca-current"
readonly shared_dir="/home/ubuntu/.config/okx-dca"

if [[ ! "$release_sha" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Invalid release SHA." >&2
  exit 64
fi

mkdir -p "$deploy_root" "$releases_dir"
touch "$log_file"
exec 9>"$lock_file"
if ! flock -n 9; then
  echo "Another deployment is already running." >&2
  exit 75
fi

log() {
  printf '%s sha=%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$release_sha" "$*" | tee -a "$log_file"
}

compose() {
  local project_dir="$1"
  local image_sha="$2"
  shift 2
  RELEASE_SHA="$image_sha" docker compose \
    --project-name public \
    --project-directory "$project_dir/deploy/public" \
    --file "$project_dir/deploy/public/docker-compose.yml" \
    "$@"
}

check_exchange_is_idle() {
  if ! docker inspect public-backend-1 >/dev/null 2>&1; then
    log "guard_failed reason=backend_container_missing"
    return 1
  fi

  local attempt
  local guard_status=0
  for attempt in 1 2 3 4 5; do
    guard_status=0
    docker exec public-backend-1 python -c '
import asyncio
import json
from decimal import Decimal

from app.core.settings import get_settings
from app.exchange.okx_demo import OkxDemoClient

async def main() -> int:
    client = OkxDemoClient(get_settings())
    try:
        pending = await client.get_pending_orders("SWAP")
        positions = await client.get_positions("SWAP")
    finally:
        await client.close()
    active_positions = [
        row for row in positions if abs(Decimal(str(row.get("pos") or "0"))) > 0
    ]
    print(json.dumps({"pendingOrders": len(pending), "activePositions": len(active_positions)}))
    return 42 if pending or active_positions else 0

raise SystemExit(asyncio.run(main()))
' || guard_status=$?

    if [[ "$guard_status" -eq 0 ]]; then
      return 0
    fi
    if [[ "$guard_status" -eq 42 ]]; then
      log "blocked reason=active_exchange_state attempt=$attempt"
      return 42
    fi
    log "guard_retry reason=okx_status_unavailable status=$guard_status attempt=$attempt"
    sleep $((attempt * 3))
  done

  log "guard_failed reason=okx_status_unavailable status=$guard_status"
  return "$guard_status"
}

health_ok() {
  local payload
  payload="$(docker exec public-caddy-1 wget -qO- http://backend:8000/api/v1/health 2>/dev/null)" || return 1
  [[ "$payload" == *'"ok":true'* ]] \
    && [[ "$payload" == *'"strategyReady":true'* ]] \
    && [[ "$payload" == *'"wsConnected":true'* ]] \
    && [[ "$payload" == *'"lastError":null'* ]]
}

log "started"
check_exchange_is_idle

readonly release_dir="$releases_dir/$release_sha"
if [[ ! -e "$release_dir" ]]; then
  readonly archive_path="$(mktemp "$deploy_root/archive.$release_sha.XXXXXX.tar.gz")"
  readonly staging_dir="$(mktemp -d "$releases_dir/.staging.$release_sha.XXXXXX")"
  cleanup_staging() {
    rm -f -- "$archive_path"
    if [[ -d "$staging_dir" ]]; then
      rm -rf -- "$staging_dir"
    fi
  }
  trap cleanup_staging EXIT

  cat > "$archive_path"
  if tar -tzf "$archive_path" | grep -Eq '(^|/)\.env\.public$|^deploy/public/Caddyfile$'; then
    log "archive_rejected reason=server_only_file_present"
    exit 65
  fi
  tar --extract --gzip --file "$archive_path" \
    --directory "$staging_dir" \
    --no-same-owner \
    --no-same-permissions
  test -f "$staging_dir/deploy/public/docker-compose.yml"
  test -f "$staging_dir/deploy/public/Frontend.Dockerfile"
  printf '%s\n' "$release_sha" > "$staging_dir/.release_sha"
  mv "$staging_dir" "$release_dir"
  rm -f -- "$archive_path"
  trap - EXIT
else
  cat >/dev/null
  test "$(cat "$release_dir/.release_sha")" = "$release_sha"
fi

test -f "$shared_dir/.env.public"
test -f "$shared_dir/Caddyfile"
ln -sfn "$shared_dir/.env.public" "$release_dir/deploy/public/.env.public"
ln -sfn "$shared_dir/Caddyfile" "$release_dir/deploy/public/Caddyfile"

readonly previous_dir="$(readlink -f "$current_link" 2>/dev/null || true)"
readonly previous_sha="$(cat "$shared_dir/current_sha" 2>/dev/null || true)"

log "building"
compose "$release_dir" "$release_sha" build

ln -sfnT "$release_dir" "$current_link"
log "activating previous_sha=${previous_sha:-legacy}"
if ! compose "$release_dir" "$release_sha" up -d --remove-orphans; then
  deployment_failed=1
else
  deployment_failed=0
fi

if [[ "$deployment_failed" -eq 0 ]]; then
  for _ in $(seq 1 60); do
    if health_ok; then
      printf '%s\n' "$release_sha" > "$shared_dir/current_sha"
      log "succeeded"
      exit 0
    fi
    sleep 2
  done
  log "health_check_failed"
fi

if [[ -n "$previous_dir" && -d "$previous_dir/deploy/public" ]]; then
  log "rolling_back previous_sha=${previous_sha:-legacy}"
  ln -sfnT "$previous_dir" "$current_link"
  if [[ "$previous_sha" =~ ^[0-9a-f]{40}$ ]]; then
    compose "$previous_dir" "$previous_sha" up -d --remove-orphans
  else
    RELEASE_SHA=legacy docker compose \
      --project-name public \
      --project-directory "$previous_dir/deploy/public" \
      --file "$previous_dir/deploy/public/docker-compose.yml" \
      up -d --build --remove-orphans
  fi
else
  log "rollback_unavailable"
fi

exit 1
