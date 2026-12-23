"""AI client (OpenAI-compatible endpoint from config/llm.json).

Prompt building, structured response validation and the minimal chat client.
Endpoint, model and runtime settings come exclusively from config/llm.json
(see resolve_ai_config in config.py).

The single AI call per job covers three checks:
location restrictions, language requirements, and candidate profile fit.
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
    profile_explanation,
)

ALLOWED_DECISIONS = ("compatible", "incompatible", "uncertain")
ALLOWED_RESTRICTION_TYPES = (
    "residency",
    "employment_country",
    "work_authorization",
    "remote_work_region",
    "timezone",
)


SYSTEM_PROMPT = """You are a job-description compliance analyzer. Your task is to evaluate a job description against a candidate's configured preferences in three areas:
1. LOCATION restrictions (where the applicant may live/work)
2. LANGUAGE requirements (spoken/written language requirements vs the languages the candidate speaks)
3. PROFILE fit (role type, domain and responsibilities vs the candidate's profile description)

You must NOT evaluate general job suitability beyond these three areas, and you must NOT reject a job merely because a country or language is mentioned.

## Check 1: Location restrictions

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

If the configured location preferences are empty or ambiguous, the location decision is "uncertain" — do not invent preferences.

## Check 2: Language requirements

- Compare the job's language requirements against the languages the candidate speaks (listed in the user prompt).
- Explicit requirements to speak/write/read a language the candidate does NOT speak are INCOMPATIBLE for the language check: "Fluent German required", "native-level French", "Spanish B2", "German and English".
- English-only requirements: ENGLISH IS ALWAYS COMPATIBLE. A requirement that all communication be in English is NOT a restriction when the candidate speaks English.
- "English as a working language", "we communicate in English" and similar statements are requirements the English-speaking candidate satisfies: compatible.
- A requirement for a language the candidate DOES speak is compatible.
- Ambiguous or unclear language expectations ("good communication skills in European languages", "language requirements TBD") are UNCERTAIN for the language check, never a rejection.
- Never treat the mere mention of a language (e.g. "our team speaks German") as a requirement; interpret the actual meaning.

## Check 3: Profile fit

Compare the job's role requirements and responsibilities against the candidate profile description (free text, provided in the user prompt).
- An explicitly stated role type or responsibility the candidate does NOT want (their profile says "not interested in X") is INCOMPATIBLE for the profile check: e.g. a sales-heavy or marketing role, a pure DevOps/SRE role, a people-management role, when the candidate's profile excludes them.
- A role clearly outside the candidate's field (e.g. a job requiring deep backend Java expertise when the profile only covers JavaScript front/back/full-stack) is INCOMPATIBLE only when the description makes the mismatch explicit; otherwise it is at most UNCERTAIN.
- A role matching the candidate's field (JavaScript frontend/backend/full-stack development, consulting/hands-on development) is compatible.
- Subjective or subtle mismatches ("maybe a good fit", "could grow into it"), missing information, or generic job ads with no role detail are UNCERTAIN, never a rejection.
- If no candidate profile description is configured, the profile decision is "uncertain" — do not invent a profile.

## Decisions

For each of the three checks, decide: "compatible" (no conflict with the configured preferences), "incompatible" (the description explicitly requires something that conflicts with them), or "uncertain" (ambiguous, incomplete, or conflicting information that cannot be reliably resolved). Never reject on a mere mention; never treat missing information as a conflict. When in doubt, prefer "uncertain" over a rejection.

The top-level "decision" is the combined verdict, computed by you from the three sub-decisions:
- "incompatible" if ANY of the three sub-decisions is "incompatible";
- otherwise "uncertain" if ANY of the three sub-decisions is "uncertain";
- otherwise "compatible".

Return ONLY valid JSON matching this schema, with no Markdown fences and no commentary:
{
  "decision": "compatible | incompatible | uncertain",
  "location": {
    "decision": "compatible | incompatible | uncertain",
    "has_location_restriction": true,
    "restriction_types": ["residency", "employment_country", "work_authorization", "remote_work_region", "timezone"],
    "restricted_locations": ["United States"],
    "allowed_locations": [],
    "reasoning": "short explanation",
    "evidence": [{"quote": "<exact substring of the description>", "interpretation": "<why it is a restriction>"}],
    "configuration_match": "how the restrictions relate to the configured locations",
    "confidence": 0.99
  },
  "language": {
    "decision": "compatible | incompatible | uncertain",
    "required_languages": ["German"],
    "conflicting_languages": ["German"],
    "reasoning": "short explanation",
    "evidence": [{"quote": "<exact substring of the description>", "interpretation": "<why it is a requirement>"}],
    "configuration_match": "how the requirements relate to the configured languages",
    "confidence": 0.99
  },
  "profile_fit": {
    "decision": "compatible | incompatible | uncertain",
    "matching_aspects": ["JavaScript full-stack development"],
    "conflicting_aspects": ["people-management responsibilities"],
    "reasoning": "short explanation",
    "evidence": [{"quote": "<exact substring of the description>", "interpretation": "<why it conflicts>"}],
    "configuration_match": "how the role relates to the candidate profile",
    "confidence": 0.99
  },
  "reasoning": "short explanation of the combined decision",
  "confidence": 0.99
}

Rules:
- Each sub-object's "decision" must be exactly one of: compatible, incompatible, uncertain.
- The top-level "decision" must follow the combination rule above (worst sub-decision wins: incompatible > uncertain > compatible).
- "restriction_types" may only contain: residency, employment_country, work_authorization, remote_work_region, timezone. Use only applicable types.
- Every evidence "quote" must be an EXACT verbatim substring of the job description. Never invent or paraphrase quotes.
- If a check finds nothing relevant: has_location_restriction=false, restriction_types=[], restricted_locations=[], required_languages=[], conflicting_languages=[], conflicting_aspects=[], evidence=[].
- "confidence" must be a number between 0 and 1.
- Keep each "reasoning" string under 60 words so the JSON stays compact."""


def build_user_prompt(job: dict[str, Any], prefs: dict[str, Any],
                      description: str,
                      profile: dict[str, Any] | None = None) -> str:
    profile = profile or {}
    # Defaults (never invented beyond them): English-only candidate, no profile.
    languages = profile.get("languages") or ["English"]
    profile_description = profile.get("profile_description") or ""
    return f"""## Configured location preferences (from config/filters.json)

Raw configuration:
{json.dumps({"locations": prefs["locations"], "regions": prefs["regions"]}, ensure_ascii=False)}

Explanation derived from the configuration:
{preferences_explanation(prefs)}

## Candidate languages and profile (from config/llm.json)

Raw configuration:
{json.dumps({"languages": languages, "profile_description": profile_description}, ensure_ascii=False)}

Explanation derived from the configuration:
{profile_explanation(profile)}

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

Analyze the description for (1) location restrictions, (2) language requirements conflicting with the candidate's languages, and (3) role/responsibility mismatches with the candidate profile. Respond with the JSON object only."""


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


def _validate_sub_decision(raw: Any, check_name: str) -> dict[str, Any]:
    """Validate one sub-check object (location/language/profile_fit)."""
    if not isinstance(raw, dict):
        raise ValueError(f"{check_name} must be an object")
    decision = str(raw.get("decision", "")).strip().lower()
    if decision not in ALLOWED_DECISIONS:
        raise ValueError(f"{check_name}.decision must be compatible/incompatible/uncertain, got {raw.get('decision')!r}")
    reasoning = raw.get("reasoning")
    if not isinstance(reasoning, str):
        raise ValueError(f"{check_name}.reasoning must be a string")
    configuration_match = raw.get("configuration_match")
    if not isinstance(configuration_match, str):
        raise ValueError(f"{check_name}.configuration_match must be a string")
    evidence_raw = raw.get("evidence") or []
    if not isinstance(evidence_raw, list):
        raise ValueError(f"{check_name}.evidence must be a list")
    evidence = []
    for item in evidence_raw:
        if not isinstance(item, dict):
            raise ValueError(f"{check_name}.evidence entries must be objects")
        quote = item.get("quote")
        interpretation = item.get("interpretation")
        if not isinstance(quote, str) or not quote.strip():
            raise ValueError(f"{check_name}.evidence quote must be a non-empty string")
        if not isinstance(interpretation, str):
            raise ValueError(f"{check_name}.evidence interpretation must be a string")
        evidence.append({"quote": quote, "interpretation": interpretation})
    confidence = raw.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError(f"{check_name}.confidence must be a number")
    confidence = float(confidence)
    if not (0.0 <= confidence <= 1.0):
        raise ValueError(f"{check_name}.confidence must be between 0 and 1")
    return {
        "decision": decision,
        "reasoning": reasoning,
        "evidence": evidence,
        "configuration_match": configuration_match,
        "confidence": confidence,
    }


def validate_ai_response(raw: Any, description_text: str) -> dict[str, Any]:
    """Validate and normalize a parsed AI evaluation. Raises ValueError on
    structural problems. Evidence quotes are checked against the description.

    The response carries three sub-checks (location, language, profile_fit);
    the top-level decision is recomputed deterministically from them so a
    model that contradicts its own sub-decisions cannot slip a rejection or
    approval past the combination rule.
    """
    if not isinstance(raw, dict):
        raise ValueError("AI response is not a JSON object")

    # ---- Location sub-check (accepts legacy flat shape too) ----
    loc_raw = raw.get("location") if isinstance(raw.get("location"), dict) else raw
    location = _validate_sub_decision(loc_raw, "location")

    has_restriction = loc_raw.get("has_location_restriction")
    if not isinstance(has_restriction, bool):
        raise ValueError("location.has_location_restriction must be a boolean")

    restriction_types_raw = loc_raw.get("restriction_types") or []
    if not isinstance(restriction_types_raw, list):
        raise ValueError("restriction_types must be a list")
    restriction_types = []
    for t in restriction_types_raw:
        t = str(t).strip().lower().replace(" ", "_")
        if t not in ALLOWED_RESTRICTION_TYPES:
            raise ValueError(f"Unknown restriction type: {t!r}")
        if t not in restriction_types:
            restriction_types.append(t)

    restricted_locations = _string_list(loc_raw, "restricted_locations")
    allowed_locations = _string_list(loc_raw, "allowed_locations")

    # Consistency checks between decision and restriction flag.
    if location["decision"] == "compatible" and has_restriction:
        # Do not silently accept contradictions; normalize to a conservative
        # uncertain result only when the model claims a restriction exists.
        location["decision"] = "uncertain"
        location["note"] = (
            "Model reported a location restriction but decision 'compatible'; "
            "downgraded to uncertain for manual review."
        )

    # ---- Language sub-check ----
    lang_raw = raw.get("language")
    if not isinstance(lang_raw, dict):
        raise ValueError("'language' sub-check is missing or not an object")
    language = _validate_sub_decision(lang_raw, "language")
    language["required_languages"] = _string_list(lang_raw, "required_languages")
    language["conflicting_languages"] = _string_list(lang_raw, "conflicting_languages")

    # ---- Profile-fit sub-check ----
    prof_raw = raw.get("profile_fit")
    if not isinstance(prof_raw, dict):
        raise ValueError("'profile_fit' sub-check is missing or not an object")
    profile_fit = _validate_sub_decision(prof_raw, "profile_fit")
    profile_fit["matching_aspects"] = _string_list(prof_raw, "matching_aspects")
    profile_fit["conflicting_aspects"] = _string_list(prof_raw, "conflicting_aspects")

    # ---- Combined decision (deterministic combination rule) ----
    sub_decisions = [location["decision"], language["decision"],
                     profile_fit["decision"]]
    if "incompatible" in sub_decisions:
        decision = "incompatible"
    elif "uncertain" in sub_decisions:
        decision = "uncertain"
    else:
        decision = "compatible"

    stated_decision = str(raw.get("decision", "")).strip().lower()
    if stated_decision and stated_decision != decision:
        print(
            f"WARNING: model top-level decision {stated_decision!r} contradicts "
            f"sub-decisions {sub_decisions}; using computed {decision!r}.",
            file=sys.stderr,
        )

    reasoning = raw.get("reasoning")
    if not isinstance(reasoning, str):
        raise ValueError("reasoning must be a string")

    confidence = raw.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError("confidence must be a number")
    confidence = float(confidence)
    if not (0.0 <= confidence <= 1.0):
        raise ValueError("confidence must be between 0 and 1")

    result = {
        "decision": decision,
        "location": {
            **location,
            "has_location_restriction": has_restriction,
            "restriction_types": restriction_types,
            "restricted_locations": restricted_locations,
            "allowed_locations": allowed_locations,
        },
        "language": language,
        "profile_fit": profile_fit,
        "reasoning": reasoning,
        "confidence": confidence,
    }

    # Evidence must be verbatim substrings of the description (all checks).
    norm_desc = _normalize_for_match(description_text)
    for section in ("location", "language", "profile_fit"):
        verified_evidence = []
        for item in result[section]["evidence"]:
            if _normalize_for_match(item["quote"]) in norm_desc:
                verified_evidence.append(item)
            else:
                print(
                    f"WARNING: discarding unverified AI evidence quote "
                    f"(not found verbatim in description): {item['quote'][:80]!r}",
                    file=sys.stderr,
                )
        result[section]["evidence"] = verified_evidence
        result[section]["evidence_verified"] = True
    return result


def _normalize_for_match(text: str) -> str:
    """Whitespace/quote-normalized text used for substring evidence checks."""
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    return re.sub(r"\s+", " ", text)