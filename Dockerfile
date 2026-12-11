ARG HIGRESS_REGISTRY=higress-registry.cn-hangzhou.cr.aliyuncs.com
ARG AGENTTEAMS_CONTROLLER_IMAGE=higress-registry.cn-hangzhou.cr.aliyuncs.com/agentteams/agentteams-controller:v1.2.6

FROM ${HIGRESS_REGISTRY}/higress/mc:20260216 AS mc

FROM ${AGENTTEAMS_CONTROLLER_IMAGE} AS controller

# Build the public CLI from the same pinned Core as the protocol assets.
FROM higress-registry.cn-hangzhou.cr.aliyuncs.com/higress/golang:1.26-alpine AS public-cli
WORKDIR /build
COPY --from=agentteams /agentteams-controller/ ./
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 go build -o /out/agt ./cmd/agt && /out/agt assistant --help > /dev/null

FROM node:24-bookworm-slim

ARG DSH_VERSION=0.1.1-rc.2
ARG NODE_MIN_VERSION=24.22.1
# Reject a stale/floating Node or a non-24 major, and enforce the 2026-10-21 floor.
# The base tag is floating; use docker build --pull to refresh it.
RUN node -e 'const requiredMajor=24; const [a,b,c]=process.versions.node.split(".").map(Number); const [x,y,z]=process.argv[1].split(".").map(Number); if (a!==requiredMajor || a<x || (a===x&&b<y) || (a===x&&b===y&&c<z)) { console.error(`Node ${process.versions.node} is not Node ${requiredMajor}.x >= ${process.argv[1]}`); process.exit(1) }' "${NODE_MIN_VERSION}"


RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        jq \
        python3 \
        python3-venv \
        tini \
        tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY --from=mc /usr/bin/mc /usr/local/bin/mc.bin
COPY --from=shared . /opt/agentteams/scripts/lib/
RUN python3 -m venv /opt/venv/agentteams \
    && /opt/venv/agentteams/bin/pip install --no-cache-dir -r /opt/agentteams/scripts/lib/telemetry/requirements.txt openai==2.54.0
ENV PATH="/opt/venv/agentteams/bin:${PATH}" \
    TEAMHARNESS_PYTHON=/opt/venv/agentteams/bin/python3
COPY --from=public-cli /out/agt /usr/local/bin/agt

COPY package.json /opt/agentteams/dsh/package.json
# Keep rc.2's Cordis services at its tested source snapshot versions.
# Newer compatible-range packages changed the loader/HMR service APIs.
RUN npm install --global "pnpm@11.7.0" \
    && npm install --prefix /opt/agentteams/dsh --omit=dev "@deepseek-ai/dsh@${DSH_VERSION}" \
    && ln -s /opt/agentteams/dsh/node_modules/.bin/dsh /usr/local/bin/dsh \
    && npm cache clean --force

# rc.2 overwrites a streamed tool ID with empty continuation deltas. Keep
# the earlier ID so tool results remain valid when sessions are restored.
RUN python3 - <<'PY'
from pathlib import Path
path = Path('/opt/agentteams/dsh/node_modules/@deepseek-ai/dsh-llm-deepseek/lib/index.js')
source = path.read_text()
old = 'if (call.id !== void 0) block.callId = call.id;'
assert source.count(old) == 1, 'Revalidate the DSH tool-call ID compatibility fix'
path.write_text(source.replace(old, 'if (call.id) block.callId = call.id;'))
PY

# rc.2 turns server-returned isError into an untyped exception, losing its terminal origin.
COPY scripts/patch-native-mcp.py /opt/agentteams/scripts/patch-native-mcp.py
RUN python3 /opt/agentteams/scripts/patch-native-mcp.py /opt/agentteams/dsh
COPY scripts/patch-workspace-prompt.py /opt/agentteams/scripts/patch-workspace-prompt.py
RUN python3 /opt/agentteams/scripts/patch-workspace-prompt.py /opt/agentteams/dsh

COPY --from=teamharness . /opt/agentteams/plugins/teamharness/
COPY plugins/teamharness/adapters/deepseek-harness/ /opt/agentteams/plugins/teamharness/adapters/deepseek-harness/
# Pin the pnpm store outside $HOME. The profile pnpm-workspace.yaml is the
# effective config source (copied to workers by the entrypoint): pnpm records
# the store in node_modules/.modules.yaml at install time and refuses to run
# against a store recorded under a different HOME (ERR_PNPM_UNEXPECTED_STORE).
# The image builds the profile as root, while workers run with
# HOME=/root/agentteams-fs/agents/<worker>, so an unpinned store makes every
# controller-driven plugin install/remove fail at runtime.
#
# Keep the adapter tarball at a stable path inside the image instead of deleting
# it: the template profile references it through a file: spec in package.json,
# and a deleted tarball makes every later whole-tree re-resolution fail with
# ENOENT. Installing from the stable path also records the stable path as the
# spec, so no follow-up rewrite is needed.
ARG PNPM_STORE_DIR=/opt/agentteams/pnpm-store
ARG ADAPTER_PACK_DIR=/opt/agentteams/adapter-pack
RUN mkdir -p /opt/agentteams/dsh-template/profiles/headless "${ADAPTER_PACK_DIR}" \
    && printf 'storeDir: %s\n' "${PNPM_STORE_DIR}" > /opt/agentteams/dsh-template/profiles/headless/pnpm-workspace.yaml \
    && DSH_HOME=/opt/agentteams/dsh-template pnpm --dir /opt/agentteams/plugins/teamharness/adapters/deepseek-harness pack --pack-destination "${ADAPTER_PACK_DIR}" \
    && DSH_HOME=/opt/agentteams/dsh-template dsh plugin --profile headless add "${ADAPTER_PACK_DIR}"/*.tgz \
    && cmp /opt/agentteams/plugins/teamharness/adapters/deepseek-harness/managed-native.js /opt/agentteams/dsh-template/profiles/headless/node_modules/agentteams-teamharness-dsh/managed-native.js \
    && grep -q "storeDir: ${PNPM_STORE_DIR}" /opt/agentteams/dsh-template/profiles/headless/pnpm-workspace.yaml \
    && grep -q "file:${ADAPTER_PACK_DIR}/" /opt/agentteams/dsh-template/profiles/headless/package.json \
    && grep -q "${PNPM_STORE_DIR}/v11" /opt/agentteams/dsh-template/profiles/headless/node_modules/.modules.yaml

COPY scripts/deepseek-harness-worker-entrypoint.sh /opt/agentteams/scripts/deepseek-harness-worker-entrypoint.sh
COPY scripts/agent-tools-path.sh /etc/profile.d/agent-tools-path.sh
COPY scripts/agentteams-dsh /usr/local/bin/agentteams-dsh
COPY scripts/bridge_state.py /opt/agentteams/scripts/bridge_state.py
COPY scripts/matrix_channel.py /opt/agentteams/scripts/matrix_channel.py
COPY scripts/matrix_bridge.py /opt/agentteams/scripts/matrix_bridge.py
COPY scripts/protected_dsh.py /opt/agentteams/scripts/protected_dsh.py
COPY scripts/runtime_env.py /opt/agentteams/scripts/runtime_env.py

RUN chmod +x /opt/agentteams/scripts/lib/mc-wrapper.sh \
        /opt/agentteams/scripts/deepseek-harness-worker-entrypoint.sh \
        /opt/agentteams/scripts/matrix_bridge.py \
        /opt/agentteams/scripts/runtime_env.py \
        /usr/local/bin/agentteams-dsh \
    && ln -sf /opt/agentteams/scripts/lib/mc-wrapper.sh /usr/local/bin/mc \
    && mkdir -p /root/agentteams-fs/agents

WORKDIR /root/agentteams-fs/agents
EXPOSE 8088
COPY --from=controller \
    /opt/agentteams/agent/skills/worker-management/scripts/install-worker-skill.sh \
    /opt/agentteams/agent/skills/worker-management/scripts/safe-extract-worker-skill.py \
    /opt/agentteams/agent/skills/worker-management/scripts/push-worker-skills.sh \
    /opt/agentteams/agent/skills/worker-management/scripts/

COPY health_adapter.py /opt/agentteams/health_adapter.py
RUN printf '#!/bin/sh\nexec /opt/venv/agentteams/bin/python3 /opt/agentteams/health_adapter.py "$@"\n' > /opt/agentteams/harness-health \
    && chmod 0755 /opt/agentteams/harness-health

ENV AGENTTEAMS_WORKER_SKILL_HOT_RELOAD=1
LABEL io.agentteams.harness.prompt-source="workspace-v1"
ENTRYPOINT ["/usr/bin/tini", "--", "/opt/agentteams/scripts/deepseek-harness-worker-entrypoint.sh"]
