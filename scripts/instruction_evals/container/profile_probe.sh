#!/bin/sh
# Collects the effective OpenCode profile state for the host verifier. Raw
# debug output stays in /tmp; only whitelisted fields go to /var/eval.
set -eu

OUT="${1:-/var/eval}"
CONFIG_PATH="/home/node/.config/opencode/opencode.json"
RAW_CONFIG="/tmp/eval-profile-config.json"
RAW_AGENTS="/tmp/eval-profile-agents.json"

attempt=0
while true; do
  if opencode debug config --standalone >"$RAW_CONFIG" 2>/dev/null; then
    if jq -e --arg path "$CONFIG_PATH" 'any(.[]?; .type == "document" and .path == $path)' \
      "$RAW_CONFIG" >/dev/null 2>&1; then
      break
    fi
  fi
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 20 ]; then
    echo "profile probe: config document was not returned" >&2
    exit 91
  fi
  sleep 0.1
done

jq --arg path "$CONFIG_PATH" '
  [ .[] | select(.type == "document" and .path == $path) | .info ] | .[0]
  | {
      "$schema": .["$schema"],
      shell,
      update,
      share,
      model,
      default_agent,
      permissions,
      compaction,
      experimental,
      agents,
      providers,
      plugins,
      mcp,
      plugin,
      permission,
      policies
    }
  | with_entries(select(.value != null))
' "$RAW_CONFIG" >"$OUT/profile-config.json"

opencode debug agents --standalone >"$RAW_AGENTS" 2>/dev/null
jq '[.[] | {id, name, description, mode, hidden, model, permissions, system} | with_entries(select(.value != null))]' \
  "$RAW_AGENTS" >"$OUT/profile-agents.json"
opencode models --standalone >"$OUT/profile-models.txt" 2>/dev/null
