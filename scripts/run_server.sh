#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VENV_DIR="$PROJECT_ROOT/.venv"
if [ ! -d "$VENV_DIR" ]; then
    VENV_DIR="$PROJECT_ROOT/.worktrees/feat-core/.venv"
fi

cd "$PROJECT_ROOT"
source "$VENV_DIR/bin/activate"
set -a
source .env
set +a

# GUI launchd jobs do not inherit the interactive shell's PATH. Keep the
# coding-agent CLIs discoverable without duplicating their selection logic.
export PATH="$HOME/.local/node/bin:$HOME/.local/bin:$PATH"
export PYTHONUNBUFFERED=1

# Pin the currently deployed source during the maintenance restart.
MAC_DEPLOYED_SOURCE="$PROJECT_ROOT/.mac/restart_operations/mac-reconcile-a8ff355-20261216-1658/release/src"
export AGENT_CONFIG_PATH="$PROJECT_ROOT/.worktrees/mac-reconcile-a8ff355-20261216-1658/agent_config.json"
test -s "$AGENT_CONFIG_PATH"
export WECHAT_CHOICE_BINDING="$(cat "$PROJECT_ROOT/.mac/restart_operations/mac-reconcile-a8ff355-20261216-1658/choice-binding.private")"
test "${#WECHAT_CHOICE_BINDING}" -eq 64
export PYTHONDONTWRITEBYTECODE=1
test "$(cat "$PROJECT_ROOT/.mac/restart_operations/mac-reconcile-a8ff355-20261216-1658/editable/_editable_impl_mac_system.pth")" = "$MAC_DEPLOYED_SOURCE"
test -f "$MAC_DEPLOYED_SOURCE/mac_system/api/main.py"
export PYTHONPATH="$MAC_DEPLOYED_SOURCE${PYTHONPATH:+:$PYTHONPATH}"

export CODEX_BIN="$PROJECT_ROOT/.mac/codex-runtime/0.177.3-darwin-arm64/package/vendor/aarch64-apple-darwin/bin/codex"
test -x "$CODEX_BIN"

# Resolve optional tools relative to the service root even with isolated Python sources.
if [[ -z "${DSH_BIN:-}" && -x "$PROJECT_ROOT/.mac/dsh-runtime/node_modules/.bin/dsh" ]]; then
    export DSH_BIN="$PROJECT_ROOT/.mac/dsh-runtime/node_modules/.bin/dsh"
fi

exec "$VENV_DIR/bin/uvicorn" mac_system.api.main:app \
    --host "${MCS_HOST:-127.0.0.1}" --port "${MCS_PORT:-18080}" --log-config logging.yaml
