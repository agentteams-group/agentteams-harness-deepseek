include versions.env

IMAGE ?= ghcr.io/agentteams-group/agentteams-harness-deepseek
VERSION ?= dev
PLATFORMS ?= linux/amd64,linux/arm64
AT_SOURCE ?= https://github.com/agentscope-ai/AgentTeams.git\#$(AT_REF)
SHARED_CONTEXT ?= $(AT_SOURCE):shared/lib
TEAMHARNESS_CONTEXT ?= $(AT_SOURCE):plugins/teamharness
# Uncommitted ReMe plugin bundle: @agentscope-ai/reme-dsh-plugin 0.1.3,
# built from ReMe commit 0f2f6734. The directory must contain
# agentscope-ai-reme-dsh-plugin-0.1.3-dsh030rc2.tgz
# (SHA-256 eff0a48689c0752ada3ad3da607e294e38734f86c3eaac59f886cdd09201d0e9).
# The default matches the AgentTeamGuide build workspace; override it elsewhere.
REME_PLUGIN_CONTEXT ?= $(abspath $(CURDIR)/../../../../artifacts)
DOCKER_BUILD_ARGS ?=
BUILD_ARGS = --build-context agentteams=$(AT_SOURCE) --build-context shared=$(SHARED_CONTEXT) --build-context teamharness=$(TEAMHARNESS_CONTEXT) --build-context remeplugin=$(REME_PLUGIN_CONTEXT) --build-arg DSH_VERSION=$(DSH_VERSION) $(DOCKER_BUILD_ARGS)

.PHONY: test build push smoke
test:
	npm install --prefix plugins/teamharness/adapters/deepseek-harness --ignore-scripts --no-package-lock --omit=optional
	PYTHONPATH="$(AT_SOURCE)/shared/lib:$(AT_SOURCE)/shared/lib/telemetry:$${PYTHONPATH:-}" python3 -m pytest tests -q
	node --test tests/*.test.mjs

build:
	docker buildx build --pull --load $(BUILD_ARGS) -t $(IMAGE):$(VERSION) .

push:
	docker buildx build --pull --push --platform $(PLATFORMS) $(BUILD_ARGS) -t $(IMAGE):$(VERSION) .

smoke:
	docker run --rm --network none --entrypoint python3 -v "$(CURDIR)/tests:/tests:ro" -e DSH_MODEL_API=openai-completions -e EXPECT_DSH_UPGRADE=1 -e PYTHONPATH=/opt/agentteams/scripts:/opt/agentteams/scripts/lib $(IMAGE):$(VERSION) /tests/harness_upgrade_smoke.py
	docker run --rm --network none --entrypoint python3 -v "$(CURDIR)/tests/git_bundle_smoke.py:/tmp/git_bundle_smoke.py:ro" $(IMAGE):$(VERSION) /tmp/git_bundle_smoke.py
	docker run --rm --entrypoint python3 -e PYTHONPATH=/opt/agentteams/scripts:/opt/agentteams/scripts/lib -v "$(CURDIR)/tests/headless_smoke.py:/tmp/headless_smoke.py:ro" $(IMAGE):$(VERSION) /tmp/headless_smoke.py
	docker run --rm -v "$(CURDIR)/tests/native/session-fixture.mjs:/opt/agentteams/dsh/session-fixture.mjs:ro" --entrypoint node -e AGENTTEAMS_INTERACTIONS_MODULE=/opt/agentteams/plugins/teamharness/adapters/deepseek-harness/matrix-interactions.js -v "$(CURDIR)/tests/native/matrix-interactions.mjs:/opt/agentteams/dsh/test-matrix-interactions.mjs:ro" $(IMAGE):$(VERSION) --test /opt/agentteams/dsh/test-matrix-interactions.mjs
	docker run --rm --entrypoint node -e AGENTTEAMS_INTERACTIONS_MODULE=/opt/agentteams/plugins/teamharness/adapters/deepseek-harness/matrix-interactions.js -v "$(CURDIR)/tests/native/session-fixture.mjs:/opt/agentteams/dsh/session-fixture.mjs:ro" -v "$(CURDIR)/tests/native/matrix-progress.mjs:/opt/agentteams/dsh/test-matrix-progress.mjs:ro" $(IMAGE):$(VERSION) --test /opt/agentteams/dsh/test-matrix-progress.mjs
	docker run --rm --entrypoint node -v "$(CURDIR)/tests/native/recovery-mcp.mjs:/opt/agentteams/dsh/test-recovery-mcp.mjs:ro" $(IMAGE):$(VERSION) --test /opt/agentteams/dsh/test-recovery-mcp.mjs
	# Direct module import needs the runtime peer dependencies normally provided by the DSH loader.
	docker run --rm -v "$(CURDIR)/tests/native/session-fixture.mjs:/opt/agentteams/dsh/session-fixture.mjs:ro" --entrypoint /bin/sh -e AGENTTEAMS_MANAGED_NATIVE_MODULE=/opt/agentteams/dsh-template/profiles/headless/node_modules/agentteams-teamharness-dsh/managed-native.js -v "$(CURDIR)/tests/native/managed-input.mjs:/opt/agentteams/dsh/test-managed-input.mjs:ro" -v "$(CURDIR)/tests/native/sandbox-refusal.mjs:/opt/agentteams/dsh/test-sandbox-refusal.mjs:ro" -e AGENTTEAMS_DSH_PATCH=/opt/agentteams/plugins/teamharness/adapters/deepseek-harness/cordis.patch.yml -v "$(CURDIR)/tests/native/model-protocol.mjs:/opt/agentteams/dsh/test-model-protocol.mjs:ro" -v "$(CURDIR)/tests/native/read-failure.mjs:/opt/agentteams/dsh/test-read-failure.mjs:ro" $(IMAGE):$(VERSION) -ec 'ln -s /opt/agentteams/dsh/node_modules /opt/agentteams/dsh-template/node_modules; exec node --test /opt/agentteams/dsh/test-managed-input.mjs /opt/agentteams/dsh/test-sandbox-refusal.mjs /opt/agentteams/dsh/test-model-protocol.mjs /opt/agentteams/dsh/test-read-failure.mjs'
	docker run --rm -v "$(CURDIR)/tests/native/session-fixture.mjs:/opt/agentteams/dsh/session-fixture.mjs:ro" --network none --entrypoint /bin/sh -e AGENTTEAMS_PUBLIC_TASK_MODULE=/opt/agentteams/dsh-template/profiles/headless/node_modules/agentteams-teamharness-dsh/public-task.js -e AGENTTEAMS_PLUGIN_DIR=/opt/agentteams/plugins/teamharness -v "$(CURDIR)/tests/native/public-task.mjs:/opt/agentteams/dsh/test-public-task.mjs:ro" $(IMAGE):$(VERSION) -ec 'ln -s /opt/agentteams/dsh/node_modules /opt/agentteams/dsh-template/node_modules; exec node --test /opt/agentteams/dsh/test-public-task.mjs'
	docker run --rm --network none --entrypoint /opt/venv/agentteams/bin/python3 -e PYTHONPATH=/opt/agentteams/scripts:/opt/agentteams/scripts/lib -e AGENTTEAMS_PLUGIN_DIR=/opt/agentteams/plugins/teamharness -e AGENTTEAMS_TEST_ADAPTER_SOURCE=/dm/plugins/teamharness/adapters/deepseek-harness -v "$(CURDIR):/dm:ro" $(IMAGE):$(VERSION) /dm/tests/native_trace_smoke.py

	# A real server-returned MCP error is terminal; a lost transport remains unconfirmed.
	docker run --rm --entrypoint /bin/sh -e PYTHONPATH=/opt/agentteams/scripts:/opt/agentteams/scripts/lib -v "$(CURDIR)/tests/native:/opt/agentteams/tests/native:ro" $(IMAGE):$(VERSION) -ec 'ln -s /opt/agentteams/dsh/node_modules /opt/agentteams/node_modules; exec node --test /opt/agentteams/tests/native/mcp-policy.mjs /opt/agentteams/tests/native/mcp-session-recovery.mjs'

direct-control-smoke:
	docker run --rm --entrypoint /opt/venv/agentteams/bin/python3 -v "$(CURDIR)/tests/messages_fixture.py:/tmp/messages_fixture.py:ro" -v "$(CURDIR)/tests/direct_control_smoke.py:/tmp/direct_control_smoke.py:ro" -e PYTHONPATH=/opt/agentteams/scripts:/opt/agentteams/scripts/lib $(IMAGE):$(VERSION) /tmp/direct_control_smoke.py steer
	docker run --rm --entrypoint /opt/venv/agentteams/bin/python3 -v "$(CURDIR)/tests/messages_fixture.py:/tmp/messages_fixture.py:ro" -v "$(CURDIR)/tests/direct_control_smoke.py:/tmp/direct_control_smoke.py:ro" -e PYTHONPATH=/opt/agentteams/scripts:/opt/agentteams/scripts/lib $(IMAGE):$(VERSION) /tmp/direct_control_smoke.py stop
