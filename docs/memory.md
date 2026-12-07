# Session Continuity and User Profiles

TerraAgent currently provides two deliberately separate forms of continuity.

## Session archive

The active conversation remains in the session message log. When the replay
window or token budget is exceeded, `TerraAgentSessionConsolidator` summarizes
the evicted prefix into the same chat's
`sessions/{chat_id}/history/history.jsonl`. A bounded `# Session Archive`
section is then available to later turns in that chat.

This is session-local context management. It does not create cross-chat user
history or run a periodic long-term consolidation job.

## User profile

Each authenticated user has two small profile documents:

- `SOUL.md` stores durable interaction-style and response preferences;
- `USER.md` stores explicit stable facts, preferences, and corrections.

The main Agent may decide to update a profile only when the user explicitly
provides durable information. It must not store temporary task state, inferred
facts, credentials, raw conversation, tool output, or project progress.

## Model tool versus internal RPC

The model sees one narrow tool:

```text
update_user_profile(target, old_text, new_text)
```

It does not see internal RPCs and cannot provide a user ID or file path. The
actual write flow is:

```text
TerraAgentRunner
  -> update_user_profile (model-facing tool)
  -> TerraAgentProfileRepository
  -> TerraAgentSandboxClient.internal_edit_user_profile
  -> sandbox-runner
  -> atomic edit under the trusted current uid
```

Initialization and prompt reads likewise use typed sandbox-runner internal
operations. The general `edit_file` model tool cannot access profile files.

The runner validates target type, trusted identity, UTF-8 content, exact-match
replacement, per-user locking, and the configured size limit. Existing files
are never overwritten by image upgrades.
