# agentteams-harness-deepseek

DeepSeek Harness runtime integration for [AgentTeams](https://github.com/agentscope-ai/AgentTeams).

Native approvals and `ask_user_question` use inline Dashboard cards. Approval
decisions are bound to the original human, room and request; the native session's
`approval/decided` event produces the final receipt. Question answers preserve
question IDs, multiple selections and custom text. `DSH_PERMISSION_MODE` keeps
its existing default; use `workspace-write` when testing interactive escalation.
`make smoke` exercises the pinned approval and question services.
Migrated from `deepseek-harness/` and `plugins/teamharness/adapters/deepseek-harness/`
at AgentTeams commit `67c8e807c4d210537b753f8121710181825bdfac` (Apache-2.0).

This experimental harness supports Manager, Worker and Team Leader roles using
the same image and the declared member role. It preserves
the pinned `@deepseek-ai/dsh@0.3.0-rc.4` dependency overrides (the 0.3.0 line
carries the streamed tool-call ID fix upstream). Manager private rooms use the saved DM policy and verified
room membership, including additional authorized Human accounts.

The native output budget defaults to 16,384 tokens. Set the existing
`AGENTTEAMS_MODEL_MAX_TOKENS` environment variable to the selected model's
supported budget when a reasoning model needs more room; reasoning tokens count
toward that limit. Native output truncation is reported as a failure, never a
successful Task submission. An assigned Task may continue once in the saved native session, using verified
results and existing files to finish its next step. This requires all recorded
operations to have confirmed outcomes. An unknown write remains fenced.

## Build and test

Docker BuildKit is required. Shared environment scripts and the common
TeamHarness bundle are fetched from the commit pinned in `versions.env`;
the DeepSeek adapter in this repository is overlaid on that bundle.

```sh
make test
make build
make smoke
```

The DSH worker template also ships the pinned ReMe memory plugin
(`@agentscope-ai/reme-dsh-plugin` 0.1.3, built from ReMe commit `0f2f6734`).
Its tarball is not committed; the build receives it through the `remeplugin`
BuildKit context. Point `REME_PLUGIN_CONTEXT` at the directory containing
`agentscope-ai-reme-dsh-plugin-0.1.3-dsh030rc2.tgz` (SHA-256
`eff0a48689c0752ada3ad3da607e294e38734f86c3eaac59f886cdd09201d0e9`); the
Makefile default matches the AgentTeamGuide build workspace. The Dockerfile
verifies that checksum, installs the plugin into the headless template profile
next to the TeamHarness adapter, and asserts its bundle and resolved
`reme-memory-scope`/`reme-memory` rows are present.

```sh
make build REME_PLUGIN_CONTEXT=/abs/path/to/artifacts
```

Unit tests need Python 3.11+ and Node.js 22+ and use no model credentials.
The image smoke test runs the real packaged DSH CLI with a deterministic
local model fixture, including tool execution and session continuation.

To develop against local shared dependencies:

```sh
make build SHARED_CONTEXT=../AgentTeams/shared/lib \
  TEAMHARNESS_CONTEXT=../AgentTeams/plugins/teamharness
```

Version tags (`v*`) publish amd64/arm64 images to
`ghcr.io/agentteams-group/agentteams-harness-deepseek` after unit and image
smoke tests. `make push VERSION=v0.1.0` publishes manually after registry login.
No release tag is created as part of the source migration.

## Layout and ownership

- `scripts/`: Matrix bridge, room sessions, workspace sync and entrypoint.
- `plugins/teamharness/adapters/deepseek-harness/`: DSH-native adapter.
- `tests/`: runtime unit tests, packaged CLI smoke and optional live checks.

Controller, CRDs, Helm, installers, role templates and the shared TeamHarness
bundle remain in AgentTeams. This repository owns runtime code and packaging.
The main repository must consume the pinned harness revision before its builds
switch to this source.

Startup retains the existing `AGENTTEAMS_WORKER_NAME`, `AGENTTEAMS_FS_*`,
`AGENTTEAMS_RUNTIME`, Matrix identity and per-worker object storage contract.
Finish active turns and sync workspace state before replacing an image.

The PowerShell compatibility probes require a built DSH checkout and a full
TeamHarness bundle (from the pinned AgentTeams source) alongside the adapter.
Live Kubernetes checks in `tests/k8s_lifecycle_smoke.ps1` and
`tests/team_e2e_smoke.ps1` require an existing stack and model credentials;
unit/image smoke tests do not claim to verify that live environment.

Managed gateway models whose alias starts with `gpt-` default to the Responses
API. Other projected gateway models use Chat Completions. The managed profile
uses `dsh-llm-pi-ai` for both routes. Set `DSH_MODEL_API` to `openai-responses`
or `openai-completions` to select one explicitly. Native DeepSeek endpoints
use the Messages API in DSH 0.3. If you set `DEEPSEEK_BASE_URL` directly for a
Chat Completions server, also set `DSH_MODEL_API=openai-completions`.

Task turns have no implicit one-hour Harness deadline. Set `AGENTTEAMS_DSH_TASK_TIMEOUT_SECONDS` only when you explicitly want a wall-clock limit. Temporary Controller unavailability during control polling defers that lookup; a confirmed stop, ownership change or configured timeout still terminates and reaps the owned native process group.
