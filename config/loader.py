"""Load and validate config.yaml into AppConfig."""
import os
import json
import tempfile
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
    for settings in (cfg.notifications.email, cfg.notifications.telegram):
        bws_config = Path(settings.bws_config_file)
        if not bws_config.is_absolute():
            settings.bws_config_file = str((Path(path).resolve().parent / bws_config).resolve())
    vendor_dir = Path(cfg.vendors.directory)
    if not vendor_dir.is_absolute():
        cfg.vendors.directory = str((Path(path).resolve().parent / vendor_dir).resolve())
    return cfg


def save_sender_decision(path: str, key: str, sender: str) -> None:
    """Append a sender to an email list while preserving the rest of the YAML."""
    if key not in ("include_senders", "exclude_senders"):
        raise ValueError("Invalid sender list")
    config_path = Path(path)
    text = config_path.read_text(encoding="utf-8")
    raw = yaml.safe_load(text)
    email = raw.setdefault("email", {})
    current = email.get(key) or []
    if sender.casefold() in {str(item).casefold() for item in current}:
        return
    lines = text.splitlines(keepends=True)
    import re
    section = next((i for i, line in enumerate(lines) if re.match(r"^email:\s*(?:#.*)?$", line.rstrip())), None)
    if section is None:
        raise ValueError("Cannot locate email configuration section")
    end = next((i for i in range(section + 1, len(lines)) if re.match(r"^\S", lines[i]) and not lines[i].startswith("#")), len(lines))
    entry = next((i for i in range(section + 1, end) if re.match(rf"^  {key}:\s*(?:\[\])?\s*(?:#.*)?$", lines[i].rstrip())), None)
    if entry is None:
        if key in email:
            raise ValueError(f"Cannot safely update email.{key}; use a YAML block list")
        lines.insert(section + 1, f"  {key}:\n    - {json.dumps(sender, ensure_ascii=False)}\n")
    else:
        lines[entry] = re.sub(r"\[\]", "", lines[entry], count=1)
        lines.insert(entry + 1, f"    - {json.dumps(sender, ensure_ascii=False)}\n")
    updated = "".join(lines)
    yaml.safe_load(updated)
    fd, temp_path = tempfile.mkstemp(dir=str(config_path.resolve().parent), prefix=".sender-config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(updated)
        os.replace(temp_path, config_path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
