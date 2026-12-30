#!/bin/sh
# Per-attempt mounts come from the host user. Inside the container OpenCode runs
# as `node`, so the root step takes ownership of its own mounts and drops
# privileges for good.
set -eu

NODE_UID=1000
NODE_GID=1000

if [ "$(id -u)" = "0" ]; then
  for dir in \
    /home/node/.local/share/opencode \
    /home/node/.local/state \
    /home/node/.cache/opencode \
    /home/node/.config/opencode; do
    mkdir -p "$dir"
  done
  chown -R "$NODE_UID:$NODE_GID" /home/node/repo /home/node/.config /home/node/.local /home/node/.cache
  if [ -d /var/eval ]; then
    chown "$NODE_UID:$NODE_GID" /var/eval
  fi
  exec setpriv --reuid="$NODE_UID" --regid="$NODE_GID" --init-groups "$0" "$@"
fi

exec "$@"
