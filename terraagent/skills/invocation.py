"""Helpers for TerraAgent skill invocation tracking."""

from __future__ import annotations

import posixpath
from datetime import datetime
from typing import TYPE_CHECKING, Any

from terraagent.agent.hook import AgentHook, AgentHookContext
from terraagent.skills.loader import TerraAgentSkillsLoader

if TYPE_CHECKING:
    from terraagent.session.base import Session

INVOKED_SKILLS_KEY = "invoked_skills"
_SECTION_START = "<!-- TerraAgent Invoked Skills Start -->"
_SECTION_END = "<!-- TerraAgent Invoked Skills End -->"


def skill_name_from_read_path(path: str | None) -> str | None:
    raw = str(path or "").replace("\\", "/").strip()
    if not raw:
        return None
    normalized = posixpath.normpath(raw)
    parts = [part for part in normalized.split("/") if part]
    if len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md":
        return parts[1]
    if (
        len(parts) == 4
        and parts[0] == "workspace"
        and parts[1] == "skills"
        and parts[3] == "SKILL.md"
    ):
        return parts[2]
    if (
        len(parts) == 5
        and parts[0] == "workspace"
        and parts[1] == "public"
        and parts[2] == "skills"
        and parts[4] == "SKILL.md"
    ):
        return parts[3]
    return None


def _skill_entry(loader: TerraAgentSkillsLoader, name: str) -> dict[str, str] | None:
    return next(
        (entry for entry in loader.list_skills(filter_unavailable=False) if entry["name"] == name),
        None,
    )


def expanded_skill_content(
    loader: TerraAgentSkillsLoader,
    name: str,
) -> dict[str, str] | None:
    markdown = loader.load_skill(name)
    if markdown is None:
        return None
    entry = _skill_entry(loader, name)
    path = entry["path"] if entry else f"/workspace/skills/{name}/SKILL.md"
    base_dir = path.rsplit("/", 1)[0]
    body = loader._strip_frontmatter(markdown)
    return {
        "skill_name": name,
        "path": path,
        "content": f"Base directory for this skill: {base_dir}\n\n{body}",
    }


def add_invoked_skill(
    metadata: dict[str, Any],
    loader: TerraAgentSkillsLoader,
    name: str,
    *,
    agent_id: str | None = None,
) -> bool:
    expanded = expanded_skill_content(loader, name)
    if expanded is None:
        return False
    key = f"{agent_id or ''}:{name}"
    invoked = metadata.setdefault(INVOKED_SKILLS_KEY, {})
    if not isinstance(invoked, dict):
        invoked = {}
        metadata[INVOKED_SKILLS_KEY] = invoked
    invoked[key] = {
        **expanded,
        "invoked_at": datetime.now().isoformat(),
        "agent_id": agent_id or "",
    }
    return True


def invoked_skills_section(metadata: dict[str, Any] | None) -> str:
    if not metadata:
        return ""
    invoked = metadata.get(INVOKED_SKILLS_KEY)
    if not isinstance(invoked, dict) or not invoked:
        return ""
    records = [
        record for record in invoked.values()
        if isinstance(record, dict)
        and isinstance(record.get("skill_name"), str)
        and isinstance(record.get("content"), str)
    ]
    if not records:
        return ""
    records.sort(key=lambda item: (str(item.get("agent_id") or ""), str(item["skill_name"])))
    parts = [
        f"### Skill: {record['skill_name']}\n\n{record['content']}"
        for record in records
    ]
    return "# Invoked Skills\n\n" + "\n\n---\n\n".join(parts)


def inject_invoked_skills_section(messages: list[dict[str, Any]], metadata: dict[str, Any]) -> None:
    section = invoked_skills_section(metadata)
    if not section or not messages:
        return
    system = next((message for message in messages if message.get("role") == "system"), None)
    if system is None:
        return
    content = system.get("content")
    if not isinstance(content, str):
        return
    start = content.find(_SECTION_START)
    if start != -1:
        end = content.find(_SECTION_END, start)
        if end != -1:
            content = (content[:start] + content[end + len(_SECTION_END):]).rstrip()
    system["content"] = f"{content}\n\n{_SECTION_START}\n{section}\n{_SECTION_END}"


class TerraAgentSkillInvocationHook(AgentHook):
    """Track read_file-based skill invocations and keep skill bodies in prompt context."""

    def __init__(
        self,
        loader: TerraAgentSkillsLoader,
        *,
        session: "Session | None" = None,
        agent_id: str | None = None,
    ) -> None:
        super().__init__()
        self._loader = loader
        self._session = session
        self._agent_id = agent_id
        self._local_metadata: dict[str, Any] = {}

    @property
    def _metadata(self) -> dict[str, Any]:
        if self._session is not None:
            return self._session.metadata
        return self._local_metadata

    async def after_iteration(self, context: AgentHookContext) -> None:
        changed = False
        for tool_call, result in zip(context.tool_calls, context.tool_results):
            if tool_call.name != "read_file":
                continue
            skill_name = skill_name_from_read_path(tool_call.arguments.get("path"))
            if skill_name is None:
                continue
            if isinstance(result, str) and result.startswith("Error:"):
                continue
            changed = add_invoked_skill(
                self._metadata,
                self._loader,
                skill_name,
                agent_id=self._agent_id,
            ) or changed
        if changed:
            inject_invoked_skills_section(context.messages, self._metadata)
