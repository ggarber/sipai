#!/usr/bin/env bash
# Run sipai against SIPp (https://sipp.sourceforge.net), the standard SIP traffic generator:
#   1. SIPp's built-in UAC scenario places 20 calls, 10 at a time, to examples/echo_server.py.
#   2. reinvite.xml: a call with a session-refresh re-INVITE.
#   3. errors.xml: requests the server must refuse (420, 481, 405, 415, 505).
#   4. uas.xml: SIPp answers a call placed by examples/client.py.
#
# Uses the local sipp if there is one (apt install sip-tester, brew install sipp), otherwise
# builds tests/sipp/Dockerfile and runs SIPp in Docker.
#
# Usage: tests/sipp/run.sh
set -euo pipefail

cd "$(dirname "$0")/../.."
dir=tests/sipp
server_port=${SIPP_SERVER_PORT:-15060}
uas_port=${SIPP_UAS_PORT:-15070}
logs=$(mktemp -d)
server_pid=
uas_pid=

cleanup() {
  if [ -n "$server_pid" ]; then kill "$server_pid" 2>/dev/null || true; fi
  if [ -n "$uas_pid" ]; then kill "$uas_pid" 2>/dev/null || true; fi
  docker rm -f sipai-sipp-uas >/dev/null 2>&1 || true
}
trap cleanup EXIT

if command -v sipp >/dev/null; then
  sipp() { command sipp -i 127.0.0.1 "$@"; }
  server_host=127.0.0.1
  scenarios=$dir
  uas() { command sipp -i 127.0.0.1 "$@"; }
else
  echo "sipp not found, running it in Docker"
  docker build -q -t sipai-sipp "$dir" >/dev/null
  sipp() { docker run --rm --add-host=host.docker.internal:host-gateway -v "$PWD/$dir:/scenarios:ro" sipai-sipp "$@"; }
  server_host=host.docker.internal
  scenarios=/scenarios
  uas() { docker run --rm --name sipai-sipp-uas -p "$uas_port:$uas_port" -v "$PWD/$dir:/scenarios:ro" sipai-sipp "$@"; }
fi

common=(-t t1 -nostdin -timeout 60s -timeout_error)

uv run python examples/echo_server.py --port "$server_port" --public-host 127.0.0.1 >"$logs/server.log" 2>&1 &
server_pid=$!
for _ in $(seq 50); do nc -z 127.0.0.1 "$server_port" 2>/dev/null && break; sleep 0.2; done

failed=0
run() {
  local name=$1
  shift
  echo "== $name"
  if "$@" >"$logs/$name.log" 2>&1; then
    echo "   passed"
  else
    echo "   FAILED, output:"
    tail -40 "$logs/$name.log"
    failed=1
  fi
}

run uac sipp "${common[@]}" -sn uac -s echo -m 20 -r 10 -l 10 -d 1000 "$server_host:$server_port"
run reinvite sipp "${common[@]}" -sf "$scenarios/reinvite.xml" -s echo -m 5 "$server_host:$server_port"
run errors sipp "${common[@]}" -sf "$scenarios/errors.xml" -s echo -m 1 "$server_host:$server_port"

uas "${common[@]}" -sf "$scenarios/uas.xml" -p "$uas_port" -m 1 >"$logs/uas.log" 2>&1 &
uas_pid=$!
sleep 3
run client uv run python examples/client.py "sip:sipp@127.0.0.1:$uas_port" --duration 1 --record "$logs/client.wav"
echo "== uas"
if wait "$uas_pid"; then
  echo "   passed"
else
  echo "   FAILED, output:"
  tail -40 "$logs/uas.log"
  failed=1
fi
uas_pid=

if [ "$failed" = 1 ]; then
  echo "Echo server log:"
  tail -40 "$logs/server.log"
  exit 1
fi
echo "All SIPp scenarios passed"
