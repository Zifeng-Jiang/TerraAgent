# Multiple Instances

Run multiple TerraAgent gateways with separate configuration files. There is no
legacy global workspace option: user and chat paths are derived from trusted
identity under `runtime.dataRoot`, and all user-data access goes through the
configured sandbox-runner.

## Initialize and run

```bash
terraagent onboard --config ~/.terraagent-telegram/config.json
terraagent onboard --config ~/.terraagent-discord/config.json

terraagent gateway --config ~/.terraagent-telegram/config.json
terraagent gateway --config ~/.terraagent-discord/config.json --port 18792
```

Give each simultaneously running gateway a different gateway/WebSocket port.
Runtime media, channel credentials, and other Agent-owned state are derived
from the selected config directory.

## Data isolation

For production HTTP mode, the sandbox-runner owns `runtime.dataRoot`. A gateway
and its runner must agree on that root:

- To share the same users and sessions, point gateways at the same internal
  sandbox-runner and use the same `runtime.dataRoot`.
- To isolate deployments completely, use a separate compose stack, runner, and
  data root for each instance.
- Never mount either instance's `users/` tree into a `terra-agent` container.

Example per-instance runtime section:

```json
{
  "runtime": {
    "dataRoot": "/mnt/terraagent-telegram",
    "sandboxRunnerMode": "http",
    "sandboxRunnerUrl": "http://sandbox-runner:8787"
  },
  "gateway": {
    "host": "127.0.0.1",
    "port": 18790
  }
}
```

`runtime.sandboxRunnerMode: "local"` is available only for trusted local
development and tests. It preserves typed path checks but not the production
container boundary.

## Direct CLI runs

The direct command selects the same config and runner contract:

```bash
terraagent agent --config ~/.terraagent-telegram/config.json -m "Hello"
```

It starts a local Agent process; it does not attach to an already-running
gateway. In HTTP mode, the configured sandbox-runner must be reachable.
