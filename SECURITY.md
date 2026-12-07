# Security Policy

## Reporting a vulnerability

Do not open a public issue for a suspected vulnerability. Contact the repository
maintainers through the private project security channel and include the impact,
reproduction steps, affected version, and a suggested fix when available.

## Runtime trust boundaries

TerraAgent uses two distinct execution components:

- `TerraAgentRunner` drives the LLM and model-visible tool loop. The Agent container
  has no user-data mount and must not open paths under `data_root/users`.
- `sandbox-runner` is the only service that mounts `data_root/users` and
  `data_root/public`. It resolves trusted sender/chat identity, validates typed
  operations, and starts one short-lived container for model file, Python, and shell
  calls.

Model tool arguments are untrusted. Normal tools are limited to the current session
workspace and documented read-only public roots. Internal runner RPCs are absent from
the LLM tool schema and are narrow operations for sessions, uploads, transcripts,
skills, and user profiles; they are not a generic privileged filesystem API.

The default compose topology applies these controls to one-shot tool containers:

- no network;
- read-only root filesystem and a bounded temporary filesystem;
- all Linux capabilities dropped and `no-new-privileges` enabled;
- CPU, memory, PID, and timeout limits;
- the current user's data mounted read/write and public data mounted read-only.

`sandbox-runner` holds the Docker socket and is therefore a privileged infrastructure
component. Never publish its port, attach it to an untrusted network, or let a browser
or arbitrary workload call it directly.

`runtime.sandboxRunnerMode: "local"` exists for trusted development and tests. It
keeps the typed path policy but does not provide the production container boundary.

## User identity and ingress

The repository's WebSocket and upload endpoints consume a trusted `sender_id`; user
login, session-token validation, and binding the token to that identity belong to the
upstream BFF/API gateway. Do not expose the default WebSocket/upload port directly to
the public Internet. Put it behind authenticated ingress or a trusted private network.

MCP identity headers are derived from `TerraAgentRunContext`, never from model tool
arguments. Only explicitly configured MCP servers may receive those headers.

For third-party chat channels, configure an `allowFrom` list. Omitting or leaving the
list empty denies unpaired users; use `['*']` only when public access is intentional.

## User profile protection

The main Agent can see `update_user_profile`, but that tool accepts only:

- `target`: `soul` or `user`;
- one exact `old_text` fragment;
- the minimal `new_text` replacement.

It accepts neither a sender ID nor a path. The profile repository takes identity from
the bound run context and delegates the actual write to typed sandbox-runner internal
RPCs. The runner enforces per-user isolation, exact unique matching, a user-level lock,
UTF-8 and length validation, and temporary-file plus atomic-rename persistence.
Sub-agents and the general `edit_file` tool cannot modify `SOUL.md` or `USER.md`.

Profile content has lower priority than fixed identity, safety, permission, and tool
rules. Do not store credentials, tokens, raw conversations, inferred sensitive facts,
or temporary project state in profiles.

## Secrets and configuration

- Never commit `.env`, API keys, channel tokens, MinIO credentials, or MCP secrets.
- Restrict local configuration permissions, for example
  `chmod 600 ~/.terraagent/config.json`.
- Prefer a deployment secret manager or environment injection in production.
- Use separate development and production credentials and rotate them regularly.
- Redact secrets from logs and generated support bundles.

The Agent container may hold provider credentials, so it must remain unable to mount
the user-data tree. Conversely, sandbox tool containers must not receive Agent config
or provider secrets.

## Files, media, and sessions

- Session history, Session Archive, transcripts, uploads, and tool-result spill files
  must cross sandbox-runner; do not add host-path fallback reads or writes.
- WebUI media URLs are signed, sender/chat scoped, and limited to current-session
  `data/` or `assets/` paths.
- Channel ingress/egress staging under the Agent runtime directory is Agent-owned
  transient state, not a substitute for direct user-directory access.
- Treat user files, skills, profile text, tool output, and fetched web content as
  untrusted input.

## Dependency security

Install Python dependencies from the committed `uv.lock` and frontend dependencies
from the committed WebUI lockfile. Review dependency audit findings before releases:

```bash
uvx pip-audit
cd webui && npm audit
cd ../bridge && npm audit
```

Do not apply forced major-version audit fixes without testing protocol and channel
compatibility.

## Known limitations

- Application-level rate limiting is expected at upstream ingress and providers.
- Local config files can contain plaintext secrets unless the deployment injects them
  from a secret manager.
- The sandbox-runner Docker socket makes runner compromise high impact; network and
  host access to that service must be tightly restricted.
- Third-party channel SDKs and remote MCP servers expand the trusted dependency and
  network surface.

## Production checklist

- [ ] WebSocket/upload ingress is behind authentication and trusted identity binding.
- [ ] `sandbox-runner:8787` is reachable only from the Agent network.
- [ ] The Agent container has no `users/`, `public/`, or Docker-socket mount.
- [ ] Only sandbox-runner mounts user/public data and the Docker socket.
- [ ] One-shot sandbox containers retain no-network, read-only-root, capability,
      resource, and timeout restrictions.
- [ ] Channel allow-lists or pairing policy are configured.
- [ ] Config/secrets have restricted permissions and are not committed.
- [ ] Provider spending limits and upstream request limits are configured.
- [ ] Custom skills, tools, MCP servers, and dependency audit results were reviewed.
- [ ] Logs, backups, rollback images, and incident response procedures were tested.

## Incident response

If compromise is suspected, isolate ingress and sandbox-runner, revoke provider and
channel credentials, inspect gateway/runner logs and user-data changes, rotate all
related secrets, restore from a known-good backup if necessary, and report the incident
privately to the maintainers.
