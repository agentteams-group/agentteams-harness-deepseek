#!/bin/bash
if [ -r /etc/profile.d/agent-tools-path.sh ]; then
    . /etc/profile.d/agent-tools-path.sh
fi
if [ "${AGENTTEAMS_LOG_CAPTURED:-}" != "1" ]; then
    exec python3 "${AGENTTEAMS_LOG_LIB_DIR:-/opt/agentteams/scripts/lib}/runtime_supervisor.py" --runtime deepseek-harness -- bash "$0" "$@"
fi
python3 "${AGENTTEAMS_LOG_LIB_DIR:-/opt/agentteams/scripts/lib}/runtime_observability.py" bootstrap

set -euo pipefail

if [ "${AGENTTEAMS_MATRIX_E2EE:-0}" = "1" ] || [ "${AGENTTEAMS_MATRIX_E2EE:-}" = "true" ]; then
    echo "[agentteams-dsh-worker] ERROR: DeepSeek Harness does not support Matrix E2EE; disable AGENTTEAMS_MATRIX_E2EE or choose another runtime" >&2
    exit 1
fi

DSH_LLM_CREDENTIAL="${DEEPSEEK_API_KEY:-${AGENTTEAMS_WORKER_GATEWAY_KEY:-}}"
if [ -z "${DSH_LLM_CREDENTIAL}" ] && [ -z "${AGENTTEAMS_CONTROLLER_URL:-}" ]; then
    echo "[agentteams-dsh-worker] ERROR: no LLM credential available; set DEEPSEEK_API_KEY or provide the Controller-issued gateway key" >&2
    exit 1
fi

source /opt/agentteams/scripts/lib/agentteams-env.sh

WORKER_NAME="${AGENTTEAMS_WORKER_NAME:?AGENTTEAMS_WORKER_NAME is required}"
WORKER_HOME="${AGENTTEAMS_WORKER_HOME:-/root/agentteams-fs/agents/${WORKER_NAME}}"
# The signed native turn runs under a separate uid that cannot traverse /root.
if [[ -n "${AGENTTEAMS_DSH_PROMPT_ORIGIN_SIGNER:-}" ]]; then
    export HOME="${AGENTTEAMS_WORKER_HOME:-/home/agentteams}"
    export MC_CONFIG_DIR="${MC_CONFIG_DIR:-${HOME}/.mc}"
    WORKER_HOME="${HOME}"
fi
RUNTIME_DIR="${WORKER_HOME}/runtime"
RUNTIME_CONFIG="${RUNTIME_DIR}/runtime.yaml"
REMOTE_WORKER="${AGENTTEAMS_STORAGE_PREFIX%/}/agents/${WORKER_NAME}"

log() {
    echo "[agentteams-dsh-worker $(date '+%Y-%m-%d %H:%M:%S')] $1"
}

if ensure_mc_credentials && agentteams_mc_host_configured; then
    log "Using controller-issued storage credentials"
else
    if [ "${AGENTTEAMS_STORAGE_PROVIDER:-minio}" = "oss" ]; then
        log "ERROR: OSS storage credentials are unavailable"
        exit 1
    fi
    mc alias set "${AGENTTEAMS_STORAGE_ALIAS}" \
        "${AGENTTEAMS_FS_ENDPOINT:?AGENTTEAMS_FS_ENDPOINT is required}" \
        "${AGENTTEAMS_FS_ACCESS_KEY:?AGENTTEAMS_FS_ACCESS_KEY is required}" \
        "${AGENTTEAMS_FS_SECRET_KEY:?AGENTTEAMS_FS_SECRET_KEY is required}" >/dev/null
fi

mkdir -p "${WORKER_HOME}" "${RUNTIME_DIR}"
export HOME="${WORKER_HOME}"
export DSH_HOME="${WORKER_HOME}/.dsh"
export TEAMHARNESS_RUNTIME_CONFIG="${RUNTIME_CONFIG}"
export TEAMHARNESS_WORKSPACE="${WORKER_HOME}/workspace"
export TEAMHARNESS_SHARED_DIR="${WORKER_HOME}/shared"
export TEAMHARNESS_DSH_SKILL_ROOT="${RUNTIME_DIR}/dsh-skills"
export TEAMHARNESS_PYTHON="${TEAMHARNESS_PYTHON:-/opt/venv/agentteams/bin/python3}"
export AGENTTEAMS_PLUGIN_DIR="/opt/agentteams/plugins/teamharness"
export AGENTTEAMS_MATRIX_USER_ID="@${WORKER_NAME}:${AGENTTEAMS_MATRIX_DOMAIN}"
export DEEPSEEK_API_KEY="${DSH_LLM_CREDENTIAL}"
if [ "${AGENTTEAMS_YOLO:-}" = "1" ]; then
    export DSH_PERMISSION_MODE="${DSH_PERMISSION_MODE:-danger-full-access}"
fi
unset DSH_LLM_CREDENTIAL

log "Pulling controller-projected runtime state"
RETRY=0
RUNTIME_DOWNLOAD="${RUNTIME_CONFIG}.download"
until mc mirror "${REMOTE_WORKER}/runtime/" "${RUNTIME_DIR}/" --overwrite --exclude 'runtime.yaml' >/dev/null 2>&1 \
    && (umask 077; mc cat "${REMOTE_WORKER}/runtime/runtime.yaml" > "${RUNTIME_DOWNLOAD}") \
    && "${TEAMHARNESS_PYTHON}" /opt/agentteams/scripts/runtime_env.py validate "${RUNTIME_DOWNLOAD}"; do
    RETRY=$((RETRY + 1))
    if [ "${RETRY}" -ge 12 ]; then
        rm -f "${RUNTIME_DOWNLOAD}"
        log "ERROR: runtime state is unavailable after ${RETRY} attempts"
        exit 1
    fi
    sleep 5
done
mv -f "${RUNTIME_DOWNLOAD}" "${RUNTIME_CONFIG}"

export TEAMHARNESS_DSH_MODEL="$(python3 /opt/agentteams/scripts/runtime_env.py model "${RUNTIME_CONFIG}" "${TEAMHARNESS_DSH_MODEL:-deepseek-v4-flash}")"
# Your bridge resolves the current projected gateway per turn; preserve an
# explicit DEEPSEEK_BASE_URL override instead of freezing the initial route.

mkdir -p "${DSH_HOME}"
# Preserve controller-installed plugins and profile patches. Only the bundled
# adapter belongs to the image: stale runner code cannot resume DSH 0.3 sessions.
python3 - /opt/agentteams/dsh-template "${DSH_HOME}" <<'PY'
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

template, home = map(Path, sys.argv[1:])
adapter = template / 'profiles/headless/node_modules/agentteams-teamharness-dsh'
for source in template.rglob('*'):
    target = home / source.relative_to(template)
    if source.is_dir() and not source.is_symlink():
        if target.is_symlink():
            raise RuntimeError(f'Cannot seed a DSH profile through a symlink: {target}')
        target.mkdir(exist_ok=True)
    elif source.parent == adapter or not os.path.lexists(target):
        # Replace the directory entry, never a linked pnpm store file.
        with tempfile.TemporaryDirectory(dir=target.parent) as temp:
            staged = Path(temp) / source.name
            shutil.copy2(source, staged, follow_symlinks=False)
            os.replace(staged, target)

# pnpm refuses to modify an existing installation if HOME now selects a
# different store. Only migrate the previous image's default hoisted profile.
profile = home / 'profiles/headless'
workspace = profile / 'pnpm-workspace.yaml'
modules = profile / 'node_modules/.modules.yaml'
old_store = '/root/.local/share/pnpm/store'
if workspace.is_file() and modules.is_file() and not (workspace.is_symlink() or modules.is_symlink()):
    config = workspace.read_text()
    if config.split() == ['packages:', '-', '.', 'nodeLinker:', 'hoisted', 'autoInstallPeers:', 'false']:
        try:
            metadata = json.loads(modules.read_text())
        except ValueError:
            metadata = {}
        if isinstance(metadata, dict) and metadata.get('storeDir') == old_store + '/v11':
            with tempfile.TemporaryDirectory(dir=profile) as temp:
                staged = Path(temp) / workspace.name
                # Match the image's offline install policy without overriding
                # a worker-customized workspace or a custom build argument.
                defaults = template / 'profiles/headless/pnpm-workspace.yaml'
                policy = [line for line in defaults.read_text().splitlines()
                          if line.startswith('minimumReleaseAge: ')]
                staged.write_text('\n'.join([config.rstrip(), 'storeDir: ' + old_store, *policy, '']))
                os.replace(staged, workspace)
PY
# Keep the legacy file:/tmp/adapter-pack/ spec resolvable for profiles seeded
# by older images: recreate the scratch location from the stable in-image
# copy on every startup.
mkdir -p /tmp/adapter-pack
cp -f /opt/agentteams/adapter-pack/*.tgz /tmp/adapter-pack/ 2>/dev/null || true
mkdir -p "${DSH_HOME}/sessions" "${TEAMHARNESS_WORKSPACE}"
if ! PYTHONPATH=/opt/agentteams/scripts/lib python3 -c 'from task_recovery import enabled; raise SystemExit(not enabled())' && jq -e 'any((.rooms // {})[]; .ready == true)' "${RUNTIME_DIR}/matrix-bridge-state.json" >/dev/null 2>&1; then
    log "Restoring required DeepSeek Harness sessions"
    RETRY=0
    until mc mirror "${REMOTE_WORKER}/.dsh/sessions/" "${DSH_HOME}/sessions/" --overwrite >/dev/null 2>&1; do
        RETRY=$((RETRY + 1))
        if [ "${RETRY}" -ge 12 ]; then
            log "ERROR: persisted DeepSeek Harness sessions are unavailable after ${RETRY} attempts"
            exit 1
        fi
        sleep 5
    done
else
    mc mirror "${REMOTE_WORKER}/.dsh/sessions/" "${DSH_HOME}/sessions/" --overwrite >/dev/null 2>&1 || true
fi

# T-54 FileSync equivalent: worker workspace -> S3 (local authoritative) and
# governance files (SOUL/AGENTS/HEARTBEAT) S3 -> workspace when missing.
# Best-effort; the MCP filesync tool stays the on-demand path for shared/.
if [ "${AGENTTEAMS_DSH_FILESYNC:-true}" != "false" ] && [ -n "${AGENTTEAMS_STORAGE_PREFIX:-}" ]; then
    # Restore on a fresh volume only: an existing workspace stays
    # local-authoritative, so a recreated worker gets its files back without
    # overwriting anything that survived the restart.
    if [ -z "$(find "${TEAMHARNESS_WORKSPACE}" -type f -print -quit 2>/dev/null)" ]; then
        mc mirror --overwrite --quiet "${REMOTE_WORKER}/workspace/" "${TEAMHARNESS_WORKSPACE}/" >/dev/null 2>&1 || true
    fi
    (
        while true; do
            mc mirror --overwrite --quiet "${TEAMHARNESS_WORKSPACE}/" "${REMOTE_WORKER}/workspace/" >/dev/null 2>&1 || true
            for governance_file in SOUL.md AGENTS.md HEARTBEAT.md; do
                if [ ! -f "${TEAMHARNESS_WORKSPACE}/${governance_file}" ]; then
                    mc cp --quiet "${REMOTE_WORKER}/${governance_file}" "${TEAMHARNESS_WORKSPACE}/${governance_file}" >/dev/null 2>&1 || true
                fi
            done
            # Fail-open governance audit marker: writes/prints only on a state
            # change (see shared/lib/governance_status.py); stderr stays visible.
            python3 /opt/agentteams/scripts/lib/governance_status.py \
                --workspace "${TEAMHARNESS_WORKSPACE}" \
                --status-file "${WORKER_HOME}/runtime/governance-status.json" \
                --remote "${REMOTE_WORKER}" \
                --runtime deepseek-harness --worker "${WORKER_NAME}" >/dev/null || true
            sleep "${AGENTTEAMS_DSH_FILESYNC_INTERVAL_SEC:-5}"
        done
    ) &
fi

agentteams-dsh --dump-config >/dev/null
log "DeepSeek Harness profile ready; starting Matrix channel loop"
export PYTHONPATH="/opt/agentteams/scripts/lib${PYTHONPATH:+:${PYTHONPATH}}"
python3 /opt/agentteams/scripts/lib/agentteams_receipts.py serve --runtime deepseek --workspace "${WORKER_HOME}" &
if [ -n "${AGENTTEAMS_STORAGE_PREFIX:-}" ]; then
    python3 /opt/agentteams/scripts/lib/harness_health.py --runtime deepseek-harness --member "${AGENTTEAMS_WORKER_NAME}" --parent "$$" &
fi
exec python3 /opt/agentteams/scripts/matrix_bridge.py
