# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

terraagent is a lightweight, open-source AI agent framework written in Python with a React/TypeScript WebUI. It centers around a small agent loop that receives messages from chat channels, invokes an LLM provider, executes tools, and manages session memory.

## Development Commands

```bash
# Python: run single test / lint
pytest tests/test_openai_api.py::test_function -v
ruff check terraagent/

# WebUI: dev server (proxies API/WS to gateway :8765), build, test
# Build outputs to ../terraagent/web/dist (bundled into the Python wheel)
cd webui && bun run dev      # or TERRAAGENT_API_URL=... bun run dev
cd webui && bun run build
cd webui && bun run test

# Gateway
terraagent gateway
```

## High-Level Architecture

### Core Data Flow

Messages flow through an async `MessageBus` (`terraagent/bus/queue.py`) that decouples chat channels from the agent core:

1. **Channels** (`terraagent/channels/`) receive messages from external platforms and publish `InboundMessage` events to the bus.
2. **`TerraAgentLoop`** (`terraagent/agent/loop.py`) consumes inbound messages, builds context, and coordinates the turn.
3. **`TerraAgentRunner`** (`terraagent/agent/runner.py`) handles the actual LLM conversation loop: send messages to the provider, receive tool calls, execute tools, and stream responses.
4. Responses are published as `OutboundMessage` events back to the appropriate channel.

### Key Subsystems

- **Agent Loop** (`terraagent/agent/loop.py`, `runner.py`): The core processing engine. `TerraAgentLoop` manages session keys, hooks, and context building. `TerraAgentRunner` executes the multi-turn LLM conversation with tool execution.
- **LLM Providers** (`terraagent/providers/`): Provider implementations (Anthropic, OpenAI-compatible, OpenAI Responses API, Azure, Bedrock, GitHub Copilot, OpenAI Codex, etc.) built on a common base (`base.py`). Includes audio transcription (`transcription.py`). `factory.py` and `registry.py` handle instantiation and model discovery.
- **Channels** (`terraagent/channels/`): Platform integrations (Telegram, Discord, Slack, Feishu, Matrix, WhatsApp, QQ, WeChat, WeCom, DingTalk, Email, MoChat, MS Teams, WebSocket). `manager.py` discovers and coordinates them. Channels are auto-discovered via `pkgutil` scan + entry-point plugins.
- **Tools** (`terraagent/agent/tools/`, `terraagent/sandbox/tools.py`): The model-facing surface includes sandbox-backed file/Python/shell tools, web search/fetch, MCP, subagent spawning, messaging, critic checks, and sustained goals. User-data access is delegated to sandbox-runner.
- **User Profiles** (`terraagent/profile/`): Per-user `SOUL.md` and `USER.md` access. The main Agent sees only `update_user_profile`; typed internal sandbox-runner operations perform trusted initialization, reads, and atomic edits.
- **Session Management** (`terraagent/session/`): Sandbox-backed per-session history, Session Archive consolidation, TTL-based auto-compaction, transcript replay, and sustained goal state tracking (`goal_state.py`). No Dream job or cross-chat long-term memory is implemented.
- **Sandbox Boundary** (`terraagent/sandbox/`): The sandbox-runner client/service and model-facing sandbox tools. Agent and gateway code must not directly read or write user data paths.
- **Config** (`terraagent/config/schema.py`, `loader.py`): Pydantic-based configuration loaded from `~/.terraagent/config.json`. Supports camelCase aliases for JSON compatibility.
- **Bridge** (`bridge/`): TypeScript services (e.g. WhatsApp bridge) bundled into the wheel via `pyproject.toml` `force-include`.
- **WebUI** (`webui/`): Vite-based React SPA that talks to the gateway over a WebSocket multiplex protocol. The dev server proxies `/api`, `/webui`, `/auth`, and WebSocket traffic to the gateway.
- **API Server** (`terraagent/api/server.py`): OpenAI-compatible HTTP API (`/v1/chat/completions`, `/v1/models`) for programmatic access.
- **Command Router** (`terraagent/command/`): Slash command routing and built-in command handlers.
- **Heartbeat** (`terraagent/heartbeat/`): Periodic agent wake-up service for scheduled task checking.
- **Pairing** (`terraagent/pairing/`): DM sender approval store with persistent pairing codes per channel.
- **Skills** (`terraagent/skills/`): Built-in skill definitions loaded into agent context, including long-goal, GitHub, summarization, and skill-authoring workflows.
- **Security** (`terraagent/security/`): PTH file guard and other security measures activated at CLI entry.

### Entry Points

- **CLI**: `terraagent/cli/commands.py`
- **Python SDK**: `terraagent/facade.py`

## Project-Specific Notes

- Architecture constraints: [`.agent/design.md`](.agent/design.md)
- Security boundaries: [`.agent/security.md`](.agent/security.md)
- Common gotchas: [`.agent/gotchas.md`](.agent/gotchas.md)

## Branching Strategy

See [`CONTRIBUTING.md`](./CONTRIBUTING.md) for the full two-branch model (`main` vs `nightly`) and PR guidelines.

## Code Style

- Python 3.11+, asyncio throughout.
- Line length: 100.
- Linting: `ruff` with rules E, F, I, N, W (E501 ignored).
- pytest with `asyncio_mode = "auto"`.

## Common File Locations

- Config schema: `terraagent/config/schema.py`
- Provider base / new provider template: `terraagent/providers/base.py`
- Channel base / new channel template: `terraagent/channels/base.py`
- Tool registry: `terraagent/agent/tools/registry.py`
- WebUI dev proxy config: `webui/vite.config.ts`
- Tests mirror the `terraagent/` package structure.
