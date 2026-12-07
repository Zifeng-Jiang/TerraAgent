# TerraAgent Architecture

This document is the source of truth for the standalone TerraAgent runtime.

## 1. Scope

TerraAgent is a multi-user Agent-as-a-Service runtime for Earth observation and
remote-sensing workflows. The runtime is a single product and a single code
path: there is no legacy/alternate agent mode and no Boolean switch that
selects between implementations.

This refactor must preserve the currently active TerraAgent capabilities:

- WebSocket gateway and WebUI streaming, reasoning, progress, and HITL;
- per-user and per-chat data isolation;
- sandbox filesystem, Python, and shell tools;
- public datasets and user/public/bundled skills;
- MCP clients with trusted per-request identity headers;
- main-agent and sub-agent execution through one runner abstraction;
- critic checks, model presets, provider fallback, retry, and redaction;
- uploads, vision/text/path attachment modes, media replay, and transcripts;
- session persistence, session consolidation, and Session Archive injection;
- durable Goal/long-task state.

The following are explicitly out of scope and must not be registered at
runtime:

- Dream processing or Dream schedules;
- user-level `MEMORY.md`;
- user-level conversation-history memory queues;
- `memory/history.jsonl` and `.dream_cursor`;
- Dream Git history and Dream commands.

## 2. Package and runtime shape

The Python distribution is `terraagent-ai`, the import package is
`terraagent`, and the CLI is `terraagent`.

The intended module ownership is:

```text
terraagent/
├── agent/          # TerraAgentLoop, TerraAgentRunner, sub-agents, context
├── profile/        # per-user SOUL.md and USER.md repository/tool
├── session/        # sessions, consolidation, Session Archive
├── sandbox/        # sandbox-runner client/service and sandbox tools
├── gateway/        # WebSocket, upload, media, transcript ingress
├── tools/
├── providers/
├── skills/
└── config/
```

Core public names use TerraAgent terminology:

- `TerraAgent`
- `TerraAgentLoop`
- `TerraAgentRunner`
- `TerraAgentRunSpec`
- `TerraAgentRunResult`
- `TerraAgentSubagentManager`
- `TerraAgentContextBuilder`
- `TerraAgentSessionManager`
- `TerraAgentSessionConsolidator`
- `TerraAgentSessionArchiveStore`
- `TerraAgentProfileRepository`
- `TerraAgentClient` in the WebUI
- `TerraAgentConfig` at the configuration root

Generic helper/value types may retain generic names when they are not public
product abstractions. Runtime compatibility aliases for the former package,
CLI, headers, environment variables, or classes are not allowed.

## 3. Runner boundaries

`TerraAgentRunner` and `sandbox-runner` are different components.

`TerraAgentRunner` owns the LLM/tool iteration loop. It receives a run spec,
calls the provider, dispatches registered tools, handles injections/HITL, and
returns a run result. It never opens host user-data paths.

The TerraAgent `sandbox-runner` is the only service that owns host user-data
filesystem access. It validates trusted identity, resolves the user/session
layout, performs internal state operations, and starts ephemeral tool
sandboxes. The terra-agent/gateway container has no user-data bind mount.

There are two deliberately different sandbox-runner interfaces:

1. **Model-facing tools** such as `read_file`, `edit_file`, `exec_python`, and
   `exec_shell` are included in the LLM tool schema. Model arguments are
   untrusted. sandbox-runner executes these operations in an ephemeral sandbox
   and limits them to the current chat plus explicitly shared read-only roots.
2. **sandbox-runner internal RPCs** are called only by trusted TerraAgent
   modules such as the profile repository, session manager, gateway, and
   transcript store. They are absent from the LLM tool schema. Each operation
   has a narrow typed contract and validates identity and path class again in
   sandbox-runner; it is not a generic privileged filesystem tool.

Internal RPC execution in the sandbox-runner process and model-tool execution
inside an ephemeral sandbox therefore share one data-plane owner but have
different trust and exposure rules. Neither interface allows
`TerraAgentRunner` to open a host user-data path.

## 4. User and session layout

For trusted `sender_id` and `chat_id`, sandbox-runner resolves:

```text
data_root/
├── public/
│   ├── datasets/
│   └── skills/
└── users/
    └── uid_{sender_id}/
        ├── SOUL.md
        ├── USER.md
        ├── skills/
        └── sessions/
            └── {chat_id}/
                ├── data/
                ├── assets/
                ├── work/
                ├── tmp/
                ├── tool_results/
                └── history/
                    ├── agent.jsonl
                    ├── transcript.jsonl
                    ├── history.jsonl
                    └── .cursor
```

Model-facing filesystem tools are limited to the current chat plus the
documented shared skill/dataset roots. Session `history/`, `tool_results/`,
user profile files, and all internal state remain unavailable through normal
filesystem/shell tools.

## 5. Session continuity (not long-term memory)

`TerraAgentSessionConsolidator` preserves the existing token-pressure,
replay-window, and optional idle-compaction behavior. Evicted messages are
summarized into the current chat's
`sessions/{chat_id}/history/history.jsonl` through sandbox-runner internal
operations. `TerraAgentContextBuilder` injects a bounded `# Session Archive`
for that chat.

No summary is copied into a user-level memory queue. No Dream cursor exists.
This session mechanism must not be described or exposed as cross-chat
long-term memory.

## 6. Per-user profile

Each user has two mutable profile documents:

- `SOUL.md`: user-specific interaction style and tone preferences;
- `USER.md`: stable user facts, durable preferences, and explicit corrections.

Packaged templates are immutable initialization defaults. On first access,
sandbox-runner performs an idempotent create-if-missing initialization under
`users/uid_{sender_id}/`. Existing profile files are never overwritten during
an image upgrade.

The read path is:

```text
TerraAgentContextBuilder
  -> TerraAgentProfileRepository
  -> TerraAgentSandboxClient
  -> sandbox-runner internal RPC
  -> users/uid_{sender_id}/SOUL.md or USER.md
```

The main agent alone receives the model-facing `update_user_profile` tool.
Sub-agents do not. The tool accepts a target enum (`soul` or `user`) and exact
`old_text`/`new_text`; it never accepts a sender ID or arbitrary path. Trusted
identity is taken only from `TerraAgentRunContext`. Actual profile storage is
always performed by the typed `ensure_user_profile`, `read_user_profile`, and
`edit_user_profile` sandbox-runner internal RPCs; the general model-facing
`edit_file` tool cannot access these files.

The write path is:

```text
TerraAgentRunner
  -> update_user_profile
  -> TerraAgentProfileRepository
  -> TerraAgentSandboxClient
  -> sandbox-runner internal RPC
  -> atomic edit of the current user's profile
```

The main agent may update a profile only for explicit/stable facts,
preferences, corrections, or requested interaction style. It must not store
temporary task state, inferred sensitive facts, secrets, raw conversation,
tool output, or project working context. Edits are minimal and conflict-aware.

sandbox-runner enforces:

- target allow-listing rather than arbitrary paths;
- trusted sender resolution and cross-user rejection;
- a per-user file lock;
- exact-match edits;
- UTF-8 regular-file validation;
- a 16,000-character limit per file;
- temporary-file plus atomic rename writes.

Profile content is injected below immutable TerraAgent identity, platform
policy, security, and tool rules. It can personalize behavior but cannot
override those rules.

## 7. Agent, tools, and MCP

The main agent and sub-agents execute through the same runner and the same
sandbox tool protocol. Sub-agents use the same current-user/current-chat
isolation and do not receive profile mutation or critic tools.

MCP connections preserve configured transports, provider retry behavior, and
trusted identity-header injection. Identity headers are derived from runtime
context, never model arguments.

The critic remains a normal main-agent tool with the existing maximum-call
limit. Goal state remains durable session metadata and must survive session
consolidation.

## 8. Gateway and external interfaces

The supported product ingress is the TerraAgent WebSocket/WebUI and upload
surface. External names are:

- configuration directory: `~/.terraagent`;
- environment prefix: `TERRAAGENT_`;
- identity header: `X-TerraAgent-Sender-Id`;
- authentication header: `X-TerraAgent-Auth`;
- WebUI storage keys: `terraagent.*`.

The WebSocket gateway preserves current streaming, turn injection, replay,
media signing, upload, transcript, and error behavior. Frontend and backend
header/name migrations ship atomically.

## 9. Migration and provenance

`terraagent migrate` is a one-time migration command. It backs up and converts
the former configuration, removes mode/Dream fields, reports renamed
environment variables, and leaves `data_root/users/**` in place. It does not
import Dream memory or `MEMORY.md`.

Runtime aliases are not retained after migration. Required upstream license
and provenance text remains in `THIRD_PARTY_NOTICES.md`; this is the sole
intentional product-name exception outside migration material.

## 10. Validation gates

The refactor is complete only when:

- active TerraAgent capability contracts still pass;
- profile initialization/read/edit/isolation tests pass;
- the agent container has no direct user-data access;
- no Dream task, command, config, or user memory directory is created;
- Python unit/integration tests, Ruff, WebUI tests/build, and Docker smoke pass;
- runtime source contains no legacy package imports, product mode flags, CLI,
  headers, environment names, or user-visible branding.
