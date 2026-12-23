"""Sequential AI evaluation (Phase 2) with caching.

Evaluations are strictly sequential (one AI request at a time). Cache
invalidation uses content hash + location config hash + profile hash +
prompt version.
"""
from __future__ import annotations

import json
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable

from .ai import (
    AIError,
    AIClient,
    SYSTEM_PROMPT,
    build_user_prompt,
    extract_json_object,
    validate_ai_response,
)
from jobhunter.common.jobs import job_key
from jobhunter.common.json_io import load_json, now_iso, write_json

from .config import AI_MAX_RETRIES

# Prompt version: cache invalidation for evaluations. v3: single combined AI
# call now also checks language requirements and candidate profile fit
# (location/language/profile_fit sub-decisions + combined decision). v2:
# citizenship / security-clearance requirements explicitly classified as
# work_authorization restrictions, and the extractor gained embed-shell recovery.
PROMPT_VERSION = "loc-eval-v3"


def load_cached_evaluations(path: Path) -> dict[str, dict[str, Any]]:
    data = load_json(path)
    if not isinstance(data, dict):
        return {}
    out = {}
    for rec in data.get("evaluations") or []:
        if isinstance(rec, dict) and rec.get("job_key"):
            out[rec["job_key"]] = rec
    return out


def evaluation_cache_valid(rec: dict[str, Any], content_hash: str,
                           config_hash: str) -> bool:
    return (
        rec.get("status") == "evaluated"
        and rec.get("content_hash") == content_hash
        and rec.get("config_hash") == config_hash
        and rec.get("prompt_version") == PROMPT_VERSION
    )


def evaluate_one(client: AIClient, job: dict[str, Any], description: str,
                 prefs: dict[str, Any],
                 profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """One AI evaluation with a controlled retry (count from config/llm.json).
    Raises AIError when the model output cannot be used."""
    user_prompt = build_user_prompt(job, prefs, description, profile)
    max_retries = client.max_retries() if hasattr(client, "max_retries") else AI_MAX_RETRIES
    last_error: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            raw = client.chat(SYSTEM_PROMPT, user_prompt)
        except AIError as exc:
            last_error = exc
            continue
        try:
            parsed = extract_json_object(raw)
            return validate_ai_response(parsed, description)
        except (ValueError, json.JSONDecodeError) as exc:
            last_error = exc
            # Controlled retry: ask the model to fix its output.
            try:
                raw = client.chat(
                    SYSTEM_PROMPT,
                    user_prompt
                    + f"\n\nYour previous response was invalid: {exc}. "
                    "Respond again with ONLY the valid JSON object.",
                )
                parsed = extract_json_object(raw)
                return validate_ai_response(parsed, description)
            except Exception as exc2:
                last_error = exc2
                break
    raise AIError(str(last_error) if last_error else "unknown AI failure")


def _job_identity(job: dict[str, Any]) -> dict[str, Any]:
    """The stable identity fields shared by every evaluation record."""
    return {
        "source_id": job.get("source_id"),
        "title": job.get("title"),
        "company": job.get("company"),
        "url": job.get("url"),
    }


def phase_evaluate(jobs: list[dict[str, Any]],
                   descriptions: dict[str, dict[str, Any]],
                   prefs: dict[str, Any],
                   evaluations_path: Path,
                   reevaluate: bool,
                   client: AIClient,
                   profile: dict[str, Any] | None = None,
                   progress: Callable[[str], None] | None = None) -> dict[str, dict[str, Any]]:
    """Run the sequential AI evaluation phase. Returns {job_key: evaluation}.

    Evaluations are strictly sequential: one AI request at a time, in input
    order. `client` only needs a `.chat(system, user)` method. Cache
    invalidation uses the location prefs hash plus the candidate-profile
    (languages + profile description) hash.
    """
    emit = progress or (lambda msg: print(msg, flush=True))
    to_eval = [(job, descriptions.get(job_key(job))) for job in jobs]

    cached = load_cached_evaluations(evaluations_path)
    results: "OrderedDict[str, dict[str, Any]]" = OrderedDict()

    evaluable: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for job, desc in to_eval:
        if not desc or desc.get("download_status") not in ("success", "cached"):
            results[job_key(job)] = {
                "job_key": job_key(job),
                **_job_identity(job),
                "status": "no_description",
                "decision": None,
                "error": "no successfully downloaded description",
            }
            continue
        evaluable.append((job, desc))

    emit("\nPHASE 2: AI EVALUATION (location + language + profile)")
    model_ref = getattr(getattr(client, "config", None), "get", None)
    if model_ref:
        emit(f"Model: {client.config['model_ref']} | prompt version: {PROMPT_VERSION}\n")
    else:
        emit(f"Prompt version: {PROMPT_VERSION}\n")
    total_eval = len(evaluable)
    pending = []
    for idx, (job, desc) in enumerate(evaluable, start=1):
        key = job_key(job)
        rec = {
            "job_key": key,
            **_job_identity(job),
            "content_hash": desc.get("content_hash"),
            "config_hash": prefs["hash"],
            "profile_hash": (profile or {}).get("hash", ""),
            "prompt_version": PROMPT_VERSION,
        }
        cached_rec = cached.get(key)
        profile_hash = (profile or {}).get("hash", "")
        if (not reevaluate and cached_rec
                and evaluation_cache_valid(cached_rec, desc.get("content_hash", ""),
                                           prefs["hash"])
                and cached_rec.get("profile_hash", "") == profile_hash):
            rec.update({k: v for k, v in cached_rec.items()
                        if k in ("status", "decision", "location", "language",
                                 "profile_fit", "reasoning", "confidence",
                                 "evaluated_at", "note", "evidence_verified")})
            rec.setdefault("status", "evaluated")
            rec["cache_hit"] = True
            results[key] = rec
            emit(f"[cached] {rec.get('title', '?')[:50]} -> {rec.get('decision')}")
            continue
        pending.append((key, job, desc, rec))

    total_pending = len(pending)
    for i, (key, job, desc, rec) in enumerate(pending, start=1):
        title = str(job.get("title") or "?")[:50]
        emit(f"[{i}/{total_pending}] Evaluating {title}")
        try:
            evaluation = evaluate_one(client, job, desc["description_text"],
                                      prefs, profile)
            rec.update(evaluation)
            rec["status"] = "evaluated"
            rec["evaluated_at"] = now_iso()
            rec["cache_hit"] = False
        except AIError as exc:
            rec["status"] = "error"
            rec["error"] = str(exc)
            rec["decision"] = None
            rec["evaluated_at"] = now_iso()
            rec["cache_hit"] = False
            emit(f"    AI error: {exc}")
        results[key] = rec

    # Persist full evaluation state (including errors so they can be retried).
    write_json(evaluations_path, {
        "generated_at": now_iso(),
        "prompt_version": PROMPT_VERSION,
        "config_hash": prefs["hash"],
        "profile_hash": (profile or {}).get("hash", ""),
        "count": len(results),
        "evaluations": list(results.values()),
    })
    return results
