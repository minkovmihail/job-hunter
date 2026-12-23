"""Configuration for the stage-2 evaluation pipeline.

AI runtime settings (config/llm.json — the only runtime LLM source; runtime
settings are decoupled from development settings) and location preferences
from config/filters.json. Language requirements and the candidate profile
description are stage-2-only knobs and also live in config/llm.json.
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

# Default languages spoken by the candidate (stage-2 language check).
DEFAULT_LANGUAGES = ["English"]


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


def load_candidate_profile(ai_config: dict[str, Any]) -> dict[str, Any]:
    """Extract the language + profile-fit check preferences from config/llm.json.

    Returns ``{"languages": [...], "profile_description": str}`` plus a hash
    used for evaluation-cache invalidation. Missing keys fall back to the
    defaults (English only, no profile description) so existing config files
    keep working; values are never invented beyond the defaults.
    """
    raw_languages = ai_config.get("languages")
    if raw_languages is None:
        languages = list(DEFAULT_LANGUAGES)
    elif not isinstance(raw_languages, list) or not all(
        isinstance(x, str) and x.strip() for x in raw_languages
    ):
        raise AIConfigError(
            "'languages' in config/llm.json must be a list of non-empty strings "
            "(e.g. [\"English\"])"
        )
    else:
        languages = [x.strip() for x in raw_languages]

    raw_profile = ai_config.get("profile_description")
    if raw_profile is None:
        profile_description = ""
    elif not isinstance(raw_profile, str):
        raise AIConfigError(
            "'profile_description' in config/llm.json must be a string "
            "(free text describing the candidate)"
        )
    else:
        profile_description = raw_profile.strip()

    profile = {"languages": languages, "profile_description": profile_description}
    profile["hash"] = sha256_text(json.dumps(profile, sort_keys=True))
    return profile


def profile_explanation(profile: dict[str, Any]) -> str:
    """Plain-language explanation of the language + profile preferences,
    derived strictly from the configured values (never invented)."""
    languages = profile.get("languages") or []
    description = profile.get("profile_description") or ""
    parts = []
    if languages:
        parts.append(
            "Languages spoken by the candidate: " + ", ".join(languages) + "."
        )
    else:
        parts.append("No languages are configured, so the language check has "
                     "nothing concrete to compare against.")
    if description:
        parts.append(
            "Candidate profile (free text, provided by the user): " + description
        )
    else:
        parts.append(
            "No candidate profile description is configured, so the profile-fit "
            "check has nothing concrete to compare against."
        )
    return " ".join(parts)


class AIConfigError(Exception):
    pass


def resolve_ai_config(root: Path, llm_config_path: Path | None = None) -> dict[str, Any]:
    """Resolve the AI model/endpoint from config/llm.json.

    Runtime settings are decoupled from development settings (opencode.json):
    the evaluator reads ONLY config/llm.json. No API key is invented or
    hardcoded: when the endpoint requires one, the config names the
    environment variable that holds it (``api_key_env``).

    ``llm_config_path`` overrides the default ``root/config/llm.json``
    (used by tests and the ``--llm-config`` CLI flag). The stage-2 check
    knobs ``languages`` and ``profile_description`` are passed through raw;
    their validation/defaults live in load_candidate_profile().
    """
    cfg_path = llm_config_path or root / "config" / "llm.json"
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

    # Stage-2 check knobs (languages + candidate profile). Kept raw here;
    # the full validation/defaults happen in load_candidate_profile().
    raw_languages = cfg.get("languages")
    if raw_languages is not None:
        if not isinstance(raw_languages, list):
            raise AIConfigError(
                f"'languages' in {cfg_path} must be a list of strings"
            )
        for item in raw_languages:
            if not isinstance(item, str) or not item.strip():
                raise AIConfigError(
                    f"'languages' in {cfg_path} must contain only non-empty strings"
                )

    raw_profile = cfg.get("profile_description")
    if raw_profile is not None and not isinstance(raw_profile, str):
        raise AIConfigError(
            f"'profile_description' in {cfg_path} must be a string"
        )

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
        # None means "not configured"; load_candidate_profile() applies defaults.
        "languages": list(raw_languages) if raw_languages is not None else None,
        "profile_description": raw_profile,
    }
