#!/usr/bin/env bash
# Start the official BIRD-Interact ADK services from WSL. Docker owns only
# PostgreSQL; these Python services need Linux PostgreSQL client binaries.
set -euo pipefail

ADK_ROOT="${BIRD_ADK_ROOT:?Set BIRD_ADK_ROOT to the BIRD-Interact-ADK checkout.}"
PYTHON_BIN="${BIRD_ADK_PYTHON:-$HOME/.venvs/bird-interact-adk/bin/python}"
HOST="${BIRD_SERVICE_HOST:-0.0.0.0}"
LOG_DIR="${BIRD_ADK_LOG_DIR:-$HOME/.cache/bird-interact-adk}"

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "BIRD_ADK_PYTHON is not executable: $PYTHON_BIN" >&2
  exit 1
fi

mkdir -p "$LOG_DIR"
cd "$ADK_ROOT"
export PYTHONPATH="$ADK_ROOT"
export NO_PROXY="${NO_PROXY:-127.0.0.1,localhost}"
export no_proxy="${no_proxy:-127.0.0.1,localhost}"

# Do not kill arbitrary uvicorn processes: only replace listeners on BIRD's
# three documented ports when callers explicitly request a fresh start.
if [[ "${BIRD_REPLACE_SERVICES:-0}" == "1" ]]; then
  for port in 6000 6001 6002; do
    fuser -k "${port}/tcp" 2>/dev/null || true
  done
fi

nohup "$PYTHON_BIN" -m uvicorn system_agent.server:app --host "$HOST" --port 6000 --log-level warning >"$LOG_DIR/system-agent.log" 2>&1 &
nohup "$PYTHON_BIN" -m uvicorn user_simulator.server:app --host "$HOST" --port 6001 --log-level warning >"$LOG_DIR/user-simulator.log" 2>&1 &
nohup "$PYTHON_BIN" -m uvicorn db_environment.server:app --host "$HOST" --port 6002 --log-level warning >"$LOG_DIR/db-environment.log" 2>&1 &

for _ in $(seq 1 30); do
  if curl --noproxy '*' -fsS http://127.0.0.1:6000/health >/dev/null \
    && curl --noproxy '*' -fsS http://127.0.0.1:6001/health >/dev/null \
    && curl --noproxy '*' -fsS http://127.0.0.1:6002/health >/dev/null; then
    echo "ALL_SERVICES_READY"
    exit 0
  fi
  sleep 1
done

echo "BIRD ADK services did not become healthy; inspect $LOG_DIR." >&2
exit 1
