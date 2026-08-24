#!/usr/bin/env bash
set -Eeuo pipefail

readonly deploy_command="${SSH_ORIGINAL_COMMAND:-}"
read -r -a command_parts <<<"$deploy_command"

if [[ "${#command_parts[@]}" -ne 2 ]] \
  || [[ "${command_parts[0]}" != "deploy" ]] \
  || [[ ! "${command_parts[1]}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Only 'deploy <40-character commit SHA>' is allowed." >&2
  exit 64
fi

exec /home/ubuntu/.local/lib/okx-deploy/deploy.sh "${command_parts[1]}"
