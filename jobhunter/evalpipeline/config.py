"""Configuration for the stage-2 evaluation pipeline.

AI runtime settings (config/llm.json — the only runtime LLM source; runtime
settings are decoupled from development settings) and location preferences
from config/filters.json.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from jobhunter.common.json_io import load_json, sha256_text

# AI runtime defaults, used only when config/llm.json does not override them.
AI_TIMEOUT = 300
AI_MAX_RETRIES = 1  # one controlled retry on malformed/failed response
AI_MAX_TOKENS = 2048
AI_TEMPERATURE = 0.0


def load_location_preferences(config: dict[str, Any]) -> dict[str, Any]:
    """Extract location preferences from the filters config, without inventing
    any preference. Returns the raw values plus a hash for cache invalidation."""
    locations = [str(x).strip() for x in (config.get("locations") or []) if str(x).strip()]
    regions = [str(x).strip() for x in (config.get("regions") or []) if str(x).strip()]
    prefs = {"locations": locations, "regions": regions}
    prefs["hash"] = sha256_text(json.dumps(prefs, sort_keys=True))
    return prefs


def preferences_explanation(prefs: dict[str, Any]) -> str:
    """Plain-language explanation of the configured allowed locations, derived
    strictly from the configured values (never invented)."""
    parts = []
    if prefs["locations"]:
        parts.append(
            "Allowed location values (as matched against job listings): "
            + ", ".join(prefs["locations"])
        )
    if prefs["regions"]:
        parts.append("Allowed regions: " + ", ".join(prefs["regions"]))
    if not parts:
        parts.append(
            "No location preferences are configured (locations and regions are "
            "both empty), so there is nothing concrete to check the job against."
        )
    return " ".join(parts)


class AIConfigError(Exception):
    pass


def resolve_ai_config(root: Path) -> dict[str, Any]:
    """Resolve the AI model/endpoint from config/llm.json.

    Runtime settings are decoupled from development settings (opencode.json):
    the evaluator reads ONLY config/llm.json. No API key is invented or
    hardcoded: when the endpoint requires one, the config names the
    environment variable that holds it (``api_key_env``).
    """
    cfg_path = root / "config" / "llm.json"
    cfg = load_json(cfg_path)
    if not isinstance(cfg, dict):
        raise AIConfigError(
            f"Could not read LLM configuration from {cfg_path}; "
            "create it with provider, model and base_url (see config/llm.json)"
        )

    provider = str(cfg.get("provider") or "").strip()
    if not provider:
        raise AIConfigError(f"'provider' is missing in {cfg_path}")

    model = str(cfg.get("model") or "").strip()
    if not model:
        raise AIConfigError(f"'model' is missing in {cfg_path}")

    base_url = str(cfg.get("base_url") or cfg.get("baseURL") or "").strip().rstrip("/")
    if not base_url:
        raise AIConfigError(
            f"'base_url' is missing in {cfg_path}; the script only supports "
            "OpenAI-compatible endpoints"
        )
    if not base_url.startswith(("http://", "https://")):
        raise AIConfigError(f"'base_url' in {cfg_path} is not an http(s) URL")

    api_key_env = cfg.get("api_key_env") or cfg.get("apiKey")
    if api_key_env is not None and not isinstance(api_key_env, str):
        raise AIConfigError(
            f"'api_key_env' in {cfg_path} must be a string or null"
        )
    api_key = os.environ.get(api_key_env) if api_key_env else None

    def _int_setting(name: str, default: int) -> int:
        value = cfg.get(name, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise AIConfigError(f"'{name}' in {cfg_path} must be an integer")
        return value

    def _float_setting(name: str, default: float) -> float:
        value = cfg.get(name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise AIConfigError(f"'{name}' in {cfg_path} must be a number")
        return float(value)

    max_tokens = _int_setting("max_tokens", AI_MAX_TOKENS)
    if max_tokens <= 0:
        raise AIConfigError(f"'max_tokens' in {cfg_path} must be positive")
    temperature = _float_setting("temperature", AI_TEMPERATURE)
    if not (0.0 <= temperature <= 2.0):
        raise AIConfigError(f"'temperature' in {cfg_path} must be between 0 and 2")
    timeout_seconds = _float_setting("timeout_seconds", AI_TIMEOUT)
    if timeout_seconds <= 0:
        raise AIConfigError(f"'timeout_seconds' in {cfg_path} must be positive")
    max_retries = _int_setting("max_retries", AI_MAX_RETRIES)
    if max_retries < 0:
        raise AIConfigError(f"'max_retries' in {cfg_path} must be >= 0")

    return {
        "provider": provider,
        "model": model,
        "base_url": base_url,
        "api_key": api_key,
        "model_ref": f"{provider}/{model}",
        "max_tokens": max_tokens,
        "temperature": temperature,
        "timeout_seconds": timeout_seconds,
        "max_retries": max_retries,
    }
