# Deployment

## Docker

> [!IMPORTANT]
> The default `docker-compose.yml` is the TerraAgent production topology:
> `terra-agent` has no host volumes and talks to the internal `sandbox-runner`.
> Only `sandbox-runner` mounts `data_root/users` and `data_root/public`; do not add
> those mounts to `terra-agent`. In particular, `SOUL.md`, `USER.md`, session files,
> uploads, and tool files must all cross the typed runner boundary.

### Docker Compose

> [!IMPORTANT]
> TerraAgent Phase 1 的 WebSocket 与 HTTP 上传入口采用 `sender_id`-only 模型，
> 应用层不在本仓内校验登录 token；用户登录、会话 token 与 `sender_id` 绑定由上游
> BFF / 业务后端完成。默认 `docker-compose.yml` 将 `gateway-proxy` 的 `8765`
> 发布到宿主机所有网卡（默认全网卡绑定），便于从局域网或远程开发机访问。不要把
> 该端口直接发布到公网或不可信网络；请先经上游鉴权反代、可信内网边界或主机防火墙
> 限制访问来源。

Build the exec sandbox image first, then start the stack including the guard
container that pins `terra-agent-sandbox:latest` so `docker system prune -a`
does not remove it while the guard is running:

```bash
docker compose --profile build build sandbox-image
docker compose up -d sandbox-runner terra-agent sandbox-image-guard
```

On shared hosts (e.g. AI-01), install a host-level watchdog (outside this repo)
that rebuilds the sandbox image and restarts the guard if either is missing:

```bash
# One-time setup (requires sudo)
sudo install -m 755 /path/to/terra-agent-ensure-sandbox-image.sh \
  /usr/local/bin/terra-agent-ensure-sandbox-image.sh
sudo touch /var/log/terra-agent-sandbox-watchdog.log \
  /var/lock/terra-agent-sandbox-rebuild.lock
sudo chown "$(whoami):$(whoami)" \
  /var/log/terra-agent-sandbox-watchdog.log \
  /var/lock/terra-agent-sandbox-rebuild.lock

# jzf crontab — runs every minute
* * * * * /usr/local/bin/terra-agent-ensure-sandbox-image.sh

# Check watchdog log
tail -f /var/log/terra-agent-sandbox-watchdog.log
```

```bash
docker compose logs -f terra-agent sandbox-runner
docker compose down
```

Running only the Agent image is intentionally unsupported in production: it would
either leave the default HTTP runner unavailable or require mounting user data into
the Agent container. For trusted local development and tests only, set
`runtime.sandboxRunnerMode` to `"local"`; this preserves the same typed operations but
does not provide the production container boundary.

The native systemd and LaunchAgent examples below also require the configured
HTTP sandbox-runner to be reachable. They start only the gateway process; they
do not replace or embed the production runner service.

## Linux Service

Run the gateway as a systemd user service so it starts automatically and restarts on failure.

**1. Find the terraagent binary path:**

```bash
which terraagent   # e.g. /home/user/.local/bin/terraagent
```

**2. Create the service file** at `~/.config/systemd/user/terraagent-gateway.service` (replace `ExecStart` path if needed):

```ini
[Unit]
Description=TerraAgent Gateway
After=network.target

[Service]
Type=simple
ExecStart=%h/.local/bin/terraagent gateway
Restart=always
RestartSec=10
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=%h

[Install]
WantedBy=default.target
```

**3. Enable and start:**

```bash
systemctl --user daemon-reload
systemctl --user enable --now terraagent-gateway
```

**Common operations:**

```bash
systemctl --user status terraagent-gateway        # check status
systemctl --user restart terraagent-gateway       # restart after config changes
journalctl --user -u terraagent-gateway -f        # follow logs
```

If you edit the `.service` file itself, run `systemctl --user daemon-reload` before restarting.

> **Note:** User services only run while you are logged in. To keep the gateway running after logout, enable lingering:
>
> ```bash
> loginctl enable-linger $USER
> ```

## macOS LaunchAgent

Use a LaunchAgent when you want `terraagent gateway` to stay online after you log in, without keeping a terminal open.

**1. Get the absolute `terraagent` path:**

```bash
which terraagent   # e.g. /Users/youruser/.local/bin/terraagent
```

Use that exact path in the plist. It keeps the Python environment from your install method.

**2. Create `~/Library/LaunchAgents/ai.terraagent.gateway.plist`:**

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>ai.terraagent.gateway</string>

  <key>ProgramArguments</key>
  <array>
    <string>/Users/youruser/.local/bin/terraagent</string>
    <string>gateway</string>
    <string>--config</string>
    <string>/Users/youruser/.terraagent/config.json</string>
  </array>

  <key>RunAtLoad</key>
  <true/>

  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>

  <key>StandardOutPath</key>
  <string>/Users/youruser/.terraagent/logs/gateway.log</string>

  <key>StandardErrorPath</key>
  <string>/Users/youruser/.terraagent/logs/gateway.error.log</string>
</dict>
</plist>
```

**3. Load and start it:**

```bash
mkdir -p ~/Library/LaunchAgents ~/.terraagent/logs
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/ai.terraagent.gateway.plist
launchctl enable gui/$(id -u)/ai.terraagent.gateway
launchctl kickstart -k gui/$(id -u)/ai.terraagent.gateway
```

**Common operations:**

```bash
launchctl list | grep ai.terraagent.gateway
launchctl kickstart -k gui/$(id -u)/ai.terraagent.gateway   # restart
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/ai.terraagent.gateway.plist
```

After editing the plist, run `launchctl bootout ...` and `launchctl bootstrap ...` again.

> **Note:** if startup fails with "address already in use", stop the manually started `terraagent gateway` process first.
