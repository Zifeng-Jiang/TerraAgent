"""One-time migration from the retired Nanobot configuration surface."""

from __future__ import annotations

import json
import shutil
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from terraagent.config.schema import TerraAgentConfig


@dataclass(slots=True)
class TerraAgentMigrationReport:
    source: Path
    destination: Path
    backup: Path
    removed: list[str] = field(default_factory=list)
    renamed: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def migrate_nanobot_config(
    source: Path,
    destination: Path,
    *,
    force: bool = False,
) -> TerraAgentMigrationReport:
    """Back up, normalize, validate, and write one legacy config file."""
    source = source.expanduser().resolve()
    destination = destination.expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"legacy config not found: {source}")
    if destination.exists() and not force:
        raise FileExistsError(
            f"destination already exists: {destination}; pass --force to replace it"
        )

    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"legacy config is not valid JSON: {source}") from exc
    if not isinstance(raw, dict):
        raise ValueError("legacy config root must be a JSON object")

    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = source.with_name(f"{source.name}.backup-{timestamp}")
    shutil.copy2(source, backup)
    report = TerraAgentMigrationReport(source, destination, backup)

    converted = deepcopy(raw)
    legacy_runtime = converted.pop("terraagent", None)
    runtime = converted.get("runtime")
    if runtime is None and isinstance(legacy_runtime, dict):
        runtime = legacy_runtime
        converted["runtime"] = runtime
        report.renamed.append("terraagent -> runtime")
    elif not isinstance(runtime, dict):
        runtime = {}
        converted["runtime"] = runtime

    for key in ("enabled", "enabledChannels", "enabled_channels"):
        if key in runtime:
            runtime.pop(key, None)
            report.removed.append(f"runtime.{key}")

    defaults = converted.get("agents", {}).get("defaults", {})
    if isinstance(defaults, dict):
        if "dream" in defaults:
            defaults.pop("dream", None)
            report.removed.append("agents.defaults.dream")
        if "memoryWindow" in defaults:
            defaults.pop("memoryWindow", None)
            report.removed.append("agents.defaults.memoryWindow")
        if "memory_window" in defaults:
            defaults.pop("memory_window", None)
            report.removed.append("agents.defaults.memory_window")
        if "workspace" in defaults:
            defaults.pop("workspace", None)
            report.removed.append("agents.defaults.workspace")
        if str(defaults.get("botName") or defaults.get("bot_name") or "").lower() == "nanobot":
            if "botName" in defaults:
                defaults["botName"] = "TerraAgent"
            else:
                defaults["bot_name"] = "TerraAgent"
            report.renamed.append("agents.defaults.botName")

    for key in ("cron", "dream"):
        if key in converted:
            converted.pop(key, None)
            report.removed.append(key)

    tools = converted.get("tools")
    if isinstance(tools, dict):
        for key in (
            "restrictToWorkspace",
            "restrict_to_workspace",
            "my",
            "imageGeneration",
            "image_generation",
        ):
            if key in tools:
                tools.pop(key, None)
                report.removed.append(f"tools.{key}")
        exec_config = tools.get("exec")
        if isinstance(exec_config, dict):
            for key in ("enable", "pathAppend", "path_append", "sandbox"):
                if key in exec_config:
                    exec_config.pop(key, None)
                    report.removed.append(f"tools.exec.{key}")

    converted, env_changes = _replace_legacy_strings(converted)
    if env_changes:
        report.renamed.append(f"{env_changes} legacy path/environment reference(s)")

    validated = TerraAgentConfig.model_validate(converted)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    try:
        temporary.write_text(
            json.dumps(validated.model_dump(mode="json", by_alias=True), indent=2, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        temporary.replace(destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise

    report.notes.extend(
        [
            "Existing runtime.dataRoot/users data remains in place and was not moved.",
            "Dream state, MEMORY.md, and legacy user memory history are intentionally not migrated.",
            "Review deployment environment names and use the TERRAAGENT_ prefix.",
        ]
    )
    return report


def _replace_legacy_strings(value: Any) -> tuple[Any, int]:
    changes = 0

    def visit(item: Any) -> Any:
        nonlocal changes
        if isinstance(item, str):
            updated = item.replace("NANOBOT_", "TERRAAGENT_").replace(
                ".nanobot", ".terraagent"
            )
            if updated != item:
                changes += 1
            return updated
        if isinstance(item, list):
            return [visit(child) for child in item]
        if isinstance(item, dict):
            return {key: visit(child) for key, child in item.items()}
        return item

    return visit(value), changes
