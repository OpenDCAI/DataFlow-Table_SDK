#!/usr/bin/env bash
# Start the official BIRD-Interact ADK services from WSL. Docker owns only
# PostgreSQL; these Python services need Linux PostgreSQL client binaries.
set -euo pipefail

ADK_ROOT="${BIRD_ADK_ROOT:?Set BIRD_ADK_ROOT to the BIRD-Interact-ADK checkout.}"
PYTHON_BIN="${BIRD_ADK_PYTHON:-$HOME/.venvs/bird-interact-adk/bin/python}"
HOST="${BIRD_SERVICE_HOST:-0.0.0.0}"
LOG_DIR="${BIRD_ADK_LOG_DIR:-$HOME/.cache/bird-interact-adk}"
SYSTEM_AGENT_PORT="${BIRD_SYSTEM_AGENT_PORT:-6000}"
USER_SIM_PORT="${BIRD_USER_SIM_PORT:-6001}"
DB_ENV_PORT="${BIRD_DB_ENV_PORT:-6002}"

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "BIRD_ADK_PYTHON is not executable: $PYTHON_BIN" >&2
  exit 1
fi

mkdir -p "$LOG_DIR"
cd "$ADK_ROOT"
export PYTHONPATH="$ADK_ROOT"
export NO_PROXY="${NO_PROXY:-127.0.0.1,localhost}"
export no_proxy="${no_proxy:-127.0.0.1,localhost}"

# The HTTP health endpoints do not use PostgreSQL. Verify the database before
# reporting this service stack as ready, otherwise every task init would fail
# later with a misleading HTTP 500 after Docker Desktop is restarted.
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

# A worker may use a private service-port trio while sharing the immutable
# benchmark PostgreSQL container. These are the names the official settings
# object resolves after .env has been loaded.
export SYSTEM_AGENT_PORT USER_SIM_PORT DB_ENV_PORT

# The official services use their own model only for the BIRD system/user
# simulator.  An evaluation wrapper can override it after .env has loaded when
# a gateway group exposes a different model family.  This keeps the simulator
# functional without changing the checked-out BIRD configuration.
if [[ -n "${BIRD_SERVICE_MODEL:-}" ]]; then
  export SYSTEM_AGENT_MODEL="$BIRD_SERVICE_MODEL"
  export USER_SIM_MODEL="$BIRD_SERVICE_MODEL"
fi
if [[ -n "${BIRD_SERVICE_API_BASE:-}" ]]; then
  export LITELLM_API_BASE="$BIRD_SERVICE_API_BASE"
fi
if [[ -n "${BIRD_SERVICE_API_KEY:-}" ]]; then
  export LITELLM_API_KEY="$BIRD_SERVICE_API_KEY"
fi
PG_HOST="${PG_HOST:-127.0.0.1}"
PG_PORT="${PG_PORT:-5432}"
PG_USER="${PG_USER:-root}"
PG_PASSWORD="${PG_PASSWORD:-123123}"
if ! PGPASSWORD="$PG_PASSWORD" psql -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" -d postgres -c 'SELECT 1;' >/dev/null 2>&1; then
  echo "PostgreSQL is unreachable at ${PG_HOST}:${PG_PORT}. Start Docker Desktop and the BIRD PostgreSQL container before starting the services." >&2
  exit 1
fi

# Do not kill arbitrary uvicorn processes: only replace listeners on BIRD's
# three documented ports when callers explicitly request a fresh start.
if [[ "${BIRD_REPLACE_SERVICES:-0}" == "1" ]]; then
  for port in "$SYSTEM_AGENT_PORT" "$USER_SIM_PORT" "$DB_ENV_PORT"; do
    fuser -k "${port}/tcp" 2>/dev/null || true
  done
fi

nohup "$PYTHON_BIN" -m uvicorn system_agent.server:app --host "$HOST" --port "$SYSTEM_AGENT_PORT" --log-level warning >"$LOG_DIR/system-agent.log" 2>&1 &
nohup "$PYTHON_BIN" -m uvicorn user_simulator.server:app --host "$HOST" --port "$USER_SIM_PORT" --log-level warning >"$LOG_DIR/user-simulator.log" 2>&1 &
nohup "$PYTHON_BIN" -m uvicorn db_environment.server:app --host "$HOST" --port "$DB_ENV_PORT" --log-level warning >"$LOG_DIR/db-environment.log" 2>&1 &

for _ in $(seq 1 30); do
  if curl --noproxy '*' -fsS "http://127.0.0.1:${SYSTEM_AGENT_PORT}/health" >/dev/null \
    && curl --noproxy '*' -fsS "http://127.0.0.1:${USER_SIM_PORT}/health" >/dev/null \
    && curl --noproxy '*' -fsS "http://127.0.0.1:${DB_ENV_PORT}/health" >/dev/null; then
    echo "ALL_SERVICES_READY"
    exit 0
  fi
  sleep 1
done

echo "BIRD ADK services did not become healthy; inspect $LOG_DIR." >&2
exit 1
