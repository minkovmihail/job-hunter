"""AI client (OpenAI-compatible endpoint from config/llm.json).

Prompt building, structured response validation and the minimal chat client.
Endpoint, model and runtime settings come exclusively from config/llm.json
(see resolve_ai_config in config.py).
"""
from __future__ import annotations

import json
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from typing import Any

from .config import (
    AI_MAX_RETRIES,
    AI_MAX_TOKENS,
    AI_TEMPERATURE,
    AI_TIMEOUT,
    preferences_explanation,
)

ALLOWED_DECISIONS = ("compatible", "incompatible", "uncertain")
ALLOWED_RESTRICTION_TYPES = (
    "residency",
    "employment_country",
    "work_authorization",
    "remote_work_region",
    "timezone",
)


SYSTEM_PROMPT = """You are a job-description compliance analyzer. Your ONLY task is to detect location-related restrictions in a job description that may conflict with a candidate's configured location preferences.

You must NOT evaluate general job suitability, skills, salary, seniority, or anything else. You must NOT reject a job merely because a country is mentioned.

Restriction types you must look for:
- residency: the applicant must reside/live in a specific place ("must currently reside in the United States").
- employment_country: the employer can only employ people in specific countries (registered entity, approved payroll countries).
- work_authorization: the applicant must already have the right to work somewhere, or sponsorship is unavailable. This INCLUDES citizenship and vetting requirements that effectively bar non-citizens/non-residents: "U.S. citizenship required", "must be able to pass a background investigation", security-clearance eligibility (e.g. HSPD-12, PIV card, TS/SCI). Such requirements are location/work-authorization restrictions: when the configured preferences are worldwide/open, a "U.S. citizenship required" listing is INCOMPATIBLE.
- remote_work_region: remote work is limited to a region ("Remote within Europe only", "not open to candidates outside the EEA").
- timezone: ONLY when it effectively imposes a geographical limitation (must reside in a country, must work from a specific time-zone region). A generic requirement to overlap with business hours (e.g. "overlap with US Eastern business hours") is NOT automatically a residency restriction.

Critical distinctions:
- Employer headquarters location, office locations, customer locations, and team locations are NOT restrictions on where the applicant must be. ("Our headquarters are in New York. Fully remote, open worldwide." is NOT a US restriction.)
- "Work with our US-based team" is NOT automatically a geographical restriction.
- The country where the job can be performed matters; the country where the applicant must reside matters; work-authorization requirements matter. Interpret the actual meaning, not keyword matches.
- A citizenship or security-clearance requirement (see work_authorization above) IS a restriction even when the listing says "Remote": e.g. "U.S. citizenship and ability to pass an HSPD-12 Tier 2 background investigation and obtain a federal Personal Identity Verification (PIV) card" bars non-US-citizen applicants and must not be treated as unrestricted.

Decision rules:
- compatible: no relevant geographical restriction, or the requirements are compatible with the configured locations.
- incompatible: the description explicitly restricts applicants to locations that conflict with the configured preferences.
- uncertain: ambiguous restrictions, incomplete information, or conflicting statements that cannot be reliably resolved. Never reject on a mere mention of a country; never treat missing information as a restriction. When in doubt, prefer uncertain over a rejection.

If the configured location preferences are empty or ambiguous, return decision "uncertain" and explain why — do not invent preferences.

Return ONLY valid JSON matching this schema, with no Markdown fences and no commentary:
{
  "decision": "compatible | incompatible | uncertain",
  "has_location_restriction": true,
  "restriction_types": ["residency", "employment_country", "work_authorization", "remote_work_region", "timezone"],
  "restricted_locations": ["United States"],
  "allowed_locations": [],
  "reasoning": "short explanation",
  "evidence": [{"quote": "<exact substring of the description>", "interpretation": "<why it is a restriction>"}],
  "configuration_match": "how the restrictions relate to the configured locations",
  "confidence": 0.99
}

Rules:
- "decision" must be exactly one of: compatible, incompatible, uncertain.
- "restriction_types" may only contain: residency, employment_country, work_authorization, remote_work_region, timezone. Use only applicable types.
- Every evidence "quote" must be an EXACT verbatim substring of the job description. Never invent or paraphrase quotes.
- If no restriction is found: has_location_restriction=false, restriction_types=[], restricted_locations=[], evidence=[].
- "confidence" must be a number between 0 and 1."""


def build_user_prompt(job: dict[str, Any], prefs: dict[str, Any], description: str) -> str:
    return f"""## Configured location preferences (from config/filters.json)

Raw configuration:
{json.dumps({"locations": prefs["locations"], "regions": prefs["regions"]}, ensure_ascii=False)}

Explanation derived from the configuration:
{preferences_explanation(prefs)}

## Job metadata

- Title: {job.get("title", "")}
- Employer: {job.get("company", "")}
- Original listed location: {job.get("location", "") or "(none)"}
- Normalized regions: {json.dumps(job.get("regions") or [], ensure_ascii=False)}
- Working-hour regions: {json.dumps(job.get("working_hour_regions") or [], ensure_ascii=False)}

## Full extracted job description

<<<DESCRIPTION_START
{description}
DESCRIPTION_END>>>

Analyze the description for location-related restrictions conflicting with the configured preferences. Respond with the JSON object only."""


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract the first balanced JSON object from model output, tolerating
    stray prose or Markdown fences."""
    text = text.strip()
    # Strip Markdown fences if present
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Scan for a balanced {...} block
    start = text.find("{")
    if start == -1:
        raise ValueError("No JSON object found in AI response")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                candidate = text[start:i + 1]
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
    raise ValueError("Unbalanced JSON object in AI response")


class AIError(Exception):
    pass


def _string_list(raw: dict[str, Any], key: str) -> list[str]:
    """String list field from a parsed response; missing/None becomes []."""
    value = raw.get(key) or []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ValueError(f"{key} must be a list of strings")
    return value


class AIClient:
    """Minimal OpenAI-compatible chat client using stdlib urllib.

    Endpoint, model and runtime settings come exclusively from config/llm.json
    (see resolve_ai_config).
    """

    def __init__(self, config: dict[str, Any]):
        self.config = config

    def max_retries(self) -> int:
        return self.config.get("max_retries", AI_MAX_RETRIES)

    def chat(self, system: str, user: str, max_tokens: int | None = None) -> str:
        payload = {
            "model": self.config["model"],
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens
            if max_tokens is not None
            else self.config.get("max_tokens", AI_MAX_TOKENS),
            "temperature": self.config.get("temperature", AI_TEMPERATURE),
        }
        req = urllib.request.Request(
            self.config["base_url"].rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if self.config.get("api_key"):
            req.add_header("Authorization", f"Bearer {self.config['api_key']}")
        try:
            with urllib.request.urlopen(
                req, timeout=self.config.get("timeout_seconds", AI_TIMEOUT)
            ) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            raise AIError(f"HTTP {exc.code} from AI endpoint: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AIError(f"Network error contacting AI endpoint: {exc}") from exc

        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AIError(f"Unexpected AI response shape: {body!r:.200}") from exc
        if not isinstance(content, str) or not content.strip():
            raise AIError("AI returned empty content")
        return content


def validate_ai_response(raw: Any, description_text: str) -> dict[str, Any]:
    """Validate and normalize a parsed AI evaluation. Raises ValueError on
    structural problems. Evidence quotes are checked against the description."""
    if not isinstance(raw, dict):
        raise ValueError("AI response is not a JSON object")

    decision = str(raw.get("decision", "")).strip().lower()
    if decision not in ALLOWED_DECISIONS:
        raise ValueError(f"Invalid decision: {raw.get('decision')!r}")

    has_restriction = raw.get("has_location_restriction")
    if not isinstance(has_restriction, bool):
        raise ValueError("has_location_restriction must be a boolean")

    restriction_types_raw = raw.get("restriction_types") or []
    if not isinstance(restriction_types_raw, list):
        raise ValueError("restriction_types must be a list")
    restriction_types = []
    for t in restriction_types_raw:
        t = str(t).strip().lower().replace(" ", "_")
        if t not in ALLOWED_RESTRICTION_TYPES:
            raise ValueError(f"Unknown restriction type: {t!r}")
        if t not in restriction_types:
            restriction_types.append(t)

    restricted_locations = _string_list(raw, "restricted_locations")
    allowed_locations = _string_list(raw, "allowed_locations")

    reasoning = raw.get("reasoning")
    if not isinstance(reasoning, str):
        raise ValueError("reasoning must be a string")

    evidence_raw = raw.get("evidence") or []
    if not isinstance(evidence_raw, list):
        raise ValueError("evidence must be a list")
    evidence = []
    for item in evidence_raw:
        if not isinstance(item, dict):
            raise ValueError("evidence entries must be objects")
        quote = item.get("quote")
        interpretation = item.get("interpretation")
        if not isinstance(quote, str) or not quote.strip():
            raise ValueError("evidence quote must be a non-empty string")
        if not isinstance(interpretation, str):
            raise ValueError("evidence interpretation must be a string")
        evidence.append({"quote": quote, "interpretation": interpretation})

    configuration_match = raw.get("configuration_match")
    if not isinstance(configuration_match, str):
        raise ValueError("configuration_match must be a string")

    confidence = raw.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError("confidence must be a number")
    confidence = float(confidence)
    if not (0.0 <= confidence <= 1.0):
        raise ValueError("confidence must be between 0 and 1")

    result = {
        "decision": decision,
        "has_location_restriction": has_restriction,
        "restriction_types": restriction_types,
        "restricted_locations": restricted_locations,
        "allowed_locations": allowed_locations,
        "reasoning": reasoning,
        "evidence": evidence,
        "configuration_match": configuration_match,
        "confidence": confidence,
    }

    # Consistency checks between decision and restriction flag.
    if decision == "compatible" and has_restriction:
        # Do not silently accept contradictions; normalize to a conservative
        # uncertain result only when the model claims a restriction exists.
        result = dict(result)
        result["decision"] = "uncertain"
        result["note"] = (
            "Model reported a location restriction but decision 'compatible'; "
            "downgraded to uncertain for manual review."
        )

    # Evidence must be verbatim substrings of the description.
    norm_desc = _normalize_for_match(description_text)
    verified_evidence = []
    for item in result["evidence"]:
        if _normalize_for_match(item["quote"]) in norm_desc:
            verified_evidence.append(item)
        else:
            print(
                f"WARNING: discarding unverified AI evidence quote "
                f"(not found verbatim in description): {item['quote'][:80]!r}",
                file=sys.stderr,
            )
    result["evidence"] = verified_evidence
    result["evidence_verified"] = True
    return result


def _normalize_for_match(text: str) -> str:
    """Whitespace/quote-normalized text used for substring evidence checks."""
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    return re.sub(r"\s+", " ", text)
