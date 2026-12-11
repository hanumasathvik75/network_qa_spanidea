"""Load and persist the Network_QA settings."""

from __future__ import annotations

import json
import os
from pathlib import Path


CONFIG_PATH = Path(__file__).with_name("qa_config.json")


def load_config(path: str | Path = CONFIG_PATH) -> dict:
    config_path = Path(path)
    try:
        with config_path.open(encoding="utf-8") as config_file:
            config = json.load(config_file)
    except FileNotFoundError as error:
        raise RuntimeError(f"Configuration file not found: {config_path}") from error
    except json.JSONDecodeError as error:
        raise RuntimeError(f"Invalid JSON in {config_path}: {error}") from error
    if not isinstance(config, dict):
        raise RuntimeError(f"Configuration in {config_path} must be a JSON object.")
    for required in ("controller_url", "api_prefix", "project_name"):
        if not config.get(required):
            raise RuntimeError(f"Missing required setting {required!r} in {config_path}.")
    return config


def save_config(config: dict, path: str | Path = CONFIG_PATH) -> None:
    """Atomically save config without ever writing console/API passwords."""
    config_path = Path(path)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = config_path.with_suffix(config_path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as config_file:
        json.dump(config, config_file, indent=2)
        config_file.write("\n")
        config_file.flush()
        os.fsync(config_file.fileno())
    temporary.replace(config_path)
