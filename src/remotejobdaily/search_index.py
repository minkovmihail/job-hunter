from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from .source import fetch_text


def decode_delta_base36(encoded: str) -> list[int]:
    """Decode comma-separated base36 deltas into ascending posting IDs."""
    total = 0
    result: list[int] = []
    for token in encoded.split(","):
        token = token.strip().lower()
        if not token:
            continue
        delta = int(token, 36)
        if delta < 0:
            raise ValueError(f"Negative delta: {token}")
        total += delta
        result.append(total)
    return result


def load_shard(path: Path) -> dict[str, str]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected object in index shard: {path}")
    return value


def fold(value: str) -> str:
    value = unicodedata.normalize("NFD", value.lower())
    return "".join(ch for ch in value if unicodedata.category(ch) != "Mn")


def query_tokens(query: str) -> list[str]:
    # Mirrors the site's lowercasing/diacritic folding and word tokenization.
    words = re.findall(r"[a-z0-9]+", fold(query))
    stop = {"a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "is", "it", "of", "on", "or", "the", "to", "with"}
    return [word for word in words if word not in stop]


def hits_for_prefix(shard: dict[str, str], prefix: str) -> set[int]:
    hits: set[int] = set()
    for word, encoded in shard.items():
        if word.startswith(prefix):
            hits.update(decode_delta_base36(encoded))
    return hits


def search_jobs(dataset: dict[str, Any], shard_dir: Path, query: str) -> list[dict[str, Any]]:
    """Approximate the site's ANDed search: each token must match title/company or index."""
    tokens = query_tokens(query)
    jobs = dataset.get("jobs", [])
    if not tokens:
        return jobs[:]
    shard_cache: dict[str, dict[str, str]] = {}
    result = []
    hit_cache: dict[str, set[int]] = {}
    for job in jobs:
        text = fold(f"{job.get('t', '')} {job.get('e', '')}")
        matched = True
        for token in tokens:
            if token in text:
                continue
            shard_name = re.sub(r"[^a-z0-9]", "_", token[:2])
            if shard_name not in shard_cache:
                path = shard_dir / f"{shard_name}.json"
                shard_cache[shard_name] = load_shard(path) if path.exists() else {}
            if token not in hit_cache:
                hit_cache[token] = hits_for_prefix(shard_cache[shard_name], token)
            if job.get("n") is None or job["n"] not in hit_cache[token]:
                matched = False
                break
        if matched:
            result.append(job)
    return result


def ensure_query_shards(query: str, shard_dir: Path) -> None:
    """Download any missing RemoteJobDaily index shards needed by query."""
    shard_dir.mkdir(parents=True, exist_ok=True)
    names = sorted({re.sub(r"[^a-z0-9]", "_", token[:2]) for token in query_tokens(query)})
    for name in names:
        path = shard_dir / f"{name}.json"
        if path.exists():
            # Validate cached files before trusting them.
            load_shard(path)
            continue
        url = f"https://remotejobdaily.com/s/{name}.json"
        body = fetch_text(url)
        value = json.loads(body)
        if not isinstance(value, dict):
            raise ValueError(f"Expected JSON object from index shard: {url}")
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

def matching_job_keys(
    jobs: list[dict[str, Any]], queries: list[str], shard_dir: Path
) -> tuple[set[str], set[str]]:
    """Return source posting IDs and URLs for jobs matching any include query.

    URLs are essential because some current RemoteJobDaily records no longer
    expose the numeric ``n`` posting ID. Each configured query is ANDed across
    its tokens; the configured query list is ORed.
    """
    ids: set[str] = set()
    urls: set[str] = set()
    compact_jobs = [job.get("raw", {}) for job in jobs]
    dataset = {"jobs": compact_jobs}
    for query in queries:
        if not query_tokens(query):
            continue
        ensure_query_shards(query, shard_dir)
        for raw_job in search_jobs(dataset, shard_dir, query):
            posting_id = raw_job.get("n")
            url = str(raw_job.get("u") or "").strip().rstrip("/")
            if posting_id is not None:
                ids.add(str(posting_id))
            if url:
                urls.add(url)
    return ids, urls


def matching_posting_ids(jobs: list[dict[str, Any]], queries: list[str], shard_dir: Path) -> set[str]:
    """Backward-compatible ID-only helper; prefer matching_job_keys."""
    ids, _urls = matching_job_keys(jobs, queries, shard_dir)
    return ids
