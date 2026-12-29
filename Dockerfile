ARG HIGRESS_REGISTRY=higress-registry.cn-hangzhou.cr.aliyuncs.com
ARG AGENTTEAMS_CONTROLLER_IMAGE=higress-registry.cn-hangzhou.cr.aliyuncs.com/agentteams/agentteams-controller:v1.2.6

FROM ${HIGRESS_REGISTRY}/higress/mc:20260216 AS mc

FROM ${AGENTTEAMS_CONTROLLER_IMAGE} AS controller

# Build the public CLI from the same pinned Core as the protocol assets.
FROM higress-registry.cn-hangzhou.cr.aliyuncs.com/higress/golang:1.26-alpine AS public-cli
WORKDIR /build
COPY --from=agentteams /agentteams-controller/ ./
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 go build -o /out/agt ./cmd/agt && /out/agt assistant --help > /dev/null && /out/agt time --help > /dev/null

FROM node:24-bookworm-slim

ARG DSH_VERSION=0.3.0-rc.4
ARG NODE_MIN_VERSION=24.24.0
ARG PNPM_STORE_DIR=/opt/agentteams/pnpm-store
ARG PNPM_MINIMUM_RELEASE_AGE=0
ARG ADAPTER_PACK_DIR=/opt/agentteams/adapter-pack
# Reject a stale/floating Node or a non-24 major, and enforce the 2026-12-09 security floor.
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
# Pin the Cordis service versions that DSH 0.3.0 was built against: its
# compatible ranges move the loader/HMR service APIs, so a stale snapshot
# breaks dsh-app-boot at import time.
RUN npm install --global "pnpm@11.7.0" \
    && npm install --prefix /opt/agentteams/dsh --omit=dev "@deepseek-ai/dsh@${DSH_VERSION}" \
    && ln -s /opt/agentteams/dsh/node_modules/.bin/dsh /usr/local/bin/dsh \
    && npm cache clean --force

# DSH 0.3.0 fixed the streamed tool-call ID overwrite upstream: the request
# serializer now keeps the call ids of empty tool results, so the 0.1.x shim
# no longer applies and is dropped on this line.

# Stage large MCP results as workspace files before returning them to DSH.
COPY scripts/patch-native-mcp.py /opt/agentteams/scripts/patch-native-mcp.py
RUN python3 /opt/agentteams/scripts/patch-native-mcp.py /opt/agentteams/dsh
COPY scripts/patch-workspace-prompt.py /opt/agentteams/scripts/patch-workspace-prompt.py
RUN python3 /opt/agentteams/scripts/patch-workspace-prompt.py /opt/agentteams/dsh

COPY --from=teamharness . /opt/agentteams/plugins/teamharness/
COPY plugins/teamharness/adapters/deepseek-harness/ /opt/agentteams/plugins/teamharness/adapters/deepseek-harness/
# Pin the pnpm store outside $HOME: the image builds the profile as root, while
# the worker runs with HOME=/root/agentteams-fs/agents/<worker>; pnpm refuses a
# store recorded under a different HOME (ERR_PNPM_UNEXPECTED_STORE). The
# profile pnpm-workspace.yaml is the effective config source and is copied to
# workers by the entrypoint; minimumReleaseAge is pinned because the worker
# network namespace has no registry route and pnpm 11 defaults it to 1440m.
#
# Keep the adapter tarball at a stable path inside the image instead of deleting
# it: the template profile records that path in package.json, and deleting the
# tarball makes every later whole-tree re-resolution fail with ENOENT.
#
# The ReMe memory plugin is not committed: the Makefile passes the directory
# holding the pinned tarball as the BuildKit named context `remeplugin`
# (REME_PLUGIN_CONTEXT). Provenance: agentscope-ai/ReMe commit 0f2f6734,
# @agentscope-ai/reme-dsh-plugin 0.1.3. The checksum pins the tested tarball.
ARG REME_PLUGIN_VERSION=0.1.3
ARG REME_PLUGIN_FILE=agentscope-ai-reme-dsh-plugin-0.1.3-dsh030rc2.tgz
ARG REME_PLUGIN_SHA256=eff0a48689c0752ada3ad3da607e294e38734f86c3eaac59f886cdd09201d0e9
COPY --from=remeplugin ${REME_PLUGIN_FILE} ${ADAPTER_PACK_DIR}/
RUN echo "${REME_PLUGIN_SHA256}  ${ADAPTER_PACK_DIR}/${REME_PLUGIN_FILE}" | sha256sum -c - \
    && mkdir -p /opt/agentteams/dsh-template/profiles/headless "$PNPM_STORE_DIR" "${ADAPTER_PACK_DIR}" \
    && printf 'packages:\n  - "."\nnodeLinker: hoisted\nautoInstallPeers: false\nstoreDir: %s\nminimumReleaseAge: %s\n' "$PNPM_STORE_DIR" "$PNPM_MINIMUM_RELEASE_AGE" > /opt/agentteams/dsh-template/profiles/headless/pnpm-workspace.yaml \
    && DSH_HOME=/opt/agentteams/dsh-template pnpm --dir /opt/agentteams/plugins/teamharness/adapters/deepseek-harness pack --pack-destination "${ADAPTER_PACK_DIR}" \
    && DSH_HOME=/opt/agentteams/dsh-template dsh plugin --profile headless add "${ADAPTER_PACK_DIR}"/agentteams-teamharness-dsh-*.tgz \
    && DSH_HOME=/opt/agentteams/dsh-template dsh plugin --profile headless add "${ADAPTER_PACK_DIR}/${REME_PLUGIN_FILE}" \
    && cmp /opt/agentteams/plugins/teamharness/adapters/deepseek-harness/managed-native.js /opt/agentteams/dsh-template/profiles/headless/node_modules/agentteams-teamharness-dsh/managed-native.js \
    && grep -q "storeDir: ${PNPM_STORE_DIR}" /opt/agentteams/dsh-template/profiles/headless/pnpm-workspace.yaml \
    && grep -q "file:${ADAPTER_PACK_DIR}/" /opt/agentteams/dsh-template/profiles/headless/package.json \
    && grep -q "${PNPM_STORE_DIR}/v11" /opt/agentteams/dsh-template/profiles/headless/node_modules/.modules.yaml \
    && jq -e '.dependencies | has("@agentscope-ai/reme-dsh-plugin")' /opt/agentteams/dsh-template/profiles/headless/package.json >/dev/null \
    && jq -e '(.dsh.profile.bundles // []) | index("@agentscope-ai/reme-dsh-plugin") != null' /opt/agentteams/dsh-template/profiles/headless/package.json >/dev/null \
    && test "$(jq -r .version /opt/agentteams/dsh-template/profiles/headless/node_modules/@agentscope-ai/reme-dsh-plugin/package.json)" = "${REME_PLUGIN_VERSION}" \
    && DSH_HOME=/opt/agentteams/dsh-template dsh --profile headless --dump-config > /tmp/headless-config.yml \
    && grep -q 'id: reme-memory-scope' /tmp/headless-config.yml \
    && grep -q 'id: reme-memory' /tmp/headless-config.yml \
    && rm -f /tmp/headless-config.yml

# Retained 0.1.x profiles record this absolute store path. Reuse the image's
# populated store so offline plugin changes can resolve adapter dependencies.
RUN if [ "$PNPM_STORE_DIR" != /root/.local/share/pnpm/store ]; then \
        mkdir -p /root/.local/share/pnpm && ln -sT "$PNPM_STORE_DIR" /root/.local/share/pnpm/store; \
    fi && test -d /root/.local/share/pnpm/store/v11

COPY scripts/deepseek-harness-worker-entrypoint.sh /opt/agentteams/scripts/deepseek-harness-worker-entrypoint.sh
COPY scripts/agent-tools-path.sh /etc/profile.d/agent-tools-path.sh
COPY scripts/agentteams-dsh /usr/local/bin/agentteams-dsh
COPY scripts/bridge_state.py /opt/agentteams/scripts/bridge_state.py
COPY scripts/assistant_topics.py /opt/agentteams/scripts/assistant_topics.py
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
    /opt/agentteams/agent/skills/worker-management/scripts/safe-extract-worker-skill.py \
    /opt/agentteams/agent/skills/worker-management/scripts/push-worker-skills.sh \
    /opt/agentteams/agent/skills/worker-management/scripts/
COPY --from=agentteams /manager/agent/skills/worker-management/references/skills-management.md /opt/agentteams/agent/skills/worker-management/references/

COPY health_adapter.py /opt/agentteams/health_adapter.py
RUN printf '#!/bin/sh\nexec /opt/venv/agentteams/bin/python3 /opt/agentteams/health_adapter.py "$@"\n' > /opt/agentteams/harness-health \
    && chmod 0755 /opt/agentteams/harness-health

ENV AGENTTEAMS_WORKER_SKILL_HOT_RELOAD=1
LABEL io.agentteams.harness.prompt-source="workspace-v1" \
      io.agentteams.reme-plugin.version="0.1.3" \
      io.agentteams.reme-plugin.source="agentscope-ai/ReMe@0f2f6734" \
      io.agentteams.reme-plugin.sha256="eff0a48689c0752ada3ad3da607e294e38734f86c3eaac59f886cdd09201d0e9"
ENTRYPOINT ["/usr/bin/tini", "--", "/opt/agentteams/scripts/deepseek-harness-worker-entrypoint.sh"]
