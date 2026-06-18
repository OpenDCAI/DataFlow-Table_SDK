"""
Configuration management for TableAgent framework.
Provides instance-based configuration to avoid global state conflicts.
"""

import yaml
from pathlib import Path
from typing import Any, Dict, Optional

from tableagent.logger import get_logger

log = get_logger(__name__)


class Config:
    """Instance-based configuration manager."""

    def __init__(self, config_path: str):
        """
        Initialize configuration from YAML file.

        Args:
            config_path: Path to config.yaml file
        """
        self.path = Path(config_path)
        self._cache: Optional[Dict[str, Any]] = None

        if not self.path.exists():
            raise FileNotFoundError(f"Config file not found: {self.path}")

    def load(self, reload: bool = False) -> Dict[str, Any]:
        """Load configuration from YAML file."""
        if self._cache is None or reload:
            with open(self.path, "r", encoding="utf-8") as f:
                self._cache = yaml.safe_load(f) or {}
        return self._cache

    def get(self, key: str) -> Any:
        """
        Get configuration value by dot-notation key.

        Args:
            key: Dot-separated key path (e.g., "api.openai.model")

        Returns:
            Configuration value

        Raises:
            KeyError: If key not found
        """
        config = self.load()
        keys = key.split(".")
        value = config

        for k in keys:
            if isinstance(value, dict) and k in value:
                value = value[k]
            else:
                raise KeyError(f"Config key not found: {key}")

        return value
