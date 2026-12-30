#!/bin/sh
# Runs one OpenCode task against the local stub provider for the CLI example.
set -eu

PROMPT="${1:-Reply with EVAL-STUB-OK. Do not call any tools.}"
PORT=18080
CAPTURE="$(mktemp /tmp/eval-example-capture.XXXXXX.json)"
LOG="$(mktemp /tmp/eval-example-stub.XXXXXX.log)"

node /usr/local/bin/eval-stub-provider.mjs "$CAPTURE" "$PORT" >"$LOG" 2>&1 &
STUB=$!
cleanup() {
  kill "$STUB" 2>/dev/null || true
}
trap cleanup EXIT

i=0
while ! curl -fsS "http://127.0.0.1:${PORT}/v1/models" >/dev/null 2>&1; do
  i=$((i + 1))
  if [ "$i" -ge 100 ]; then
    echo "eval stub provider did not start" >&2
    exit 90
  fi
  sleep 0.1
done

opencode run --standalone --format json --model eval-stub/stub "$PROMPT"
