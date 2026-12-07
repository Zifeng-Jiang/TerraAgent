"""TerraAgent skill loading from package resources and sandbox-runner storage."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

import yaml

from terraagent.runtime.context import current_terraagent_context, require_terraagent_context
from terraagent.sandbox.client import TerraAgentSandboxClient

BUILTIN_SKILLS_DIR = Path(__file__).parent
_STRIP_SKILL_FRONTMATTER = re.compile(
    r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n?",
    re.DOTALL,
)


class TerraAgentSkillsLoader:
    """Merge package skills with per-user and public sandbox-runner skills.

    User and public skill trees are never traversed by the Agent process.  The
    loader's only remote storage interface is ``TerraAgentSandboxClient``.
    """

    def __init__(
        self,
        *,
        disabled_skills: set[str] | None = None,
        runner_client: TerraAgentSandboxClient | None = None,
        builtin_skills_dir: Path | None = None,
    ) -> None:
        self.builtin_skills = builtin_skills_dir or BUILTIN_SKILLS_DIR
        self.disabled_skills = set(disabled_skills or ())
        self._runner = runner_client

    def _runner_client(self) -> TerraAgentSandboxClient:
        if self._runner is None:
            self._runner = TerraAgentSandboxClient(require_terraagent_context().config)
        return self._runner

    @staticmethod
    def _skill_entries_from_dir(
        base: Path,
        source: str,
        *,
        skip_names: set[str] | None = None,
    ) -> list[dict[str, str]]:
        if not base.exists():
            return []
        entries: list[dict[str, str]] = []
        for skill_dir in base.iterdir():
            if not skill_dir.is_dir() or (skip_names and skill_dir.name in skip_names):
                continue
            skill_file = skill_dir / "SKILL.md"
            if skill_file.is_file():
                entries.append(
                    {"name": skill_dir.name, "path": str(skill_file), "source": source}
                )
        return entries

    def _user_skill_entries(self) -> list[dict[str, str]]:
        ctx = current_terraagent_context()
        if ctx is None:
            return []
        return [
            {
                "name": name,
                "path": f"{ctx.layout.sandbox_user_skills_dir}/{name}/SKILL.md",
                "source": "user",
            }
            for name in self._runner_client().internal_list_user_skill_names(ctx)
        ]

    def _public_skill_entries(self) -> list[dict[str, str]]:
        ctx = current_terraagent_context()
        if ctx is None:
            return []
        return [
            {
                "name": name,
                "path": f"{ctx.layout.sandbox_public_skills_dir}/{name}/SKILL.md",
                "source": "public",
            }
            for name in self._runner_client().internal_list_public_skill_names(ctx)
        ]

    def _read_runner_skill(self, name: str, *, public: bool) -> str | None:
        ctx = current_terraagent_context()
        if ctx is None:
            return None
        root = (
            ctx.layout.sandbox_public_skills_dir
            if public
            else ctx.layout.sandbox_user_skills_dir
        )
        return self._runner_client().internal_read_text(f"{root}/{name}/SKILL.md", ctx)

    def list_skills(self, filter_unavailable: bool = True) -> list[dict[str, str]]:
        user_entries = self._user_skill_entries()
        user_names = {entry["name"] for entry in user_entries}
        public_entries = [
            entry for entry in self._public_skill_entries() if entry["name"] not in user_names
        ]
        taken_names = user_names | {entry["name"] for entry in public_entries}
        builtin_entries = self._skill_entries_from_dir(
            self.builtin_skills,
            "builtin",
            skip_names=taken_names,
        )
        skills = [
            entry
            for entry in [*user_entries, *public_entries, *builtin_entries]
            if entry["name"] not in self.disabled_skills
        ]
        if filter_unavailable:
            return [entry for entry in skills if self._check_requirements(self._get_skill_meta(entry["name"]))]
        return skills

    def load_skill(self, name: str) -> str | None:
        content = self._read_runner_skill(name, public=False)
        if content is not None:
            return content
        content = self._read_runner_skill(name, public=True)
        if content is not None:
            return content
        path = self.builtin_skills / name / "SKILL.md"
        try:
            return path.read_text(encoding="utf-8") if path.is_file() else None
        except (OSError, UnicodeError):
            return None

    def load_skills_for_context(self, skill_names: list[str]) -> str:
        parts = [
            f"### Skill: {name}\n\n{self._strip_frontmatter(markdown)}"
            for name in skill_names
            if (markdown := self.load_skill(name))
        ]
        return "\n\n---\n\n".join(parts)

    def get_skill_metadata(self, name: str) -> dict[str, Any] | None:
        content = self.load_skill(name)
        if not content or not content.startswith("---"):
            return None
        match = _STRIP_SKILL_FRONTMATTER.match(content)
        if not match:
            return None
        try:
            parsed = yaml.safe_load(match.group(1))
        except yaml.YAMLError:
            return None
        if not isinstance(parsed, dict):
            return None
        return {str(key): value for key, value in parsed.items()}

    @staticmethod
    def _strip_frontmatter(content: str) -> str:
        if not content.startswith("---"):
            return content
        match = _STRIP_SKILL_FRONTMATTER.match(content)
        return content[match.end() :].strip() if match else content

    @staticmethod
    def _parse_terraagent_metadata(raw: object) -> dict[str, Any]:
        if isinstance(raw, dict):
            data = raw
        elif isinstance(raw, str):
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                return {}
        else:
            return {}
        payload = data.get("terraagent", data.get("openclaw", {}))
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _check_requirements(skill_meta: dict[str, Any]) -> bool:
        requires = skill_meta.get("requires", {})
        required_bins = requires.get("bins", [])
        required_env_vars = requires.get("env", [])
        return all(shutil.which(cmd) for cmd in required_bins) and all(
            os.environ.get(var) for var in required_env_vars
        )

    @staticmethod
    def _get_missing_requirements(skill_meta: dict[str, Any]) -> str:
        requires = skill_meta.get("requires", {})
        return ", ".join(
            [
                f"CLI: {name}"
                for name in requires.get("bins", [])
                if not shutil.which(name)
            ]
            + [
                f"ENV: {name}"
                for name in requires.get("env", [])
                if not os.environ.get(name)
            ]
        )

    def _get_skill_meta(self, name: str) -> dict[str, Any]:
        metadata = self.get_skill_metadata(name) or {}
        return self._parse_terraagent_metadata(metadata.get("metadata"))

    def _get_skill_description(self, name: str) -> str:
        metadata = self.get_skill_metadata(name) or {}
        description = metadata.get("description")
        return description if isinstance(description, str) and description else name

    def get_always_skills(self) -> list[str]:
        return [
            entry["name"]
            for entry in self.list_skills(filter_unavailable=True)
            if (metadata := self.get_skill_metadata(entry["name"]) or {})
            and (
                self._parse_terraagent_metadata(metadata.get("metadata")).get("always")
                or metadata.get("always")
            )
        ]

    def build_skills_summary(self, exclude: set[str] | None = None) -> str:
        lines: list[str] = []
        for entry in self.list_skills(filter_unavailable=False):
            name = entry["name"]
            if exclude and name in exclude:
                continue
            metadata = self._get_skill_meta(name)
            description = self._get_skill_description(name)
            if self._check_requirements(metadata):
                lines.append(f"- **{name}** — {description}  `{entry['path']}`")
            else:
                missing = self._get_missing_requirements(metadata)
                suffix = f" (unavailable: {missing})" if missing else " (unavailable)"
                lines.append(f"- **{name}** — {description}{suffix}  `{entry['path']}`")
        return "\n".join(lines)


def make_skills_loader(*, disabled_skills: set[str] | None = None) -> TerraAgentSkillsLoader:
    """Build a loader bound to the current TerraAgent run when available."""
    ctx = current_terraagent_context()
    runner = TerraAgentSandboxClient(ctx.config) if ctx is not None else None
    return TerraAgentSkillsLoader(disabled_skills=disabled_skills, runner_client=runner)
