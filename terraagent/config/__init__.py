"""Configuration module for terraagent."""

from terraagent.config.loader import get_config_path, load_config
from terraagent.config.paths import (
    get_bridge_install_dir,
    get_cli_history_path,
    get_data_dir,
    get_logs_dir,
    get_media_dir,
    get_runtime_subdir,
)
from terraagent.config.schema import TerraAgentConfig

__all__ = [
    "TerraAgentConfig",
    "load_config",
    "get_config_path",
    "get_data_dir",
    "get_runtime_subdir",
    "get_media_dir",
    "get_logs_dir",
    "get_cli_history_path",
    "get_bridge_install_dir",
]
