"""Config package — exposes load_config helper."""
from .config_schema import AppConfig
from .loader import load_config

__all__ = ["AppConfig", "load_config"]
