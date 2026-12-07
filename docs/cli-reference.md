# CLI Reference

| Command | Description |
|---------|-------------|
| `terraagent onboard` | Initialize configuration at `~/.terraagent/` |
| `terraagent onboard --wizard` | Launch the interactive onboarding wizard |
| `terraagent onboard -c <config>` | Initialize or refresh a specific instance config |
| `terraagent migrate` | Back up and convert a legacy configuration to TerraAgent |
| `terraagent agent -m "..."` | Chat with the agent |
| `terraagent agent -c <config> -m "..."` | Chat using a specific config and sandbox-runner |
| `terraagent agent` | Interactive chat mode |
| `terraagent agent --no-markdown` | Show plain-text replies |
| `terraagent agent --logs` | Show runtime logs during chat |
| `terraagent serve` | Start the OpenAI-compatible API |
| `terraagent gateway` | Start the gateway |
| `terraagent status` | Show status |
| `terraagent provider login openai-codex` | OAuth login for providers |
| `terraagent channels login <channel>` | Authenticate a channel interactively |
| `terraagent channels status` | Show channel status |

Interactive mode exits: `exit`, `quit`, `/exit`, `/quit`, `:q`, or `Ctrl+D`.
