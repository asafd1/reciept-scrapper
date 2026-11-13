"""Load and validate config.yaml into AppConfig."""
import os
from pathlib import Path
import yaml
from .config_schema import AppConfig


def load_config(path: str = "config/config.yaml") -> AppConfig:
    if not os.path.exists(path):
        raise FileNotFoundError(f"Config file not found: {path}")

    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    cfg = AppConfig.model_validate(raw)
    bws_config = Path(cfg.gmail.bws_config_file)
    if not bws_config.is_absolute():
        cfg.gmail.bws_config_file = str((Path(path).resolve().parent / bws_config).resolve())
    token_bws_config = Path(cfg.gmail.token_bws_config_file)
    if not token_bws_config.is_absolute():
        cfg.gmail.token_bws_config_file = str((Path(path).resolve().parent / token_bws_config).resolve())
    resend_bws_config = Path(cfg.errors.resend.bws_config_file)
    if not resend_bws_config.is_absolute():
        cfg.errors.resend.bws_config_file = str((Path(path).resolve().parent / resend_bws_config).resolve())
    vendor_dir = Path(cfg.vendors.directory)
    if not vendor_dir.is_absolute():
        cfg.vendors.directory = str((Path(path).resolve().parent / vendor_dir).resolve())
    return cfg
