# TerraAgent Standalone Architecture

This historical filename is retained so existing documentation links remain
valid. TerraAgent now has one standalone runtime; there is no phase-selected
or alternate product implementation.

The authoritative architecture, data-plane rules, profile design, migration
contract, and validation gates are maintained in
[ARCHITECTURE.md](./ARCHITECTURE.md).

In particular:

- `TerraAgentRunner` owns only the LLM/tool-call loop;
- sandbox-runner is the only module that accesses host user data;
- model-facing file/Python/shell tools run in an ephemeral sandbox;
- trusted internal state operations are typed sandbox-runner RPCs and are not
  exposed to the model;
- user `SOUL.md` and `USER.md` changes enter through the model-visible
  `update_user_profile` tool, while their actual read/edit/init operations use
  sandbox-runner internal RPCs;
- session archive, uploads, transcripts, user skills, and profile files never
  fall back to direct Agent-process host access.
