# terraagent webui

The browser front-end for the terraagent gateway. It is built with Vite + React 18 +
TypeScript + Tailwind 3 + shadcn/ui, talks to the gateway over the WebSocket
multiplex protocol, and reads session metadata from the embedded REST surface
on the same port.

For the TerraAgent project overview, see the root [`README.md`](../README.md).
Gateway and WebSocket 接入说明见 [`docs/ARCHITECTURE.phase1.md`](../docs/ARCHITECTURE.phase1.md)。

## Just want to use the WebUI?

WebUI 随 gateway 一并提供。启用 WebSocket channel 并运行 `terraagent gateway` 后，在浏览器打开 gateway 端口即可；配置与部署细节见 [`docs/ARCHITECTURE.phase1.md`](../docs/ARCHITECTURE.phase1.md)。**仅使用 WebUI 时无需关心本目录源码。**

This `webui/` tree is for people **hacking on the WebUI itself** (UI changes, new components, styling, etc.).

## Layout

```text
webui/                 source tree (this directory)
terraagent/web/dist/      build output served by the gateway
```

## Develop the WebUI (Vite HMR)

### 1. Install terraagent from source

From the repository root:

```bash
pip install -e .
```

> Editable installs intentionally **skip** the WebUI bundle step — Vite HMR is faster than rebuilding `dist/` on every change.

### 2. Enable the WebSocket channel

In `~/.terraagent/config.json`:

```json
{ "channels": { "websocket": { "enabled": true } } }
```

### 3. Start the gateway

In one terminal:

```bash
terraagent gateway
```

### 4. Start the WebUI dev server

In another terminal:

```bash
cd webui
bun install            # npm install also works
bun run dev
```

Then open `http://127.0.0.1:5173`.

By default the dev server proxies `/api`, `/webui`, `/auth`, and WebSocket traffic to `http://127.0.0.1:8765`.

If your gateway listens on a non-default port, point the dev server at it:

```bash
TERRAAGENT_API_URL=http://127.0.0.1:9000 bun run dev
```

### Access from another device (LAN)

To use the WebUI from another device on the same network, set `host` to `"0.0.0.0"` and configure a `token` or `tokenIssueSecret` in `~/.terraagent/config.json`:

```json
{
  "channels": {
    "websocket": {
      "enabled": true,
      "host": "0.0.0.0",
      "port": 8765,
      "tokenIssueSecret": "your-secret-here"
    }
  }
}
```

The gateway will refuse to start if `host` is `"0.0.0.0"` and neither `token` nor `tokenIssueSecret` is set.

Then open `http://<your-ip>:8765` on the other device. The WebUI will show an authentication form where you enter the secret. It is saved in your browser so you only need to enter it once.

## Build for packaged runtime

You usually do not need to run this by hand: `python -m build` invokes the WebUI build automatically when packaging the wheel.

If you want to preview the production bundle locally without rebuilding the wheel:

```bash
cd webui
bun run build          # writes to ../terraagent/web/dist
```

The gateway picks up the new bundle on the next restart.

## Test

```bash
cd webui
bun run test
```

## Acknowledgements

- [`agent-chat-ui`](https://github.com/langchain-ai/agent-chat-ui) for UI and
  interaction inspiration across the chat surface.
