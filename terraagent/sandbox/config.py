"""Configuration for sandbox-runner execution policy."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class TerraAgentSandboxExecConfig(BaseModel):
    """Policy applied by sandbox-runner to model-requested shell execution."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    timeout: int = Field(default=60, ge=1, le=600)
    allowed_env_keys: list[str] = Field(default_factory=list)
    allow_patterns: list[str] = Field(default_factory=list)
    deny_patterns: list[str] = Field(default_factory=list)
