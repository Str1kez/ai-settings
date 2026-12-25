#!/bin/sh
# Runs one real OpenCode session against the local stub provider and leaves the
# captured model requests in /var/eval/capture.json for the host to verify.
set -eu

CAPTURE="${1:-/var/eval/capture.json}"
PORT=18080

node /usr/local/bin/eval-stub-provider.mjs "$CAPTURE" "$PORT" >/var/eval/stub.log 2>&1 &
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

opencode run --standalone --format json --model eval-stub/stub \
  "Reply with EVAL-STUB-OK. Do not call any tools."
